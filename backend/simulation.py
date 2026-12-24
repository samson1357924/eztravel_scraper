"""Bounded, cold-start replay of locally recorded rounds. No delivery worker."""

from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import LargeBinary, case, create_engine, event, func, select
from sqlalchemy.pool import QueuePool

from . import alerts
from .contracts import TaskSpec
from .database import Conflict, NotFound, _foreign_keys, normalize_stop, normalized_due, utc
from .history import RUN_SEQUENCE
from .observations import PRICE_STATES
from .schema import (
    metadata,
    monitor_tasks as tasks,
    pending_evaluations,
    price_observations as prices,
    runs,
)
from .store import Store, _config_bytes, _readable_id

MAX_RUNS = 100
MAX_PRICES = 1500
MAX_ROWS = 500
_CHANNELS = {"email"}  # Only a queue identity in the disposable database.


class _Replay(Store):
    def __init__(self):
        # A unique named memory database lets nested reads check out their own
        # connections without rolling back a writer on a shared connection.
        self.engine = create_engine(
            f"sqlite:///file:{uuid4().hex}?mode=memory&cache=shared&uri=true",
            poolclass=QueuePool,
        )
        event.listen(self.engine, "connect", _foreign_keys)


def _bounded(column, limit=128):
    return case(
        (func.length(column.cast(LargeBinary)) <= limit, _config_bytes(column))
    ).label(column.name)


def _rounds(conn, task_id, version, start, end):
    current = conn.scalar(
        select(tasks.c.version).where(tasks.c.id == task_id, ~tasks.c.deleted)
    )
    if current is None:
        raise NotFound("resource not found")
    if type(version) is not int or version != current:
        raise Conflict("stale task version")
    r = runs.c
    finished = func.normalized_due(_bounded(r.finished_at))
    # Keep snapshots out of the history scan and its temporary sort. Match
    # alert history even if the clock rolls back between runs.
    prefix = (
        select(RUN_SEQUENCE)
        .select_from(runs)
        .where(r.task_id == task_id, finished >= start, finished < end)
        .order_by(RUN_SEQUENCE)
        .limit(MAX_RUNS + 1)
        .correlate(None)
    )
    p = prices.c
    stopped_slots = (
        select(func.count())
        .where(p.run_id == r.id, p.source == r.stop_source, p.selected)
        .correlate(runs)
        .scalar_subquery()
    )
    query = (
        select(
            case((r.status == "failed", stopped_slots)).label("stopped_slots"),
            RUN_SEQUENCE.label("sequence"),
            _bounded(r.id),
            _bounded(r.snapshot, 65536),
            _bounded(r.status),
            _bounded(r.created_at),
            _bounded(r.started_at),
            finished.label("finished_at"),
            r.cancel_requested,
            (r.completed == r.planned).label("all_completed"),
            r.error.is_(None).label("clean"),
            _bounded(r.error),
            _bounded(r.stop_source),
            _bounded(r.stop_detail),
            _bounded(r.stop_origin),
            case((func.typeof(r.requests) == "integer", r.requests)).label("requests"),
        )
        .where(RUN_SEQUENCE.in_(prefix))
        .order_by(RUN_SEQUENCE)
    )
    return conn.execute(query).mappings().all()


def _prices(conn, task_id, run_id, spec, remaining):
    p = prices.c
    # Never copy catalogs, provider responses or unrelated scopes. Optional
    # schedule evidence is used only for the automatic observation deadline.
    columns = [
        _bounded(c) for c in (p.id, p.source, p.departure_date, p.observed_at, p.status)
    ]
    columns.append(
        case((func.typeof(p.price_minor) == "integer", p.price_minor)).label(
            "price_minor"
        )
    )
    for flag in (p.selected, p.complete, p.verified):
        columns.append(case((flag.in_([0, 1]), flag)).label(flag.name))
    for column, limit in ((p.diagnostic, 2048), (p.flight, 2048), (p.offers, 32768)):
        if column is p.diagnostic or spec.observe:
            columns.append(
                case(
                    (
                        (func.typeof(column) == "blob")
                        & (func.length(column) <= limit),
                        column,
                    )
                ).label(column.name)
            )
    query = (
        select(*columns)
        .where(
            p.task_id == task_id,
            p.run_id == run_id,
            p.source.in_(spec.sources),
            p.origin == spec.origin,
            p.destination == spec.destination,
            p.mode == spec.mode,
            p.currency == "TWD",
            p.scope == spec.fare_scope,
        )
        .order_by(p.source, p.departure_date, p.id)
        .limit(remaining + 1)
    )
    return conn.execute(query).mappings().all()


