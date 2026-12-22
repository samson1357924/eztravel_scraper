"""Read models for the calendar. Never fall back to an old price on errors."""

from datetime import date, datetime

from sqlalchemy import Integer, LargeBinary, and_, case, func, literal_column, select

from backend.contracts import TaskSpec
from backend.database import Database, normalized_due, utc
from backend.revocations import mask_pending, pending_db
from backend.schema import monitor_tasks, price_observations, runs


def complete_observation():
    """Eligible run and row, before checking the observation timestamp."""
    p, r = price_observations.c, runs.c
    return and_(
        p.complete,
        r.finished_at.is_not(None),
        (
            (p.status == "price")
            & (p.price_minor > 0)
            & (
                r.status.in_(("succeeded", "partial", "scope_gap"))
                # The chosen scope can be absent even though every request
                # completed and another scope has an independently valid fare.
                | (~p.selected & (r.status == "failed") & r.error.is_(None)
                   & (r.completed == r.planned))
            )
        )
        | ((p.status == "sold_out") & r.status.in_(("succeeded", "partial", "empty"))),
        ~r.cancel_requested,
    )


def utc_stamp(column):
    """SQL counterpart to normalized_due for offset-aware alert comparisons."""
    return func.normalized_due(column.cast(LargeBinary))


def stable_observation():
    """Complete prices and sold-out results both advance observation time."""
    return and_(
        complete_observation(),
        (utc_stamp(price_observations.c.observed_at) <= utc_stamp(runs.c.finished_at)).is_(True),
    )


def stable_price():
    """Only prices can participate in comparisons."""
    return and_(stable_observation(), price_observations.c.status == "price")


# A task has at most one active run. Its insertion order also breaks ties
# between runs with identical timestamps, unlike random observation IDs.
RUN_SEQUENCE = literal_column("runs.rowid")


def _previous_time(keys):
    p = price_observations.c
    return func.max(case((stable_observation(), utc_stamp(p.observed_at)))).over(
        partition_by=keys, order_by=RUN_SEQUENCE, rows=(None, -1)
    )


def _advances(c):
    return c.previous.is_(None) | (c.observed_utc > c.previous)


def _eligible(c):
    return c.stable & _advances(c) & (c.status == "price")


# Display-only blobs are unnecessary in alerts and window sorts. History,
# trend and calendar rejoin them by observation ID after ranking.
_DISPLAY_COLUMNS = (price_observations.c.offers, price_observations.c.diagnostic)
HISTORY_COLUMNS = tuple(
    c for c in price_observations.c if c.name not in {col.name for col in _DISPLAY_COLUMNS}
)


def timed_prices():
    """Read raw timestamp bytes so a corrupt row cannot abort an alert scan."""
    p = price_observations.c
    columns = [c for c in HISTORY_COLUMNS if c.name != "observed_at"]
    return select(*columns, p.observed_at.cast(LargeBinary).label("observed_at"))


def decoded_times(conn, query):
    """Compare instants in UTC, retaining invalid rows for recovery and dedup."""
    for row in conn.execute(query).mappings():
        yield dict(row, observed_at=normalized_due(row["observed_at"]) or "")


def _valid_departure():
    # Audit history can span arbitrary dates. Require a canonical calendar
    # day before fetching SQLite TEXT, including for unbounded API requests.
    day = price_observations.c.departure_date
    return and_(day >= "0001-01-01", day == func.date(day, "+0 days"))


def _ranked_history(query, columns):
    """Determine preceding stable observations before pagination or aggregation."""
    p, r = price_observations.c, runs.c
    keys = (p.origin, p.destination, p.mode, p.scope, p.departure_date, p.source, p.currency)
    return (
        query.where(_valid_departure()).with_only_columns(*columns).order_by(None)
        .join(runs, r.id == p.run_id)
        .add_columns(
            RUN_SEQUENCE.label("sequence"),
            r.status.label("run_status"),
            utc_stamp(p.observed_at).label("observed_utc"),
            stable_observation().label("stable"),
            _previous_time(keys).label("previous"),
        )
        .subquery()
    )


