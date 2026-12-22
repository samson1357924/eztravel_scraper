"""Read shared restrictions and recover a confirmed denial while collectors are offline."""

from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import os
import stat
import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

import cli_policy
import state_util

STATE = ".scraper_state.json"
HISTORY = ".stop-actions.json"
DENIALS = ("http_401", "http_403")
MARKERS = (*DENIALS, "detail_in_flight", "clock_unavailable", "retry_after_out_of_range")


class Release(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    permission_confirmed: bool


class Action(BaseModel):
    at: datetime
    result: Literal["started", "released", "busy", "changed", "unconfirmed", "unavailable", "backup_failed", "uncertain"]
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    actor: Literal["admin"] = "admin"
    reason: Literal["http_401", "http_403"] | None = None


class Status(BaseModel):
    kind: Literal["clear", "blocked", "cooldown", "in_flight", "unknown"]
    reason: Literal["http_401", "http_403", "http_429", "http_503", "clock_unavailable",
                    "retry_after_out_of_range", "detail_in_flight"] | None = None
    source: Literal["Ct", "EzTravel"] | None = None
    issued: datetime | None = None
    until: datetime | None = None
    now: datetime = Field(default_factory=lambda: datetime.now(UTC))
    revision: str | None = None
    actions: list[Action] = Field(default_factory=list)


class Refused(Exception):
    pass


def _read(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}, None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("unsafe state")
    state = state_util._read_dict_strict(path)
    after = path.lstat()
    if (info.st_ino, info.st_ctime_ns) != (after.st_ino, after.st_ctime_ns):
        raise ValueError("state changed")
    revision = hashlib.sha256(f"{info.st_dev}-{info.st_ino}-{info.st_ctime_ns}".encode()).hexdigest()
    return state, revision


def _describe(state, revision):
    now = time.time()
    if cli_policy._active_cooldown_state_unverifiable(state, now):
        return Status(kind="unknown")
    marker = state.get("request_blocked")
    issued = state.get("rate_limit_issued_at")
    until = state.get("rate_limit_until")
    event = state.get("detail_stop")
    source = None
    reason = marker if marker in MARKERS else None
    if isinstance(event, dict) and issued is not None and event.get("issued") == issued:
        if marker is None and event.get("reason") in ("http_429", "http_503"):
            reason = event["reason"]
        if event.get("reason") == reason and event.get("source") in ("Ct", "EzTravel"):
            source = event["source"]
    if marker == "detail_in_flight":
        return Status(kind="in_flight", reason=marker)
    if "request_blocked" in state:
        kind = "blocked"
    elif until is not None and until > now:
        kind = "cooldown"
    else:
        return Status(kind="clear")
    return Status(
        kind=kind, revision=revision, source=source, reason=reason,
        issued=datetime.fromtimestamp(issued, UTC) if issued is not None else None,
        until=datetime.fromtimestamp(until, UTC) if until is not None else None,
    )


def current(root):
    try:
        return _describe(*_read(root / STATE))
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return Status(kind="unknown")


def _actions(root):
    data, _ = _read(root / HISTORY)
    return [Action.model_validate(row) for row in data.get("actions", [])[:50]]


def report(root):
    status = current(root)
    status.actions = _actions(root)
    return status


@contextmanager
def _offline(root):
    # Same worker singleton as Store.worker_lock, without startup DB mutations.
    import fcntl

    path = root / "monitor.sqlite3.worker.lock"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "r+b") as worker:
        info = os.fstat(worker.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise Refused("unavailable")
        try:
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("busy") from None
        fd = state_util.try_acquire_lock(root / STATE)
        if fd is None:
            raise Refused("busy")
        try:
            with state_util.state_lock(root / STATE):
                yield
        finally:
            os.close(fd)


def release(root, body):
    path = root / STATE
    with state_util.state_lock(root / HISTORY):
        previous = _actions(root)[:49]
        action = Action(at=datetime.now(UTC), id=uuid4().hex, result="started")

        def record(result):
            action.result = result
            state_util.atomic_write_json(
                root / HISTORY, {"actions": [a.model_dump(mode="json") for a in [action, *previous]]},
                require_dir_sync=True,
            )

        record("started")
        failure = "unavailable"
        try:
            if not body.permission_confirmed:
                raise Refused("unconfirmed")
            with _offline(root):
                state, revision = _read(path)
                if revision != body.revision:
                    raise Refused("changed")
                status = _describe(state, revision)
                if status.kind != "blocked" or status.reason not in DENIALS or not status.issued or not status.until:
                    raise Refused("unavailable")
                action.reason = status.reason
                if status.until > status.now:
                    raise Refused("unavailable")
                failure = "backup_failed"
                backup = root / f".stop-backup-{action.id}.json"
                state_util.atomic_write_json(backup, state, require_dir_sync=True)
                if _read(backup)[0] != state:
                    raise Refused("backup_failed")
                if _read(path)[1] != revision or time.time() < state["rate_limit_until"]:
                    raise Refused("changed")
                failure = "uncertain"
                del state["request_blocked"]
                state_util.atomic_write_json(path, state, require_dir_sync=True)
        except Refused as err:
            record(err.args[0])
            raise
        except (ValueError, OSError, TypeError, OverflowError, RecursionError):
            record(failure)
            raise
        record("released")