def _result(run_id, finished, source=None, day=None, price=None, reason=None):
    return dict(
        run_id=run_id,
        finished_at=finished,
        source=source,
        departure_date=day,
        price_minor=price,
        baseline_minor=None,
        comparison_minor=None,
        hits=[],
        reasons=[],
        suppressed=[reason] if reason else [],
    )


def _prepare(raw, spec, original, start, finished):
    row = dict(raw)
    for name in ("source", "departure_date", "status", "id"):
        row[name] = (row[name] or b"").decode()
    observed = normalized_due(row["observed_at"])
    amount = row["price_minor"]
    selected = original.fare_scope == spec.fare_scope
    if (
        not row["id"]
        or row["status"] not in PRICE_STATES
        or row["complete"] is None
        or row["verified"] is None
        or not observed
        or observed > finished
        or row["source"] not in original.sources
        or row["selected"] != selected
        or (not selected and not original.retain_connecting)
        or (row["status"] == "price" and (type(amount) is not int or amount <= 0))
        or (row["status"] != "price" and amount is not None)
    ):
        raise ValueError("invalid observation")
    row.update(
        observed_at=observed,
        selected=True,
        scope=spec.fare_scope,
        origin=spec.origin,
        destination=spec.destination,
        mode=spec.mode,
        currency="TWD",
    )
    if observed < start:
        return row, "pre_range"
    if row["status"] == "sold_out" and row["complete"]:
        return row, "sold_out"
    if row["status"] != "price":
        return row, "missing"
    if not row["complete"]:
        return row, "incomplete"
    if not spec.alert_fresh(row, datetime.fromisoformat(finished)):
        return row, "expired"
    return row, None


def _evaluate(memory, run, records, now, *, history_only):
    enabled = not history_only and alerts.evaluation_intent(run, _CHANNELS) is not None
    with memory.write() as conn:
        conn.execute(runs.insert().values(run))
        for record in records:
            conn.execute(
                prices.insert().values(
                    **record, task_id=run["task_id"], run_id=run["id"]
                )
            )
        if not enabled:
            return [], [], False
        conn.execute(pending_evaluations.insert().values(run_id=run["id"]))
    trace = []
    events = alerts.evaluate_run(memory, run["id"], now, _CHANNELS, trace=trace)
    memory.evaluation_complete(run["id"])
    return trace, [event["payload"] for event in events], enabled


def _key(item):
    return item["source"], item["departure_date"]


def _validated_stop_source(raw, original):
    """Validate the recorded response independently of the draft's sources."""
    try:
        stop = (raw.get("stop_source") or b"").decode()
        error = (raw.get("error") or b"").decode() or None
        detail = (raw.get("stop_detail") or b"").decode() or None
        origin = (raw.get("stop_origin") or b"").decode() or None
        status = (raw.get("status") or b"").decode()
    except (UnicodeDecodeError, AttributeError):
        return None
    requests = raw.get("requests")
    if type(requests) is not int or requests <= 0:
        return None
    # Only the calendar adapter records an access-page refusal, never a detail source.
    if detail == "access_page" and original.mode != "calendar":
        return None
    if not stop or stop not in original.sources:
        return None
    # Use the same diagnostic contract as the formal store.
    row = {
        "status": status,
        "error": error,
        "stop_detail": detail,
        "stop_source": stop,
        "stop_origin": origin,
        "requests": requests,
    }
    normalize_stop(row)
    return row["stop_source"]


def _days(first, last):
    for offset in range((last - first).days + 1):
        yield (first + timedelta(days=offset)).isoformat()


