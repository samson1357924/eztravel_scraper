"""Read models for the calendar. Never fall back to an old price on errors."""

from datetime import date, datetime

from sqlalchemy import LargeBinary, and_, case, func, literal_column, select

from backend.contracts import TaskSpec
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


# A task has at most one active run. Its insertion order also breaks ties
# between runs with identical timestamps, unlike random observation IDs.
RUN_SEQUENCE = literal_column("runs.rowid")


def _mask_uncollected(conn, task_id, rows):
    """Hide obsolete values without adding synthetic observations to price history."""
    remaining = {row["id"]: row for row in rows}
    sequence = {key: row.pop("sequence") for key, row in remaining.items()}
    r = runs.c
    incomplete = (
        select(
            RUN_SEQUENCE.label("sequence"),
            r.id,
            r.created_at,
            r.started_at,
            r.finished_at,
            r.snapshot.cast(LargeBinary).label("snapshot"),
        )
        .where(
            r.task_id == task_id,
            RUN_SEQUENCE > min(sequence.values()),
            r.finished_at.is_not(None),
            r.completed < r.planned,
        )
        .order_by(RUN_SEQUENCE.desc())
    )
    for run in conn.execute(incomplete):
        try:
            spec = TaskSpec.model_validate_json(run.snapshot)
            start, end = spec.run_dates(
                datetime.fromisoformat(run.created_at),
                datetime.fromisoformat(run.started_at or run.created_at),
            )
        except (ValueError, TypeError, OverflowError):
            continue  # A corrupt legacy snapshot cannot identify a window.
        for key, row in list(remaining.items()):
            if sequence[key] >= run.sequence:
                del remaining[key]
            elif (
                row["origin"] == spec.origin
                and row["destination"] == spec.destination
                and row["mode"] == spec.mode
                and row["source"] in spec.sources
                and start.isoformat() <= row["departure_date"] <= end.isoformat()
            ):
                row.update(
                    id=f"missing:{run.id}:{row['source']}:{row['departure_date']}",
                    run_id=run.id,
                    observed_at=run.finished_at,
                    status="missing",
                    complete=False,
                    verified=False,
                    price_minor=None,
                )
                del remaining[key]
        if not remaining:
            break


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
    # Only strictly advancing observations can establish new alert baselines.
    previous = func.max(case((stable_price(), p.observed_at))).over(
        partition_by=keys, order_by=RUN_SEQUENCE, rows=(None, -1)
    )
    rank = func.row_number().over(
        partition_by=keys,
        order_by=RUN_SEQUENCE.desc(),
    )
    # A task may have been repurposed. Resolve the current route and sources
    # in this same SQL statement, even if an editor updates it concurrently.
    sources = func.json_each(t.spec, "$.sources").table_valued("value")
    rows = (
        select(
            price_observations,
            RUN_SEQUENCE.label("sequence"),
            stable_price().label("stable"),
            previous.label("previous"),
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
    c = rows.c
    advancing = c.previous.is_(None) | (c.observed_at > c.previous)
    lowest = func.min(case((c.stable & advancing, c.price_minor))).over(
        partition_by=(c.departure_date, c.source, c.currency)
    )
    ranked = select(rows, lowest.label("low_minor")).subquery()
    query = (
        select(*(col for col in ranked.c if col.key not in ("position", "previous")))
        .where(ranked.c.position == 1)
        .order_by(ranked.c.departure_date, ranked.c.source, ranked.c.currency)
    )
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        result = [dict(row) for row in conn.execute(query).mappings()]
        for row in result:
            if not row.pop("stable") and row["status"] == "price":
                row["complete"] = False
        if result:
            _mask_uncollected(conn, task_id, result)
        return result
