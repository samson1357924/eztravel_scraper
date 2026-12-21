"""One initial learning period for a fixed single-day fare series."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .contracts import TaskSpec
from .database import NotFound, _get
from .rules import observation_exception
from .schema import monitor_tasks


def _estimate(start, departure):
    # Half-up rounding of 10% of remaining 24-hour days, without float ties.
    days = (departure - start + timedelta(days=5)) // timedelta(days=10)
    return start + timedelta(days=min(7, days)) if days > 0 else None


def deadline(task, spec, rows):
    """Anchor to creation, correcting the estimate with the first known flight."""
    if not spec.observe:
        return None
    if spec.observe_until is not None:
        return spec.observe_until
    start = datetime.fromisoformat(task["created_at"]).astimezone(UTC)
    zone = ZoneInfo(spec.timezone)
    fallback = _estimate(start, datetime.combine(spec.start_date, time.min, zone))
    # When midnight rounds to zero, only the very first quote may establish
    # a one-day period. Later quotes cannot undo a normal first notification.
    cutoff = fallback or start + timedelta(days=1)
    for index, row in enumerate(rows):
        if fallback is None and index:
            break
        # A late schedule must never reopen a completed observation period.
        if datetime.fromisoformat(row["finished_at"]) >= cutoff:
            break
        raw = row.get("itinerary_departure") or (row.get("flight") or {}).get("departure")
        if not isinstance(raw, str):
            continue
        try:
            flight = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if flight.date() == spec.start_date:
            return _estimate(start, flight if flight.tzinfo else flight.replace(tzinfo=zone))
    return fallback


def allows(store, task_id, snapshot, rows, run_id, now, *, conn=None):
    """Respect both collection and dispatch settings, even on worker replay."""
    try:
        task = store.get_task(task_id) if conn is None else _get(conn, monitor_tasks, task_id)
        current = TaskSpec.model_validate(task["spec"])
    except (NotFound, ValueError, TypeError):
        return False
    if current.fare_scope != snapshot.fare_scope:
        return False
    # A later schedule must not shift the deadline of a replayed quote.
    if snapshot.rules or current.rules:
        for i, sample in enumerate(rows):
            if sample["run_id"] == run_id:
                rows = rows[:i + 1]
                break
        else:
            return False
    ends = [deadline(task, spec, rows) for spec in (snapshot, current)]
    end = max((stamp for stamp in ends if stamp is not None), default=None)
    if end is None:
        return True
    previous = []
    for row in rows:
        price = row["price_minor"]
        if row["run_id"] == run_id:
            if datetime.fromisoformat(row["oldest_at"]) >= end:
                return now >= end
            # Never flush a backlog of in-window alerts when the report is due.
            return now < end and all(
                observation_exception(spec, previous, price)
                for spec, stop in zip((snapshot, current), ends)
                if stop is not None and datetime.fromisoformat(row["oldest_at"]) < stop
            )
        previous.append(price)
    return False