def _replay(memory, task_id, version, spec, start, raw, run_id, batch, capacity):
    finished = raw["finished_at"]
    now = datetime.fromisoformat(finished)

    def skip(code):
        return [_result(run_id, finished, reason=code)]

    if raw["cancel_requested"] or raw["status"] == b"cancelled":
        return skip("cancelled")
    try:
        original = TaskSpec.model_validate_json(raw["snapshot"])
        created, started = (
            datetime.fromisoformat(normalized_due(raw[k]))
            for k in ("created_at", "started_at")
        )
        first, last = spec.run_dates(created, started)
        old_first, old_last = original.run_dates(created, started)
        status = raw["status"].decode()
    except (ValueError, OverflowError, TypeError, AttributeError, RecursionError):
        return skip("invalid")
    if (original.origin, original.destination, original.mode) != (
        spec.origin,
        spec.destination,
        spec.mode,
    ):
        return skip("uncollected")
    if created > started or started > now:
        return skip("invalid")
    if first > last:
        return skip("expired")
    # The stored outcome describes the originally selected scope. A clean,
    # fully processed round can independently cover another retained scope.
    alternate = (
        original.retain_connecting
        and original.fare_scope != spec.fare_scope
    )
    scope_ok = spec.fare_scope == original.fare_scope or alternate
    if (
        alternate
        and raw["clean"]
        and raw["all_completed"]
        and status in {"failed", "partial", "scope_gap", "empty"}
    ):
        status = "partial"
    # A gap in the selected scope followed by a stop can leave the worker
    # with zero successful slots even when another retained scope has a fare.
    # Only a verified source-specific stop can explain a failed projection.
    stop = None if raw["clean"] else _validated_stop_source(raw, original)
    failed_alternate = status == "failed" and alternate and not raw["clean"]
    history_only = False
    if failed_alternate:
        # A failed selected scope has no usable fare to enrich. A list stop
        # must leave at least one uncollected date for the named source.
        history_only = (
            stop is None or raw["all_completed"]
            or raw["stopped_slots"] >= (old_last - old_first).days + 1
        )
        # Preserve complete evidence for subsequent cache comparisons. The
        # history reader excludes failed selected rows, so represent these
        # observations as a partial draft and gate evaluation separately.
        status = "partial"
    if status not in {"succeeded", "partial", "scope_gap", "empty"}:
        return skip("failed")

    if status == "succeeded" and (not raw["all_completed"] or not raw["clean"]):
        return skip("invalid")
    if ((last - first).days + 1) * len(spec.sources) > capacity:
        return None
    # Match canonical days as bytes before parsing any other fields. A broken
    # date cannot supply coverage or erase another day's independent history.
    original_days = {day.encode() for day in _days(old_first, old_last)}
    by_slot = {_key(item): item for item in batch}
    # Only attribute a broken date if exactly one original slot could own
    # it. Multiple gaps cannot establish which day was actually collected.
    damaged_dates = set()
    for source in original.sources:
        encoded = source.encode()
        days = [day for candidate, day in by_slot if candidate == encoded]
        if len(days) == len(original_days) and len(original_days.difference(days)) == 1:
            damaged_dates.add(encoded)
    results = {}
    records = []
    cached = set()
    for day in _days(first, last):
        raw_day = day.encode()
        for source in spec.sources:
            key = source, day
            item = by_slot.get((source.encode(), raw_day))
            if item is None:
                # Do not attribute a malformed date to an uncollected slot.
                invalid = (
                    raw["all_completed"]
                    and source.encode() in damaged_dates
                    and raw_day in original_days
                    and source in original.sources
                )
                results[key] = _result(
                    run_id, finished, source, day, reason="invalid" if invalid else "uncollected"
                )
                continue
            try:
                row, reason = _prepare(item, spec, original, start, finished)
                if raw_day not in original_days or (
                    status == "empty" and row["status"] == "price"
                ):
                    raise ValueError("inconsistent observation")
            except (ValueError, TypeError, OverflowError):
                results[key] = _result(run_id, finished, source, day, reason="invalid")
                continue
            results[key] = _result(
                run_id, finished, source, day, row["price_minor"], reason
            )
            if (row["diagnostic"] or {}).get("cached"):
                cached.add(key)
            if reason in (None, "sold_out", "expired"):
                records.append(row)

    # Replay complete observations even when another source stopped. A partial
    # round can trigger per-source rules and advances source watermarks, but
    # cannot be a best-fare winner.
    if failed_alternate and not records:
        return skip("failed")

    # A draft may narrow sources/dates and/or switch to the other retained
    # scope. When every draft-required source×day×scope slot has complete
    # valid evidence and the original error is attributable only outside that
    # draft scope, replay the same complete outcome a same-scope complete run
    # would have produced.
    narrowed = (
        scope_ok
        and set(spec.sources) <= set(original.sources)
        and first >= old_first
        and last <= old_last
        and (
            alternate
            or set(spec.sources) < set(original.sources)
            or first > old_first
            or last < old_last
        )
    )
    if (
        narrowed
        and not history_only
        and status in {"partial", "scope_gap"}
        and len(records) == len(results)
        and (raw["clean"] or (stop is not None and stop not in spec.sources))
    ):
        # A complete observation advances the source watermark even when
        # expired. The formal evaluator checks freshness before each alert.
        status = "succeeded" if any(row["status"] == "price" for row in records) else "empty"
    # A missing or out-of-window source must not create a cross-source winner.
    if spec.best_fare and len(records) < len(results) and status == "succeeded":
        status = "partial"
    run = dict(
        id=run_id,
        task_id=task_id,
        task_version=version,
        snapshot=spec.model_dump(mode="json"),
        status=status,
        created_at=utc(created),
        started_at=utc(started),
        finished_at=finished,
        cancel_requested=False,
        trigger="manual",
        completed=len(records),
        planned=len(results),
    )
    trace, payloads, enabled = _evaluate(memory, run, records, now, history_only=history_only)
    if history_only:
        # With no trustworthy stop attribution, the round cannot notify.
        # Retain its validated observations only in the isolated history so
        # that a later cache hit cannot masquerade as a new observation.
        return skip("failed")
    summary_only = spec.daily_summary and not any((
        spec.rules is not None and spec.notify_first, spec.history_low, spec.target_price_minor,
        spec.min_drop_minor, spec.relative_drop_pct, spec.range_lowest,
    ))
    for item in trace:
        if summary_only:
            item["suppressed"] = [
                "summary_only" if reason == "no_match" else reason
                for reason in item["suppressed"]
            ]
        results[_key(item)].update(item, comparison_minor=item.get("baseline_minor"))
    for payload in payloads:
        result = results[_key(payload)]
        result["reasons"] = payload["reasons"]
        # Payload is the formal evaluation result; keep parity even when a
        # summary-only send carries no baseline.
        result["baseline_minor"] = payload["baseline_minor"]
        if set(result["reasons"]) - {"summary"}:
            # Drop only suppressions that contradict an emitted hit. replay and
            # incomplete_coverage can coexist with real hits (summary/watermark,
            # or a target/rule hit on an incomplete range).
            result["suppressed"] = [
                item for item in result["suppressed"] if item != "no_match"
            ]
    for key, result in results.items():
        if result["reasons"]:
            continue
        if key in cached and "cached" not in result["suppressed"]:
            result["suppressed"].append("cached")
        if not result["suppressed"]:
            if not enabled:
                reason = "disabled"
            elif spec.best_fare:
                reason = "not_winner" if trace or payloads else "incomplete"
            else:
                reason = "unavailable"
            result["suppressed"].append(reason)
    return [results[k] for k in sorted(results)]