def _display_time(c):
    # The response model accepts some legacy timestamps that cannot
    # establish a comparison baseline. Keep them in chronological audits.
    return func.coalesce(c.observed_utc, func.audit_timestamp(c.observed_at.cast(LargeBinary)))


def scope_counts(query):
    p = price_observations.c
    c = _ranked_history(query, (p.scope, p.observed_at, p.status)).c
    return select(
        c.scope, func.min(_display_time(c)).label("first_at"),
        func.count().label("total"),
        func.count().filter(c.stable).label("complete"),
        func.count().filter(_eligible(c)).label("comparable"),
    ).group_by(c.scope)


def _price_columns(c):
    # The response model accepts RFC 3339, while repaired SQLite timestamps
    # may use compact offsets. Emit the same instant used for comparisons.
    stamp = _display_time(c).label("observed_at")
    return [stamp if col.name == "observed_at" else c[col.name] for col in HISTORY_COLUMNS]


def history_query(query, *, observed_since=None, trend=False):
    """Derive eligibility in collection order before filtering by time or page."""
    p = price_observations.c
    rows = _ranked_history(query, HISTORY_COLUMNS)
    c = rows.c
    history = select(
        *_price_columns(c),
        c.run_status,
        _eligible(c).label("comparison_eligible"),
    )
    display_time = history.selected_columns.observed_at
    history = history.where(display_time.is_not(None))
    if observed_since is not None:
        try:
            history = history.where(display_time >= utc(observed_since))
        except OverflowError as exc:
            raise ValueError("time outside supported range") from exc
    if trend:
        return _trend_query(history.add_columns(c.observed_utc).where(_eligible(c)).subquery())
    return (
        history.add_columns(*_DISPLAY_COLUMNS)
        .join(price_observations, p.id == c.id)
        .order_by(display_time.desc(), c.sequence.desc(), c.id)
    )


def _trend_query(rows):
    """UTC monthly extrema for one departure, plus one older period per source."""
    c = rows.c
    month = func.substr(c.observed_utc, 1, 4).cast(Integer) * 12 + func.substr(
        c.observed_utc, 6, 2
    ).cast(Integer)
    # A single common cutoff keeps comparisons across sources meaningful.
    buckets = select(
        rows, func.max(month, func.max(month).over() - 120).label("bucket")
    ).subquery()
    b = buckets.c

    def rank(amount):
        return func.row_number().over(
            partition_by=(
                b.origin,
                b.destination,
                b.mode,
                b.scope,
                b.source,
                b.currency,
                b.bucket,
            ),
            order_by=(amount, b.observed_utc, b.id),
        )

    ranked = select(
        buckets,
        rank(b.price_minor).label("lowest"),
        rank(b.price_minor.desc()).label("highest"),
    ).subquery()
    result = ranked.c
    return (
        select(*(result[col.name] for col in rows.c if col.key != "observed_utc"), *_DISPLAY_COLUMNS)
        .join(price_observations, price_observations.c.id == result.id)
        .where((result.lowest == 1) | (result.highest == 1))
        .order_by(result.observed_utc.desc(), result.id)
    )


