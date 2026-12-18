"""Application queries shared by local adapters. No scheduler or provider imports."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import stat
from threading import Lock
import time

from sqlalchemy import select

import cli_policy
import request_ledger
import state_util

from .calendar import Criteria, ExportCache, OfflineCalendar, Result
from .channels import Channels, ChannelTestCooldown, ConfigUnavailable
from .contracts import TaskSpec
from .database import _get
from .history import calendar_rows
from .schema import monitor_tasks as tasks, runs
from .store import RUN_ORDER, Conflict, NotFound, Store

__all__ = ["ChannelTestCooldown", "Conflict", "MonitorService", "NotFound"]


def _request_status(data_dir: Path, now: datetime):
    try:
        used = request_ledger.read_used(data_dir / request_ledger.LEDGER_FILENAME)
    except (OSError, request_ledger.UnverifiableClockRollbackError):
        used = None
    blocked = used is None or used >= request_ledger.DAILY_REQUEST_BUDGET
    in_flight = False
    until = None
    state_path = data_dir / ".scraper_state.json"
    try:
        if not stat.S_ISREG(state_path.lstat().st_mode):
            raise ValueError("invalid state file")
        state = state_util._read_dict_strict(state_path)
        in_flight = state.get("request_blocked") == "detail_in_flight"
        blocked |= "request_blocked" in state
        blocked |= cli_policy._active_cooldown_state_unverifiable(state, now.timestamp())
        for key in ("rate_limit_issued_at", "rate_limit_until"):
            value = state.get(key, 0)
            if type(value) not in (float, int):
                raise ValueError("invalid cooldown")
            if value > now.timestamp():
                blocked = True
                if key == "rate_limit_until":
                    until = datetime.fromtimestamp(value, UTC)
    except FileNotFoundError:
        pass
    except (ValueError, OSError, OverflowError):
        blocked = True
    return {
        "daily_limit": request_ledger.DAILY_REQUEST_BUDGET,
        "daily_used": used,
        "blocked": blocked,
        "detail_in_flight": in_flight,
        "cooldown_until": until,
    }


class MonitorService(Store):
    """Extend the existing queue service with read models for the operator."""

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "monitor.sqlite3")
        self.channels = Channels(data_dir)
        self._calendar_lock = Lock()
        self._exports = ExportCache()

    def health(self):
        return super().health() | _request_status(self.path.parent, datetime.now(UTC))

    def channel_summary(self):
        return self.channels.summary()

    def configure_channel(self, channel, enabled, values):
        self.channels.update(channel, enabled, values)

    def queue_channel_test(self, channel):
        self.channels.queue_test(channel)

    def request_recovery(self, delivery_id):
        try:
            revisions = self.channels.enabled_revisions(warnings=True)
        except (ConfigUnavailable, OSError, ValueError, RecursionError):
            revisions = None
        return self.recover_delivery(delivery_id, datetime.now(UTC), revisions)

    def _scan_calendar(self, criteria, start, end, now, max_age):
        # The shared parsed-export cache is single-reader. Never let a slow
        # directory occupy the API thread pool or hold an open DB connection.
        if not self._calendar_lock.acquire(blocking=False):
            raise OSError("calendar busy")
        directory = self.path.parent / "calendar"
        try:
            deadline = time.monotonic() + 2

            def checkpoint(_):
                if time.monotonic() >= deadline:
                    raise TimeoutError

            try:
                directory.lstat()
                calendar = OfflineCalendar(directory, max_age, exports=self._exports)
                skipped = calendar.scan(criteria, start, end, now, checkpoint)
            except FileNotFoundError:
                return [
                    Result(start + timedelta(days=i), "missing")
                    for i in range((end - start).days + 1)
                ], 0
            rows = calendar.query(criteria, start, end, now, checkpoint=checkpoint)
            return rows, skipped
        except (ValueError, OverflowError):
            raise OSError("calendar unavailable") from None
        finally:
            self._calendar_lock.release()

    def calendar_status(self, task_id, *, version=None):
        task = self.get_task(task_id, version=version)
        spec = TaskSpec.model_validate(task["spec"])
        if spec.mode != "calendar":
            raise ValueError("expected calendar task")
        criteria = Criteria(origin=spec.origin, destination=spec.destination)
        now = datetime.now(UTC)
        start, end = spec.run_dates(now, now)
        max_age = timedelta(days=7)
        rows, skipped = (
            ([], 0)
            if end < start
            else self._scan_calendar(criteria, start, end, now, max_age)
        )
        missing = [r.date for r in rows if r.status not in ("price", "sold_out")]
        windows = {
            r.first_month: r.observed_at
            for r in rows
            if r.first_month and r.observed_at
        }
        with self.engine.connect() as conn:
            last_success = conn.scalar(
                select(runs.c.finished_at)
                .where(
                    runs.c.task_id == task_id,
                    runs.c.task_version == task["version"],
                    runs.c.status.in_(("succeeded", "empty", "partial")),
                    runs.c.finished_at.is_not(None),
                )
                .order_by(*RUN_ORDER)
                .limit(1)
            )
            _get(conn, tasks, task_id, task["version"])
        return dict(
            source=criteria.source,
            checked_at=now,
            last_success_at=last_success,
            total_days=len(rows),
            fresh_days=len(rows) - len(missing),
            stale_days=sum(r.status == "stale" for r in rows),
            missing_dates=missing,
            windows=[
                dict(first_month=month, observed_at=stamp, valid_until=stamp + max_age)
                for month, stamp in sorted(windows.items())
            ],
            skipped_files=skipped,
            http_requests=0,
            source_requests=None,
        )

    def calendar(self, task_id, start, end, *, version=None):
        self.get_task(task_id, version=version)
        rows = calendar_rows(self, task_id, start, end)
        if version is not None:
            self.get_task(task_id, version=version)
        return rows

    def prices(
        self,
        task_id,
        start,
        end,
        source,
        limit,
        offset,
        *,
        version=None,
        observed_since=None,
        trend=False,
    ):
        spec = self.get_task(task_id, version=version)["spec"]
        rows = self.list_prices(
            task_id,
            start,
            end,
            origin=spec["origin"],
            destination=spec["destination"],
            mode=spec["mode"],
            allowed_sources=spec["sources"],
            source=source,
            audit=True,
            observed_since=observed_since,
            trend=trend,
            limit=limit,
            offset=offset,
        )
        if version is not None:
            self.get_task(task_id, version=version)
        return rows
