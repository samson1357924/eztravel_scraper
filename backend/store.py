"""Persistent API queue and independent single-host worker repository."""

from contextlib import contextmanager
from datetime import datetime, timedelta
import logging
from uuid import uuid4

from sqlalchemy import case, func, literal_column, select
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
        select(prices.c.status, prices.c.complete).where(prices.c.run_id == run["id"])
    ).all()
    if not rows or len(rows) != values.get("completed", run["completed"]):
        raise ValueError("progress must match recorded observations")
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
            select(tasks.c.version, tasks.c.next_run_at).where(
                tasks.c.id == task_id, ~tasks.c.deleted
            )
        )
        .mappings()
        .first()
    )
    if not task:
        raise NotFound("resource not found")
    if type(version) is not int or version != task["version"]:
        raise Conflict("stale task version")
    return task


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
                    next_run_at=stamp if spec.enabled else None,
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
            return _page(conn, query, limit, offset)

    def update_task(self, task_id, spec: TaskSpec, version: int, now: datetime):
        with self.write() as conn:
            task = _editable_task(conn, task_id, version)
            spec = TaskSpec.model_validate(spec)
            due = task["next_run_at"] or utc(now)
            conn.execute(
                tasks.update()
                .where(tasks.c.id == task_id)
                .values(
                    version=version + 1,
                    updated_at=utc(now),
                    spec=spec.model_dump(mode="json"),
                    next_run_at=due if spec.enabled else None,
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
        with self.write() as conn:
            due = conn.scalars(
                select(tasks.c.id)
                .where(~tasks.c.deleted, tasks.c.next_run_at <= utc(now))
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
                except (ValueError, RecursionError, OverflowError):
                    logging.getLogger(__name__).warning("Paused invalid task %s", key)
                else:
                    if spec.enabled:
                        result.append(_enqueue(conn, task, now, "scheduled", spec))
                        next_run_at = utc(
                            now + timedelta(minutes=spec.interval_minutes)
                        )
                conn.execute(
                    tasks.update()
                    .where(tasks.c.id == key)
                    .values(next_run_at=next_run_at)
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
            return _page(conn, query, limit, offset)

    @contextmanager
    def worker_lock(self, now):
        """Hold for the entire worker lifetime. A previous owner's work cannot resume."""
        import fcntl

        with self.path.with_name(self.path.name + ".worker.lock").open("a") as lock:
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

    def health(self):
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            return {
                "heartbeat_at": conn.scalar(select(worker_state.c.heartbeat_at)),
                "queue_depth": conn.scalar(
                    select(func.count())
                    .select_from(runs)
                    .where(runs.c.status == "queued")
                ),
                "next_run_at": conn.scalar(select(func.min(tasks.c.next_run_at))),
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
                except (ValueError, RecursionError, OverflowError):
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

    def unfinished_evaluations(self, *, task_id=None):
        """Return the next batch, or just the head of one task's entire queue."""
        query = (
            select(pending_evaluations.c.run_id)
            .join(runs)
            # Inserted on finish by the single worker. UUIDs do not order ties.
            .order_by(runs.c.finished_at, literal_column("pending_evaluations.rowid"))
            .limit(20 if task_id is None else 1)
        )
        if task_id is not None:
            query = query.where(runs.c.task_id == task_id)
        with self.engine.connect() as conn:
            return list(conn.scalars(query))

    def evaluation_complete(self, run_id):
        with self.write() as conn:
            conn.execute(
                pending_evaluations.delete().where(
                    pending_evaluations.c.run_id == run_id
                )
            )
