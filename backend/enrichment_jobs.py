"""Bounded mailbox for manual requests. No matching handles or supplier data.

Expired claims are terminal. Only a failed, unsent preflight may release a
claim within the original queue deadline. Only the worker
that still has the original one-shot in-memory match can dispatch requests.
"""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import state_util
from .contracts import iso_date
from .database import Conflict, utc

_LIMIT = 128
_WAIT = timedelta(minutes=10)
_KEEP = timedelta(days=1)
_ACTIVE = ("queued", "running")
_Id = Annotated[str, Field(pattern="^[0-9a-f]{32}$")]


class QueueFull(Conflict):
    """The bounded manual queue cannot admit another job."""


class Job(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    task_id: _Id
    run_id: _Id
    departure_date: str
    version: int = Field(gt=0, lt=2**63)
    created_at: str
    updated_at: str
    status: Literal["queued", "running", "complete", "partial", "unavailable", "failed"]
    requests: int | None = Field(ge=0, le=6)

    @field_validator("departure_date")
    @classmethod
    def day(cls, value):
        return date.fromisoformat(iso_date(value)).isoformat()

    @field_validator("created_at", "updated_at")
    @classmethod
    def timestamp(cls, value):
        if len(value) > 32 or utc(datetime.fromisoformat(value)) != value:
            raise ValueError("invalid job time")
        return value

    @model_validator(mode="after")
    def consistent(self):
        if (self.updated_at < self.created_at
                or (self.status in _ACTIVE and self.requests != 0)
                or (self.status != "failed" and self.requests is None)
                or (self.status == "queued" and self.created_at != self.updated_at)):
            raise ValueError("inconsistent manual request")
        return self


def _key(row):
    return row["task_id"], row["run_id"], row["departure_date"]


def _read(path):
    try:
        data = state_util._read_dict_strict(path, max_bytes=65536)
    except FileNotFoundError:
        return []
    if data.keys() != {"jobs"} or not isinstance(data["jobs"], list) or len(data["jobs"]) > _LIMIT:
        raise ValueError("invalid manual queue")
    rows = [Job.model_validate(row).model_dump() for row in data["jobs"]]
    if len({_key(row) for row in rows}) != len(rows) or sum(row["status"] == "running" for row in rows) > 1:
        raise ValueError("duplicate manual requests")
    return rows


@contextmanager
def _queue(directory, now, *, readonly=False, lock_missing=False):
    directory = Path(directory)
    if (".." in directory.parts or directory.is_symlink() or directory.stat().st_mode & 0o077
            or state_util.fcntl is None):
        raise OSError("manual queue requires private locked storage")
    path = directory / ".enrichment-jobs.json"
    stamp = utc(now)
    if not path.is_symlink() and not path.exists() and readonly and not lock_missing:
        yield {}
        return
    with state_util.state_lock(path):
        original = _read(path)
        rows = {}
        for row in original:
            elapsed = now.astimezone(UTC) - datetime.fromisoformat(row["updated_at"])
            if row["status"] in _ACTIVE and elapsed >= _WAIT:
                running = row["status"] == "running"
                row = dict(row, status="failed" if running else "unavailable",
                           requests=None if running else 0, updated_at=max(row["updated_at"], stamp))
            elif elapsed >= _KEEP:
                continue
            rows[_key(row)] = row
        yield rows
        if not readonly and original != list(rows.values()):
            state_util.atomic_write_json(path, {"jobs": list(rows.values())}, require_dir_sync=True)


def lookup(data_dir, task_id, run_id, day, now):
    """Read an existing result without triggering work."""
    with _queue(data_dir, now, readonly=True) as rows:
        return rows.get((task_id, run_id, str(iso_date(day))))


def enqueue(data_dir, task_id, run_id, day, version, now):
    stamp = utc(now)
    job = Job(task_id=task_id, run_id=run_id, departure_date=str(iso_date(day)), version=version,
              created_at=stamp, updated_at=stamp, status="queued", requests=0).model_dump()
    with _queue(data_dir, now) as rows:
        key = _key(job)
        if key in rows:
            if rows[key]["version"] != version:
                raise Conflict("manual request already bound to another version")
            return rows[key]
        if len(rows) >= _LIMIT:
            raise QueueFull("manual queue full")
        rows[key] = job
        return job


def claim(data_dir, now):
    """Publish the running state and release the file lock before provider I/O."""
    try:
        (Path(data_dir) / ".enrichment-jobs.json").lstat()
    except FileNotFoundError:
        return None
    with _queue(data_dir, now) as rows:
        if not any(row["status"] == "running" for row in rows.values()):
            for key, row in rows.items():
                if row["status"] == "queued" and row["created_at"] <= utc(now):
                    rows[key] = dict(row, updated_at=utc(now), status="running")
                    return rows[key]
    return None


def release_unsent(data_dir, job, now):
    """Only for a storage failure before the worker consumes a match."""
    key = _key(job)
    with _queue(data_dir, now) as rows:
        if rows.get(key) != job or job["status"] != "running":
            raise Conflict("stale manual claim")
        expired = now.astimezone(UTC) - datetime.fromisoformat(job["created_at"]) >= _WAIT
        rows[key] = dict(job, status="unavailable" if expired else "queued",
                         updated_at=utc(now) if expired else job["created_at"])


def finish(data_dir, job, status, requests, now):
    if status in _ACTIVE:
        raise ValueError("expected terminal status")
    key = _key(job)
    with _queue(data_dir, now) as rows:
        if rows.get(key) != job or job["status"] != "running":
            raise Conflict("stale manual claim")
        rows[key] = Job.model_validate(dict(
            job, status=status, requests=requests, updated_at=utc(now)
        )).model_dump()
        return rows[key]
