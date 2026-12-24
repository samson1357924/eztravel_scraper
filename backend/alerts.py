"""Evaluate persisted prices and drain the outbox under the worker's process lock."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from inspect import signature
import re
import sqlite3
from zoneinfo import ZoneInfo

from sqlalchemy import LargeBinary, func, literal_column, select
from sqlalchemy.exc import OperationalError

from domain_models import PriceObservation, SearchCriteria
from price_rules import WatchRule, evaluate_rule, is_in_cooldown, should_rearm

from . import best_fare
from .alert_rendering import fits_telegram, render_alert
from .channels import AlertExpired, Channels, ConfigUnavailable, RecipientChanged
from .contracts import TaskSpec, validate_scope
from .database import Conflict, NotFound, normalized_due, utc
from .history import RUN_SEQUENCE, complete_observation, decoded_times, timed_prices
from .observations import (
    CHANNELS,
    EVALUATION_RETRY_SECONDS,
    delivery_query,
    event_query,
    UnreadableIntent,
    decode_delivery,
    decode_event,
    delivery_due_time,
    scope_current,
)
from .offers import comparison
from .rules import decide, summary_due, trace_row
from .schema import (
    deliveries,
    legacy_baselines,
    monitor_tasks as tasks,
    notification_events as events,
    price_observations as prices,
    runs,
)


def _rule(spec, task_id):
    if not any(
        (
            spec.target_price_minor,
            spec.history_low,
            spec.relative_drop_pct,
            spec.min_drop_minor,
        )
    ):
        return None
    absolute = spec.min_drop_minor
    return WatchRule(
        task_id,
        target_price_minor=spec.target_price_minor,
        history_low_min_drop_minor=(absolute or 0) if spec.history_low else None,
        relative_drop_minor=absolute
        if spec.relative_drop_pct or not spec.history_low
        else None,
        relative_drop_pct=spec.relative_drop_pct,
        cooldown_seconds=spec.cooldown_minutes * 60,
    )


@dataclass
class _Series:
    watermark: str | None = None
    last: PriceObservation | None = None
    low: PriceObservation | None = None
    peak: int = 0
    alert: dict | None = None
    inferred_alert: bool = False
    replay: bool = False
    legacy: int | None = None
    seen: set[int] = field(default_factory=set)
    uncertain: set[int] = field(default_factory=set)

    def accepts(self, row):
        stamp = row["observed_at"]
        if self.watermark is None or stamp > self.watermark:
            return True
        if stamp < self.watermark:
            return False
        # Only an identical cached result can provide coverage or a summary.
        if self.last and utc(self.last.observed_at) == stamp:
            return row["price_minor"] == self.last.amount_minor
        return row["status"] == "sold_out"

    def add(self, obs):
        self.last = obs
        if self.low is None or obs.amount_minor < self.low.amount_minor:
            self.low = obs
        if self.alert and utc(obs.observed_at) > self.alert["observed_at"]:
            self.peak = max(self.peak, obs.amount_minor)


def _possible_summary_sources(conn, raw, today, sources):
    """A merged summary may use a price key. Bound its local date even if the zone is lost."""
    finished = normalized_due(raw["finished_at"])
    stamp = finished or normalized_due(raw["stored_created_at"])
    if stamp:
        # Creation may be delayed. It bounds the latest possible summary
        # date, while only the run's finish time gives a lower bound.
        difference = (
            date.fromisoformat(today) - datetime.fromisoformat(stamp).date()
        ).days
        if difference > 1 or (finished and difference < -1):
            return set()
    try:
        original = TaskSpec.model_validate_json(raw["snapshot"])
        day = (
            datetime.fromisoformat(finished)
            .astimezone(ZoneInfo(original.timezone))
            .date()
        )
        if day.isoformat() != today:
            return set()
        run_id = raw["stored_run_id"].decode("utf-8")
    except (TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return set(sources)
    p = prices.c
    candidates = conn.scalars(
        select(p.source.cast(LargeBinary))
        .where(p.run_id == run_id, p.selected, p.complete, p.status == "price")
        .distinct()
    )
    known = {source.encode(): source for source in original.sources}
    keys = set(candidates)
    if not keys or not keys.issubset(known):
        # A damaged source might account for any of the original feeds.
        return set(original.sources)
    return {known[key] for key in keys}


def _invalid_price_time(spec, row, finished):
    try:
        _, observed, _ = spec.alert_times(row, None)
    except (TypeError, ValueError):
        return True
    return observed > finished


def _daily_rules(spec):
    return any((spec.notify_first, spec.history_low, spec.min_drop_minor, spec.relative_drop_pct))


def _potential_price(spec, row, *, coverage):
    """Rule conditions that cannot be changed by repairing an observation time."""
    if row["status"] != "price":
        return False
    if coverage and spec.daily_summary:
        return True  # Summary is independent of the AND/OR price rules.
    if spec.rules.mode == "and":
        if spec.range_lowest and not coverage:
            return False
        if spec.target_price_minor and row["price_minor"] > spec.target_price_minor:
            return False
    return bool(
        _daily_rules(spec) or (coverage and spec.range_lowest)
        or (spec.target_price_minor and row["price_minor"] <= spec.target_price_minor)
    )


def _all_prices_reserved(conn, run, spec, rows, days):
    """Bound same-run intents without trusting a damaged event payload."""
    # Count even unreadable times and quotes that expired after completion:
    # one may own the damaged event while a fresh quote is still missing.
    finished = datetime.fromisoformat(run["finished_at"])
    per_day = _daily_rules(spec) or spec.target_price_minor is not None
    # Range minimum and summary both attach to the same lowest day per source.
    slots = {
        (row["source"], row["id"] if per_day else None)
        for row in rows if _potential_price(spec, row, coverage=True)
        and (_invalid_price_time(spec, row, finished) or spec.alert_fresh(row, finished))
    }
    # An event may belong to a date that became unreadable after insertion.
    # Include those possible reservations without decoding the date or using
    # it as evidence of coverage. Each selected price has a unique row ID.
    p = prices.c
    excluded = select(
        p.id, p.source, p.status, p.price_minor, p.observed_at.cast(LargeBinary).label("observed_at"),
    ).where(
        p.run_id == run["id"], p.task_id == run["task_id"], p.selected,
        p.source.in_(spec.sources), p.scope == spec.fare_scope, p.complete,
        p.status == "price", p.currency == "TWD", p.departure_date.not_in(days),
    )
    for row in decoded_times(conn, excluded):
        # The original day is unknown. Even the last possible departure
        # cannot make an observation already past its TTL eligible.
        probe = dict(row, departure_date=days[-1])
        if _potential_price(spec, row, coverage=True) and (
            _invalid_price_time(spec, probe, finished) or spec.alert_fresh(probe, finished)
        ):
            slots.add((row["source"], row["id"] if per_day else None))
    # As in _history, the linked run owns the event even if its redundant
    # task key is damaged. The current run was already loaded by its ID.
    count = conn.scalar(select(func.count()).select_from(events).where(events.c.run_id == run["id"]))
    return count == len(slots)


def _departure_days(criteria):
    # A lexical BETWEEN also admits impossible dates and malformed UTF-8.
    # Match the actual calendar days before SQLite decodes any result rows.
    return [
        (criteria.start_date + timedelta(days=offset)).isoformat()
        for offset in range(criteria.day_count)
    ]


def _history(conn, run, criteria, spec, today, candidates):
    """Only the low, latest and post-alert high are needed per series."""
    task_id = run["task_id"]
    days = _departure_days(criteria)
    start, end = days[0], days[-1]
    series = defaultdict(_Series)
    e = events.c
    summarized = set()
    damaged_runs = set()
    current_order = conn.scalar(select(RUN_SEQUENCE).select_from(runs).where(runs.c.id == run["id"]))
    # JSON extraction in SQLite aborts the whole query on malformed history.
    # Stream bytes and retain the original event keys, including failed sends.
    history = (
        event_query()
        .add_columns(runs.c.finished_at.cast(LargeBinary).label("finished_at"))
        # A run linked to an existing task owns the event even if its payload
        # is unreadable. Use the event key only when that link is unavailable.
        .outerjoin(tasks, tasks.c.id == runs.c.task_id)
        .where(func.coalesce(tasks.c.id, e.task_id) == task_id)
        .order_by(literal_column("notification_events.rowid").desc())
    )
    task_key = task_id.encode()
    for raw in conn.execute(history).mappings():
        # Only history can recover the redundant key. Dispatch and recovery
        # must still reject the damaged stored event.
        if raw["run_task_id"] == task_key and raw["stored_task_id"] != task_key:
            raw = dict(raw, stored_task_id=task_key)
        event, original = decode_event(raw)
        if original is None:
            try:
                original = TaskSpec.model_validate_json(raw["snapshot"])
            except (ValueError, TypeError, OverflowError, RecursionError):
                pass  # Keep the conservative damaged-event suppression.
        if original is not None and original.fare_scope != spec.fare_scope:
            continue
        payload = event["payload"]
        if spec.rules is not None and raw["run_rowid"] is not None and raw["run_rowid"] >= current_order:
            # A partial replay can already own some of this run's intents.
            # A manually replayed older run must not overtake later events.
            # Neither may supply a baseline or a cooldown timestamp.
            if payload is None:
                if raw["run_rowid"] == current_order and not _all_prices_reserved(
                    conn, run, spec, candidates, days
                ):
                    raise UnreadableIntent("cannot verify partially queued fare notifications")
                return None
            series[payload["source"], payload["departure_date"]].replay = True
            if payload.get("summary_date") == today:
                summarized.add(payload["source"])
            continue
        if payload is None:
            run_key = raw["stored_run_id"]
            rule = event["rule"]
            if rule != "summary":
                damaged_runs.add(run_key)
            if spec.daily_summary and (not rule or "summary" in rule.split(",")):
                summarized.update(
                    _possible_summary_sources(conn, raw, today, spec.sources)
                )
            continue
        if payload.get("summary_date") == today:
            summarized.add(payload["source"])
        if (
            payload["reasons"] == ["summary"]
            or not start <= payload["departure_date"] <= end
            or payload["mode"] != spec.mode
            or payload["origin"] != spec.origin
            or payload["destination"] != spec.destination
        ):
            continue
        state = series[payload["source"], payload["departure_date"]]
        if state.alert is None:
            state.alert = payload
        if payload["generation"] == state.alert["generation"]:
            state.seen.add(payload["price_minor"])

    if spec.mode == "detail" and spec.fare_scope == "all":
        b = legacy_baselines.c
        baseline = select(legacy_baselines).where(
            b.source_confirmed.is_(True),
            b.task_id == task_id,
            b.origin == spec.origin,
            b.destination == spec.destination,
            b.departure_date.in_(days),
        )
        for row in conn.execute(baseline):
            series[row.source, row.departure_date].legacy = row.price_minor

    p, r = prices.c, runs.c
    # A task runs serially. Wall times can tie or roll back between runs,
    # so recovery must use insertion order alone to identify earlier runs.
    query = (
        # Only the observed minimum participates in alert history.
        timed_prices().add_columns(r.finished_at.cast(LargeBinary).label("finished_at"))
        .join(runs, p.run_id == r.id)
        .where(
            p.task_id == task_id,
            p.scope == spec.fare_scope,
            RUN_SEQUENCE < current_order,
            p.origin == spec.origin,
            p.destination == spec.destination,
            p.mode == spec.mode,
            p.currency == "TWD",
            p.source.in_(spec.sources),
            p.departure_date.in_(days),
            complete_observation(),
        )
        .order_by(RUN_SEQUENCE)
    )
    for row in decoded_times(conn, query):
        state = series[row["source"], row["departure_date"]]
        damaged = row["status"] == "price" and row["run_id"].encode() in damaged_runs
        if damaged:
            # An unreadable timestamp cannot invalidate a possible prior send.
            state.uncertain.add(row["price_minor"])
        completed = normalized_due(row["finished_at"])
        if not row["observed_at"] or not completed or row["observed_at"] > completed:
            continue  # No reliable watermark, cooldown or comparison baseline.
        if damaged:
            if not state.alert or row["observed_at"] > state.alert["observed_at"]:
                state.inferred_alert = True
                state.alert = {
                    "generation": state.alert["generation"] if state.alert else 0,
                    "observed_at": row["observed_at"],
                    "price_minor": row["price_minor"],
                }
        if state.watermark is not None and row["observed_at"] <= state.watermark:
            continue
        state.watermark = row["observed_at"]
        if row["status"] == "price":
            state.add(_observation(row, criteria))
    return series, summarized


def _observation(row, criteria):
    return PriceObservation(
        criteria,
        date.fromisoformat(row["departure_date"]),
        datetime.fromisoformat(row["observed_at"]),
        row["price_minor"],
        row["currency"],
        row["source"],
        row["mode"],
        row["verified"],
    )


def _match(spec, rule, current, state, is_lowest, *, entry=None):
    """Return reasons, comparison amount and re-arm generation."""
    alert = state.alert
    generation = alert["generation"] if alert else 0
    skip = (set(), None, generation)

    def block(reason):
        if entry is not None:
            entry["suppressed"] = [reason]
        return skip

    if spec.rules is not None:
        amount = current.amount_minor
        # A confirmed legacy import suppresses only its own target condition.
        if spec.target_price_minor and state.legacy and amount >= state.legacy:
            if spec.rules.mode == "and":
                return block("duplicate")
            spec = spec.model_copy(update={"target_price_minor": None})
        decision = decide(
            spec, amount=amount, observed_at=current.observed_at,
            previous=state.last.amount_minor if state.last else None,
            low=state.low.amount_minor if state.low else None,
            notified=alert["price_minor"] if alert and not state.inferred_alert else None,
            notified_at=datetime.fromisoformat(alert["observed_at"]) if alert else None,
            generation=generation, peak=state.peak, is_lowest=is_lowest,
            seen=amount in state.seen, uncertain=amount in state.uncertain,
            entry=entry,
        )
        if not decision.reasons:
            return skip
        return set(decision.reasons), decision.baseline_minor, decision.generation
    blocked = None
    if current.amount_minor in state.uncertain:
        blocked = "uncertain"
    elif not state.last and not spec.notify_first:
        blocked = "first_muted"
    elif alert and is_in_cooldown(
        datetime.fromisoformat(alert["observed_at"]),
        current.observed_at,
        spec.cooldown_minutes * 60,
    ):
        blocked = "cooldown"
    # Only tracing needs the underlying tests when an early gate applies.
    if blocked and entry is None:
        return skip

    # The range minimum describes this run, so evaluate it outside the
    # historical rule engine, which compares against previous runs.
    history = [obs for obs in (state.low, state.last) if obs]
    hit = evaluate_rule(rule, history, current) if rule else None
    reasons = set(hit.reasons) if hit else set()
    if spec.range_lowest and is_lowest:
        reasons.add("range_lowest")
    amount = current.amount_minor
    if "target_price" in reasons:
        reasons.remove("target_price")
        if (not state.legacy or amount < state.legacy) and (
            not alert or amount <= alert["price_minor"]
        ):
            reasons.add("target")
    if not reasons:
        if entry is not None:
            if spec.history_low and state.low:
                entry["baseline_minor"] = state.low.amount_minor
            elif (spec.min_drop_minor or spec.relative_drop_pct) and state.last:
                entry["baseline_minor"] = state.last.amount_minor
            else:
                entry["baseline_minor"] = spec.target_price_minor
        return block(blocked or "no_match")
    if hit and hit.comparison_money:
        baseline = hit.comparison_money.amount_minor
    elif "target" in reasons:
        baseline = spec.target_price_minor
    else:
        baseline = state.last.amount_minor if state.last else None
    if entry is not None:
        entry.update(hits=sorted(reasons), baseline_minor=baseline)
    if blocked:
        return block(blocked)
    if amount in state.seen:
        if (
            amount != alert["price_minor"]
            or not spec.rearm_pct
            or not should_rearm(amount, state.peak, spec.rearm_pct)
        ):
            return block("duplicate")
        generation += 1
        reasons.add("rearm")
    if not state.last:
        reasons.add("first")
    if entry is not None:
        entry["hits"] = sorted(reasons)
    return reasons, baseline, generation


def evaluation_intent(run, channels):
    """Return the validated rule and snapshot, or None when no alert can be made."""
    if not set(channels) <= CHANNELS:
        raise ValueError("invalid channels")
    if (
        not channels
        or run["cancel_requested"]
        or run["status"] not in ("succeeded", "partial", "scope_gap")
    ):
        return None
    spec = TaskSpec.model_validate(run["snapshot"])
    if spec.rules is not None:
        if any((spec.notify_first, spec.history_low, spec.min_drop_minor,
                spec.relative_drop_pct, spec.target_price_minor, spec.range_lowest, spec.daily_summary)):
            return spec, None
        return None
    rule = _rule(spec, run["task_id"])
    if not rule and not spec.daily_summary and not spec.range_lowest:
        return None
    return spec, rule


def _run_prices(store, run, criteria):
    # Read times independently so an invalid UTF-8 value cannot hide other
    # prices or prevent checking whether this run has any missing intents.
    p = prices.c
    query = (
        timed_prices()
        .where(p.task_id == run["task_id"], p.run_id == run["id"], p.selected,
               p.departure_date.in_(_departure_days(criteria)))
        .order_by(p.observed_at.desc(), p.id)
    )
    with store.engine.connect() as conn:
        return list(decoded_times(conn, query))


def _pending_dates(spec, rows, missing, day_count, summary):
    """Return dates whose event reasons can still change after repair."""
    if not missing:
        return set()
    pending = set()
    # Independent daily conditions can still match an unreadable price even
    # when a different day is permanently absent. Sold-out rows never alert.
    for row in missing:
        if _potential_price(spec, row, coverage=False):
            pending.add(row["departure_date"])
    # Range and summary attach only to the lowest price. Delay that event
    # before queueing it, since retries cannot add reasons to a stored intent.
    if (summary or spec.range_lowest) and len(rows) + len(missing) == day_count:
        winner = min(
            (r for r in rows + missing if r["status"] == "price"),
            key=lambda r: (r["price_minor"], r["departure_date"]),
            default=None,
        )
        if winner and (
            summary or spec.rules.mode != "and" or not spec.target_price_minor
            or winner["price_minor"] <= spec.target_price_minor
        ):
            pending.add(winner["departure_date"])
    return pending


def evaluate_run(store, run_id, now, channels, *, trace=None):
    """Queue a complete price once across matching rules. No notification I/O."""
    channels = channels if isinstance(channels, dict) else set(channels)
    run = store.get_run(run_id)
    intent = evaluation_intent(run, channels)
    if intent is None:
        return []
    spec, rule = intent
    # Direct recovery must respect the same per-task FIFO as the worker.
    if spec.rules is not None and store.unfinished_evaluations(task_id=run["task_id"]) != [run_id]:
        return []
    if spec.best_fare:
        return best_fare.evaluate(store, run, spec, now, channels, trace=trace)
    start, end = spec.run_dates(
        datetime.fromisoformat(run["created_at"]),
        datetime.fromisoformat(run["started_at"]),
    )
    if end < start:
        return []
    criteria = SearchCriteria(spec.origin, spec.destination, start, end, cabin="Any")
    finished = datetime.fromisoformat(run["finished_at"])
    if spec.rules is not None:
        # Even an unreadable SQLite price row cannot outlive the last
        # departure or the TTL measured from the end of collection.
        latest = dict(departure_date=end.isoformat(), observed_at=run["finished_at"])
        spec.alert_times(latest, None)
        if not spec.alert_fresh(latest, now):
            return []
    today = finished.astimezone(ZoneInfo(spec.timezone)).date()
    summary = summary_due(spec, finished)
    # A run has at most 366 calendar or 124 detail rows.
    rows = _run_prices(store, run, criteria)
    cutoff = min(utc(now), utc(finished))
    # A damaged same-run event must not consume the pending evaluation
    # while a still-fresh price may be missing its notification.
    candidates = [
        row for row in rows
        if row["source"] in spec.sources
        and row["scope"] == spec.fare_scope
        and row["complete"]
        and row["status"] in ("price", "sold_out")
        and row["currency"] == "TWD"
    ]
    rows = [
        row for row in candidates
        if row["observed_at"] <= cutoff and spec.alert_fresh(row, now)
    ]
    # Completion is the latest possible observation. An unreadable time
    # cannot prove expiry while a missing price could still be recovered.
    uncertain = defaultdict(list)
    if spec.rules is not None:
        for row in candidates:
            if _invalid_price_time(spec, row, finished) and spec.alert_fresh(
                dict(row, observed_at=run["finished_at"]), now
            ):
                uncertain[row["source"]].append(row)
    if not uncertain and not any(row["status"] == "price" for row in rows):
        return []
    with store.engine.connect() as conn:
        history = _history(conn, run, criteria, spec, today.isoformat(), candidates)
        if history is None:
            return []
        series, summarized = history
    queued = []
    deferred = False
    for source in spec.sources:
        source_rows = [
            row
            for row in rows
            if row["source"] == source
            and series[source, row["departure_date"]].accepts(row)
        ]
        pending = _pending_dates(
            spec, source_rows, uncertain.get(source), criteria.day_count,
            summary and source not in summarized,
        )
        if any(
            r["departure_date"] in pending and not series[source, r["departure_date"]].replay
            for r in uncertain[source]
        ):
            deferred = True
        valid = [row for row in source_rows if row["status"] == "price"]
        if not valid:
            continue
        lowest = min(valid, key=lambda r: (r["price_minor"], r["departure_date"]))
        covered = len(source_rows) == criteria.day_count
        for row in valid:
            current = _observation(row, criteria)
            state = series[source, row["departure_date"]]
            if state.replay:
                continue
            # Evaluate a possible winner with coverage first. If another
            # condition rules it out, waiting could starve the next run.
            provisional = row["departure_date"] in pending
            entry = trace_row(trace, row)
            if row["observed_at"] == state.watermark:
                # Repeated calendar exports can still supply a new day's summary.
                reasons, baseline, generation = set(), None, 0
                if entry is not None:
                    entry["suppressed"].append("replay")
            elif state.alert and row["observed_at"] <= state.alert["observed_at"]:
                if entry is not None:
                    entry["suppressed"].append("replay")
                continue  # Re-evaluation
            else:
                reasons, baseline, generation = _match(
                    spec, rule, current, state, (covered or provisional) and row is lowest,
                    entry=entry,
                )
            if (
                summary
                and source not in summarized
                and row is lowest
                and ((covered or provisional) if spec.rules is not None else state.last or spec.notify_first)
            ):
                reasons.add("summary")
            if provisional and reasons.intersection({"summary", "range_lowest"}):
                # Waiting for coverage must not expire an independent alert.
                # Re-evaluate without coverage instead of dropping the range
                # reason, which would incorrectly bypass an AND requirement.
                retry = now.astimezone(UTC) + timedelta(seconds=EVALUATION_RETRY_SECONDS)
                if spec.alert_fresh(row, retry) or row["observed_at"] == state.watermark:
                    deferred = True
                    continue
                reasons, baseline, generation = _match(spec, rule, current, state, False, entry=entry)
                if not reasons:
                    deferred = True
                    continue
            if entry is not None and not covered and row is lowest and (
                spec.range_lowest or (summary and spec.rules is not None and source not in summarized)
            ):
                entry["suppressed"].append("incomplete_coverage")
            if reasons:
                try:
                    event = store.queue_event(
                        row["id"],
                        reasons,
                        channels,
                        now,
                        baseline_minor=baseline,
                        generation=generation,
                        summary_date=today if "summary" in reasons else None,
                        summary_count=len(valid) if "summary" in reasons else None,
                    )
                except UnreadableIntent:
                    # The unique key is still reserved even if the original
                    # observation was pruned or this run is being replayed.
                    continue
                if event["run_id"] == run_id:
                    queued.append(event)
    if deferred:
        raise UnreadableIntent("cannot verify fare observation time")
    return queued


_LABELS = {
    "first": "首次觀測",
    "history_low": "歷史新低",
    "target": "達目標價",
    "relative_drop": "較前次跌價",
    "range_lowest": "本輪區間最低",
    "rearm": "回升後再跌",
    "summary": "每日摘要",
}


def _money(amount):
    return f"TWD {amount // 100:,}.{amount % 100:02d}"


@dataclass(frozen=True)
class FareView:
    route_date: str
    source_mode: str
    amount: str
    details: tuple[str, ...]
    disclaimer: str
    url: str

    @property
    def price(self):
        return f"{self.amount}　{self.source_mode}"

    def plain_text(self):
        return "\n".join((self.route_date, self.price, "", *self.details, "", self.disclaimer, self.url))


def _matches_observation(row, payload):
    return (
        row["source"] == payload["source"]
        and row["price_minor"] == payload["price_minor"]
        and utc(datetime.fromisoformat(row["observed_at"])) == utc(datetime.fromisoformat(payload["observed_at"]))
    )


def _detail_cities(mode, origin, destination):
    if mode != "detail":
        return set()
    from scraper import _SCOPED_CITY_ALTERNATES

    return {origin, destination}.intersection(_SCOPED_CITY_ALTERNATES)


def _actual_airports(store, event, spec):
    """The alerted source may not be in the three cheapest combined offers."""
    payload = event["payload"]
    if not _detail_cities(spec.mode, spec.origin, spec.destination):
        return None
    try:
        day = date.fromisoformat(payload["departure_date"])
        row, = store.list_prices(
            payload["task_id"], day, day, run_id=event["run_id"], source=payload["source"],
            origin=spec.origin, destination=spec.destination, mode="detail", currency="TWD",
        )
        if (
            row["scope"] != spec.fare_scope or not row["complete"]
            or not _matches_observation(row, payload) or not row["offers"]
        ):
            return None
        projection = {k: row[k] for k in ("status", "complete", "price_minor", "flight")}
        projection["offers"] = row["offers"][:1]
        winner = validate_scope(spec.fare_scope, projection, row["source"], spec, day.isoformat())["offers"][0]
        legs = winner["itinerary"]["legs"]
        return legs[0]["departure_airport"], legs[-1]["arrival_airport"]
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError,
            OSError, sqlite3.OperationalError, OperationalError, NotFound):
        # A pruned or unreadable observation cannot establish an airport.
        return None


def fare_view(payload, *, direct_only=False, connecting_only=False, configurable=False,
              best_fare=False, airports=None):
    """Only structured fields are rendered. Never interpolate settings or errors."""
    origin, destination = payload["origin"], payload["destination"]
    day = date.fromisoformat(payload["departure_date"])
    reasons = payload["reasons"]
    amount = payload["price_minor"]
    mode = "日曆參考價" if payload["mode"] == "calendar" else "明細價"
    scope = "直飛" if direct_only else "轉機" if connecting_only else ""
    route_date = f"{origin} → {destination}　{day.isoformat()} 出發"
    cities = _detail_cities(payload["mode"], origin, destination)
    if airports:
        route_date = f"{airports[0]} → {airports[1]}　{day.isoformat()} 出發"
    elif cities:
        route_date = "城市搜尋 " + route_date
    source_mode = scope + mode
    labels = _LABELS | {"relative_drop": "達降價門檻"} if configurable else _LABELS
    lines = ["、".join(labels[r] for r in reasons)]
    if payload.get("summary_count"):
        lines.append(
            f"{payload['summary_date']} 跨來源最低價" if best_fare else
            f"{payload['summary_date']} 本輪有價 {payload['summary_count']} 日中最低"
        )
    baseline = payload["baseline_minor"]
    if baseline:
        label = next(
            (
                name
                for reason, name in (
                    ("history_low", "同日歷史低價"),
                    ("relative_drop", "前次有效價"),
                    ("target", "目標價"),
                )
                if reason in reasons
            ),
            "前次有效價",
        )
        if configurable and "relative_drop" in reasons:
            label = "比較基準"
        delta = abs(baseline - amount)
        direction = (
            "高出" if amount > baseline else "低於" if amount < baseline else "差額"
        )
        lines.append(
            f"{label} {_money(baseline)}，{direction} {_money(delta)}（{Decimal(delta * 100) / baseline:.2f}%）"
        )
    lines.append(f"來源 {payload['source']} · 觀測時間 {payload['observed_at']}")
    disclaimer = (
        "票價未保證可下單，請以訂購頁為準。"
        if payload["verified"]
        else "尚未驗證，票價未保證可下單，請以訂購頁為準。"
    )
    if cities == {"TPE"}:
        disclaimer += " 台北城市搜尋可能包含桃園與松山，請確認機場。"
    elif cities:
        disclaimer += " 城市搜尋可能包含多個機場，請確認機場。"
    if connecting_only:
        disclaimer += " 訂購頁含直飛，請核對轉機航段。"
    url = (
        f"https://flight.eztravel.com.tw/tickets-oneway-{origin.lower()}-{destination.lower()}/"
        f"?outbounddate={day.strftime('%d%%2F%m%%2F%Y')}"
        + f"&direct={str(direct_only).lower()}&adults=1&cabintype=any"
    )
    return FareView(route_date, source_mode, _money(amount), tuple(lines), disclaimer, url)


def format_alert(payload, *, direct_only=False):
    return fare_view(payload, direct_only=direct_only).plain_text()


_BAG_LABEL = {True: "含免費託運行李", False: "不含免費託運行李", None: "行李資訊未知"}


def _adult_bag_inclusion(item):
    # The projection retains at most eight rows. A missing row could change
    # inclusion even if every visible segment has an allowance.
    rows = item.get("baggage", ())
    legs = (item.get("itinerary") or {}).get("legs", ())
    if not legs or len(rows) >= 8 or item.get("condition_status") not in ("matched", "partial", "conflict"):
        return None
    adult = [row for row in rows if row["passenger"] == "adult" and row.get("check_in")]
    if {row["segment"] for row in adult} != set(range(1, len(legs) + 1)):
        return None
    values = {row["check_in"] != "無" for row in adult}
    return values.pop() if len(values) == 1 else None


def _effective_notify_baggage(store, task_id, spec):
    """Respect an operator turning notify_baggage off after an event was queued."""
    if not spec.notify_baggage:
        return False
    try:
        with store.engine.connect() as conn:
            raw = conn.scalar(select(tasks.c.spec.cast(LargeBinary)).where(tasks.c.id == task_id))
        if raw is None:
            return False
        current_spec = TaskSpec.model_validate_json(raw)
    except (
        OSError, sqlite3.OperationalError, OperationalError,
        ValueError, TypeError, OverflowError, RecursionError,
    ):
        return False
    return current_spec.notify_baggage


def _bag_summary(item, detailed):
    evidence = item.get("baggage_evidence")
    included = item.get("checked_baggage")
    code = item.get("baggage_code")
    if evidence == "conflict":
        included = None
    elif included is None:
        if item.get("baggage_kg"):
            included = True
        elif evidence == "detail":
            included = _adult_bag_inclusion(item)
    if not detailed:
        if (
            included is None
            and evidence not in ("conflict", "detail")
            and type(code) is int
            and code in (1, 3)
        ):
            return f"託運未確認（清單代碼 {code}，僅供參考，請向供應商核對）"
        return _BAG_LABEL[included]
    if item.get("condition_status") in ("matched", "partial", "conflict"):
        if evidence == "conflict":
            return "託運行李額度未確認（衝突／未知）"
        if evidence == "unavailable" and any(row.get("check_in") for row in item.get("baggage", ())):
            return "成人託運行李額度未確認"
        if evidence not in ("detail", "tag"):
            return "託運行李額度未確認"
        if included is False:
            scoped = any(row["passenger"] != "adult" for row in item.get("baggage", ()))
            return ("成人" if scoped else "") + _BAG_LABEL[False]
        if evidence == "tag" and item.get("baggage_kg"):
            return f"成人免費託運行李 {item['baggage_kg']} kg"
        if any(row.get("check_in") for row in item.get("baggage", ())):
            return "免費託運行李按旅客與航段列示"
    return "託運行李額度未確認"


_PASSENGERS = {"adult": "成人", "child": "兒童", "infant": "嬰兒"}


def _bag_lines(item, *, compact=False):
    if item.get("condition_status") in ("matched", "partial", "conflict"):
        evidence = item.get("baggage_evidence")
        for bag in item.get("baggage", ()):
            parts = [f"航段 {bag['segment']}", _PASSENGERS[bag["passenger"]]]
            if "sequence" in bag:
                parts.append(f"序號 {bag['sequence']}")
            value = bag.get("check_in")
            # Evidence grades the adult summary. Other travelers can have
            # uncontested scoped allowances even with no adult detail, an adult
            # tag, or an adult/tag conflict (conditions drops internally
            # conflicted allowances before storing baggage[]).
            dependent = bag["passenger"] != "adult" and evidence in ("tag", "unavailable", "conflict")
            if not value or (evidence != "detail" and not dependent):
                parts.append(
                    "託運行李額度衝突／未知" if evidence == "conflict" else "託運行李額度未確認"
                )
            elif value == "無":
                parts.append(_BAG_LABEL[False])
            else:
                amount = value.replace("件每件", " 件，每件 ").replace("KG", " kg")
                if value.endswith("件"):
                    amount = value[:-1] + " 件"
                parts.append(f"免費託運行李 {amount}")
            if compact:
                yield " · ".join(parts)
                continue
            for key, label in (("carry_on", "手提"), ("personal", "個人物品")):
                parts.append(f"{label} {bag.get(key, '未知')}")
            if "combined_kg" in bag:
                parts.append(f"手提與個人物品合計上限 {bag['combined_kg']} kg")
            yield " · ".join(parts)


def _condition_lines(item, detailed=False):
    if not item.get("condition_status"):
        yield "購票條件 · 尚未補查或無補查紀錄"
    if detailed:
        yield from _bag_lines(item)
    actions = {"change": "改票", "refund": "退票"}
    if item.get("baggage") and not item.get("penalties"):
        yield "退改明細未知"
    for rule in item.get("penalties", ()):
        usage = rule.get("usage", "使用狀態未知")
        fee = rule.get("fee", "費用未知")
        if rule["kind"] == "service":
            action = actions.get(rule.get("service_for"), "用途未知 · ")
            yield f"{usage} · {action}服務費 {rule.get('fee', '未知')}"
            continue
        passenger = _PASSENGERS.get(rule.get("passenger"), "旅客未知")
        period = rule.get("period", "時段未知")
        action = actions[rule["kind"]]
        if rule.get("allowed") is False:
            status = rule.get("restriction") or f"不可{action}"
            if "fee" in rule:
                status += f" · {fee}"
        elif rule.get("allowed") is True:
            status = f"{action} {fee}" if "fee" in rule else f"可{action} · 費用未知"
        else:
            status = f"{action}許可未知 · {fee}"
        yield f"{usage} · {passenger} · {period} · {status}"


def _condition_summary(item, detailed=False):
    baggage = _bag_summary(item, detailed)
    refund = {True: "可退票", False: "不可退票"}.get(item.get("refundable"), "退票未知")
    if item.get("refund_tag"):
        refund += f" · 退票費 {item['refund_tag']}"
    fee = item.get("change_fee_minor")
    change = f"改票 {_money(fee)} 起" if fee else "改票費未知"
    if tag := item.get("change_tag"):
        change = tag if tag == "不可改票" else f"改票費 {tag}"
    rules = f"{refund} · {change}"
    detail = {
        "provided": "已取得補充條件", "unavailable": "供應商未提供可核對的補充條件",
        "skipped": "已略過退改補查", "failed": "退改補查失敗",
    }.get(item.get("penalties_status"))
    if detail:
        rules += f"（{detail}）"
    status = {
        "matched": "已核對方案", "unavailable": "未取得可核對條件",
        "skipped": "已略過補查（快取或驗證限制）", "unmatched": "無法配對方案",
        "failed": "補查失敗", "partial": "取得部分條件", "conflict": "條件證據衝突",
    }.get(item.get("condition_status"))
    return baggage, rules, f"購票條件 · {status}\n" if status else ""


def _winner_view(store, event, current, view, *, legacy=False, detailed=False):
    """Only describe the alerted source's own winner, never a cheaper companion."""
    payload = event["payload"]

    def unknown(reason="無法核對本次報價"):
        if legacy and not detailed:
            return replace(view, details=(*view.details, _BAG_LABEL[None]))
        line = f"購票條件 · {reason}，退改條件未知 · {_bag_summary({}, detailed)}"
        return replace(view, details=(*view.details, line))

    try:
        group = comparison(
            store, payload["task_id"], event["run_id"], payload["departure_date"], fresh_at=current,
        )
        winner = next((o for o in group["offers"] if o["source"] == payload["source"]), None)
        if not winner:
            winner = group.get("source_winners", {}).get(payload["source"])
        if (not winner and payload["source"] in group["covered_sources"]
                and len(group["offers"]) == 3
                and all(o["price_minor"] < payload["price_minor"] for o in group["offers"])):
            return unknown("本來源報價未列入同輪前三名")
        if not winner or not _matches_observation(winner, payload):
            return unknown()
        baggage, rules, status = _condition_summary(winner, detailed)
        lines = [status.strip() or "購票條件 · 尚未補查或無補查紀錄", baggage, rules]
        if status:
            details = list(_condition_lines(winner, detailed))
            lines.extend(details[:8])
            if len(details) > 8:
                lines.append("其餘購票條件請至 WebUI 查看。")
        return replace(view, details=(*_flight_lines(winner), _supplier(winner), *lines, *view.details))
    except (NotFound, ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError,
            OSError, sqlite3.OperationalError, OperationalError):
        return unknown()


