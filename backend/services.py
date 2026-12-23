"""Application queries shared by local adapters. No scheduler or provider imports."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import json
import stat
from threading import Lock
import time
from zoneinfo import ZoneInfo

from sqlalchemy import LargeBinary, func, select, text
from sqlalchemy.exc import OperationalError

import cli_policy
import request_ledger
import state_util

from . import enrichment_jobs, expansion_jobs, simulation
from .expansion_lookup import lookup_offer
from .calendar import Criteria, ExportCache, OfflineCalendar, Result
from .catalog_read import catalog_flags, catalog_page
from .channels import Channels, ChannelTestCooldown, ConfigUnavailable
from .contracts import TaskSpec
from .database import _get, normalized_due
from .history import calendar_rows, scope_counts
from .offers import _checked_offers, comparison
from .reliability import summarize
from .schema import (
    deliveries,
    monitor_tasks as tasks,
    notification_events,
    pending_evaluations,
    price_observations,
    runs,
)
from .store import _editable_task, _updated_schedule
from .store import RUN_ORDER, Conflict, NotFound, Store, recent_results, retained_history, pending_scope_change

__all__ = ["ChannelTestCooldown", "Conflict", "MonitorService", "NotFound"]


def _history_scope(spec, scope):
    if scope is not None and spec.mode != "detail":
        raise ValueError("scopes require detail searches")
    return scope or spec.fare_scope


_REQUIRED_SUMMARY_KEYS = ("status", "departure_date", "observed_at", "source", "price_minor", "complete", "offers")


def _summary_offer(row, original, scope):
    for key in _REQUIRED_SUMMARY_KEYS:
        if key not in row:
            raise KeyError(key)
    offers = row["offers"]
    if original is None or row["status"] != "price" or not isinstance(offers, list) or not offers:
        return None
    try:
        valid = _checked_offers(row, original, scope, date.fromisoformat(row["departure_date"]))
        # Partial legacy rows may lose unstructured quotes during validation.
        # Never promote a sibling, even if it has the same price.
        if valid and valid[0] == offers[0]:
            return dict(valid[0], observed_at=row["observed_at"])
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        return None
    return None


def _same_offer_search(current, original, scope):
    return (
        current.origin == original.origin
        and current.destination == original.destination
        and (original.retain_connecting or original.fare_scope == scope)
        and current.mode == original.mode
        and set(current.sources) == set(original.sources)
    )


def _request_status(data_dir: Path, now: datetime):
    try:
        used, policy = request_ledger.read_budget_snapshot(data_dir / request_ledger.LEDGER_FILENAME)
        limit = policy["daily_limit"]
        general_limit = request_ledger.general_limit(policy)
    except (OSError, ValueError, request_ledger.UnverifiableClockRollbackError):
        policy = {}
        used = limit = general_limit = None
    reasons = []
    if used is None or limit is None:
        reasons.append("ledger")
    elif used >= limit:
        reasons.append("budget")
    elif used >= general_limit:
        reasons.append("general_budget")
    remaining = None if used is None or limit is None else max(0, limit - used)
    in_flight = False
    until = None
    state_path = data_dir / ".scraper_state.json"
    try:
        if not stat.S_ISREG(state_path.lstat().st_mode):
            raise ValueError("invalid state file")
        state = state_util._read_dict_strict(state_path)
        in_flight = state.get("request_blocked") == "detail_in_flight"
        if "request_blocked" in state:
            reasons.append("in_flight" if in_flight else "restriction")
        if cli_policy._active_cooldown_state_unverifiable(state, now.timestamp()):
            reasons.append("state")
        for key in ("rate_limit_issued_at", "rate_limit_until"):
            value = state.get(key, 0)
            if type(value) not in (float, int):
                raise ValueError("invalid cooldown")
            if value > now.timestamp():
                if key == "rate_limit_until":
                    until = datetime.fromtimestamp(value, UTC)
                    reasons.append("cooldown")
                elif "state" not in reasons:
                    reasons.append("state")
    except FileNotFoundError:
        pass
    except (ValueError, OSError, OverflowError):
        if "state" not in reasons:
            reasons.append("state")
    return {
        "daily_limit": limit,
        "general_limit": general_limit,
        "daily_warning_percent": policy.get("warning_percent"),
        "reserve_percent": policy.get("reserve_percent"),
        "daily_used": used,
        "daily_remaining": remaining,
        "general_remaining": None if remaining is None else max(0, general_limit - used),
        "notification_remaining": remaining,
        "pause_reasons": reasons,
        "blocked": bool(reasons),
        "detail_in_flight": in_flight,
        "cooldown_until": until,
    }


def _request_costs(spec, days, count):
    costs = dict(base=0, retry=0, always=0, notify=0, manual=0)
    if spec.live_calendar and days > 0:
        # A rolling interval may straddle a month boundary even with two days.
        months = 1 + (days + 26) // 28
        if spec.start_date and spec.end_date:
            last = spec.end_date
            first = last - timedelta(days=days - 1)
            months = 12 * (last.year - first.year) + last.month - first.month + 1
        costs["base"] = count * ((months + 1) // 2)
    if spec.mode == "detail":
        departures = days * count
        costs["base"] = departures * len(spec.sources)
        costs["retry"] = count if spec.retry_timeouts else 0
        # Three prices and three penalties calls per day across all sources.
        if spec.enrichment_policy != "never":
            costs[spec.enrichment_policy] = departures * 6
        elif spec.notify_baggage:
            costs["notify"] = departures * 3
    return costs


def _automatic(costs):
    return costs["base"] + costs["retry"] + costs["always"]


def _runs(duration, minutes):
    slots, remainder = divmod(duration, timedelta(minutes=minutes))
    return slots + bool(remainder)


def _accelerated(spec):
    return ((spec.mode == "detail" or spec.live_calendar) and spec.promotion is not None
            and spec.promotion.interval_minutes < spec.interval_minutes)


def _forecast(spec, now, duration, scheduled):
    """Configured cadence plus only the incremental runs inside this horizon."""
    # Manual-only and naturally retired tasks both lack an automatic slot.
    # Keep them in the metrics scan for version matching and run history.
    if not scheduled or not spec.enabled or (spec.mode != "detail" and not spec.live_calendar) or spec.expired(now):
        return _request_costs(spec, 0, 0)
    first, last = spec.run_dates(now, now)
    costs = _request_costs(spec, (last - first).days + 1, _runs(duration, spec.interval_minutes))
    if _accelerated(spec):
        window = spec.promotion
        start = max(window.start_at, now)
        span = min(window.end_at - start, duration - (start - now))
        if span > timedelta(0) and not spec.expired(start):
            first, last = spec.run_dates(start, start)
            extra = _runs(span, window.interval_minutes) - _runs(span, spec.interval_minutes)
            for key, value in _request_costs(spec, (last - first).days + 1, extra).items():
                costs[key] += value
    return costs


def _preview_totals(conn, spec, task_id, now, duration, scheduled, start):
    """Replace the edited task once. Unknown peer costs must not become zero."""
    totals = _forecast(spec, now, duration, scheduled)
    t = tasks.c
    query = select(t.spec.cast(LargeBinary), t.next_run_at.is_not(None)).where(~t.deleted)
    if task_id is not None:
        query = query.where(t.id != task_id)
    count = 0
    for index, (raw, peer_scheduled) in enumerate(conn.execute(query.limit(1001))):
        if index == 1000:
            return None, None
        try:
            other = TaskSpec.model_validate_json(raw)
            for key, value in _forecast(other, now, duration, peer_scheduled).items():
                totals[key] += value
            if start is None or not peer_scheduled or not other.enabled or not _accelerated(other):
                continue
            window = other.promotion
            shared = max(start, window.start_at)
            if (shared < min(spec.promotion.end_at, window.end_at)
                    and not other.expired(shared) and not spec.expired(shared)):
                count += 1
        except (ValueError, TypeError, OverflowError, RecursionError):
            return None, None
    return totals, count


def _preview_status(spec, due, now):
    if not spec.enabled:
        return "disabled"
    if spec.expired(now):
        return "expired"
    if due is None:
        return "manual"
    if not spec.promotion:
        return "none"
    if now >= spec.promotion.end_at:
        return "ended"
    if now < spec.promotion.start_at:
        return "scheduled"
    return "active"


def _task_metrics(conn, now, demand_task_id=None):
    """Read only current versions. Each indexed lookup stops after 100 final runs."""
    t = tasks.c
    query = select(
        t.id.cast(LargeBinary), t.version, t.spec.cast(LargeBinary), t.next_run_at.is_not(None)
    ).where(~t.deleted)
    costs = dict(base=0, retry=0, always=0, notify=0, manual=0)
    completed = planned = savings = longest = 0
    valid = True
    selected_demand = selected_version = None
    for task_id, version, raw, scheduled in conn.execute(query):
        try:
            task_id = task_id.decode()
            selected = task_id == demand_task_id
            if selected and type(version) is int and version > 0:
                selected_version = version
            spec = TaskSpec.model_validate_json(raw)
            if not spec.enabled or spec.expired(now):
                if selected and selected_version is not None:
                    selected_demand = 0
                continue
            demand = _forecast(spec, now, timedelta(days=1), scheduled)
        except (ValueError, TypeError, OverflowError, RecursionError):
            valid = False
            continue
        if selected and selected_version is not None:
            selected_demand = _automatic(demand)
        for key, value in demand.items():
            costs[key] += value
        # task_version_runs orders each task version by insertion, even if the
        # wall clock moved backwards. Stop at the first non-partial result.
        with recent_results(conn, task_id, version, 100) as recent:
            streak = 0
            for partial, done, total, requests in recent:
                if streak == 0 and all(
                    x is not None and x >= 0 for x in (done, total, requests)
                ):
                    completed += done
                    planned += total
                    if spec.mode == "detail":
                        savings += max(0, done - requests)
                if not partial:
                    break
                streak += 1
            longest = max(longest, streak)
    return dict(
        daily_demand=_automatic(costs) if valid else None,
        daily_demand_at=now, task_daily_demand=selected_demand,
        demand_task_version=selected_version,
        **{f"daily_{k}_demand": v if valid else None for k, v in costs.items()},
        latest_completed=completed,
        latest_planned=planned,
        latest_cache_hits_estimate=savings,
        max_partial_streak=longest,
    )


def _backlog(conn):
    r, d, e = runs.c, deliveries.c, notification_events.c
    deliveries_count, oldest_delivery = conn.execute(
        select(
            func.count(), func.min(func.normalized_due(e.created_at.cast(LargeBinary)))
        )
        .select_from(deliveries.join(notification_events, d.event_id == e.id))
        .where(d.status.in_(("pending", "retry")))
    ).one()
    evaluations, oldest_evaluation = conn.execute(
        select(
            func.count(), func.min(func.normalized_due(r.finished_at.cast(LargeBinary)))
        ).select_from(
            pending_evaluations.join(runs, pending_evaluations.c.run_id == r.id)
        )
    ).one()
    return dict(
        pending_deliveries=deliveries_count,
        oldest_delivery_at=oldest_delivery,
        pending_evaluations=evaluations,
        oldest_evaluation_at=oldest_evaluation,
        oldest_queued_at=conn.scalar(
            select(func.min(func.normalized_due(r.created_at.cast(LargeBinary)))).where(
                r.status == "queued"
            )
        ),
    )


class MonitorService(Store):
    """Extend the existing queue service with read models for the operator."""

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "monitor.sqlite3")
        self.channels = Channels(data_dir)
        self._calendar_lock = Lock()
        self._exports = ExportCache()

    def notification_simulation(self, task_id, version, spec, start, end):
        return simulation.simulate(self, task_id, version, spec, start, end)

    def promotion_preview(self, spec, task_id, version):
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            now = datetime.now(UTC)
            if task_id is None:
                spec = spec.for_creation()
                due = now if spec.enabled and not spec.expired(now) else None
            else:
                row = _editable_task(conn, task_id, version)
                previous = TaskSpec.model_validate_json(row["raw_spec"])
                spec = spec.preserve_enrichment(previous)
                due = _updated_schedule(
                    previous, spec, normalized_due(row["raw_due"]),
                    now, normalized_due(row["raw_normal_due"]),
                    schedule_retired=row["schedule_retired"],
                )
            status = _preview_status(spec, due, now)
            window = spec.promotion
            days = extra = 0
            overlap_start = None
            if status in ("scheduled", "active"):
                start = max(now, window.start_at)
                # Compare two cadences starting together, freezing the departure
                # set at the first instant of the remaining window.
                duration = min(timedelta(days=1), window.end_at - start)
                try:
                    first, last = spec.run_dates(start, start)
                except OverflowError as exc:
                    raise ValueError("unsupported promotion dates") from exc
                days = max(0, (last - first).days + 1)
                if days:
                    extra = _runs(duration, window.interval_minutes) - _runs(duration, spec.interval_minutes)
                    if _accelerated(spec):
                        overlap_start = start
                else:
                    status = "outside"
            # The ledger resets at host-local midnight, including on DST days.
            tomorrow = now.astimezone().date() + timedelta(days=1)
            reset = datetime.combine(tomorrow, datetime.min.time()).astimezone(UTC)
            totals, overlaps = _preview_totals(
                conn, spec, task_id, now, reset - now, due is not None, overlap_start,
            )
        costs = _request_costs(spec, days, extra)
        budget = _request_status(self.path.parent, now)
        return dict(
            at=now, status=status, next_run_at=due, window=window,
            normal_interval_minutes=spec.interval_minutes,
            effective_interval_minutes=spec.effective_interval(now) if due else spec.interval_minutes,
            daily_remaining=budget["daily_remaining"],
            general_remaining=budget["general_remaining"],
            budget_applicable=overlap_start is not None and overlap_start < reset,
            today_demand=_automatic(totals) if totals is not None else None,
            today_notify_demand=totals["notify"] if totals is not None else None,
            today_manual_demand=totals["manual"] if totals is not None else None,
            additional_demand=_automatic(costs),
            additional_notify_demand=costs["notify"],
            additional_manual_demand=costs["manual"],
            overlap_count=overlaps,
        )

    def health(self, task_id=None):
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            now = datetime.now(UTC)
            result = self._health(conn, now)
            result.update(_task_metrics(conn, now, task_id))
            result.update(_backlog(conn))
        # BEGIN is deferred. A heartbeat may commit before the first read.
        now = datetime.now(UTC)
        result.update(_request_status(self.path.parent, now))
        beat = result["heartbeat_at"]
        age = (now - datetime.fromisoformat(beat)).total_seconds() if beat else -1
        if not 0 <= age < result["heartbeat_timeout_seconds"]:
            result["worker_status"] = "offline"
        else:
            result["worker_status"] = (
                "idle" if result["activity"] in (None, "idle") else "busy"
            )
        if result["live_enabled"] is False:
            result["pause_reasons"].append("live_disabled")
        return result

    def budget_policy(self):
        return request_ledger.read_policy(self.path.parent / request_ledger.LEDGER_FILENAME)

    def update_budget_policy(self, body):
        return request_ledger.update_policy(self.path.parent / request_ledger.LEDGER_FILENAME, **body)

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
        if spec.mode != "calendar" or spec.live_calendar:
            raise ValueError("expected calendar task")
        criteria = Criteria(
            origin=spec.origin, destination=spec.destination, direct_only=spec.direct_only
        )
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

    def fare_scopes(self, task_id, *, version=None):
        """Read switch guards and per-scope coverage from one consistent snapshot."""
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            task = _get(conn, tasks, task_id)
            if version is not None and task["version"] != version:
                raise Conflict("stale task version")
            spec = TaskSpec.model_validate(task["spec"])
            if spec.mode != "detail":
                raise ValueError("scope data requires detail searches")
            p = price_observations.c
            now = datetime.now(UTC)
            start, end = spec.dates(now)
            scopes = ("all", "direct", "connecting")
            query = select(price_observations).where(
                p.task_id == task_id, runs.c.task_id == task_id, p.mode == "detail",
                p.origin == spec.origin, p.destination == spec.destination,
                p.source.in_(spec.sources), p.currency == "TWD", p.scope.in_(scopes),
                p.departure_date.between(start.isoformat(), end.isoformat()),
            )
            from .reports import pending_end_report

            report_pending = pending_end_report(self, conn, task_id, spec, now)
            rows = {row["scope"]: dict(row) for row in conn.execute(scope_counts(query)).mappings()}
            return dict(
                current=spec.fare_scope, start_date=start, end_date=end,
                retained_history=retained_history(conn, task_id, spec),
                report_pending=report_pending,
                pending=report_pending or pending_scope_change(conn, task_id),
                scopes=[
                    rows.get(scope, dict(scope=scope, first_at=None, total=0, complete=0, comparable=0))
                    for scope in scopes
                ],
            )

    def calendar(self, task_id, start, end, *, version=None, scope=None):
        task = self.get_task(task_id, version=version)
        scope = _history_scope(TaskSpec.model_validate(task["spec"]), scope)
        rows = calendar_rows(self, task_id, start, end, scope=scope)
        self.get_task(task_id, version=task["version"])
        return rows

    def _offer_search(self, task_id, run_id, version, scope):
        task = self.get_task(task_id, version=version)
        current = TaskSpec.model_validate(task["spec"])
        run = self.get_run(run_id)
        if run["task_id"] != task_id:
            raise NotFound("unknown run")
        original = TaskSpec.model_validate(run["snapshot"])
        scope = _history_scope(current, scope)
        if not _same_offer_search(current, original, scope):
            raise NotFound("different search")
        return task, run, original, scope

    def fare_catalog(
        self,
        task_id,
        run_id,
        departure_date,
        *,
        version=None,
        source=None,
        kind=None,
        scope=None,
        limit=50,
        offset=0,
        snapshot=None,
    ):
        try:
            task, run, original, _ = self._offer_search(task_id, run_id, version, scope)
            result = catalog_page(
                self, run, original, departure_date, source=source, kind=kind,
                scope=scope, limit=limit, offset=offset, snapshot=snapshot,
            )
            self.get_task(task_id, version=task["version"])
            return result
        except OperationalError as exc:
            raise OSError("invalid stored run") from exc

    def offers(self, task_id, run_id, departure_date, *, version=None, scope=None):
        task, run, original, scope = self._offer_search(task_id, run_id, version, scope)
        result = comparison(self, task_id, run_id, departure_date, scope=scope)
        result.update(catalog_flags(self, run, original, date.fromisoformat(result["departure_date"])))
        result["catalog_current_version"] = run["task_version"] == task["version"]
        self.get_task(task_id, version=task["version"])
        return result

    def fare_expansion(self, task_id, request, *, enqueue=False):
        self.get_task(task_id)
        day = request.departure_date
        now = datetime.now(UTC)
        key = (self.path.parent, task_id, request.run_id, day.isoformat(),
               request.version, request.source, request.ordinal, request.page, now)
        try:
            existing = expansion_jobs.lookup(*key)
            if existing is not None and existing["status"] not in ("queued", "running"):
                if not enqueue or not expansion_jobs.is_retryable_unsent(existing):
                    return existing
            spec, _, oldest = lookup_offer(
                self, task_id, request.run_id, day, version=request.version,
                source=request.source, ordinal=request.ordinal,
            )
            if not enqueue:
                return existing
            if existing is not None and existing["status"] in ("queued", "running"):
                return existing
            eligible_window = (
                timedelta() <= now - oldest < timedelta(minutes=15)
                and day >= now.astimezone(ZoneInfo(spec.timezone)).date()
            )
            if existing is not None:
                if not eligible_window:
                    return existing
                return expansion_jobs.enqueue(*key, retry_unsent=True, require_previous=True)
            if not eligible_window:
                raise Conflict("expired expansion")
            return expansion_jobs.enqueue(*key, require_previous=True)
        except ValueError:
            raise OSError("invalid expansion queue") from None

    def enrichment(self, task_id, run_id, departure_date, version, *, enqueue=False):
        """Admit one explicit request. Only the worker may contact a supplier."""
        task = self.get_task(task_id, version=version)
        current = TaskSpec.model_validate(task["spec"])
        run = self.get_run(run_id)
        if run["task_id"] != task_id:
            raise NotFound("unknown run")
        original = TaskSpec.model_validate(run["snapshot"])
        if current.mode != "detail" or not _same_offer_search(current, original, current.fare_scope):
            raise NotFound("different search")
        now = datetime.now(UTC)
        if enqueue:
            if (
                run["task_version"] != version
                or current.enrichment_policy != "manual" or original.enrichment_policy != "manual"
                or original.fare_scope != current.fare_scope
                or original.retain_connecting != current.retain_connecting
            ):
                raise Conflict("manual requests require the current manual task")
            # Expiry prevents new work, not a retry of an accepted POST.
            try:
                existing = enrichment_jobs.lookup(self.path.parent, task_id, run_id, departure_date, now)
            except ValueError:
                raise OSError("invalid manual queue") from None
            if existing and existing["version"] == version:
                self.get_task(task_id, version=version)
                return existing
            ranked = comparison(self, task_id, run_id, departure_date, fresh_at=now)
            if not ranked["complete"] or not ranked["offers"]:
                raise Conflict("no complete fresh comparison")
        self.get_task(task_id, version=version)
        # No DB transaction spans the mailbox lock. The worker checks the
        # task version and eligibility again before spending any requests.
        try:
            if enqueue:
                return enrichment_jobs.enqueue(
                    self.path.parent, task_id, run_id, departure_date, version, now,
                )
            return enrichment_jobs.lookup(self.path.parent, task_id, run_id, departure_date, now)
        except ValueError:
            raise OSError("invalid manual queue") from None

    def reliability(
        self, task_id, start, end, departure_date, source, retry_timeouts, *, version=None, scope=None
    ):
        with self.engine.connect() as conn:
            # A deferred read snapshot keeps the two indexed lookups consistent.
            conn.exec_driver_sql("BEGIN")
            task = _get(conn, tasks, task_id)
            if version is not None and task["version"] != version:
                raise Conflict("stale task version")
            return summarize(conn, task_id, start, end, departure_date, source, retry_timeouts, scope=scope)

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
        scope=None,
    ):
        task = self.get_task(task_id, version=version)
        spec = task["spec"]
        current = TaskSpec.model_validate(spec)
        scope = _history_scope(current, scope)
        rows = self.list_prices(
            task_id,
            start,
            end,
            origin=spec["origin"],
            destination=spec["destination"],
            mode=spec["mode"],
            allowed_sources=spec["sources"],
            source=source,
            scope=scope,
            audit=True,
            observed_since=observed_since,
            trend=trend,
            limit=limit,
            offset=offset,
        )
        run_ids = {row["run_id"] for row in rows}
        compatible = {}
        if current.mode == "detail" and run_ids:
            with self.engine.connect() as conn:
                snapshots = conn.execute(
                    select(runs.c.id, runs.c.snapshot.cast(LargeBinary)).where(
                        runs.c.task_id == task_id, runs.c.id.in_(run_ids)
                    )
                )
                for run_id, snapshot in snapshots:
                    try:
                        original = TaskSpec.model_validate_json(snapshot)
                        if _same_offer_search(current, original, scope):
                            compatible[run_id] = original
                    except (ValueError, TypeError, RecursionError):
                        continue
        catalogs = {}
        if current.mode == "detail" and run_ids:
            with self.engine.connect() as conn:
                keys = [[row["run_id"], row["source"], row["departure_date"]] for row in rows]
                owners = conn.execute(text("""
                    SELECT p.run_id, p.source, p.departure_date,
                           normalized_due(CAST(p.observed_at AS BLOB)) AS observed_at,
                           p.status, h.observation_id, h.pruned
                    FROM json_each(:keys) AS k
                    CROSS JOIN price_observations AS p
                    LEFT JOIN fare_catalogs AS h ON h.observation_id = p.id
                    WHERE p.run_id = json_extract(k.value, '$[0]')
                      AND p.source = json_extract(k.value, '$[1]')
                      AND p.departure_date = json_extract(k.value, '$[2]')
                      AND p.selected = 1 AND p.task_id = :task_id
                      AND p.mode = 'detail' AND p.origin = :origin
                      AND p.destination = :destination AND p.currency = 'TWD'
                """), dict(keys=json.dumps(keys), task_id=task_id,
                           origin=spec["origin"], destination=spec["destination"]))
                for owner in owners:
                    catalogs[(owner.run_id, owner.source, owner.departure_date)] = owner
        for row in rows:
            owner = catalogs.get((row["run_id"], row["source"], row["departure_date"]))
            status = None
            if row["status"] != "missing" and owner and owner.observed_at == row["observed_at"]:
                if owner.observation_id is not None:
                    status = "pruned" if owner.pruned else "available"
                elif owner.status in ("price", "sold_out", "scope_gap"):
                    status = "summary_only"
            row["catalog_status"] = status
            original = compatible.get(row["run_id"])
            row["offer_comparison_available"] = original is not None
            row["summary_offer"] = _summary_offer(row, original, scope)
        self.get_task(task_id, version=task["version"])
        return rows
