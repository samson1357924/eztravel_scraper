"""One comparable fare per complete single-day detail run."""

from datetime import datetime
import logging
from itertools import groupby
from operator import itemgetter

from sqlalchemy import LargeBinary, func, select

from .contracts import TaskSpec
from .history import RUN_SEQUENCE, stable_observation
from .observations import UnreadableIntent
from .schema import notification_events, price_observations as prices, runs, monitor_tasks as tasks


def samples(store, task_id, spec):
    """Yield the winning observations in collection order, excluding reused quotes."""
    p, r = prices.c, runs.c
    query = (
        select(prices, r.snapshot.cast(LargeBinary).label("raw_snapshot"), r.finished_at, r.status.label("run_status"))
        .join(runs, p.run_id == r.id)
        .where(
            p.task_id == task_id,
            r.task_id == task_id,
            p.origin == spec.origin,
            p.destination == spec.destination,
            p.mode == "detail",
            p.departure_date == spec.start_date.isoformat(),
            p.currency == "TWD",
            p.source.in_(spec.sources),
            stable_observation(),
        )
        .order_by(RUN_SEQUENCE, p.source)
    )
    watermark = {}
    with store.engine.connect() as conn:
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
                or head["run_status"] != "succeeded"
                or len(batch) != len(spec.sources)
            ):
                continue
            # Later TTL changes must not alter which historical runs qualified.
            try:
                original = TaskSpec.model_validate_json(head["raw_snapshot"])
                finished = datetime.fromisoformat(head["finished_at"])
            except (ValueError, TypeError, OverflowError, RecursionError):
                logging.getLogger(__name__).warning("Unreadable fare history for run %s", head["run_id"])
                raise
            if not all(original.alert_fresh(row, finished) for row in batch):
                continue
            candidates = [row for row in batch if row["status"] == "price"]
            if candidates:
                winner = min(candidates, key=itemgetter("price_minor", "source"))
                yield dict(winner, oldest_at=min(row["observed_at"] for row in batch))


def evaluate(store, run, spec, now, channels):
    """Emit at most one first or strict new low across all selected sources."""
    if run["status"] != "succeeded":
        return []
    with store.engine.connect() as conn:
        # Match alert history ownership even if the redundant event key
        # is damaged. Fall back to it only when no task resolves via the run.
        first_sent = conn.scalar(
            select(1)
            .select_from(notification_events)
            .outerjoin(runs, runs.c.id == notification_events.c.run_id)
            .outerjoin(tasks, tasks.c.id == runs.c.task_id)
            .where(func.coalesce(tasks.c.id, notification_events.c.task_id) == run["task_id"])
            .limit(1)
        ) is not None
    low = None
    winner = None
    for row in samples(store, run["task_id"], spec):
        if row["run_id"] == run["id"]:
            winner = row
        elif winner is not None:
            return []  # Do not replay a superseded observation.
        elif low is None or row["price_minor"] < low:
            low = row["price_minor"]
    if (
        winner is None
        or (first_sent and low is not None and winner["price_minor"] >= low)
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
            {"first" if not first_sent else "history_low"},
            channels,
            now,
            baseline_minor=low if first_sent else None,
        )
    except UnreadableIntent:
        return []
    return [event]


def coverage_fresh(store, run_id, spec, now, *, conn=None):
    """Retries must also expire when the oldest source quote expires."""
    p = prices.c
    query = (
        select(p.source, p.observed_at, p.departure_date)
        .join(runs, p.run_id == runs.c.id)
        .where(
            p.run_id == run_id,
            runs.c.status == "succeeded",
            stable_observation(),
        )
    )
    if conn is None:
        with store.engine.connect() as connection:
            rows = connection.execute(query).mappings().all()
    else:
        rows = conn.execute(query).mappings().all()
    return {r["source"] for r in rows} == set(spec.sources) and all(
        spec.alert_fresh(r, now) for r in rows
    )