def _supplier(item):
    return "海外供應商" if item.get("overseas") is True else "供應商未知"


def _flight_lines(item):
    legs = (item.get("itinerary") or {}).get("legs") or []
    for index, flight in enumerate(legs or [item.get("flight") or {}]):
        number = flight.get("flight_number")
        airline = flight.get("airline")
        carrier = isinstance(airline, str) and re.fullmatch(r"[A-Z0-9]{2,3}", airline)
        if not isinstance(number, str) or not re.fullmatch(r"(?:[A-Z0-9]{2,3})?[0-9]{1,4}[A-Z]?", number):
            number = f"航空公司 {airline} · 班號未知" if carrier else "班號未知"
        elif carrier and not number.startswith(airline):
            number = f"{airline} {number}"

        def endpoint(key):
            value = flight.get(key)
            try:
                stamp = datetime.fromisoformat(value).isoformat(" ", timespec="minutes")
            except (TypeError, ValueError):
                stamp = "時間未知"
            return stamp

        label = "航段與機場未知"
        if legs:
            label = "直飛" if len(legs) == 1 else f"轉機 第 {index + 1} 段"
            transfer = flight.get("transfer_minutes")
            if index and transfer is not None:
                label += f"（轉機 {transfer} 分鐘）"
            stops = flight.get("stop_count")
            if stops:
                label = (label + " · " if len(legs) > 1 else "") + f"經停 {stops} 次"
            dep_airport = flight.get("departure_airport") or "機場未知"
            arr_airport = flight.get("arrival_airport") or "機場未知"
            label += f" · {dep_airport} → {arr_airport}"
        yield f"{number} · {label} · {endpoint('departure')} → {endpoint('arrival')}"


