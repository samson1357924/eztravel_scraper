"""One comparable fare per complete single-day detail run."""

from contextlib import nullcontext
from datetime import datetime
from fractions import Fraction
import logging
from itertools import groupby
from operator import itemgetter
from zoneinfo import ZoneInfo

from sqlalchemy import LargeBinary, func, select

from .contracts import TaskSpec, validate_scope
from .database import normalized_due
from .history import RUN_SEQUENCE, complete_observation, decoded_times, timed_prices
from .observation_window import allows, deadline
from .observations import UnreadableIntent, decode_event, event_query
from .rules import decide, summary_due, trace_row
from .schema import notification_events, price_observations as prices, runs, monitor_tasks as tasks


def _itinerary_departure(conn, winner, spec):
    """Read only a winning offer until the first known schedule is found."""
    projection = {k: winner[k] for k in ("status", "complete", "price_minor", "flight")}
    projection["offers"] = conn.scalar(select(prices.c.offers).where(prices.c.id == winner["id"]))
    try:
        valid = validate_scope(
            winner["scope"], projection, winner["source"], spec, winner["departure_date"]
        )
    except ValueError:
        return None  # Damaged optional details cannot override the date estimate.
    return valid["offers"][0]["itinerary"]["legs"][0]["departure"]


def samples(store, task_id, spec, *, conn=None, through=None):
    """Yield the winning observations in collection order, excluding reused quotes."""
    p, r = prices.c, runs.c
    query = (
        timed_prices().add_columns(
            # Reports materialize this entire series. Keep per-offer details
            # out of history scans. Fetch a missing first departure separately.
            r.snapshot.cast(LargeBinary).label("raw_snapshot"),
            r.finished_at.cast(LargeBinary).label("raw_finished_at"),
            r.status.label("run_status"),
            ((r.completed == r.planned) & r.error.is_(None)).label("round_complete"),
        )
        .join(runs, p.run_id == r.id)
        .where(
            p.task_id == task_id,
            r.task_id == task_id,
            p.origin == spec.origin,
            p.destination == spec.destination,
            p.mode == "detail",
            p.scope == spec.fare_scope,
            p.departure_date == spec.start_date.isoformat(),
            p.currency == "TWD",
            p.source.in_(spec.sources),
            complete_observation(),
        )
        .order_by(RUN_SEQUENCE, p.source)
    )
    if through is not None:
        cutoff = select(RUN_SEQUENCE).select_from(runs).where(r.id == through).correlate(None)
        query = query.where(RUN_SEQUENCE <= cutoff.scalar_subquery())
    watermark = {}
    last_winner_at = ""
    itinerary_known = False
    with store.engine.connect() if conn is None else nullcontext(conn) as conn:
        rows = decoded_times(conn, query)
        for _, group in groupby(rows, itemgetter("run_id")):
            batch = list(group)
            head = batch[0]
            finished_at = normalized_due(head["raw_finished_at"])
            if not finished_at:
                continue
            # A partial run or a sold-out source also advances its own clock.
            eligible = True
            for row in batch:
                source = row["source"]
                # Both bounds are canonical UTC. Invalid or late observations
                # cannot establish a comparison or advance a source clock.
                if not watermark.get(source, "") < row["observed_at"] <= finished_at:
                    eligible = False
                else:
                    watermark[source] = row["observed_at"]
            if (
                not eligible
                or (head["run_status"] != "succeeded" and (
                    head["selected"] or not head["round_complete"]
                ))
                or len(batch) != len(spec.sources)
            ):
                continue
            # Later TTL changes must not alter which historical runs qualified.
            try:
                original = TaskSpec.model_validate_json(head["raw_snapshot"])
                finished = datetime.fromisoformat(finished_at)
            except (ValueError, TypeError, OverflowError, RecursionError):
                logging.getLogger(__name__).warning(
                    "Unreadable fare history for run %s", head["run_id"]
                )
                raise
            # Inactive results can establish a historical comparison, never
            # an alert. Reject mixed or inconsistent scope metadata.
            selected = original.fare_scope == spec.fare_scope
            if any(row["selected"] != selected for row in batch) or (
                not selected and not original.retain_connecting
            ):
                raise ValueError("inconsistent scope history")
            if not all(original.alert_fresh(row, finished) for row in batch):
                continue
            candidates = [row for row in batch if row["status"] == "price"]
            if candidates:
                winner = min(candidates, key=itemgetter("price_minor", "source"))
                # A different source can advance its own clock but still
                # predate the last winner. Preserve legacy snapshot semantics.
                if original.rules is not None and winner["observed_at"] <= last_winner_at:
                    continue
                last_winner_at = max(last_winner_at, winner["observed_at"])
                # Reports retain the series in memory. Drop the serialized
                # snapshot after validation and keep only the window settings.
                sample = dict(winner)
                del sample["raw_snapshot"], sample["round_complete"], sample["raw_finished_at"]
                if original.retain_connecting and not itinerary_known:
                    departure = _itinerary_departure(conn, winner, original)
                    if departure:
                        sample["itinerary_departure"] = departure
                        itinerary_known = True
                yield dict(
                    sample,
                    finished_at=finished_at,
                    observe=original.observe,
                    observe_until=original.observe_until,
                    oldest_at=min(row["observed_at"] for row in batch),
                )


