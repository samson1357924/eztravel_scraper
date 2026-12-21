"""Bounded, read-only statistics for recorded detail list requests."""

from collections import Counter
from datetime import UTC, timedelta

from sqlalchemy import case, func, select

from . import dto
from .contracts import DetailDiagnostic
from .database import utc
from .schema import price_observations, runs
from .store import ACTIVE, _INVALID_CONFIG, _RUN_FIELDS, _decode_run

MAX_RUNS = 5000
MAX_ROWS = 50000


def _rate(numerator, denominator):
    return dto.ReliabilityRate(
        numerator=numerator, denominator=denominator,
        rate=numerator / denominator if denominator else None,
    )


def _record(counts, row, spec):
    counts["observations"] += 1
    if (
        row.diagnostic is None or row.complete is None or row.source not in spec.sources
        or (row.status == "scope_gap" and (not spec.retain_connecting or row.complete))
        or row.status not in ("price", "sold_out", "error", "scope_gap")
    ):
        counts["unknown"] += 1
        return
    facts = DetailDiagnostic.model_validate(row.diagnostic)
    if row.status == "scope_gap" and facts.reason is not None:
        counts["unknown"] += 1
        return
    if facts.cached:
        # A cached record can carry retry_count from the original run.
        counts["cached"] += 1
        return
    if (
        (facts.retry_count and not spec.retry_timeouts)
        or facts.for_observation(row.status, row.complete) != facts
    ):
        counts["unknown"] += 1
        return

    counts["fresh"] += 1
    if row.status == "error":
        counts["errors"] += 1
    elif row.status == "scope_gap":
        counts["scope_gaps"] += 1
        # A timeout followed by a gap still has a known first failure.
        counts["first_gaps"] += not facts.retry_count
    elif not row.complete:
        counts["incomplete"] += 1
    else:
        counts[row.status] += 1
        counts["recovered"] += facts.retry_count

    if facts.duration_ms is not None:
        counts["duration_samples"] += 1
        counts["duration_ms"] += facts.duration_ms

    # Only a first list timeout permits a retry. The original subtype and
    # elapsed time were not retained. Never count a recovered retry twice.
    counts["retries"] += facts.retry_count
    if row.status == "error" and facts.reason in (None, "unknown"):
        counts["unclassified_final"] += 1
        counts["unclassified_first"] += not facts.retry_count
    if facts.reason in ("connect_timeout", "read_timeout"):
        counts[facts.reason] += 1
        counts["single_timeout"] += not facts.retry_count


def _source(source, counts):
    n = counts["fresh"]
    success = counts["price"] + counts["sold_out"]
    final_known = n - counts["unclassified_final"]
    retries = counts["retries"]
    samples = counts["duration_samples"]
    return dto.SourceReliability(
        source=source, observations=counts["observations"], fresh=n,
        cached=counts["cached"], unknown=counts["unknown"], attempts=n + retries,
        price=counts["price"], sold_out=counts["sold_out"],
        scope_gaps=counts["scope_gaps"],
        incomplete=counts["incomplete"], errors=counts["errors"],
        first_success=_rate(success - counts["recovered"], n - counts["first_gaps"]),
        final_success=_rate(success, n - counts["scope_gaps"]),
        first_timeout=_rate(retries + counts["single_timeout"], n - counts["unclassified_first"]),
        first_timeout_unknown_type=retries,
        connect_timeout=_rate(counts["connect_timeout"], final_known),
        read_timeout=_rate(counts["read_timeout"], final_known),
        retry_recovery=_rate(counts["recovered"], retries),
        duration_samples=samples,
        average_duration_ms=counts["duration_ms"] / samples if samples else None,
    )


def _runs(conn, task_id, start, end, retry_timeouts, scope):
    r = runs.c
    # Use the same byte-safe projection and validation as the run list.
    # SQLite may otherwise fail decoding TEXT before we can isolate the row.
    query = select(*_RUN_FIELDS).where(
        r.task_id == task_id, r.created_at >= utc(start), r.created_at < utc(end)
    ).limit(MAX_RUNS + 1)
    specs = {}
    counts = Counter()
    for i, fields in enumerate(conn.execute(query)):
        if i >= MAX_RUNS:
            raise ValueError("too many runs")
        try:
            key, spec, created = _decode_run(*fields)
            _, _, raw_created, _, _, raw_status, _, _, raw_error = fields
            # Only the writer's canonical UTC format has the same ordering
            # as the indexed text range. Never count an offset in the wrong window.
            if raw_created != utc(created).encode():
                raise ValueError("noncanonical run timestamp")
            status = raw_status.decode()
            error = raw_error.decode() if raw_error else None
        except _INVALID_CONFIG:
            counts["unknown"] += 1
            continue
        if spec.mode != "detail" or (
            retry_timeouts is not None and spec.retry_timeouts != retry_timeouts
        ):
            continue
        if scope is not None and spec.fare_scope != scope:
            continue
        specs[key] = spec
        counts["total"] += 1
        if status in ACTIVE:
            counts["active"] += 1
        elif status == "cancelled":
            counts["cancelled"] += 1
        elif error in ("budget", "rate_limited", "timeout"):
            counts[error] += 1
        elif error or status in ("interrupted", "config_error"):
            counts["other_stops"] += 1
    return specs, dto.ReliabilityRuns(**{
        key: counts[key] for key in dto.ReliabilityRuns.model_fields
    })


def summarize(conn, task_id, start, end, departure_date, source, retry_timeouts, *, scope=None):
    try:
        start, end = start.astimezone(UTC), end.astimezone(UTC)
    except OverflowError:
        raise ValueError("invalid time range") from None
    if not start < end or end - start > timedelta(days=31):
        raise ValueError("invalid time range")
    specs, totals = _runs(conn, task_id, start, end, retry_timeouts, scope)
    counts = {key: Counter() for key in ([source] if source else ("Ct", "EzTravel"))}
    day = departure_date.isoformat() if departure_date else None
    # Use the unique (run_id, source, departure_date) index in small batches.
    # Apply filters after the cap so sparse matches cannot hide a large scan.
    ids = list(specs)
    p = price_observations.c
    # Project matches instead of decoding arbitrary SQLite TEXT. Keep these
    # checks out of WHERE so malformed and filtered rows still cost scan budget.
    matches = (p.task_id == task_id) & (p.mode == "detail") & p.source.in_(list(counts))
    if day is not None:
        matches &= p.departure_date == day
    projection = select(
        p.run_id,
        case((matches, p.source)).label("source"),
        case((p.status.in_(("price", "sold_out", "error", "scope_gap")), p.status)).label("status"),
        case((p.complete.in_((False, True)), p.complete)).label("complete"),
        case((func.typeof(p.diagnostic) == "blob", p.diagnostic)).label("diagnostic"),
    )
    remaining = MAX_ROWS
    for offset in range(0, len(ids), 500):
        query = projection.where(p.selected, p.run_id.in_(ids[offset:offset + 500])).limit(remaining + 1)
        for row in conn.execute(query):
            remaining -= 1
            if remaining < 0:
                raise ValueError("too many observations")
            if row.source is not None:
                _record(counts[row.source], row, specs[row.run_id])
    return dto.Reliability(
        start=start, end=end, runs=totals,
        scopes=sorted({spec.fare_scope for spec in specs.values()}),
        sources=[_source(key, values) for key, values in counts.items()],
    )
