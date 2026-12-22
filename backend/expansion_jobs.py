"""Private mailbox for explicit expansion of a single catalog entry and page."""

import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import state_util
from .contracts import FareOffer, iso_date
from .database import Conflict, utc
from .dto import MoneyMinor
from .enrichment_jobs import Job as ManualJob

_LIMIT = 192
_MAX_BYTES = 8 * 1024 * 1024
_REVOCATIONS_FILE = ".pending-revocations.json"
_REVOCATIONS_LIMIT = 256
_REVOCATIONS_MAX_BYTES = 2 * 1024 * 1024
_REVOCATION_PAIRS_LIMIT = 500
_WAIT = timedelta(minutes=10)
_KEEP = timedelta(days=1)
_ACTIVE = ("queued", "running")
_Source = Literal["Ct", "EzTravel"]
_Page = Annotated[int, Field(ge=0, le=166)]


class QueueFull(Conflict):
    """No more room for expansion requests."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class CandidateOffer(FareOffer):
    price_minor: MoneyMinor
    change_fee_minor: MoneyMinor | None = None
    flight: None = None
    itinerary: None = None


class Candidate(_Strict):
    status: Literal["verified", "missing", "changed", "ambiguous", "unavailable"]
    offer: CandidateOffer


class QuoteOffer(CandidateOffer):
    source: _Source | None = None


class Quote(_Strict):
    status: Literal["verified", "new", "changed", "ambiguous", "unknown_source"]
    offer: QuoteOffer

    @model_validator(mode="after")
    def association(self):
        if self.status in ("verified", "new"):
            if not self.offer.source:
                raise ValueError("missing source")
        elif (self.status == "unknown_source" and self.offer.source
              or self.offer.penalties_status not in (None, "skipped")):
            raise ValueError("unverified quote")
        return self


class Result(_Strict):
    status: Literal["ok", "partial", "failed", "unmatched", "skipped", "unavailable"]
    page: _Page
    total: int = Field(ge=0, le=500)
    has_more: bool
    candidates: list[Candidate] = Field(max_length=500)
    quotes: list[Quote] = Field(max_length=3)

    @model_validator(mode="after")
    def pagination(self):
        if (self.has_more != (3 * (self.page + 1) < self.total)
                or len(self.quotes) != min(3, max(0, self.total - self.page * 3))
                or self.total and self.status not in ("ok", "partial")):
            raise ValueError("invalid expansion page")
        return self


class Job(ManualJob):
    source: _Source
    ordinal: int = Field(ge=0, lt=500)
    page: _Page
    requests: int | None = Field(ge=0, le=4)
    result: Result | None
    claimed: bool | None = None

    @model_validator(mode="after")
    def check_result(self):
        if self.result:
            if self.status in _ACTIVE or self.requests is None or self.result.page != self.page:
                raise ValueError("unexpected expansion result")
        elif self.status in ("complete", "partial"):
            raise ValueError("missing expansion result")
        if self.status == "queued" and self.claimed is True:
            raise ValueError("queued job cannot be claimed")
        if self.status == "running" and self.claimed is False:
            raise ValueError("running job must be claimed")
        return self


def _dump(job):
    row = job.model_dump(exclude_none=True)
    row.setdefault("requests", None)
    row.setdefault("result", None)
    return row


def _key(row):
    return tuple(row[k] for k in ("task_id", "run_id", "departure_date", "version", "source", "ordinal", "page"))


def _read(path):
    try:
        data = state_util._read_dict_strict(path, max_bytes=_MAX_BYTES)
    except FileNotFoundError:
        return []
    if data.keys() != {"jobs"} or not isinstance(data["jobs"], list) or len(data["jobs"]) > _LIMIT:
        raise ValueError("invalid expansion queue")
    rows = []
    snapshots = {}
    for raw in data["jobs"]:
        result = raw.get("result") if isinstance(raw, dict) else None
        if isinstance(result, dict) and "candidates_page" in result:
            page = result.pop("candidates_page")
            if type(page) is not int or "candidates" in result:
                raise ValueError("invalid candidate reference")
            result["candidates"] = []
            row = _dump(Job.model_validate(raw))
            # Only share an already validated snapshot from this catalog entry.
            snapshot = snapshots.get((*_key(row)[:-1], page))
            if snapshot is None:
                raise ValueError("missing candidate snapshot")
            row["result"]["candidates"] = snapshot
        else:
            row = _dump(Job.model_validate(raw))
            if row["result"] is not None:
                snapshots[_key(row)] = row["result"]["candidates"]
        rows.append(row)
    if len({_key(row) for row in rows}) != len(rows) or sum(row["status"] == "running" for row in rows) > 1:
        raise ValueError("duplicate expansion requests")
    return rows


def _pack(rows):
    # Rebuild references after expiry so surviving pages remain self-contained.
    jobs = []
    snapshots = {}
    identities = {}
    for row in rows:
        result = row["result"]
        if result and result["candidates"]:
            candidates = result["candidates"]
            scope = _key(row)[:-1]
            identity = (scope, id(candidates))
            if identity not in identities:
                key = (scope, json.dumps(candidates, ensure_ascii=False))
                identities[identity] = snapshots.setdefault(key, row["page"])
            page = identities[identity]
            if page != row["page"]:
                packed = dict(result, candidates_page=page)
                del packed["candidates"]
                row = dict(row, result=packed)
        jobs.append(row)
    return {"jobs": jobs}


@contextmanager
def _queue(directory, now, *, readonly=False):
    directory = Path(directory)
    if (".." in directory.parts or directory.is_symlink() or directory.stat().st_mode & 0o077
            or state_util.fcntl is None):
        raise OSError("expansion queue requires private locked storage")
    path = directory / ".expansion-jobs.json"
    utc(now)  # Reject naive clocks before evaluating expiry.
    if not path.is_symlink() and not path.exists() and readonly:
        yield {}
        return
    with state_util.state_lock(path):
        original = _read(path)
        rows = {}
        for row in original:
            updated = datetime.fromisoformat(row["updated_at"])
            elapsed = now.astimezone(UTC) - updated
            if row["status"] in _ACTIVE and elapsed >= _WAIT:
                if elapsed >= _WAIT + _KEEP:
                    continue
                running = row["status"] == "running"
                row = dict(row, status="failed" if running else "unavailable",
                           requests=None if running else 0, updated_at=utc(updated + _WAIT))
            elif elapsed >= _KEEP:
                continue
            rows[_key(row)] = row
        yield rows
        if not readonly and original != list(rows.values()):
            data = _pack(rows.values())
            if len(json.dumps(data, ensure_ascii=False).encode()) > _MAX_BYTES:
                raise QueueFull("expansion storage full")
            state_util.atomic_write_json(path, data, require_dir_sync=True)


def _new(task_id, run_id, day, version, source, ordinal, page, now):
    stamp = utc(now)
    return _dump(Job(task_id=task_id, run_id=run_id, departure_date=str(iso_date(day)), version=version,
                     source=source, ordinal=ordinal, page=page, created_at=stamp, updated_at=stamp,
                     status="queued", requests=0, result=None, claimed=False))


def is_retryable_unsent(row):
    """True only for a queued job that expired without ever being claimed or dispatched."""
    return (
        isinstance(row, dict)
        and row.get("status") == "unavailable"
        and row.get("requests") == 0
        and row.get("result") is None
        and row.get("claimed") is False
    )


def _previous_page_ok(rows, key):
    if key[-1] == 0:
        return True
    prev = rows.get((*key[:-1], key[-1] - 1))
    return bool(
        prev is not None
        and prev["status"] in ("complete", "partial")
        and prev["result"] is not None
        and prev["result"].get("has_more") is True
    )


def _has_pending_mailbox_revocation_locked(path, scope):
    return any(
        _revocation_scope(row) == scope and row["mailbox_pending"]
        for row in _read_revocations(path)
    )


@contextmanager
def _revocation_lock(directory, *, allow_missing_dir_files=False):
    path = _revocations_path(directory)
    if allow_missing_dir_files:
        jobs_path = Path(directory) / ".expansion-jobs.json"
        if (not path.is_symlink() and not path.exists()
                and not jobs_path.is_symlink() and not jobs_path.exists()):
            yield None
            return
    with state_util.state_lock(path):
        yield path


def lookup(data_dir, task_id, run_id, day, version, source, ordinal, page, now):
    from .revocations import guard_pending

    key = _key(_new(task_id, run_id, day, version, source, ordinal, page, now))
    # Global lock order: .pending-revocations.json.lock -> .expansion-jobs.json.lock.
    with _revocation_lock(data_dir, allow_missing_dir_files=True) as rev_path:
        if rev_path is None:
            return None
        with _queue(data_dir, now, readonly=True) as rows:
            row = rows.get(key)
        if row and row["result"] is not None and (
            guard_pending(Path(data_dir))
            or _has_pending_mailbox_revocation_locked(rev_path, key[:4])
        ):
            return dict(row, status="unavailable", result=None)
        return row


def enqueue(
    data_dir, task_id, run_id, day, version, source, ordinal, page, now,
    *, retry_unsent=False, require_previous=False,
):
    from .revocations import guard_pending

    job = _new(task_id, run_id, day, version, source, ordinal, page, now)
    key = _key(job)
    # Global lock order: .pending-revocations.json.lock -> .expansion-jobs.json.lock.
    with _revocation_lock(data_dir) as rev_path:
        revoked = (guard_pending(Path(data_dir))
                   or _has_pending_mailbox_revocation_locked(rev_path, key[:4]))
        with _queue(data_dir, now) as rows:
            if key in rows:
                existing = rows[key]
                if revoked and existing["result"] is not None:
                    return dict(existing, status="unavailable", result=None)
                if retry_unsent and is_retryable_unsent(existing) and not revoked:
                    if require_previous and page > 0 and not _previous_page_ok(rows, key):
                        raise Conflict("previous expansion page not completed")
                    rows[key] = job
                return rows[key]
            if require_previous and page > 0 and (revoked or not _previous_page_ok(rows, key)):
                raise Conflict("previous expansion page not completed")
            if len(rows) >= _LIMIT:
                raise QueueFull("expansion queue full")
            rows[key] = job
            return rows[key]


def claim(data_dir, now):
    """Publish the running state and release the file lock before provider I/O."""
    try:
        (Path(data_dir) / ".expansion-jobs.json").lstat()
    except FileNotFoundError:
        return None
    with _queue(data_dir, now) as rows:
        if not any(row["status"] == "running" for row in rows.values()):
            for key, row in rows.items():
                if row["status"] == "queued" and row["created_at"] <= utc(now):
                    rows[key] = dict(row, updated_at=utc(now), status="running", claimed=True)
                    return rows[key]
    return None


class _FullOffer(FareOffer):
    source: _Source | None = None
    model_config = ConfigDict(hide_input_in_errors=True)


def _project(result):
    # The selected catalog entry already supplies the flight and itinerary.
    if not isinstance(result, dict):
        raise ValueError("invalid expansion result")
    projected = result.copy()
    for name, limit in (("candidates", 500), ("quotes", 3)):
        rows = result.get(name)
        if not isinstance(rows, list) or len(rows) > limit:
            raise ValueError("invalid expansion rows")
        items = []
        for item in rows:
            if not isinstance(item, dict):
                raise ValueError("invalid expansion item")
            offer = _FullOffer.model_validate(item.get("offer"))
            facts = offer.model_dump(exclude={"flight", "itinerary"}, exclude_none=True)
            items.append(dict(item, offer=facts))
        projected[name] = items
    return projected


def finish(data_dir, job, status, requests, now, result=None):
    if status in _ACTIVE:
        raise ValueError("expected terminal status")
    key = _key(job)
    with _queue(data_dir, now) as rows:
        if rows.get(key) != job or job["status"] != "running":
            raise Conflict("stale expansion claim")
        rows[key] = _dump(Job.model_validate(dict(
            job, status=status, requests=requests, updated_at=utc(now),
            result=_project(result) if result is not None else None,
        )))
        return rows[key]


def invalidate_day(data_dir, task_id, run_id, day, version, now):
    """Revoke published evidence after a collision, retaining counts and original expiry."""
    scope = (task_id, run_id, str(iso_date(day)), version)
    with _queue(data_dir, now) as rows:
        for key, row in rows.items():
            if key[:4] == scope and row["result"] is not None:
                rows[key] = dict(row, status="unavailable", result=None)


class Revocation(_Strict):
    """Durable, handle-free retry record for conflict revocations."""

    task_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    departure_date: str
    version: int = Field(ge=1)
    db_pending: bool
    mailbox_pending: bool
    db_gen: int = Field(ge=0)
    mailbox_gen: int = Field(ge=0)
    offers: list[list[_FullOffer]] = Field(max_length=_REVOCATION_PAIRS_LIMIT)

    @field_validator("departure_date")
    @classmethod
    def check_date(cls, value):
        return str(iso_date(value))

    @field_validator("offers")
    @classmethod
    def check_pairs(cls, value):
        if any(len(pair) != 2 for pair in value):
            raise ValueError("expected offer pairs")
        return value

    @model_validator(mode="after")
    def pending_evidence(self):
        if self.db_pending != bool(self.offers) or (self.db_pending and not self.db_gen):
            raise ValueError("inconsistent database revocation")
        return self


def _revocation_scope(row):
    return (row["task_id"], row["run_id"], row["departure_date"], row["version"])


def _revocations_path(directory):
    directory = Path(directory)
    if (".." in directory.parts or directory.is_symlink() or directory.stat().st_mode & 0o077
            or state_util.fcntl is None):
        raise OSError("revocation queue requires private locked storage")
    return directory / _REVOCATIONS_FILE


def _read_revocations(path):
    try:
        data = state_util._read_dict_strict(path, max_bytes=_REVOCATIONS_MAX_BYTES)
    except FileNotFoundError:
        return []
    if data.keys() != {"revocations"} or not isinstance(data["revocations"], list):
        raise ValueError("invalid revocation queue")
    if len(data["revocations"]) > _REVOCATIONS_LIMIT:
        raise ValueError("invalid revocation queue")
    rows = [Revocation.model_validate(item).model_dump(exclude_none=True)
            for item in data["revocations"]]
    if len({_revocation_scope(row) for row in rows}) != len(rows):
        raise ValueError("duplicate revocation scopes")
    return rows


def _sync_dir(directory):
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_revocations(path, rows):
    if not rows:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        else:
            _sync_dir(path.parent)
        return
    if len(rows) > _REVOCATIONS_LIMIT:
        raise QueueFull("revocation queue full")
    payload = {"revocations": rows}
    if len(json.dumps(payload, ensure_ascii=False).encode()) > _REVOCATIONS_MAX_BYTES:
        raise QueueFull("revocation storage full")
    state_util.atomic_write_json(path, payload, require_dir_sync=True)


def _pair_key(pair):
    return json.dumps(pair, sort_keys=True, separators=(",", ":"))


def record_revocation(data_dir, task_id, run_id, day, version, pairs):
    """Persist an idempotent tombstone before dropping in-memory conflict state."""
    day_str = str(iso_date(day))
    validated_pairs = []
    for orig, enr in pairs:
        orig_norm = _FullOffer.model_validate(orig).model_dump(exclude_none=True)
        enr_norm = _FullOffer.model_validate(enr).model_dump(exclude_none=True)
        if orig_norm != enr_norm:
            validated_pairs.append([orig_norm, enr_norm])
    path = _revocations_path(data_dir)
    scope = (task_id, run_id, day_str, version)
    with state_util.state_lock(path):
        rows = {_revocation_scope(r): r for r in _read_revocations(path)}
        previous = rows.get(scope)
        if previous is None:
            entry = dict(
                task_id=task_id, run_id=run_id, departure_date=day_str, version=version,
                db_pending=False, mailbox_pending=False, db_gen=0, mailbox_gen=0, offers=[],
            )
            mailbox_only = dict(entry, mailbox_pending=True, mailbox_gen=1)
        else:
            entry = dict(previous, offers=list(previous["offers"]))
            mailbox_only = dict(previous, mailbox_pending=True, mailbox_gen=previous["mailbox_gen"] + 1)
        entry["mailbox_pending"] = True
        entry["mailbox_gen"] += 1
        overflow = False
        if validated_pairs:
            existing = {_pair_key(p) for p in entry["offers"]}
            added = False
            for pair in validated_pairs:
                key = _pair_key(pair)
                if key not in existing:
                    if len(entry["offers"]) >= _REVOCATION_PAIRS_LIMIT:
                        overflow = True
                        break
                    existing.add(key)
                    entry["offers"].append(pair)
                    added = True
            if added or not entry["db_pending"]:
                entry["db_pending"] = True
                entry["db_gen"] += 1
        rows[scope] = Revocation.model_validate(entry).model_dump(exclude_none=True)
        try:
            _write_revocations(path, list(rows.values()))
        except QueueFull:
            # Always persist mailbox_pending even when DB offer pairs overflow byte limits.
            rows[scope] = Revocation.model_validate(mailbox_only).model_dump(exclude_none=True)
            _write_revocations(path, list(rows.values()))
            raise
        if overflow:
            raise QueueFull("revocation offers full")


def list_revocations(data_dir):
    path = _revocations_path(data_dir)
    try:
        path.lstat()
    except FileNotFoundError:
        return []
    with state_util.state_lock(path):
        return _read_revocations(path)


def ack_revocation(data_dir, task_id, run_id, day, version, *, db_gen=None, mailbox_gen=None):
    path = _revocations_path(data_dir)
    scope = (task_id, run_id, str(iso_date(day)), version)
    with state_util.state_lock(path):
        rows = {_revocation_scope(r): r for r in _read_revocations(path)}
        entry = rows.get(scope)
        if entry is None:
            return
        if db_gen is not None and entry["db_pending"] and entry["db_gen"] == db_gen:
            entry["db_pending"] = False
            entry["offers"] = []
        if mailbox_gen is not None and entry["mailbox_pending"] and entry["mailbox_gen"] == mailbox_gen:
            entry["mailbox_pending"] = False
        if not entry["db_pending"] and not entry["mailbox_pending"]:
            rows.pop(scope, None)
        _write_revocations(path, list(rows.values()))


def has_pending_mailbox_revocation(data_dir, scope):
    path = _revocations_path(data_dir)
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    with state_util.state_lock(path):
        return _has_pending_mailbox_revocation_locked(path, scope)
