"""Persistent API queue and independent single-host worker repository."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import logging
import os
import stat
from uuid import uuid4

from sqlalchemy import LargeBinary, case, func, literal_column, select
from sqlalchemy.dialects.sqlite import insert

from .contracts import TaskSpec
from .database import migrate, utc, Conflict, NotFound, _get, _page, _UNSET
from .observations import Observations
from .schema import price_observations as prices
from .schema import monitor_tasks as tasks, runs, worker_state, pending_evaluations

__all__ = ["Store", "Conflict", "NotFound", "migrate", "utc"]

RUN_ORDER = (runs.c.created_at.desc(), literal_column("runs.rowid").desc())
ACTIVE = ("queued", "running")
FINAL = (
    "succeeded",
    "empty",
    "partial",
    "failed",
    "cancelled",
    "interrupted",
    "config_error",
)
ERROR_CODES = ("budget", "timeout", "rate_limited", "provider", "config", "internal")


def _readable(snapshot, created_at):
    """Exclude damaged rows before LIMIT/OFFSET and SQLAlchemy JSON decoding."""
    try:
        if not isinstance(snapshot, str) or not isinstance(created_at, str):
            return False
        TaskSpec.model_validate_json(snapshot)
        return datetime.fromisoformat(created_at).utcoffset() is not None
    except (ValueError, TypeError, OverflowError, RecursionError):
        return False


def _config_page(conn, query, spec, limit, offset):
    conn.connection.driver_connection.create_function("readable_config", 2, _readable)
    query = query.where(func.readable_config(spec, spec.table.c.created_at))
    return _page(conn, query, limit, offset)


def _enqueue(conn, task, now, trigger, spec):
    old = (
        conn.execute(
            select(runs).where(runs.c.task_id == task["id"], runs.c.status.in_(ACTIVE))
        )
        .mappings()
        .first()
    )
    if old:
        return dict(old)
    if spec.expired(now):
        raise Conflict("all departures have expired")
    start, end = spec.dates(now)
    key = uuid4().hex
    conn.execute(
        runs.insert().values(
            id=key,
            task_id=task["id"],
            task_version=task["version"],
            snapshot=spec.model_dump(mode="json"),
            status="queued",
            trigger=trigger,
            created_at=utc(now),
            planned=((end - start).days + 1) * len(spec.sources),
        )
    )
    return _get(conn, runs, key)


def _validate_result(conn, run, values):
    # record_price restricts rows to the claimed window and source set.
    # The unique constraint makes a count sufficient to prove coverage.
    rows = conn.execute(
        select(prices.c.status, prices.c.complete, prices.c.observed_at).where(
            prices.c.run_id == run["id"]
        )
    ).all()
    if not rows or len(rows) != values.get("completed", run["completed"]):
        raise ValueError("progress must match recorded observations")
    if any(row.observed_at > values["finished_at"] for row in rows):
        # Clock rollback or provider drift. Do not leave the queue running or
        # evaluate prices which the history view must discard.
        conn.execute(
            prices.update()
            .where(
                prices.c.run_id == run["id"],
                prices.c.observed_at > values["finished_at"],
            )
            .values(complete=False)
        )
        values.update(status="failed", error="provider")
        return
    has_price = any(row.status == "price" for row in rows)
    complete = (
        values["error"] is None
        and len(rows) == run["planned"]
        and all(row.complete and row.status in ("price", "sold_out") for row in rows)
    )
    if complete:
        expected = "succeeded" if has_price else "empty"
    elif has_price or any(row.complete and row.status == "sold_out" for row in rows):
        expected = "partial"
    else:
        raise ValueError("no usable observations")
    if values["status"] != expected:
        raise ValueError("status inconsistent with observation coverage")


def _editable_task(conn, task_id, version):
    # Replacing a corrupt legacy specification must not decode its old JSON.
    task = (
        conn.execute(
            select(
                tasks.c.version,
                tasks.c.next_run_at.cast(LargeBinary).label("raw_due"),
                tasks.c.spec.cast(LargeBinary).label("raw_spec"),
            ).where(tasks.c.id == task_id, ~tasks.c.deleted)
        )
        .mappings()
        .first()
    )
    if not task:
        raise NotFound("resource not found")
    if type(version) is not int or version != task["version"]:
        raise Conflict("stale task version")
    return task


def _parse_due(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def _next_interval(spec, now):
    # Intervals measure elapsed time even across daylight-saving transitions.
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    try:
        due = now.astimezone(UTC) + timedelta(minutes=spec.interval_minutes)
        return None if spec.expired(due) else utc(due)
    except OverflowError as exc:
        raise ValueError("schedule time outside supported range") from exc


def _updated_schedule(previous, spec, due, now):
    if not spec.enabled or spec.expired(now):
        return None
    if not previous.enabled or previous.expired(now):
        return utc(now)
    parsed = _parse_due(due) if due is not None else None
    if due is not None and parsed is None:
        return utc(now)
    try:
        if parsed is not None and previous.expired(parsed):
            parsed = None
    except OverflowError:
        return utc(now)
    if parsed is None and (
        previous.end_date is None
        or spec.end_date is None
        or spec.end_date > previous.end_date
        or spec.timezone != previous.timezone
    ):
        return utc(now)
    if previous.interval_minutes != spec.interval_minutes:
        return _next_interval(spec, now)
    if parsed is None:
        return None
    try:
        return None if spec.expired(parsed) else utc(parsed)
    except OverflowError:
        return utc(now)


class Store(Observations):
    def create_task(self, spec: TaskSpec, now: datetime):
        spec = TaskSpec.model_validate(spec)
        key, stamp = uuid4().hex, utc(now)
        with self.write() as conn:
            conn.execute(
                tasks.insert().values(
                    id=key,
                    version=1,
                    spec=spec.model_dump(mode="json"),
                    created_at=stamp,
                    updated_at=stamp,
                    next_run_at=stamp
                    if spec.enabled and not spec.expired(now)
                    else None,
                )
            )
            return _get(conn, tasks, key)

    def get_task(self, task_id, *, version=None):
        with self.engine.connect() as conn:
            return _get(conn, tasks, task_id, _UNSET if version is None else version)

    def list_tasks(self, limit=50, offset=0, *, include_latest=False):
        with self.engine.connect() as conn:
            query = (
                select(tasks)
                .where(~tasks.c.deleted)
                .order_by(tasks.c.created_at, tasks.c.id)
            )
            if include_latest:
                latest = (
                    select(runs.c.status)
                    .where(runs.c.task_id == tasks.c.id)
                    .order_by(*RUN_ORDER)
                    .limit(1)
                    .scalar_subquery()
                )
                query = query.add_columns(latest.label("latest_status"))
            return _config_page(conn, query, tasks.c.spec, limit, offset)

    def update_task(self, task_id, spec: TaskSpec, version: int, now: datetime):
        with self.write() as conn:
            task = _editable_task(conn, task_id, version)
            spec = TaskSpec.model_validate(spec)
            if not spec.enabled or spec.expired(now):
                next_run_at = None
            else:
                raw_due = task["raw_due"]
                if raw_due is None:
                    due = None
                elif isinstance(raw_due, (bytes, bytearray)):
                    try:
                        due = bytes(raw_due).decode("utf-8")
                    except UnicodeDecodeError:
                        due = raw_due
                else:
                    due = raw_due
                try:
                    previous = TaskSpec.model_validate_json(task["raw_spec"])
                except (ValueError, TypeError, RecursionError, OverflowError):
                    next_run_at = utc(now)  # A repaired task starts a new schedule.
                else:
                    next_run_at = _updated_schedule(previous, spec, due, now)
            conn.execute(
                tasks.update()
                .where(tasks.c.id == task_id)
                .values(
                    version=version + 1,
                    updated_at=utc(now),
                    spec=spec.model_dump(mode="json"),
                    next_run_at=next_run_at,
                )
            )
            return _get(conn, tasks, task_id)

    def delete_task(self, task_id, version: int):
        with self.write() as conn:
            _editable_task(conn, task_id, version)
            if conn.scalar(
                select(runs.c.id).where(
                    runs.c.task_id == task_id, runs.c.status.in_(ACTIVE)
                )
            ):
                raise Conflict("cancel or finish active run before deletion")
            conn.execute(
                tasks.update()
                .where(tasks.c.id == task_id)
                .values(
                    version=version + 1,
                    deleted=True,
                    next_run_at=None,
                )
            )

    def enqueue(self, task_id, now, trigger="manual", *, version=None):
        if trigger not in ("manual", "scheduled", "cli"):
            raise ValueError("invalid trigger")
        with self.write() as conn:
            task = _get(conn, tasks, task_id, _UNSET if version is None else version)
            run = _enqueue(
                conn, task, now, trigger, TaskSpec.model_validate(task["spec"])
            )

            if version is not None and run["task_version"] != version:
                raise Conflict("active run uses another task version")
            return run

    def enqueue_due(self, now):
        stamp = utc(now)
        with self.write() as conn:
            due = conn.scalars(
                select(tasks.c.id)
                .where(
                    ~tasks.c.deleted,
                    tasks.c.next_run_at.is_not(None),
                    tasks.c.next_run_at <= stamp,
                )
                .order_by(tasks.c.next_run_at, tasks.c.id)
                .limit(100)
            ).all()
            result = []
            for key in due:
                # Pause corrupt legacy rows until an edit restores their schedule.
                next_run_at = None
                try:
                    task = _get(conn, tasks, key)
                    spec = TaskSpec.model_validate(task["spec"])
                    parsed_due = _parse_due(task["next_run_at"])
                    if (
                        parsed_due is not None
                        and spec.enabled
                        and not spec.expired(now)
                        and not spec.expired(parsed_due)
                    ):
                        result.append(_enqueue(conn, task, now, "scheduled", spec))
                        next_run_at = _next_interval(spec, now)
                except (ValueError, TypeError, RecursionError, OverflowError):
                    logging.getLogger(__name__).warning(
                        "Invalid task or queued run %s", key
                    )
                conn.execute(
                    tasks.update()
                    .where(tasks.c.id == key)
                    .values(next_run_at=next_run_at)
                )
            future = conn.scalars(
                select(tasks.c.id).where(
                    ~tasks.c.deleted,
                    tasks.c.next_run_at.is_not(None),
                    tasks.c.next_run_at > stamp,
                )
            ).all()
            for key in future:
                retire = False
                try:
                    task = _get(conn, tasks, key)
                    spec = TaskSpec.model_validate(task["spec"])
                    parsed_due = _parse_due(task["next_run_at"])
                    if (
                        not spec.enabled
                        or spec.expired(now)
                        or parsed_due is None
                        or spec.expired(parsed_due)
                    ):
                        retire = True
                except (ValueError, TypeError, RecursionError, OverflowError):
                    logging.getLogger(__name__).warning(
                        "Invalid task or queued run %s", key
                    )
                    retire = True
                if retire:
                    conn.execute(
                        tasks.update()
                        .where(tasks.c.id == key)
                        .values(next_run_at=None)
                    )
            return result

    def get_run(self, run_id):
        with self.engine.connect() as conn:
            return _get(conn, runs, run_id)

    def list_runs(self, task_id=None, limit=50, offset=0):
        query = select(runs).order_by(*RUN_ORDER)
        if task_id is not None:
            query = query.where(runs.c.task_id == task_id)
        with self.engine.connect() as conn:
            return _config_page(conn, query, runs.c.snapshot, limit, offset)

    @contextmanager
    def worker_lock(self, now):
        """Hold for the entire worker lifetime. A previous owner's work cannot resume."""
        import fcntl

        path = self.path.with_name(self.path.name + ".worker.lock")
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags, 0o600), "r+b") as lock:
            info = os.fstat(lock.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
            ):
                raise OSError("unsafe worker lock")
            os.fchmod(lock.fileno(), 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Conflict("worker already running") from None
            with self.write() as conn:
                conn.execute(
                    runs.update()
                    .where(runs.c.status == "running")
                    .values(
                        status=case(
                            (runs.c.cancel_requested, "cancelled"), else_="interrupted"
                        ),
                        finished_at=utc(now),
                    )
                )
            self.heartbeat(now)
            yield self

    def heartbeat(self, now):
        with self.write() as conn:
            stamp = utc(now)
            conn.execute(
                insert(worker_state)
                .values(id=1, heartbeat_at=stamp)
                .on_conflict_do_update(
                    index_elements=["id"], set_={"heartbeat_at": stamp}
                )
            )

    def health(self, now=None):
        current = datetime.now(UTC) if now is None else now
        utc(current)
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            rows = conn.execute(
                select(
                    tasks.c.spec.cast(LargeBinary).label("raw_spec"),
                    tasks.c.next_run_at.cast(LargeBinary).label("raw_due"),
                ).where(~tasks.c.deleted, tasks.c.next_run_at.is_not(None))
            ).all()
            valid_dues = []
            for row in rows:
                try:
                    raw_spec, raw_due = row.raw_spec, row.raw_due
                    if not isinstance(raw_spec, (bytes, bytearray)) or not isinstance(
                        raw_due, (bytes, bytearray)
                    ):
                        continue
                    spec = TaskSpec.model_validate_json(raw_spec)
                    parsed = _parse_due(bytes(raw_due).decode("utf-8"))
                    if (
                        not spec.enabled
                        or spec.expired(current)
                        or parsed is None
                        or spec.expired(parsed)
                    ):
                        continue
                    valid_dues.append(parsed.astimezone(UTC))
                except (
                    ValueError,
                    TypeError,
                    RecursionError,
                    OverflowError,
                    UnicodeDecodeError,
                ):
                    continue
            return {
                "heartbeat_at": conn.scalar(select(worker_state.c.heartbeat_at)),
                "queue_depth": conn.scalar(
                    select(func.count())
                    .select_from(runs)
                    .where(runs.c.status == "queued")
                ),
                "next_run_at": utc(min(valid_dues)) if valid_dues else None,
                "last_success_at": conn.scalar(
                    select(func.max(runs.c.finished_at)).where(
                        runs.c.status.in_(("succeeded", "empty"))
                    )
                ),
                "last_failure_at": conn.scalar(
                    select(func.max(runs.c.finished_at)).where(
                        runs.c.status.in_(("failed", "interrupted", "config_error"))
                    )
                ),
            }

    def claim(self, now):
        utc(now)
        with self.write() as conn:
            if conn.scalar(select(runs.c.id).where(runs.c.status == "running")):
                return None
            while True:
                key = conn.scalar(
                    select(runs.c.id)
                    .where(runs.c.status == "queued")
                    .order_by(runs.c.created_at, runs.c.id)
                    .limit(1)
                )
                if key is None:
                    return None
                try:
                    run = _get(conn, runs, key)
                    spec = TaskSpec.model_validate(run["snapshot"])
                    start, end = spec.run_dates(
                        datetime.fromisoformat(run["created_at"]), now
                    )
                except (ValueError, TypeError, RecursionError, OverflowError):
                    conn.execute(
                        runs.update()
                        .where(runs.c.id == key)
                        .values(
                            status="config_error", error="config", finished_at=utc(now)
                        )
                    )
                    continue
                break
            planned = max(0, (end - start).days + 1) * len(spec.sources)
            conn.execute(
                runs.update()
                .where(runs.c.id == key)
                .values(status="running", started_at=utc(now), planned=planned)
            )
            return _get(conn, runs, key)

    def cancel(self, run_id, now):
        with self.write() as conn:
            run = _get(conn, runs, run_id)
            if run["status"] not in ACTIVE:
                return run
            values = {"cancel_requested": True}
            if run["status"] == "queued":
                values.update(status="cancelled", finished_at=utc(now))
            conn.execute(runs.update().where(runs.c.id == run_id).values(**values))
            return _get(conn, runs, run_id)

    def progress(self, run_id, *, completed, requests):
        return self._advance(run_id, completed, requests)

    def finish(self, run_id, status, now, *, completed=None, requests=None, error=None):
        if status not in FINAL or (error is not None and error not in ERROR_CODES):
            raise ValueError("invalid final status or error code")
        return self._advance(
            run_id,
            completed,
            requests,
            status=status,
            finished_at=utc(now),
            error=error,
        )

    def _advance(self, run_id, completed, requests, **values):
        with self.write() as conn:
            run = _get(conn, runs, run_id)
            if run["status"] != "running":
                raise Conflict("run is not active")
            for k, n in (("completed", completed), ("requests", requests)):
                if n is not None:
                    if (
                        type(n) is not int
                        or n < run[k]
                        or (k == "completed" and n > run["planned"])
                    ):
                        raise ValueError("invalid progress")
                    values[k] = n
            if "status" in values and run["cancel_requested"]:
                values["status"] = "cancelled"
            elif values.get("status") in ("succeeded", "empty", "partial"):
                _validate_result(conn, run, values)
            conn.execute(runs.update().where(runs.c.id == run_id).values(**values))
            if values.get("status") in ("succeeded", "partial"):
                conn.execute(pending_evaluations.insert().values(run_id=run_id))
            return _get(conn, runs, run_id)

    def unfinished_evaluations(self, *, task_id=None, deferred=()):
        """Fair batch by queue depth, then insertion order, even on clock rollback."""
        seq = literal_column("pending_evaluations.rowid")
        query = select(pending_evaluations.c.run_id).join(runs)
        if task_id is not None:
            query = query.where(runs.c.task_id == task_id).order_by(seq).limit(1)
        else:
            if deferred:
                blocked = (
                    select(runs.c.task_id)
                    .where(runs.c.id.in_(deferred))
                    .correlate(None)
                )
                query = query.where(runs.c.task_id.not_in(blocked))
            depth = func.row_number().over(partition_by=runs.c.task_id, order_by=seq)
            query = query.order_by(depth, seq).limit(20)
        with self.engine.connect() as conn:
            return list(conn.scalars(query))

    def evaluation_complete(self, run_id):
        with self.write() as conn:
            conn.execute(
                pending_evaluations.delete().where(
                    pending_evaluations.c.run_id == run_id
                )
            )
