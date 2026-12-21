"""Private mailbox for explicit expansion of a single catalog entry and page."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

import state_util
from .contracts import FareOffer, iso_date
from .database import Conflict, utc
from .dto import MoneyMinor
from .enrichment_jobs import Job as ManualJob

_LIMIT = 192
_MAX_BYTES = 8 * 1024 * 1024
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

    @model_validator(mode="after")
    def check_result(self):
        if self.result:
            if self.status in _ACTIVE or self.requests is None or self.result.page != self.page:
                raise ValueError("unexpected expansion result")
        elif self.status in ("complete", "partial"):
            raise ValueError("missing expansion result")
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
                     status="queued", requests=0, result=None))


def lookup(data_dir, task_id, run_id, day, version, source, ordinal, page, now):
    key = _key(_new(task_id, run_id, day, version, source, ordinal, page, now))
    with _queue(data_dir, now, readonly=True) as rows:
        return rows.get(key)


def enqueue(data_dir, task_id, run_id, day, version, source, ordinal, page, now):
    job = _new(task_id, run_id, day, version, source, ordinal, page, now)
    key = _key(job)
    with _queue(data_dir, now) as rows:
        if key not in rows:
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
                    rows[key] = dict(row, updated_at=utc(now), status="running")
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