def _offer_line(rank, item, detailed=False):
    route = "\n".join(_flight_lines(item))
    tax = {True: "含稅", False: "未稅"}.get(item.get("tax_included"), "稅費未知")
    supplier = _supplier(item)
    baggage, rules, status = _condition_summary(item, detailed)
    minutes = item.get("ticketing_minutes")
    issue = "出票時間未知"
    if minutes:
        delay = f"{minutes // 60} 小時" if minutes % 60 == 0 else f"{minutes} 分鐘"
        issue = f"付款後 {delay}出票"
    observed = datetime.fromisoformat(item["observed_at"]).isoformat(" ", timespec="minutes")
    return (
        f"#{rank} {_money(item['price_minor'])} · {supplier} · {tax}\n"
        f"{route}\n"
        f"{baggage} · {rules} · {issue}\n{status}查價 {observed} · 來源 {item['source']}"
    )


def _telegram_variants(store, event, current, text, notify_baggage=False, *, winner_text=None, limit=3):
    """Only enrich the existing delivery. Do not refresh or enqueue fares."""
    payload = event["payload"]
    day = payload["departure_date"]
    try:
        group = comparison(
            store, payload["task_id"], event["run_id"], day, fresh_at=current, telegram_limit=limit
        )
        rows = group["offers"]
        if not rows:
            return (), []
        if winner_text:
            ranked = next((item for item in rows if item["source"] == payload["source"]), None)
            if ranked is not None and not _matches_observation(ranked, payload):
                # Do not replace the alert with a ranking for a different observation.
                return (), []
        title = "同輪最低方案" if group["complete"] else "同輪方案（資料不完整）"
        lines = [_offer_line(i, item, notify_baggage) for i, item in enumerate(rows, 1)]
        detailed = [
            "\n".join([summary, *_condition_lines(item, notify_baggage)])
            for summary, item in zip(lines, rows)
        ]
        # Keep scoped checked allowances when long penalty tables do not fit.
        compact_lines = [
            "\n".join([summary, *_bag_lines(item, compact=True)])
            for summary, item in zip(lines, rows)
        ] if notify_baggage else lines
        coverage = group["coverage"]
    except (NotFound, ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError):
        # Historical observations may have been pruned or malformed. The original
        # alert still carries its own validated payload and expiry.
        return (), []

    def compose(blocks, notice=""):
        # Truncation can displace the triggering source even after ranking.
        show_winner = bool(
            winner_text and not any(
                item.get("source") == payload.get("source") for item in rows[:len(blocks)]
            )
        )
        selected = winner_text if show_winner else text
        body, link = selected.rsplit("\n", 1)
        if winner_text:
            if show_winner:
                # Keep displaced winner facts above rankings or overflow notice, while
                # moving observation metadata and the trailing disclaimer below them.
                footer_parts = []
                if body.count("\n\n") >= 2:
                    body, disclaimer = body.rsplit("\n\n", 1)
                    footer_parts.append(disclaimer)
                if "source" in payload and "observed_at" in payload and "\n\n" in body:
                    obs_line = f"來源 {payload['source']} · 觀測時間 {payload['observed_at']}"
                    header, details = body.split("\n\n", 1)
                    detail_lines = details.split("\n")
                    if obs_line in detail_lines:
                        detail_lines.remove(obs_line)
                        body = header + "\n\n" + "\n".join(detail_lines) if detail_lines else header
                        footer_parts.insert(0, obs_line)
                if footer_parts:
                    link = "\n\n".join(footer_parts) + "\n" + link
            elif text != winner_text and "\n\n" in body:
                # Show the ranked fares before observation metadata and the disclaimer.
                body, footer = body.split("\n\n", 1)
                link = footer + "\n" + link
        parts = [body, ""]
        if blocks:
            parts.extend([title, "\n\n".join(blocks)])
        if notice:
            parts.append(notice)
        return "\n".join([*parts, "", link])

    notice = "購票條件明細過長，請至 WebUI 查看。"
    variants = [compose(detailed), compose(compact_lines, notice)]
    for count in range(len(compact_lines) - 1, -1, -1):
        variants.append(compose(compact_lines[:count], "訊息過長，請至 WebUI 查看全部方案。"))
    return tuple(variants), coverage


