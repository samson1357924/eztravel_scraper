"""Persistent API queue and independent single-host worker repository."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import cached_property
import json
import logging
import os
import stat
from uuid import uuid4

from pydantic import AwareDatetime, TypeAdapter
from sqlalchemy import LargeBinary, bindparam, case, func, literal, literal_column, or_, select
from sqlalchemy.dialects.sqlite import insert

from state_util import _object_pairs_no_duplicates

from .contracts import PreservedSettingsError, TaskSpec, UpdateTaskSpec
from .schedule_jitter import LOOKAHEAD, ScheduleJitter
from .database import (
    STOP_FIELDS,
    normalize_stop,
    run_query,
    initial_due,
    task_query,
    normalized_due,
    migrate,
    utc,
    Conflict,
    NotFound,
    _get,
    _page,
    _UNSET,
)
from .observations import Observations
from .schema import deliveries, detail_progress, legacy_baselines, notification_events
from .schema import price_observations as prices
from .schema import monitor_tasks as tasks, runs, worker_state, pending_evaluations

__all__ = ["Store", "Conflict", "FlightFilterConflict", "NotFound", "migrate", "utc"]

RUN_ORDER = (runs.c.created_at.desc(), literal_column("runs.rowid").desc())
TRIGGERS = ("manual", "scheduled", "cli")
ACTIVE = ("queued", "running")
FINAL = (
    "succeeded",
    "empty",
    "partial",
    "scope_gap",
    "failed",
    "cancelled",
    "interrupted",
    "config_error",
)
ERROR_CODES = ("budget", "timeout", "rate_limited", "provider", "config", "internal")


_AWARE_DATETIME = TypeAdapter(AwareDatetime)


def _config_bytes(column):
    # SQLite decodes TEXT before calling a Python UDF or yielding a result.
    # Cast first, retaining the distinction between TEXT and malformed BLOBs.
    # Keep SQL NULL for optional fields. An empty value fails validation for
    # every field below, even when a BLOB contains a valid-looking literal.
    return case(
        (func.typeof(column) == "text", column.cast(LargeBinary)),
        (column.is_not(None), b""),
    )


# The subsequent SELECT of a complete row also decodes its other TEXT fields.
# Check those in the same pass, before paging or claiming. next_run_at is
# already read as bytes and normalized independently by task_query().
_TASK_FIELDS = (
    _config_bytes(tasks.c.id),
    _config_bytes(tasks.c.spec),
    _config_bytes(tasks.c.created_at),
    _config_bytes(tasks.c.updated_at),
)
_RUN_FIELDS = (
    _config_bytes(runs.c.id),
    _config_bytes(runs.c.snapshot),
    _config_bytes(runs.c.created_at),
    _config_bytes(runs.c.task_id),
    _config_bytes(runs.c.trigger),
    _config_bytes(runs.c.status),
    _config_bytes(runs.c.started_at),
    _config_bytes(runs.c.finished_at),
    _config_bytes(runs.c.error),
)
# A damaged text ID cannot be decoded or rebound to quarantine its row.
_RUN_ROWID = literal_column("runs.rowid")
_INVALID_CONFIG = (ValueError, TypeError, RecursionError, OverflowError)


def _readable_id(raw):
    try:
        return raw is not None and bool(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return False


def _timestamp(raw):
    # The worker parses ISO strings, while the API accepts numeric epochs too.
    if raw is None:
        raise ValueError("expected a timestamp")
    text = raw.decode("utf-8")
    parsed = datetime.fromisoformat(text)
    if parsed.utcoffset() is None or _AWARE_DATETIME.validate_python(text) != parsed:
        raise ValueError("expected an unambiguous timezone-aware datetime")
    return parsed


def _decode_config(key, snapshot, created_at, *, queued=False):
    if not _readable_id(key) or snapshot is None:
        raise ValueError("expected a text ID and configuration")
    # SQLite queue filters use the first mode, Python normally uses the last.
    # Preserve the existing last-key rule for saved tasks and historical reads.
    spec = TaskSpec.model_validate(json.loads(
        snapshot.decode("utf-8"), object_pairs_hook=_object_pairs_no_duplicates if queued else None,
    ))
    return key.decode("utf-8"), spec, _timestamp(created_at)


def _decode_task(key, spec, created_at, updated_at):
    _timestamp(updated_at)
    return _decode_config(key, spec, created_at)


def _decode_run(
    key, snapshot, created_at, task_id, trigger, status, started, finished, error
):
    if (
        not _readable_id(task_id)
        or trigger.decode("utf-8") not in TRIGGERS
        or status.decode("utf-8") not in ACTIVE + FINAL
        or (error is not None and error.decode("utf-8") not in ERROR_CODES)
    ):
        raise ValueError("invalid run metadata")
    for raw in (started, finished):
        if raw is not None:
            _timestamp(raw)
    return _decode_config(key, snapshot, created_at, queued=status == b"queued")


def _config_page(conn, query, fields, decode, limit, offset):
    """Exclude damaged rows before LIMIT/OFFSET and SQLAlchemy JSON decoding."""

    def readable(*values):
        try:
            decode(*values)
            return True
        except _INVALID_CONFIG:
            return False

    conn.connection.driver_connection.create_function(
        "readable_config", len(fields), readable
    )
    return _page(conn, query.where(func.readable_config(*fields)), limit, offset)


class _DamagedActiveRun(Conflict):
    """The worker must retire this run before a replacement can be queued."""


class PromotionMigrationRequired(RuntimeError):
    """Legacy stores cannot bind a promotion to its persisted schedule."""


class JitterMigrationRequired(RuntimeError):
    """Older workers reject task and run JSON containing jitter fields."""


_JITTER_FIELDS = {
    "schedule_jitter_enabled", "schedule_jitter_ratio", "schedule_jitter_max_seconds",
    "request_jitter_enabled", "request_delay_min_seconds", "request_delay_max_seconds",
}


def _require_schedule_schema(conn, spec):
    options = conn.get_execution_options()
    # TaskSpec omits defaults even when a new editor sends all six fields.
    if options.get("legacy_initial") and spec.model_dump(include=_JITTER_FIELDS):
        raise JitterMigrationRequired("migrate the database to 0018 before using jitter")
    if spec.promotion is not None and options.get("legacy_schedule"):
        raise PromotionMigrationRequired("migrate the database to 0017 before using promotions")


def _schedule_columns(conn):
    if conn.get_execution_options().get("legacy_schedule"):
        return literal(None).label("raw_normal_due"), literal(False).label("schedule_retired")
    return tasks.c.normal_due_at.cast(LargeBinary).label("raw_normal_due"), tasks.c.schedule_retired


def _schedule_values(conn, normal=None, retired=False, initial=None):
    if conn.get_execution_options().get("legacy_schedule"):
        return {}
    values = dict(normal_due_at=normal, schedule_retired=retired)
    if not conn.get_execution_options().get("legacy_initial"):
        values["initial_due_at"] = initial
    return values


def _schedule_version():
    return func.coalesce(runs.c.promotion_schedule_version, runs.c.task_version)


def _same_schedule(previous, spec):
    fields = ("enabled", "timezone", "start_date", "end_date", "rolling_days", "mode",
              "interval_minutes", "promotion")
    return all(getattr(previous, field) == getattr(spec, field) for field in fields)


def _jitter_enabled(column):
    safe = case((func.json_valid(column), column), else_="{}")
    return func.coalesce(func.json_extract(safe, "$.schedule_jitter_enabled"), 0) == 1


def _last_scheduled(enabled):
    # Read in task_runs index order. A delayed claim may be recent even for
    # an old enqueue. Keep the floor across an edit turning jitter off, never
    # for manual runs. Damaged historical timestamps must not retire a task.
    def timestamp(column):
        return func.coalesce(func.normalized_due(_config_bytes(column)), "")

    last_time = func.max(timestamp(runs.c.created_at), timestamp(runs.c.started_at))
    return (
        select(case((enabled | _jitter_enabled(runs.c.snapshot), last_time)))
        .where(runs.c.task_id == tasks.c.id, runs.c.trigger == "scheduled")
        .order_by(runs.c.created_at.desc(), _RUN_ROWID.desc())
        .limit(1).correlate(tasks).scalar_subquery()
    )


def _active_runs(conn):
    fallback = literal(None)
    version = runs.c.task_version
    if not conn.get_execution_options().get("legacy_schedule"):
        version = _schedule_version()
        fallback = case((
            (runs.c.status == "queued") & (runs.c.trigger == "scheduled"),
            _config_bytes(runs.c.promotion_normal_due_at),
        ))
    return select(_RUN_ROWID, version.label("schedule_version"), fallback.label("promotion_due"), *_RUN_FIELDS)


def _active_config(conn, row, now):
    """Discard expired queue-only accelerations under the same lock as enqueue/claim."""
    key, spec, created = _decode_run(*row[3:])
    if row.promotion_due is None:
        return key, spec, created
    normal = _timestamp(row.promotion_due)
    window = spec.promotion
    if not window or not window.start_at <= created < window.end_at or normal <= created:
        raise ValueError("invalid promotion slot")
    if window.start_at <= now < window.end_at:
        return key, spec, created
    conn.execute(runs.update().where(_RUN_ROWID == row[0]).values(
        status="cancelled", finished_at=utc(now)
    ))
    # The unstarted check cannot move the normal cadence. Never override
    # a subsequent schedule edit, disable, or deletion.
    if not spec.expired(normal) and not spec.expired(now):
        conn.execute(tasks.update().where(
            tasks.c.id == select(runs.c.task_id).where(_RUN_ROWID == row[0]).scalar_subquery(),
            tasks.c.version == row.schedule_version, ~tasks.c.deleted,
            tasks.c.next_run_at.is_not(None) | tasks.c.schedule_retired,
        ).values(next_run_at=utc(normal), normal_due_at=None, schedule_retired=False))
    return None


def _enqueue(conn, task, now, trigger, spec, *, promotion_due=None):
    """Return the active run and any unconsumed normal slot of a newer schedule."""
    _require_schedule_schema(conn, spec)
    old = conn.execute(
        _active_runs(conn).where(runs.c.task_id == task["id"], runs.c.status.in_(ACTIVE))
    ).first()
    if old:
        try:
            active = _active_config(conn, old, now)
        except _INVALID_CONFIG:
            raise _DamagedActiveRun("active run has an invalid configuration") from None
        if active:
            # Coalescing with a manual request or a genuine normal slot
            # makes the pending run eligible even after the window ends.
            if old.promotion_due is not None and (
                promotion_due is None
                or (old.schedule_version == task["version"] and _timestamp(old.promotion_due) <= now)
            ):
                conn.execute(runs.update().where(_RUN_ROWID == old[0]).values(
                    promotion_normal_due_at=None, promotion_schedule_version=None,
                ))
            # An older, unclaimed acceleration can still expire without
            # running. It owns only its own fallback, never the edited one.
            reserved = promotion_due if (
                old.promotion_due is not None and old.schedule_version != task["version"]
            ) else None
            return _get(conn, runs, active[0]), reserved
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
            **({"promotion_normal_due_at": promotion_due, "promotion_schedule_version": task["version"]}
               if promotion_due else {}),
            created_at=utc(now),
            planned=((end - start).days + 1) * len(spec.sources),
        )
    )
    return _get(conn, runs, key), None


def _validate_result(conn, run, values):
    # record_price restricts rows to the claimed window and source set.
    # The unique constraint makes a count sufficient to prove coverage.
    rows = conn.execute(
        select(prices.c.status, prices.c.complete, prices.c.observed_at).where(
            prices.c.run_id == run["id"], prices.c.selected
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
    gaps = any(row.status == "scope_gap" for row in rows)
    if gaps and not TaskSpec.model_validate(run["snapshot"]).retain_connecting:
        raise ValueError("unexpected scope gap")
    accounted = (
        values["error"] is None
        and len(rows) == run["planned"]
        and all(
            (row.complete and row.status in ("price", "sold_out"))
            or (not row.complete and row.status == "scope_gap")
            for row in rows
        )
    )
    if accounted:
        expected = "scope_gap" if gaps else "succeeded" if has_price else "empty"
    elif has_price or any(row.complete and row.status == "sold_out" for row in rows):
        expected = "partial"
    else:
        raise ValueError("no usable observations")
    if values["status"] != expected:
        raise ValueError("status inconsistent with observation coverage")
    return has_price


def _editable_task(conn, task_id, version):
    # Replacing a corrupt legacy specification must not decode its old JSON.
    task = (
        conn.execute(
            select(
                tasks.c.version,
                tasks.c.next_run_at.cast(LargeBinary).label("raw_due"),
                *_schedule_columns(conn),
                initial_due(conn).cast(LargeBinary).label("raw_initial"),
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


class FlightFilterConflict(Conflict):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(f"flight filter locked: {reason}")


def _flight_filter_lock(task_id, *, repair=False):
    """One predicate for API snapshots and the serialized edit guard."""
    active = select(1).where(runs.c.task_id == task_id, runs.c.status.in_(ACTIVE))
    # Retention always keeps the most recent runs per task version. Count
    # cancelled and failed runs too, including rows omitted from UI pages.
    previous = select(1).where(runs.c.task_id == task_id)
    if repair:
        # A quarantined broken snapshot must not prevent repairing the
        # original configuration with the legacy defaults.
        previous = previous.where(runs.c.status != "config_error")
    history = or_(
        previous.exists(),
        *(select(1).where(table.c.task_id == task_id).exists() for table in
          (prices, legacy_baselines, notification_events, detail_progress)),
    )
    # A change on the outbound leg must not invalidate a return silently.
    # A single uncorrelated subquery covers all pages, even for list_tasks.
    other = tasks.alias()
    outbound_ids = select(func.paired_outbound(_config_bytes(other.c.spec))).where(~other.c.deleted)
    return case(
        (active.exists(), "active"),
        (history, "history"),
        (task_id.in_(outbound_ids), "paired"),
    )


def _custom_source_lock(task_id):
    # A legacy edit cannot erase how an earlier round was evaluated.
    raw = runs.c.snapshot
    valid = case((func.json_valid(raw), raw))
    return select(1).where(
        runs.c.task_id == task_id, func.json_type(valid, "$.rules") == "object",
    ).exists()


def flight_filter_lock(conn, task_id):
    return conn.scalar(select(_flight_filter_lock(literal(task_id))))


def retained_history(conn, task_id, spec=None):
    """Check historical opt-in globally for dedupe, or for the edited search."""
    p = prices.c
    # Migration never creates siblings. A previous route's retained data
    # cannot unlock a dedicated search after a separate configuration edit.
    query = select(1).where(p.task_id == task_id, ~p.selected)
    if spec is not None:
        query = query.where(
            p.mode == spec.mode, p.origin == spec.origin, p.destination == spec.destination,
            p.source.in_(spec.sources),
        )
        if spec.start_date:
            query = query.where(p.departure_date.between(spec.start_date.isoformat(), spec.end_date.isoformat()))
    return conn.scalar(select(query.exists()))


def pending_scope_change(conn, task_id):
    """An evaluation or any outstanding channel still owns the old scope."""
    pending = select(1).select_from(pending_evaluations.join(runs)).where(runs.c.task_id == task_id)
    waiting = (
        select(1)
        .select_from(deliveries.join(notification_events).join(runs))
        .where(
            deliveries.c.status.in_(("pending", "retry")),
            or_(notification_events.c.task_id == task_id, runs.c.task_id == task_id),
        )
    )
    return conn.scalar(select(or_(pending.exists(), waiting.exists())))


def _check_filter_change(store, conn, task_id, previous, spec, now):
    if previous.live_calendar and "live_calendar" not in spec.model_fields_set and spec.mode == "calendar":
        raise FlightFilterConflict("omitted")
    if previous.rules is not None and spec.rules is None and "rules" not in spec.model_fields_set:
        raise FlightFilterConflict("omitted")
    # Selecting a single supplier changes the series even if best_fare is
    # unchanged. Preserve the old source-edit policy on legacy tasks.
    if set(previous.sources) != set(spec.sources) and (
        previous.rules is not None or spec.rules is not None or conn.scalar(
            select(_custom_source_lock(literal(task_id)))
        )
    ):
        reason = flight_filter_lock(conn, task_id)
        if reason:
            raise FlightFilterConflict(reason)
    flags = ("direct_only", "best_fare", "retain_connecting", "connecting_only")
    if all(getattr(previous, field) == getattr(spec, field) for field in flags):
        return
    reason = flight_filter_lock(conn, task_id)
    if reason == "history" and previous.best_fare == spec.best_fare:
        # Do not let a legacy client silently disable a scope or turn old
        # single-scope history into permission to reinterpret a search.
        changed = previous.fare_scope != spec.fare_scope
        stopping_collection = not changed and previous.retain_connecting and not spec.retain_connecting
        if stopping_collection or (spec.retain_connecting and retained_history(conn, task_id, previous)):
            identity = ("origin", "destination", "mode", "sources", "timezone",
                        "start_date", "end_date", "rolling_days")
            if any(getattr(previous, key) != getattr(spec, key) for key in identity):
                raise FlightFilterConflict("history")
            if pending_scope_change(conn, task_id):
                raise FlightFilterConflict("pending")
            if changed and conn.scalar(select(1).where(
                ~tasks.c.deleted, func.paired_outbound(_config_bytes(tasks.c.spec)) == task_id,
            ).limit(1)):
                raise FlightFilterConflict("paired")
            reason = None
    if reason:
        raise FlightFilterConflict(reason)
    if previous.fare_scope != spec.fare_scope and previous.observe:
        from .reports import pending_end_report

        if pending_end_report(store, conn, task_id, previous, now):
            raise FlightFilterConflict("pending")
    # Legacy clients omit these fields, which default to false.
    if any(getattr(previous, field) and not getattr(spec, field)
           and field not in spec.model_fields_set for field in flags):
        raise FlightFilterConflict("omitted")


def _validate_pair(conn, spec):
    if spec.pair_with is None:
        return
    # Read the outbound task in the same transaction as the return leg.
    raw = conn.scalar(
        select(_config_bytes(tasks.c.spec)).where(
            tasks.c.id == spec.pair_with, ~tasks.c.deleted
        )
    )
    try:
        outbound = TaskSpec.model_validate_json(raw)
    except _INVALID_CONFIG:
        raise Conflict("outbound task unavailable") from None
    if (
        not outbound.best_fare
        or outbound.pair_with is not None
        or outbound.origin != spec.destination
        or outbound.destination != spec.origin
        or outbound.start_date > spec.start_date
        or outbound.fare_scope != spec.fare_scope
        or outbound.timezone != spec.timezone
    ):
        raise Conflict("incompatible outbound task")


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


def _window_due(spec, anchor, normal_due, now):
    window = spec.promotion
    if window and now < window.end_at and window.start_at < normal_due:
        # Enter between normal slots, respecting elapsed spacing. An editor
        # adding a window mid-cycle may advance the slot only as far as now.
        due = max(now, window.start_at, anchor + timedelta(minutes=window.interval_minutes))
        if due < window.end_at:
            return min(due, normal_due)
    return normal_due


def _schedule_slots(spec, normal, now, *, anchor=None):
    """Persist the normal slot only when a window actually advances it."""
    if anchor is None:
        anchor = normal - timedelta(minutes=spec.interval_minutes)
    due = _window_due(spec, anchor, normal, now.astimezone(UTC))
    if spec.expired(due):
        return None, None
    return utc(due), utc(normal) if due < normal else None


def _next_slots(spec, now, *, reserved=None, consumed_at=None):
    # Intervals measure elapsed time even across daylight-saving transitions.
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    try:
        anchor = now.astimezone(UTC)
        step = timedelta(minutes=spec.interval_minutes)
        consumed = max(anchor, consumed_at) if consumed_at else anchor
        # A late first check consumes all elapsed rounds at once. Advance
        # arithmetically, preserving the original cadence and any reservation.
        if not reserved:
            anchor += ((consumed - anchor) // step) * step
        normal = datetime.fromisoformat(reserved) if reserved else anchor + step
        window = spec.promotion
        if window and window.start_at <= consumed < window.end_at:
            fast = timedelta(minutes=window.interval_minutes)
            first = max(window.start_at, anchor + fast)
            if first <= consumed:
                anchor = first + ((consumed - first) // fast) * fast
        return _schedule_slots(spec, normal, consumed, anchor=anchor)
    except OverflowError as exc:
        raise ValueError("schedule time outside supported range") from exc


def _next_interval(spec, now):
    return _next_slots(spec, now)[0]


def _effective_due(spec, due, normal_due_at, now):
    """Discard missed accelerated slots while keeping genuine overdue checks."""
    if not spec.enabled or spec.expired(now):
        return None
    parsed = _parse_due(due)
    normal = _parse_due(normal_due_at)
    if parsed is None:
        return None
    if normal and normal > parsed and spec.promotion and now >= spec.promotion.end_at:
        parsed = normal
    return None if spec.expired(parsed) else utc(parsed)


def _updated_slots(previous, spec, due, now, normal_due_at=None, *, schedule_retired=False, initial=None):
    """Return the next, reserved normal and unconsumed initial slots."""
    def restart():
        return utc(now), None, utc(now)

    if not spec.enabled or spec.expired(now):
        return None, None, None
    if previous.enabled and due is None and not schedule_retired and (previous.promotion or spec.promotion):
        # Only a known natural retirement can resume when the dates change.
        return None, None, None
    if not previous.enabled or previous.expired(now):
        return restart()
    parsed = _parse_due(due)
    if due is not None and parsed is None:
        return restart()
    try:
        if parsed is not None and previous.expired(parsed):
            parsed = None
    except OverflowError:
        return restart()
    if parsed is None and (
        previous.end_date is None
        or spec.end_date is None
        or spec.end_date > previous.end_date
        or spec.timezone != previous.timezone
    ):
        return restart()
    if previous.interval_minutes != spec.interval_minutes:
        return (*_next_slots(spec, now), None)
    if parsed is None:
        return None, None, None
    try:
        normal = _parse_due(normal_due_at)
        if previous.promotion != spec.promotion:
            # Recalculate from the original cadence, even if the accelerated
            # slot is overdue. Removing the window restores the normal slot.
            if normal and normal > parsed:
                parsed = normal
            if parsed > now:
                return (*_schedule_slots(spec, parsed, now), None)
            normal_due_at = None
        effective = _effective_due(spec, utc(parsed), normal_due_at, now)
        return effective, normal_due_at if effective == utc(parsed) else None, initial if effective == initial else None
    except OverflowError:
        return restart()


def _updated_schedule(previous, spec, due, now, normal_due_at=None, *, schedule_retired=False):
    return _updated_slots(previous, spec, due, now, normal_due_at, schedule_retired=schedule_retired)[0]


class ScheduleConflict(Conflict):
    """The worker advanced a schedule since the editor preview."""


def health_counter(column):
    return case(((func.typeof(column) == "integer") & (column >= 0), column)).label(
        column.name
    )


def _recent_results():
    r = runs.c
    partial = (r.status == "partial") & func.coalesce(r.error, "").not_in(
        ("budget", "config")
    )
    return (
        select(
            partial,
            health_counter(r.completed),
            health_counter(r.planned),
            health_counter(r.requests),
        )
        .where(
            r.task_id == bindparam("task"),
            r.task_version == bindparam("version"),
            r.status.not_in(ACTIVE),
        )
        .order_by(literal_column("runs.rowid").desc())
        .limit(bindparam("amount"))
    )


RECENT_RESULTS = _recent_results()


def recent_results(conn, task_id, version, limit):
    return conn.execute(RECENT_RESULTS, dict(task=task_id, version=version, amount=limit))


def _last_finished(conn, statuses):
    # Avoid calling Python once per historic run on every health poll. UTC
    # timestamps written by utc() sort chronologically. Fall back to parsing
    # every value for mixed formats or an invalid maximum.
    stamp = runs.c.finished_at
    matches = runs.c.status.in_(statuses)
    pattern = "????-??-??T??:??:??"
    standard = stamp.bool_op("GLOB")(pattern + "+00:00") | stamp.bool_op("GLOB")(
        pattern + ".??????+00:00"
    )
    raw, mixed = conn.execute(
        select(func.max(stamp).cast(LargeBinary), func.max(~standard)).where(matches)
    ).one()
    latest = normalized_due(raw)
    if not mixed and (latest is not None or raw is None):
        return latest
    return conn.scalar(
        select(func.max(func.normalized_due(stamp.cast(LargeBinary)))).where(matches)
    )


class Store(Observations):
    _future_cursor = ""
    _legacy_swept = False

    @cached_property
    def schedule_jitter(self):
        return ScheduleJitter()

    def create_task(self, spec: TaskSpec, now: datetime):
        spec = TaskSpec.model_validate(spec)
        key, stamp = uuid4().hex, utc(now)
        with self.write() as conn:
            _require_schedule_schema(conn, spec)
            _validate_pair(conn, spec)
            first = stamp if spec.enabled and not spec.expired(now) else None
            conn.execute(
                tasks.insert().values(
                    id=key,
                    version=1,
                    spec=spec.model_dump(mode="json"),
                    **_schedule_values(conn, retired=spec.enabled and first is None, initial=first),
                    created_at=stamp,
                    updated_at=stamp,
                    next_run_at=first,
                )
            )
            return dict(_get(conn, tasks, key), flight_filter_lock=None, custom_source_lock=False)

    def get_task(self, task_id, *, version=None):
        with self.engine.connect() as conn:
            task = _get(conn, tasks, task_id, _UNSET if version is None else version)
            task["flight_filter_lock"] = flight_filter_lock(conn, task_id)
            task["custom_source_lock"] = conn.scalar(select(_custom_source_lock(literal(task_id))))
            return task

    def list_tasks(self, limit=50, offset=0, *, include_latest=False, include_report_scope=False):
        """List live tasks.

        ``include_report_scope`` replaces the edit-lock fields
        (``flight_filter_lock``, ``custom_source_lock``) with the raw scope
        metadata used by report polling. No caller needs both sets of fields,
        and the edit locks probe per-task history, so they stay off the
        polling path. ``include_latest=True`` adds ``latest_status`` via a
        per-task subquery and is separate from the report-polling path.
        """
        with self.engine.connect() as conn:
            query = (
                task_query(conn)
                .where(~tasks.c.deleted)
                .order_by(tasks.c.created_at, tasks.c.id)
            )
            if include_report_scope:
                # Report polling compares the saved scope with the current one.
                query = query.add_columns(
                    _config_bytes(tasks.c.scope_changed_at).label("raw_scope_changed_at"),
                    _config_bytes(tasks.c.initial_scope).label("raw_initial_scope"),
                )
            else:
                # API and CLI callers display the serialized edit guards.
                query = query.add_columns(
                    _flight_filter_lock(tasks.c.id).label("flight_filter_lock"),
                    _custom_source_lock(tasks.c.id).label("custom_source_lock"),
                )
            if include_latest:
                latest = (
                    select(case((runs.c.status.in_(ACTIVE + FINAL), runs.c.status)))
                    .where(runs.c.task_id == tasks.c.id)
                    .order_by(*RUN_ORDER)
                    .limit(1)
                    .scalar_subquery()
                )
                query = query.add_columns(latest.label("latest_status"))
            rows = _config_page(conn, query, _TASK_FIELDS, _decode_task, limit, offset)
            for row in rows:
                row["initial_due_at"] = normalized_due(row["initial_due_at"])
                row["next_run_at"] = normalized_due(row["next_run_at"])
            return rows

    def update_task(
        self,
        task_id,
        spec: TaskSpec,
        version: int,
        now: datetime,
        *,
        expected_next_run_at=_UNSET,
    ):
        with self.write() as conn:
            task = _editable_task(conn, task_id, version)
            if not isinstance(spec, UpdateTaskSpec):
                spec = TaskSpec.model_validate(spec)
            try:
                previous = TaskSpec.model_validate_json(task["raw_spec"])
            except _INVALID_CONFIG:
                # A damaged task may still have comparable prices or a queued
                # snapshot. Do not guess the original filter in that case.
                if spec.direct_only or spec.best_fare or spec.retain_connecting or conn.scalar(
                    select(_flight_filter_lock(literal(task_id), repair=True))
                ):
                    raise Conflict("create a new task for this flight filter") from None
                previous = None
                try:
                    spec = TaskSpec.model_validate(spec)
                except ValueError as exc:
                    raise PreservedSettingsError("invalid update settings") from exc
            else:
                spec = spec.preserve_enrichment(previous)
                _check_filter_change(self, conn, task_id, previous, spec, now)
                if previous.best_fare and spec.best_fare and (
                    previous.origin != spec.origin
                    or previous.destination != spec.destination
                    or previous.start_date != spec.start_date
                    or previous.sources != spec.sources
                    or previous.timezone != spec.timezone
                ):
                    raise Conflict("create a new task to change the best fare series")
            # Check the effective spec: omitted schedule settings may have been preserved.
            _require_schedule_schema(conn, spec)
            # Losing the outbound leg must never prevent stopping a schedule.
            stopping = (
                previous is not None
                and previous.enabled
                and not spec.enabled
                and spec == previous.model_copy(update={"enabled": False})
            )
            if not stopping:
                _validate_pair(conn, spec)
            due = normalized_due(task["raw_due"])
            if expected_next_run_at is not _UNSET:
                if expected_next_run_at != _parse_due(due):
                    raise ScheduleConflict()
            elif due is None and task["raw_due"] is not None:
                # Legacy callers repair a damaged slot immediately. Editors
                # explicitly confirming null use the displayed empty schedule.
                due = task["raw_due"]
            normal_due_at = initial = None
            if not spec.enabled or spec.expired(now):
                next_run_at = None
            elif previous is None:
                next_run_at = initial = utc(now)  # A repaired task starts a new schedule.
            else:
                next_run_at, normal_due_at, initial = _updated_slots(
                    previous, spec, due, now, normalized_due(task["raw_normal_due"]),
                    schedule_retired=task["schedule_retired"], initial=normalized_due(task["raw_initial"]),
                )
            retired = bool(
                spec.enabled and next_run_at is None
                and (task["schedule_retired"] or normalized_due(task["raw_due"]) or (previous and not previous.enabled))
            )
            # Carry only the right to restore the original slot. An intervening
            # schedule edit breaks the chain even if a later edit reverts it.
            # The queued snapshot and its task_version remain immutable.
            if (previous and previous.promotion and _same_schedule(previous, spec)
                    and not conn.get_execution_options().get("legacy_schedule")):
                conn.execute(runs.update().where(
                    runs.c.task_id == task_id, runs.c.status == "queued",
                    runs.c.trigger == "scheduled", runs.c.promotion_normal_due_at.is_not(None),
                    _schedule_version() == version,
                ).values(promotion_schedule_version=version + 1))
            scope_change = {}
            if previous is not None and previous.fare_scope != spec.fare_scope:
                # A legacy report slot has no scope suffix. Keep its original
                # owner even if this task switches away and back without a run.
                scope_change = dict(
                    scope_changed_at=utc(now),
                    initial_scope=func.coalesce(tasks.c.initial_scope, previous.fare_scope),
                )
            conn.execute(
                tasks.update()
                .where(tasks.c.id == task_id)
                .values(
                    version=version + 1,
                    updated_at=utc(now),
                    **scope_change,
                    spec=spec.model_dump(mode="json"),
                    next_run_at=next_run_at,
                    **_schedule_values(conn, normal_due_at, retired, initial),
                )
            )
            return dict(
                _get(conn, tasks, task_id),
                flight_filter_lock=flight_filter_lock(conn, task_id),
                custom_source_lock=conn.scalar(select(_custom_source_lock(literal(task_id)))),
            )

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
                    **_schedule_values(conn),
                )
            )

    def enqueue(self, task_id, now, trigger="manual", *, version=None):
        if trigger not in TRIGGERS:
            raise ValueError("invalid trigger")
        with self.write() as conn:
            task = _get(conn, tasks, task_id, _UNSET if version is None else version)
            run, _ = _enqueue(
                conn, task, now, trigger, TaskSpec.model_validate(task["spec"])
            )

            if version is not None and run["task_version"] != version:
                raise Conflict("active run uses another task version")
            return run

    def enqueue_due(self, now, *, pause_detail=False):
        stamp = utc(now)
        now = now.astimezone(UTC)
        jitter = self.schedule_jitter
        waking = jitter.ready_keys(now, 100)
        pending = set()
        with self.write() as conn:
            if pause_detail and not conn.get_execution_options().get("legacy_schedule"):
                # The original slot can precede the task's next slot. Retire
                # paused advances independently so claim cannot replay it.
                snapshot = case((func.json_valid(runs.c.snapshot), runs.c.snapshot), else_="{}")
                conn.execute(runs.update().where(
                    runs.c.status == "queued", runs.c.trigger == "scheduled",
                    runs.c.promotion_normal_due_at <= stamp,
                    (func.coalesce(func.json_extract(snapshot, "$.mode"), "detail") == "detail")
                    | (func.json_extract(snapshot, "$.live_calendar") == 1),
                ).values(status="cancelled", finished_at=stamp))
            # Preserve the indexed UTC due query. Normalize a bounded batch
            # of legacy offsets first so they cannot be ordered as local time.
            slot = tasks.c.next_run_at
            # Keep the indexed due/ID comparisons intact. Filter corrupt IDs
            # before LIMIT so they cannot block the sweep or poison its cursor.
            conn.connection.driver_connection.create_function(
                "readable_id", 1, _readable_id
            )
            scheduled = (
                ~tasks.c.deleted,
                slot.is_not(None),
                func.readable_id(_config_bytes(tasks.c.id)),
            )
            # New writes already use UTC. Stop scanning for legacy offsets
            # once the startup pass is complete, even on an idle worker.
            swept = self._legacy_swept
            if not swept:
                legacy = conn.execute(
                    select(tasks.c.id, slot.cast(LargeBinary))
                    .where(*scheduled, slot.bool_op("NOT GLOB")("????-??-??T??:??:??*+00:00"))
                    .limit(100)
                ).all()
                for key, raw in legacy:
                    conn.execute(
                        tasks.update()
                        .where(tasks.c.id == key)
                        .values(next_run_at=normalized_due(raw))
                    )
                swept = len(legacy) < 100

            enabled = _jitter_enabled(tasks.c.spec)
            query = select(
                tasks.c.id,
                tasks.c.version,
                tasks.c.spec.cast(LargeBinary).label("raw_spec"),
                slot.cast(LargeBinary).label("raw_due"),
                *_schedule_columns(conn),
                initial_due(conn).cast(LargeBinary).label("raw_initial"),
                case((slot <= utc(now + LOOKAHEAD), _last_scheduled(enabled))).label("last_scheduled"),
            ).where(*scheduled)
            # Each stream is bounded. Sleeping jitter slots never block the
            # next page of due work, nor do they consume ordinary positions.
            conn.connection.driver_connection.create_function(
                "schedule_waiting", 3,
                lambda key, version, due: jitter.waiting(key, version, due, now),
            )
            awake = ~func.schedule_waiting(tasks.c.id, tasks.c.version, slot.cast(LargeBinary))
            ordinary = query.where(slot <= stamp, ~enabled, awake).order_by(slot, tasks.c.id).limit(100)
            due_jitter = query.where(slot <= stamp, enabled, awake).order_by(slot, tasks.c.id).limit(100)
            due = conn.execute(
                select(ordinary.subquery(), literal("ordinary").label("stream")).union_all(
                    select(due_jitter.subquery(), literal("jitter")),
                    query.where(tasks.c.id.in_(waking)).add_columns(literal("wake")),
                ).order_by("raw_due", "id")
            ).mappings().all()
            # Rotate through future rows without revalidating every task on
            # every tick. A restart can safely begin the sweep again.
            future = (
                conn.execute(
                    query.where(slot > stamp, tasks.c.id > self._future_cursor)
                    .order_by(tasks.c.id)
                    .limit(100)
                )
                .mappings()
                .all()
            )
            result = []
            candidates = {row["id"]: row for row in [*due, *future]}
            for task in candidates.values():
                key = task["id"]
                if jitter.waiting(key, task["version"], task["raw_due"], now):
                    pending.add(key)
                    continue
                next_run_at = normal_due_at = None
                retired = False
                try:
                    spec = TaskSpec.model_validate_json(task["raw_spec"])
                    raw_due = normalized_due(task["raw_due"])
                    fallback = normalized_due(task["raw_normal_due"])
                    effective = _effective_due(spec, raw_due, fallback, now)
                    parsed_due = _parse_due(effective)
                    if parsed_due is not None:
                        if effective == raw_due:
                            normal_due_at = fallback
                        anchor = now
                        ready = parsed_due <= now
                        earliest = _parse_due(task["last_scheduled"])
                        if earliest:
                            earliest += timedelta(minutes=60 if spec.mode == "calendar" else 5)
                        if spec.schedule_jitter_enabled and parsed_due <= now + LOOKAHEAD:
                            parsed_due, normal, ready = jitter.evaluate(
                                key, spec, parsed_due, _parse_due(normal_due_at), now,
                                initial=_parse_due(normalized_due(task["raw_initial"])),
                                version=task["version"], earliest=earliest,
                            )
                            normal_due_at = utc(normal) if normal else None
                            if parsed_due is not None:
                                # An acceleration consumed at or beyond its
                                # reserved normal slot advances from that slot.
                                anchor = normal if normal and normal <= now else parsed_due
                                if not ready or len(result) >= 100:
                                    pending.add(key)
                        elif ready and earliest and earliest > now:
                            ready = False
                            jitter.defer(key, task["version"], parsed_due, earliest)
                            pending.add(key)
                        fallback = normal_due_at if normal_due_at and normal_due_at > stamp else None
                        if not ready:
                            if parsed_due is not None:
                                if utc(parsed_due).encode() == task["raw_due"]:
                                    continue
                                next_run_at = utc(parsed_due)
                        elif pause_detail and (spec.mode == "detail" or spec.live_calendar):
                            # Skipping an advance does not consume a future normal slot.
                            next_run_at, normal_due_at = _next_slots(spec, anchor, reserved=fallback, consumed_at=now)
                        elif len(result) < 100:
                            reserved = None
                            try:
                                run, reserved = _enqueue(
                                    conn, task, now, "scheduled", spec,
                                    promotion_due=fallback,
                                )
                                result.append(run)
                            except _DamagedActiveRun:
                                # claim() isolates the old run. The task itself is valid.
                                logging.getLogger(__name__).warning(
                                    "Invalid active run for task %s", key
                                )
                            next_run_at, normal_due_at = _next_slots(spec, anchor, reserved=reserved, consumed_at=now)
                        else:
                            # A full batch must not clear an unconsumed first slot.
                            if utc(parsed_due).encode() == task["raw_due"]:
                                continue
                            next_run_at = utc(parsed_due)
                    retired = spec.enabled and raw_due is not None and next_run_at is None
                except _INVALID_CONFIG:
                    logging.getLogger(__name__).warning("Invalid task %s", key)
                conn.execute(
                    tasks.update()
                    .where(tasks.c.id == key)
                    .values(next_run_at=next_run_at, **_schedule_values(conn, normal_due_at, retired))
                )
        for key in (candidates.keys() | set(waking)) - pending:
            jitter.forget(key)
        # Waking rows can duplicate either due stream. They already have a
        # recorded target and cannot establish coverage for unseen rows.
        streams = [row["stream"] for row in due]
        jitter.scanned(now, len(future) == 100 or streams.count("ordinary") == 100
                       or streams.count("jitter") == 100)
        self._legacy_swept = swept
        self._future_cursor = future[-1]["id"] if len(future) == 100 else ""
        return result

    def get_run(self, run_id):
        with self.engine.connect() as conn:
            return _get(conn, runs, run_id)

    def list_runs(self, task_id=None, limit=50, offset=0):
        with self.engine.connect() as conn:
            query = run_query(conn).order_by(*RUN_ORDER)
            if task_id is not None:
                query = query.where(runs.c.task_id == task_id)
            rows = _config_page(conn, query, _RUN_FIELDS, _decode_run, limit, offset)
            return [normalize_stop(row) for row in rows]

    @contextmanager
    def worker_lock(self, now, *, live_enabled=None, partial_warning_threshold=None):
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
            self.heartbeat(
                now,
                live_enabled=live_enabled,
                partial_warning_threshold=partial_warning_threshold,
            )
            yield self

    def heartbeat(
        self, now, *, live_enabled=None, activity="idle", partial_warning_threshold=None
    ):
        state = dict(
            heartbeat_at=utc(now),
            live_enabled=live_enabled,
            activity=activity,
            partial_warning_threshold=partial_warning_threshold,
        )
        with self.write() as conn:
            conn.execute(
                insert(worker_state)
                .values(id=1, **state)
                .on_conflict_do_update(index_elements=["id"], set_=state)
            )

    def partial_streak(self, task_id, version, limit=100):
        """Recent consecutive partial runs eligible for operator warnings."""
        with self.engine.connect() as conn:
            rows = recent_results(conn, task_id, version, limit).scalars()
            count = 0
            for partial in rows:
                if not partial:
                    break
                count += 1
            return count

    def health(self, now=None):
        current = datetime.now(UTC) if now is None else now
        utc(current)
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            return self._health(conn, current)

    def _health(self, conn, current):
        rows = conn.execute(
            select(
                tasks.c.spec.cast(LargeBinary).label("raw_spec"),
                tasks.c.next_run_at.cast(LargeBinary).label("raw_due"),
                *_schedule_columns(conn),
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
                effective = _effective_due(spec, normalized_due(raw_due), normalized_due(row.raw_normal_due), current)
                if effective is not None:
                    valid_dues.append(datetime.fromisoformat(effective))
            except (
                ValueError,
                TypeError,
                RecursionError,
                OverflowError,
                UnicodeDecodeError,
            ):
                continue
        # The local CLI can inspect an older store before migration.
        # Read timestamp bytes before decoding. Corrupt UTF-8 in a single
        # field must not prevent an operator from inspecting the backlog.
        names = {
            row.name for row in conn.exec_driver_sql("PRAGMA table_info(worker_state)")
        }
        columns = [worker_state.c.heartbeat_at.cast(LargeBinary).label("heartbeat_at")]
        w = worker_state.c
        if "activity" in names:
            allowed = (
                "idle",
                "collecting",
                "evaluating",
                "testing",
                "delivering",
                "warning",
            )
            columns.append(
                case((w.activity.in_(allowed), w.activity)).label("activity")
            )
        for column, maximum in (
            (w.live_enabled, 1),
            (w.partial_warning_threshold, 100),
        ):
            if column.name in names:
                valid = (func.typeof(column) == "integer") & column.between(0, maximum)
                columns.append(case((valid, column)).label(column.name))
        state = (
            conn.execute(select(*columns).where(worker_state.c.id == 1))
            .mappings()
            .first()
            or {}
        )
        running = conn.execute(
            select(
                runs.c.id.cast(LargeBinary).label("id"),
                health_counter(runs.c.completed),
                health_counter(runs.c.planned),
            ).where(runs.c.status == "running")
        ).first()
        try:
            running_id = running.id.decode() if running and running.id else None
        except UnicodeDecodeError:
            running_id = None
        live = state.get("live_enabled")
        activity = state.get("activity")
        return {
            "heartbeat_at": normalized_due(state.get("heartbeat_at")),
            "live_enabled": bool(live) if live is not None else None,
            "activity": activity,
            "heartbeat_timeout_seconds": 300
            if activity
            in ("collecting", "evaluating", "testing", "delivering", "warning")
            else 90,
            "partial_warning_threshold": state.get("partial_warning_threshold"),
            "running_id": running_id,
            "running_completed": running.completed if running else None,
            "running_planned": running.planned if running else None,
            "queue_depth": conn.scalar(
                select(func.count()).select_from(runs).where(runs.c.status == "queued")
            ),
            "next_run_at": utc(min(valid_dues)) if valid_dues else None,
            "last_success_at": _last_finished(conn, ("succeeded", "empty")),
            "last_failure_at": _last_finished(
                conn, ("failed", "interrupted", "config_error")
            ),
        }

    def claim(self, now, *, pause_detail=False, reserve_round=None):
        stamp = utc(now)
        with self.write() as conn:
            if conn.scalar(select(1).where(runs.c.status == "running")):
                return None
            # A clock rollback after automatic enqueue must not bypass
            # spacing at dispatch. Invalid timestamps still reach quarantine.
            created = func.normalized_due(_config_bytes(runs.c.created_at))
            queued = _active_runs(conn).where(
                runs.c.status == "queued",
                (runs.c.trigger != "scheduled") | (func.coalesce(created, "") <= stamp),
            )
            snapshot = case((func.json_valid(runs.c.snapshot), runs.c.snapshot), else_="{}")
            offline = (
                (func.coalesce(func.json_extract(snapshot, "$.mode"), "detail") != "detail")
                & (func.coalesce(func.json_extract(snapshot, "$.live_calendar"), 0) == 0)
            )
            if pause_detail:
                # A different job in the same due batch may have triggered the stop.
                queued = queued.where((runs.c.trigger != "scheduled") | offline)
            while True:
                row = conn.execute(
                    queued
                    .order_by(runs.c.created_at, runs.c.id)
                    .limit(1)
                ).first()
                if row is None:
                    return None
                try:
                    active = _active_config(conn, row, now)
                    if not active:
                        continue
                    key, spec, created = active
                    start, end = spec.run_dates(created, now)
                except _INVALID_CONFIG:
                    conn.execute(
                        runs.update()
                        .where(_RUN_ROWID == row[0])
                        .values(
                            status="config_error", error="config", finished_at=utc(now)
                        )
                    )
                    continue
                if (spec.mode == "detail" or spec.live_calendar) and reserve_round is not None:
                    # Try once, without sleeping inside the write transaction.
                    # Leave online rows queued and let offline work proceed.
                    if not reserve_round():
                        queued = queued.where(offline)
                        continue
                break
            planned = max(0, (end - start).days + 1) * len(spec.sources)
            conn.execute(
                runs.update()
                .where(runs.c.id == key)
                .values(
                    status="running", started_at=utc(now), planned=planned,
                    **({"promotion_normal_due_at": None, "promotion_schedule_version": None}
                       if row.promotion_due is not None else {}),
                )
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

    def finish(
        self, run_id, status, now, *, completed=None, requests=None, error=None,
        stop_detail=None, stop_source=None, stop_origin=None,
    ):
        if status not in FINAL or (error is not None and error not in ERROR_CODES):
            raise ValueError("invalid final status or error code")
        return self._advance(
            run_id,
            completed,
            requests,
            status=status,
            finished_at=utc(now),
            error=error,
            stop_detail=stop_detail,
            stop_source=stop_source,
            stop_origin=stop_origin,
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
            has_price = False
            if "status" in values and run["cancel_requested"]:
                values["status"] = "cancelled"
            elif values.get("status") in ("succeeded", "empty", "partial", "scope_gap"):
                has_price = _validate_result(conn, run, values)
            if "status" in values:
                values.setdefault("requests", run["requests"])
                normalize_stop(values)
                if conn.get_execution_options().get("legacy_runs"):
                    if any(values[key] is not None for key in STOP_FIELDS):
                        raise Conflict("migrate before recording stop diagnostics")
                    for key in STOP_FIELDS:
                        del values[key]
            conn.execute(runs.update().where(runs.c.id == run_id).values(**values))
            if values.get("status") in ("succeeded", "partial") or (
                values.get("status") == "scope_gap" and has_price
            ):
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
