"""Read models for the calendar. Never fall back to an old price on errors."""

from datetime import date

from sqlalchemy import and_, case, func, select

from backend.database import Database
from backend.schema import monitor_tasks, price_observations, runs


def stable_price():
    """Complete price from a finished, uncancelled collection."""
    p, r = price_observations.c, runs.c
    return and_(
        p.complete,
        p.status == "price",
        p.price_minor > 0,
        p.observed_at <= r.finished_at,
        r.status.in_(("succeeded", "partial")),
        ~r.cancel_requested,
    )


def calendar_rows(db: Database, task_id: str, start: date, end: date) -> list[dict]:
    """Return at most one year of daily rows, separated by source and currency.

    The latest collection can consume an older calendar export. Rank by run,
    not by export time. An incomplete price can be displayed as a candidate
    but cannot establish an all-time low.
    """
    if not 0 <= (end - start).days < 366:
        raise ValueError("expected a range of 1 to 366 days")
    p, t, r = price_observations.c, monitor_tasks.c, runs.c
    keys = (p.departure_date, p.source, p.currency)
    valid = case((stable_price(), p.price_minor))
    rank = func.row_number().over(
        partition_by=keys,
        order_by=(r.started_at.desc(), r.created_at.desc(), p.id.desc()),
    )
    # A task may have been repurposed. Resolve the current route and sources
    # in this same SQL statement, even if an editor updates it concurrently.
    sources = func.json_each(t.spec, "$.sources").table_valued("value")
    rows = (
        select(
            price_observations,
            func.min(valid).over(partition_by=keys).label("low_minor"),
            rank.label("position"),
        )
        .join(monitor_tasks, t.id == p.task_id)
        .join(runs, r.id == p.run_id)
        .where(
            t.id == task_id,
            ~t.deleted,
            p.departure_date.between(start.isoformat(), end.isoformat()),
            p.origin == t.spec["origin"].as_string(),
            p.destination == t.spec["destination"].as_string(),
            p.mode == t.spec["mode"].as_string(),
            p.source.in_(select(sources.c.value).correlate(monitor_tasks)),
        )
        .subquery()
    )
    query = (
        select(*(col for col in rows.c if col.key != "position"))
        .where(rows.c.position == 1)
        .order_by(rows.c.departure_date, rows.c.source, rows.c.currency)
    )
    with db.engine.connect() as conn:
        return [dict(row) for row in conn.execute(query).mappings()]