def _prior_intents(conn, run, spec, today, amount):
    """Share notification history across winners, including failed deliveries."""
    current = conn.scalar(select(RUN_SEQUENCE).select_from(runs).where(runs.c.id == run["id"]))
    query = (
        event_query().outerjoin(tasks, tasks.c.id == runs.c.task_id)
        .where(func.coalesce(tasks.c.id, notification_events.c.task_id) == run["task_id"])
        .order_by(RUN_SEQUENCE.desc())
    )
    alert = None
    seen = summarized = False
    for raw in conn.execute(query).mappings():
        if raw["run_rowid"] is not None and raw["run_rowid"] >= current:
            return None  # Already processed, or superseded by a later event.
        event, original = decode_event(raw)
        if original is None and raw["run_task_id"] == run["task_id"].encode():
            # A damaged event cannot supply a baseline, but its owning run
            # can still prove that it belongs to a different fare scope.
            try:
                original = TaskSpec.model_validate_json(raw["snapshot"])
            except (ValueError, TypeError, OverflowError, RecursionError):
                pass
        if original is not None and original.fare_scope != spec.fare_scope:
            continue
        payload = event["payload"]
        if payload is None:
            # Preserve the pending evaluation for repair while its fare is fresh.
            raise UnreadableIntent("cannot verify prior best-fare event")
        if payload.get("summary_date") == today.isoformat():
            summarized = True
        if payload["reasons"] == ["summary"]:
            continue
        if alert is None:
            alert = payload
        if payload["generation"] == alert["generation"] and payload["price_minor"] == amount:
            seen = True
    return alert, seen, summarized


def _configured(store, run, spec, now, channels, *, trace=None):
    task_id = run["task_id"]
    day = spec.start_date.isoformat()
    # Validate before alert_fresh, which also returns False for bad data.
    latest = dict(departure_date=day, observed_at=run["finished_at"])
    _, finished, _ = spec.alert_times(latest, None)
    if not spec.alert_fresh(latest, now):
        return []
    p = prices.c
    with store.engine.connect() as conn:
        # A sold-out companion also limits coverage. Check this run before a
        # damaged historical snapshot can block an already expired evaluation.
        # Decode separately so one invalid UTF-8 value cannot abort the scan.
        observations = conn.scalars(select(p.observed_at.cast(LargeBinary)).where(
            p.run_id == run["id"], p.task_id == task_id, p.selected,
            p.scope == spec.fare_scope, p.departure_date == day, p.source.in_(spec.sources),
        ))
        # Any required source can prove expiry, even when another timestamp
        # is unreadable. Otherwise retain uncertain coverage for repair.
        damaged = False
        for raw in observations:
            try:
                row = dict(departure_date=day, observed_at=raw.decode())
                _, observed, _ = spec.alert_times(row, None)
            except (ValueError, TypeError):
                damaged = True
                continue
            if observed > finished:
                damaged = True
            elif not spec.alert_fresh(row, now):
                return []
        if damaged:
            raise ValueError("invalid required observation time")
        rows = list(samples(store, task_id, spec, conn=conn, through=run["id"]))
    if not rows or rows[-1]["run_id"] != run["id"]:
        return []
    winner = rows[-1]
    if (
        not winner["selected"]
        or not spec.alert_fresh(winner, now)
        or not spec.alert_fresh(dict(winner, observed_at=winner["oldest_at"]), now)
    ):
        return []
    entry = trace_row(trace, winner)
    allowed = allows(store, task_id, spec, rows, run["id"], now)
    if not allowed and entry is None:
        return []
    amount = winner["price_minor"]
    today = finished.astimezone(ZoneInfo(spec.timezone)).date()
    with store.engine.connect() as conn:
        history = _prior_intents(conn, run, spec, today, amount)
    if history is None:
        return []
    alert, seen, summarized = history
    end = deadline(store.get_task(task_id), spec, rows) if spec.observe else None
    previous = rows[:-1]
    learning = [
        row["price_minor"] for row in previous
        if end and datetime.fromisoformat(row["finished_at"]) < end
    ]
    peak = max((
        row["price_minor"] for row in previous
        if alert and row["observed_at"] > alert["observed_at"]
    ), default=0)
    decision = decide(
        spec, amount=amount, observed_at=datetime.fromisoformat(winner["observed_at"]),
        previous=previous[-1]["price_minor"] if previous else None,
        low=min((row["price_minor"] for row in previous), default=None),
        notified=alert["price_minor"] if alert else None,
        notified_at=datetime.fromisoformat(alert["observed_at"]) if alert else None,
        generation=alert["generation"] if alert else 0, peak=peak, seen=seen,
        observation_mean=Fraction(sum(learning), len(learning)) if learning else None,
        entry=entry,
    )
    if not allowed:
        # Trace the immediate conditions without admitting even a summary.
        entry["suppressed"].append("observation")
        return []
    reasons = set(decision.reasons)
    if not summarized and summary_due(spec, finished):
        reasons.add("summary")
    if not reasons:
        return []
    try:
        event = store.queue_event(
            winner["id"], reasons, channels, now,
            baseline_minor=decision.baseline_minor if decision.reasons else None,
            generation=decision.generation,
            summary_date=today if "summary" in reasons else None,
            summary_count=1 if "summary" in reasons else None,
        )
    except UnreadableIntent:
        return []
    return [event] if event["run_id"] == run["id"] else []