def _mask_uncollected(conn, task_id, rows):
    """Hide obsolete values without adding synthetic observations to price history."""
    remaining = {row["id"]: row for row in rows}
    sequence = {key: row.pop("sequence") for key, row in remaining.items()}
    r, p = runs.c, price_observations.c
    # A completed run can lose coverage if a departure date is damaged
    # later. Reuse its snapshot window to mask only older results.
    damaged_day = select(1).where(
        p.run_id == r.id, p.scope == rows[0]["scope"],
        _valid_departure().is_not(True),
    ).exists()
    incomplete = (
        select(
            RUN_SEQUENCE.label("sequence"),
            r.id,
            r.status,
            r.error,
            utc_stamp(r.created_at).label("created_at"),
            utc_stamp(func.coalesce(r.started_at, r.created_at)).label("started_at"),
            func.coalesce(
                utc_stamp(r.finished_at), func.audit_timestamp(r.finished_at.cast(LargeBinary))
            ).label("finished_at"),
            r.snapshot.cast(LargeBinary).label("snapshot"),
        )
        .where(
            r.task_id == task_id,
            RUN_SEQUENCE > min(sequence.values()),
            r.finished_at.is_not(None),
            (r.completed < r.planned) | damaged_day,
        )
        .order_by(RUN_SEQUENCE.desc())
    )
    for run in conn.execute(incomplete):
        try:
            spec = TaskSpec.model_validate_json(run.snapshot)
        except (ValueError, TypeError, OverflowError):
            continue  # A corrupt legacy snapshot cannot identify a window.
        if spec.mode == "detail" and run.status == "partial" and run.error == "timeout":
            continue
        try:
            created = datetime.fromisoformat(run.created_at)
            if run.started_at is None:
                start, end = spec.dates(created)
            else:
                start, end = spec.run_dates(created, datetime.fromisoformat(run.started_at))
        except (ValueError, TypeError, OverflowError):
            # Without an enqueue time a rolling window is unknown. Mask
            # matching older fares, respecting any fixed snapshot bounds.
            start, end = spec.start_date or date.min, spec.end_date or date.max
        for key, row in list(remaining.items()):
            if sequence[key] >= run.sequence:
                del remaining[key]
            elif (
                (spec.retain_connecting or row["scope"] == spec.fare_scope)
                and row["origin"] == spec.origin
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
                    flight=None,
                    offers=None,
                    diagnostic=None,
                )
                del remaining[key]
        if not remaining:
            break


def calendar_rows(db: Database, task_id: str, start: date, end: date, *, scope=None) -> list[dict]:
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
    valid_time = case((stable_observation(), utc_stamp(p.observed_at)))
    previous = _previous_time(keys)
    # Match alerts: the first valid result at the newest timestamp wins.
    # Its amount is NULL for sold-out observations.
    latest_amount = func.first_value(p.price_minor).over(
        partition_by=keys, order_by=(valid_time.desc(), RUN_SEQUENCE)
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
            *HISTORY_COLUMNS,
            RUN_SEQUENCE.label("sequence"),
            utc_stamp(p.observed_at).label("observed_utc"),
            stable_observation().label("stable"),
            latest_amount.label("latest_amount"),
            previous.label("previous"),
            rank.label("position"),
        )
        .join(monitor_tasks, t.id == p.task_id)
        .join(runs, r.id == p.run_id)
        .where(
            t.id == task_id,
            p.scope == (scope if scope is not None else case(
                (t.spec["connecting_only"].as_boolean(), "connecting"),
                (t.spec["direct_only"].as_boolean(), "direct"),
                else_="all",
            )),
            ~t.deleted,
            p.departure_date.between(start.isoformat(), end.isoformat()),
            _valid_departure(),
            p.origin == t.spec["origin"].as_string(),
            p.destination == t.spec["destination"].as_string(),
            p.mode == t.spec["mode"].as_string(),
            p.source.in_(select(sources.c.value).correlate(monitor_tasks)),
        )
        .subquery()
    )
    c = rows.c
    advancing = _advances(c)
    repeated = (c.observed_utc == c.previous) & c.price_minor.is_not_distinct_from(
        c.latest_amount
    )
    eligible = _eligible(c)
    lowest = func.min(case((eligible, c.price_minor))).over(
        partition_by=(c.departure_date, c.source, c.currency)
    )
    ranked = select(
        *_price_columns(c),
        c.sequence,
        c.position,
        (c.stable & (advancing | repeated)).label("current"),
        lowest.label("low_minor"),
    ).subquery()
    query = (
        select(*(col for col in ranked.c if col.key != "position"), *_DISPLAY_COLUMNS)
        .join(price_observations, p.id == ranked.c.id)
        .where(ranked.c.position == 1, ranked.c.observed_at.is_not(None))
        .order_by(ranked.c.departure_date, ranked.c.source, ranked.c.currency)
    )
    pending = pending_db(db, task_id)
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        result = [dict(row) for row in conn.execute(query).mappings()]
        for row in result:
            if not row.pop("current") and row["status"] in ("price", "sold_out"):
                row["complete"] = False
        if result:
            _mask_uncollected(conn, task_id, result)
        # A missing source may have no usable completion time. Never
        # resurrect its old fare or fail the other sources' response.
        return mask_pending([row for row in result if row["observed_at"] is not None], pending)
