"""Read shared restrictions and recover a confirmed denial between detail rounds."""

from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import os
import re
import stat
import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

import cli_policy
import state_util

STATE = ".scraper_state.json"
PENDING = STATE + state_util.RELEASE_PENDING_SUFFIX
HISTORY = ".stop-actions.json"
DENIALS = ("http_401", "http_403", "access_page")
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
    reason: Literal["http_401", "http_403", "access_page"] | None = None


class Status(BaseModel):
    kind: Literal["clear", "blocked", "cooldown", "in_flight", "unknown"]
    reason: Literal["http_401", "http_403", "access_page", "http_429", "http_503", "clock_unavailable",
                    "retry_after_out_of_range", "detail_in_flight"] | None = None
    source: Literal["Ct", "EzTravel"] | None = None
    issued: datetime | None = None
    until: datetime | None = None
    now: datetime = Field(default_factory=lambda: datetime.now(UTC))
    revision: str | None = None
    incident_id: str | None = Field(default=None, exclude=True)
    release_pending: bool = Field(default=False, exclude=True)
    incident_unknown: bool = Field(default=False, exclude=True)
    wait_source: Literal["provider", "local"] | None = None
    wait_verified: bool = False
    releasable: bool = False
    history_available: bool = True
    actions: list[Action] = Field(default_factory=list)


class Refused(Exception):
    pass


class _SnapshotChanged(ValueError):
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
        raise _SnapshotChanged("state changed")
    revision = hashlib.sha256(f"{info.st_dev}-{info.st_ino}-{info.st_ctime_ns}".encode()).hexdigest()
    return state, revision


def _describe(state, revision):
    now = cli_policy._finite_epoch_number(time.time())
    if now is None or cli_policy._active_cooldown_state_unverifiable(state, now):
        return Status(kind="unknown")
    marker = state.get("request_blocked")
    issued = cli_policy._finite_epoch_number(state.get("rate_limit_issued_at"))
    until = cli_policy._finite_epoch_number(state.get("rate_limit_until"))
    if marker == "detail_in_flight":
        return Status(kind="in_flight", reason=marker)
    if "request_blocked" in state:
        kind = "blocked"
    elif until is not None and until > now:
        kind = "cooldown"
    else:
        return Status(kind="clear")

    event = state.get("detail_stop")
    if not isinstance(event, dict):
        event = {}
    reason = marker if marker in MARKERS else None
    if kind == "cooldown" and event.get("reason") in ("http_429", "http_503"):
        if issued is not None and event.get("issued") == issued:
            reason = event["reason"]
    event_id = event.get("id")
    if not isinstance(event_id, str) or not re.fullmatch("[0-9a-f]{32}", event_id):
        event_id = None
    matches = reason is not None and event.get("reason") == reason
    if reason in ("clock_unavailable", "retry_after_out_of_range"):
        matches = event.get("reason") in ("http_429", "http_503")
    paired = (
        issued is not None and until is not None
        and cli_policy._finite_epoch_number(event.get("issued")) == issued
        and cli_policy._finite_epoch_number(event.get("until")) == until
    )
    verified = (
        matches and event_id is not None and paired
        and (event.get("retry_after_evidence") == "parsed" or (
            event.get("retry_after_evidence") == "absent"
            and until >= issued + cli_policy.RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS
        ))
        and event.get("clamped") is False and event.get("clock_unavailable") is False
    )
    legacy_match = issued is not None and event.get("issued") == issued and "until" not in event
    clock_failure = (
        event.get("clock_unavailable") is True and "issued" in event and "until" in event
        and event["issued"] is None and event["until"] is None
    )
    incident = event_id if matches and (paired or legacy_match or clock_failure) else None
    source = None
    if incident:
        source = event.get("source")
    if kind == "blocked" and not verified and "detail_stop" in state and not (matches and legacy_match):
        # An expired pair may belong to an earlier stop. A clamped deadline
        # is also never the provider's full waiting period.
        if not (matches and paired and event.get("clock_unavailable") is False):
            issued = None
        until = None
    return Status(
        kind=kind, revision=revision, reason=reason, incident_id=incident,
        source=source if source in ("Ct", "EzTravel") else None,
        incident_unknown="detail_stop" in state and incident is None,
        wait_source=("local" if event.get("retry_after_evidence") == "absent" else "provider") if verified else None,
        wait_verified=verified, releasable=verified and kind == "blocked" and reason in DENIALS and until <= now,
        now=datetime.fromtimestamp(now, UTC),
        issued=datetime.fromtimestamp(issued, UTC) if issued is not None else None,
        until=datetime.fromtimestamp(until, UTC) if until is not None else None,
    )