def simulate(store, task_id, version, spec, start, end):
    """Replay [start, end) by UTC completion, in causal run order.

    Cold-start automatic observation at start. Explicit observe_until stays absolute.
    """
    spec = TaskSpec.model_validate(spec)
    start, end = utc(start), utc(end)
    if (
        not timedelta(0)
        < datetime.fromisoformat(end) - datetime.fromisoformat(start)
        <= timedelta(days=366)
    ):
        raise ValueError("invalid simulation interval")
    rows = []
    count = 0
    remaining = MAX_PRICES
    memory = _Replay()
    try:
        with store.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            rounds = _rounds(conn, task_id, version, start, end)
            metadata.create_all(memory.engine)
            with memory.write() as target:
                target.execute(
                    tasks.insert().values(
                        id=task_id,
                        version=version,
                        spec=spec.model_dump(mode="json"),
                        created_at=start,
                        updated_at=start,
                    )
                )
            for raw in rounds[:MAX_RUNS]:
                if len(rows) >= MAX_ROWS:
                    break
                if not _readable_id(raw["id"]):
                    rows.append(_result(
                        f"invalid-{raw['sequence']}", raw["finished_at"], reason="invalid"
                    ))
                    count += 1
                    continue
                run_id = raw["id"].decode()
                batch = _prices(conn, task_id, run_id, spec, remaining)
                if len(batch) > remaining:
                    break
                remaining -= len(batch)
                current = _replay(
                    memory,
                    task_id,
                    version,
                    spec,
                    start,
                    raw,
                    run_id,
                    batch,
                    MAX_ROWS - len(rows),
                )
                if current is None:
                    break
                rows.extend(current)
                count += 1
    finally:
        memory.engine.dispose()
    return dict(
        run_count=count,
        hit_count=sum(bool(row["reasons"]) for row in rows),
        truncated=count < len(rounds),
        rows=rows,
    )