def _prepare_alert(channel, view, text, variants=(), coverage=()):
    """Keep the full URL in the plain fallback, even when only the link label fits."""
    # The last variant carries only the primary alert and an overflow notice.
    def companions(body):
        return coverage if variants and body not in (text, variants[-1]) else ()

    plain = next((body for body in variants if fits_telegram(body)), text)
    if view is not None:
        for body in (*variants, text):
            try:
                rich = render_alert(channel, view, body)
            except (ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError):
                # Only optional formatting can fall back. Never retry provider I/O here.
                break
            if rich is not None:
                return plain, rich, companions(body)
            if body == plain:
                break
    return plain, None, companions(plain)


class ComparisonExpired(ConfigUnavailable):
    """Optional comparison expired before any provider I/O."""


_RETRIES = (timedelta(minutes=1), timedelta(minutes=5))


class DeliveryDeferError(Exception):
    """Only the delivery queue failed to persist a postponement."""


class DeliveryMailboxError(Exception):
    """Only the delivery queue failed to update an invalid delivery row."""


class DeliveryReadError(Exception):
    """No send has started. The worker can safely retry on its next tick."""


def deliver_due(
    store,
    now,
    sender,
    limit=50,
    *,
    clock=None,
    heartbeat=None,
    pending_result=None,
    on_invalid=None,
    supplement=None,
):
    """One bounded batch from the single worker. Never hold a DB lock over I/O."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("expected limit 1..500")
    # Older callers pass the bound send method instead of the channel adapter.
    owner = getattr(sender, "__self__", None)
    if isinstance(owner, Channels):
        sender = owner
    d = deliveries.c
    due_time = delivery_due_time()
    query = (
        delivery_query()
        .where(
            d.status.in_(("pending", "retry")),
            due_time <= utc(now),
        )
        .order_by(due_time, d.id)
        .limit(limit)
    )
    try:
        with store.engine.connect() as conn:
            due = conn.execute(query).mappings().all()
    except (OSError, sqlite3.OperationalError, OperationalError) as exc:
        raise DeliveryReadError from exc
    results = []
    for index, raw in enumerate(due):
        reason = None
        try:
            # Decode inside the per-delivery guard, even for invalid SQLite TEXT.
            row = decode_delivery(raw)
            event, spec = decode_event(raw)
            created_at = event["created_at"]
            if spec is None or created_at is None:
                raise ValueError("invalid stored event")
            payload = event["payload"]
            view = fare_view(
                payload, direct_only=spec.direct_only, connecting_only=spec.connecting_only,
                configurable=spec.rules is not None, best_fare=spec.best_fare,
                airports=_actual_airports(store, event, spec),
            )
            text = view.plain_text()
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            OverflowError,
        ):
            try:
                result = store.fail_invalid_delivery(raw, now)
            except (OSError, sqlite3.OperationalError, OperationalError, Conflict, NotFound) as exc:
                raise DeliveryMailboxError from exc
            if result is not None:
                results.append(result)
                if on_invalid:
                    on_invalid(result["id"])
            if heartbeat:
                heartbeat()
            continue

        companions = []
        current = now

        def fresh(payload=payload, spec=spec, created_at=created_at):
            nonlocal current
            if clock:
                try:
                    current = clock()
                except Exception as exc:
                    raise ConfigUnavailable("clock unavailable") from exc
                if (
                    not isinstance(current, datetime)
                    or current.tzinfo is None
                    or current.utcoffset() is None
                ):
                    raise ConfigUnavailable("clock unavailable")
            else:
                current = now
            if not spec.alert_fresh(payload, current, created_at=created_at):
                return False
            try:
                with store.engine.connect() as conn:
                    if not scope_current(conn, payload["task_id"], spec):
                        return False
                # A companion can expire between rendering and Telegram I/O.
                # The caller can retry without optional data before provider I/O.
                if any(not spec.alert_fresh(item, current) for item in companions):
                    raise ComparisonExpired("comparison expired")
                return not spec.best_fare or best_fare.coverage_fresh(
                    store, payload["task_id"], event["run_id"], spec, current
                )
            except (
                OSError, sqlite3.OperationalError, OperationalError,
                ValueError, TypeError, OverflowError, RecursionError,
            ) as exc:
                # A damaged history is not a failed provider attempt.
                raise ConfigUnavailable("coverage unavailable") from exc

        try:
            if not fresh():
                raise AlertExpired
            channel = row["channel"]
            bound = isinstance(sender, Channels)
            detailed_baggage = (
                _effective_notify_baggage(store, payload["task_id"], spec)
                if spec.mode == "detail"
                else False
            )
            should_supplement = (
                supplement is not None
                and spec.mode == "detail"
                and spec.notify_conditions
                and (spec.enrichment_policy != "never" or detailed_baggage)
            )
            if should_supplement:
                def eligible():
                    if bound:
                        sender.check_recipient(channel, row["channel_revision"])
                    return fresh()

                if not eligible():
                    raise AlertExpired
                # Only an eligible delivery may trigger optional network I/O.
                # The worker consumes each run/day match once across channels.
                try:
                    if "targets" in signature(supplement).parameters:
                        targets = [(payload["source"], payload["price_minor"])]
                        seen_targets = set(targets)
                        scope_key = (payload["task_id"], event["run_id"], payload["departure_date"])
                        # Look beyond this dispatch batch before consuming the
                        # one-shot expansion for the run. Bound the read and fail
                        # closed if its scope cannot be fully enumerated.
                        # Detail runs combine reasons per selected fare: at most
                        # 62 days × 2 sources × 3 channels = 372 deliveries.
                        # Decode the date after bounding even damaged JSON rows.
                        scoped_query = delivery_query().where(
                            d.status.in_(("pending", "retry")), due_time <= utc(now),
                            events.c.task_id == payload["task_id"],
                            events.c.run_id == event["run_id"],
                        ).order_by(due_time, d.id).limit(501)
                        with store.engine.connect() as conn:
                            scoped_due = conn.execute(scoped_query).mappings().all()
                        if len(scoped_due) > 500:
                            raise ValueError("too many scoped deliveries")
                        for other_raw in scoped_due:
                            if len(targets) >= len(spec.sources):
                                break
                            try:
                                other_row = decode_delivery(other_raw)
                                other_event, other_spec = decode_event(other_raw)
                                other_payload = other_event["payload"]
                                other_created = other_event["created_at"]
                                if (
                                    other_spec is None or other_created is None
                                    or (other_payload["task_id"], other_event["run_id"],
                                        other_payload["departure_date"]) != scope_key
                                    or not other_spec.notify_conditions
                                    or (
                                        other_spec.enrichment_policy == "never"
                                        and not _effective_notify_baggage(
                                            store, other_payload["task_id"], other_spec
                                        )
                                    )
                                ):
                                    continue
                                if not other_spec.alert_fresh(
                                    other_payload, current, created_at=other_created
                                ):
                                    continue
                                if other_spec.best_fare and not best_fare.coverage_fresh(
                                    store, other_payload["task_id"], other_event["run_id"],
                                    other_spec, current,
                                ):
                                    continue
                                if bound:
                                    sender.check_recipient(
                                        other_row["channel"], other_row["channel_revision"]
                                    )
                            except Exception:
                                continue
                            pair = (other_payload["source"], other_payload["price_minor"])
                            if pair not in seen_targets:
                                seen_targets.add(pair)
                                targets.append(pair)
                        supplement(
                            payload["task_id"], event["run_id"],
                            date.fromisoformat(payload["departure_date"]),
                            guard=eligible, targets=tuple(targets),
                        )
                    else:
                        supplement(
                            payload["task_id"], event["run_id"],
                            date.fromisoformat(payload["departure_date"]), guard=eligible,
                        )
                except Exception:
                    # A failed lookup must not cause a retry of the fare alert.
                    # Never log exceptions containing upstream data.
                    pass
                if not eligible():
                    raise AlertExpired
                detailed_baggage = _effective_notify_baggage(store, payload["task_id"], spec)
            variants, coverage = (), ()
            base_text = text
            if spec.mode == "detail":
                view = _winner_view(store, event, current, view, legacy=spec.enrichment is None,
                                    detailed=detailed_baggage)
                text = view.plain_text()
            if channel == "telegram" and spec.mode == "detail":
                try:
                    variants, coverage = _telegram_variants(
                        store, event, current, base_text, detailed_baggage, winner_text=text,
                        limit=spec.telegram_offer_count,
                    )
                except (OSError, sqlite3.OperationalError, OperationalError):
                    pass
            body, rich, companions = _prepare_alert(
                channel, view if bound else None, text, variants, coverage
            )
            if bound:
                def dispatch(body, rich):
                    return sender.send_bound(
                        channel, body, revision=row["channel_revision"], fresh=fresh, rich=rich
                    ) is True

                try:
                    sent = dispatch(body, rich)
                except ComparisonExpired:
                    body, rich, companions = _prepare_alert(channel, view, text)
                    sent = dispatch(body, rich)
            else:
                sent = sender(channel, body) is True
        except ConfigUnavailable:
            current = now
            if clock:
                try:
                    current = max(now, clock())
                except Exception:
                    current = now
            try:
                store.defer_delivery(row["id"], current, current + _RETRIES[0])
            except (OSError, sqlite3.OperationalError, OperationalError, Conflict, NotFound) as exc:
                raise DeliveryDeferError from exc
            if heartbeat:
                heartbeat()
            continue
        except (RecipientChanged, AlertExpired) as exc:
            sent = False
            reason = "expired" if isinstance(exc, AlertExpired) else "recipient_changed"
        except Exception:
            sent = False  # Provider exceptions can contain credentials
        try:
            finished = max(now, clock()) if clock else now
        except Exception:
            # Never discard a known provider result because the clock failed.
            finished = now
        retry = None
        if (
            not sent
            and not reason
            and not row["recovered_at"]
            and row["attempts"] < len(_RETRIES)
        ):
            retry = finished + _RETRIES[row["attempts"]]
        status = "sent" if sent else "retry" if retry else "failed"
        outcome = dict(
            delivery_id=row["id"],
            status=status,
            now=finished,
            retry_at=retry,
            failure_reason=(reason or "exhausted") if status == "failed" else None,
        )
        if pending_result is not None:
            pending_result.update(outcome)
        results.append(store.record_delivery(**outcome))
        if pending_result is not None:
            pending_result.clear()
        if heartbeat:
            heartbeat()
    return results