def current(root):
    try:
        try:
            snapshot = _read(root / STATE)
        except _SnapshotChanged:
            # A release may atomically replace a denial while we read it.
            snapshot = _read(root / STATE)
        # Read the interlock last: a clear snapshot cannot become visible
        # until both the state and the release action have been synced.
        if state_util.release_pending(root / STATE):
            return Status(kind="unknown", release_pending=True)
        return _describe(*snapshot)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return Status(kind="unknown")


def worker_status(root):
    """Distinguish a live release from a marker left by an interrupted writer."""
    status = current(root)
    if not status.release_pending:
        return status
    try:
        # The writer holds HISTORY across both publication and unlink. Sample
        # once before notifications, never holding a lock across delivery.
        fd = state_util.try_acquire_state_lock(root / HISTORY)
        if fd is None:
            return status
        try:
            # The writer finished between our reads, or the marker is orphaned.
            latest = current(root)
            if not latest.release_pending:
                return latest
        finally:
            os.close(fd)
    except OSError:
        pass
    return Status(kind="unknown")


def _actions(root):
    try:
        data, revision = _read(root / HISTORY)
    except _SnapshotChanged:
        # A concurrent release atomically replaced the history during GET.
        data, revision = _read(root / HISTORY)
    if revision is None:
        return []
    rows = data.get("actions")
    if not isinstance(rows, list) or len(rows) > 50:
        raise ValueError("invalid stop history")
    return [Action.model_validate(row) for row in rows]


def report(root):
    status = current(root)
    try:
        status.actions = _actions(root)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        status.history_available = False
        status.releasable = False
    return status


@contextmanager
def _bounded_lock(path, deadline, *, round_lock=False):
    if state_util.fcntl is None:
        raise Refused("unavailable")
    acquire = state_util.try_acquire_lock if round_lock else state_util.try_acquire_state_lock
    fd = None
    try:
        while time.monotonic() < deadline:
            fd = acquire(path)
            if fd is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Refused("busy")
            time.sleep(min(0.1, remaining))
        if fd is None or time.monotonic() >= deadline:
            raise Refused("busy")
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise Refused("unavailable")
        yield
    finally:
        if fd is not None:
            os.close(fd)


def release(root, body):
    deadline = time.monotonic() + 3.0
    path = root / STATE
    with _bounded_lock(root / HISTORY, deadline):
        # Do not bury the unresolved action under stale POST retries.
        if state_util.release_pending(path):
            raise Refused("unavailable")
        previous = _actions(root)
        if len(previous) == 50:
            oldest_busy = next((i for i in reversed(range(50)) if previous[i].result == "busy"), -1)
            previous.pop(oldest_busy)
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
            with _bounded_lock(path, deadline, round_lock=True), _bounded_lock(path, deadline):
                state, revision = _read(path)
                if revision != body.revision:
                    raise Refused("changed")
                status = _describe(state, revision)
                if not status.releasable:
                    raise Refused("unavailable")
                action.reason = status.reason
                failure = "backup_failed"
                backup = root / f".stop-backup-{action.id}.json"
                state_util.atomic_write_json(backup, state, require_dir_sync=True)
                if _read(backup)[0] != state:
                    raise Refused("backup_failed")
                latest, latest_revision = _read(path)
                if latest_revision != revision or not _describe(latest, latest_revision).releasable:
                    raise Refused("changed")
                failure = "uncertain"
                # Publish only after BOTH writes are durable. An interrupted
                # release leaves the marker for offline inspection. If its final
                # unlink is lost to power failure we conservatively stop again.
                pending = root / PENDING
                state_util.atomic_write_json(pending, {"id": action.id}, require_dir_sync=True)
                del state["request_blocked"]
                # Consume this proof. A legacy collector setting the same
                # marker later must not be able to inherit a verified wait.
                del state["detail_stop"]
                state_util.atomic_write_json(path, state, require_dir_sync=True)
                record("released")
                pending.unlink()
                # Unlock errors after publication cannot undo a durable audit.
                failure = None
        except Refused as err:
            record(err.args[0])
            raise
        except (ValueError, OSError, TypeError, OverflowError, RecursionError):
            if failure is not None:
                record(failure)
            raise
