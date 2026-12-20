"""One comparable fare per complete single-day detail run."""

from contextlib import nullcontext
from datetime import datetime
import logging
from itertools import groupby
from operator import itemgetter

from sqlalchemy import LargeBinary, func, select

from .contracts import TaskSpec, validate_scope
from .history import HISTORY_COLUMNS, RUN_SEQUENCE, stable_observation
from .observation_window import allows, deadline
from .observations import UnreadableIntent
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


def samples(store, task_id, spec, *, conn=None):
    """Yield the winning observations in collection order, excluding reused quotes."""
    p, r = prices.c, runs.c
    query = (
        select(
            # Reports materialize this entire series. Keep per-offer details
            # out of history scans. Fetch a missing first departure separately.
            *HISTORY_COLUMNS,
            r.snapshot.cast(LargeBinary).label("raw_snapshot"),
            r.finished_at,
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
            stable_observation(),
        )
        .order_by(RUN_SEQUENCE, p.source)
    )
    watermark = {}
    itinerary_known = False
    with store.engine.connect() if conn is None else nullcontext(conn) as conn:
        rows = conn.execute(query).mappings()
        for _, group in groupby(rows, itemgetter("run_id")):
            batch = list(group)
            # A partial run or a sold-out source also advances its own clock.
            reused = False
            for row in batch:
                source = row["source"]
                if row["observed_at"] <= watermark.get(source, ""):
                    reused = True
                else:
                    watermark[source] = row["observed_at"]
            head = batch[0]
            if (
                reused
                or (head["run_status"] != "succeeded" and (
                    head["selected"] or not head["round_complete"]
                ))
                or len(batch) != len(spec.sources)
            ):
                continue
            # Later TTL changes must not alter which historical runs qualified.
            try:
                original = TaskSpec.model_validate_json(head["raw_snapshot"])
                finished = datetime.fromisoformat(head["finished_at"])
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
                # Reports retain the series in memory. Drop the serialized
                # snapshot after validation and keep only the window settings.
                sample = dict(winner)
                del sample["raw_snapshot"], sample["round_complete"]
                if original.retain_connecting and not itinerary_known:
                    departure = _itinerary_departure(conn, winner, original)
                    if departure:
                        sample["itinerary_departure"] = departure
                        itinerary_known = True
                yield dict(
                    sample,
                    observe=original.observe,
                    observe_until=original.observe_until,
                    oldest_at=min(row["observed_at"] for row in batch),
                )


def evaluate(store, run, spec, now, channels):
    """Emit at most one first or strict new low across all selected sources."""
    if run["status"] != "succeeded":
        return []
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
    if (
        winner is None
        or not winner["selected"]
        or not allows(store, run["task_id"], spec, rows, run["id"], now)
        or (has_baseline and low is not None and winner["price_minor"] >= low)
        or not spec.alert_fresh(winner, now)
        or not spec.alert_fresh(dict(winner, observed_at=winner["oldest_at"]), now)
    ):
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
            {"first" if not has_baseline else "history_low"},
            channels,
            now,
            baseline_minor=low if has_baseline else None,
        )
    except UnreadableIntent:
        return []
    return [event]


def coverage_fresh(store, task_id, run_id, spec, now, *, conn=None):
    """Recheck the observation window and the oldest source before each send."""
    rows = list(samples(store, task_id, spec, conn=conn))
    for row in rows:
        if row["run_id"] == run_id:
            return row["selected"] and spec.alert_fresh(
                dict(row, observed_at=row["oldest_at"]), now
            ) and allows(store, task_id, spec, rows, run_id, now, conn=conn)
    return False