def evaluate(store, run, spec, now, channels, *, trace=None):
    """Evaluate a single complete winner across all configured sources."""
    if run["status"] != "succeeded":
        return []
    if spec.rules is not None:
        return _configured(store, run, spec, now, channels, trace=trace)
    with store.engine.connect() as conn:
        # Match alert history ownership even if the redundant event key
        # is damaged. Fall back to it only when no task resolves via the run.
        has_baseline = conn.scalar(
            select(1)
            .select_from(notification_events)
            .outerjoin(runs, runs.c.id == notification_events.c.run_id)
            .outerjoin(tasks, tasks.c.id == runs.c.task_id)
            .where(
                func.coalesce(tasks.c.id, notification_events.c.task_id) == run["task_id"],
                select(1).where(
                    prices.c.run_id == notification_events.c.run_id,
                    prices.c.selected,
                    prices.c.scope == spec.fare_scope,
                ).exists(),
            )
            .limit(1)
        ) is not None
    low = None
    winner = None
    rows = list(samples(store, run["task_id"], spec))
    # A deliberately silent first sample establishes the low even when
    # no event was created. A delayed normal evaluation does not.
    automatic_end = None
    task = None
    for row in rows:
        if row["run_id"] == run["id"]:
            winner = row
        elif winner is not None:
            return []  # Do not replay a superseded observation.
        else:
            if low is None or row["price_minor"] < low:
                low = row["price_minor"]
            if not row["selected"]:
                has_baseline = True
            if not has_baseline and row["observe"]:
                if task is None:
                    task = store.get_task(run["task_id"])
                    automatic_end = deadline(
                        task,
                        spec.model_copy(
                            update={"observe": True, "observe_until": None}
                        ),
                        rows,
                    )
                end = row["observe_until"] or automatic_end
                has_baseline = (
                    end is not None and datetime.fromisoformat(row["oldest_at"]) < end
                )
    if winner is None or not winner["selected"]:
        return []
    entry = trace_row(trace, winner)
    reason = "first" if not has_baseline else "history_low"
    matched = not has_baseline or low is None or winner["price_minor"] < low
    if entry is not None:
        entry["baseline_minor"] = low if has_baseline else None
        if matched:
            entry["hits"].append(reason)
    if not allows(store, run["task_id"], spec, rows, run["id"], now):
        if entry is not None:
            entry["suppressed"].append("observation")
        return []
    if not matched:
        if entry is not None:
            entry["suppressed"].append("no_match")
        return []
    if not spec.alert_fresh(winner, now) or not spec.alert_fresh(
        dict(winner, observed_at=winner["oldest_at"]), now
    ):
        if entry is not None:
            entry["suppressed"].append("stale")
        return []
    with store.engine.connect() as conn:
        if conn.scalar(
            select(notification_events.c.id).where(
                notification_events.c.run_id == run["id"]
            )
        ):
            return []
    try:
        event = store.queue_event(
            winner["id"],
            {reason},
            channels,
            now,
            baseline_minor=low if has_baseline else None,
        )
    except UnreadableIntent:
        return []
    return [event]


def coverage_fresh(store, task_id, run_id, spec, now, *, conn=None):
    """Recheck the observation window and the oldest source before each send."""
    rows = list(samples(store, task_id, spec, conn=conn, through=run_id if spec.rules else None))
    for row in rows:
        if row["run_id"] == run_id:
            return row["selected"] and spec.alert_fresh(
                dict(row, observed_at=row["oldest_at"]), now
            ) and allows(store, task_id, spec, rows, run_id, now, conn=conn)
    return False
