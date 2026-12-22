"""Rank comparable quotes from one search only. Never fetch or infer a missing offer."""

from datetime import date, datetime
from operator import itemgetter

from sqlalchemy.exc import SQLAlchemyError

from .catalog import _json, matches_original
from .catalog_read import _observations, _source
from .contracts import checked_itineraries, TaskSpec, iso_date, validate_offers, validate_scope
from .database import NotFound


def _receipt(row):
    """Classify only recorded evidence; a status alone cannot prove a usable response."""
    facts = row.get("diagnostic") or {}
    if facts.get("reason") in ("connect_timeout", "read_timeout", "network_error", "http_error"):
        return "unavailable"
    if row["status"] == "scope_gap":
        return "scope_gap"
    if row["status"] == "price":
        return "no_details" if not row.get("offers") else "incomplete"
    if row["status"] == "sold_out" or facts.get("coverage") or (
        facts.get("reason") == "invalid_response" and 200 <= (facts.get("http_status") or 0) < 300
    ):
        return "incomplete"
    return "unknown"


def _checked_offers(row, spec, scope, day):
    if spec.retain_connecting:
        # Re-check persisted route, leg times, airport and winner identity.
        projection = {key: row.get(key) for key in ("status", "price_minor", "complete", "offers", "flight")}
        return validate_scope(scope, projection, row["source"], spec, day.isoformat())["offers"]
    valid = validate_offers(row["offers"], row["source"], row["price_minor"])
    if valid[0].get("flight") != row.get("flight"):
        return []
    structured = checked_itineraries(valid, row["source"], spec, day.isoformat())
    # Legacy labels alone cannot establish a candidate's itinerary.
    return valid if row["complete"] else structured


def _catalog_tail_from_validated(spec, summary, observed_at, catalog, limit):
    scope = spec.fare_scope
    kind = scope if spec.retain_connecting and scope != "all" else None
    if observed_at != summary[0]["observed_at"]:
        raise ValueError("catalog time mismatch")
    rows = [
        item for item in catalog["offers"]
        if kind is None or item.get("itinerary", {}).get("kind", "unknown") == kind
    ]
    if not rows:
        raise ValueError("missing catalog offers")
    # Leave room for three supplier picks ordered later in a catalog tie, and
    # inspect every row sharing the boundary price so off-page ties cannot hide
    # duplicate legacy labels or displaced supplier selections.
    boundary_price = rows[min(len(rows), limit + 3) - 1]["price_minor"]
    original_rows = [item for item in rows if item["price_minor"] <= boundary_price]

    # Dedicated all-flight summaries may omit legs. Never guess which of
    # several identical labels was enriched or selected in a supplier tie, but
    # preserve verified itinerary details on returned tail ranks.
    legacy = not spec.retain_connecting and scope == "all" and not any("itinerary" in s for s in summary)
    projections = []
    seen = set()
    for row in original_rows:
        projection = {k: v for k, v in row.items() if k != "itinerary"} if legacy else row
        key = _json(projection)
        if key in seen:
            raise ValueError("ambiguous catalog identity")
        seen.add(key)
        projections.append(projection)

    if len(summary) < min(3, len(projections)):
        raise ValueError("incomplete source summary")
    prices = [item["price_minor"] for item in projections]
    if prices[:len(summary)] != [item["price_minor"] for item in summary]:
        raise ValueError("catalog ranking mismatch")
    used = set()
    for item in summary:
        original = {k: v for k, v in item.items() if k != "observed_at"}
        matches = [i for i, candidate in enumerate(projections) if matches_original(original, candidate)]
        if len(matches) != 1 or matches[0] in used:
            raise ValueError("ambiguous catalog match")
        used.add(matches[0])
    return [dict(item, observed_at=summary[0]["observed_at"])
            for i, item in enumerate(original_rows) if i not in used]


def _complete_catalog_for_ranking(spec, owner, overall, info, catalog):
    if owner is None or overall is None or catalog is None:
        return False
    if info["status"] == "full":
        return True
    # PR #118 classifies catalogs with absent itinerary as "partial" in the
    # HTTP catalog API. For non-retained dedicated searches, a complete,
    # non-truncated price catalog without explicit unknown itineraries remains
    # authoritative for Telegram price ranking.
    return (
        info["status"] == "partial"
        and not spec.retain_connecting
        and not owner.truncated
        and overall.complete
        and overall.status == "price"
        and all(item.get("itinerary", {}).get("kind") != "unknown" for item in catalog["offers"])
    )


def _telegram_offers(store, run, spec, day, offers, limit):
    if limit <= 3:
        return offers[:limit]
    summaries = {
        source: [item for item in offers if item["source"] == source]
        for source in spec.sources
    }
    needed = [source for source, items in summaries.items() if items]
    if not needed:
        return offers[:limit]
    ranked = offers.copy()
    try:
        with store.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            rows = _observations(conn, run, spec, day)
            for source in needed:
                catalogs = {}
                info = _source(conn, rows, spec, source, day.isoformat(), catalogs=catalogs)
                owner = rows.get((source, spec.fare_scope))
                overall = (rows.get((source, "all")) if spec.retain_connecting else owner) if owner else None
                catalog = catalogs.get(source)
                if not _complete_catalog_for_ranking(spec, owner, overall, info, catalog):
                    raise ValueError("missing complete catalog")
                ranked.extend(_catalog_tail_from_validated(
                    spec, summaries[source], owner.observed_at, catalog, limit
                ))
    except (ValueError, TypeError, OverflowError, RecursionError, OSError, SQLAlchemyError):
        # Any unknown fourth fare could displace another source's results.
        return offers[:3]
    ranked.sort(key=itemgetter("price_minor", "source"))
    return ranked[:limit]


def comparison(store, task_id, run_id, departure_date, *, fresh_at=None, scope=None, telegram_limit=3):
    """Preserve the collection-time coverage, including unavailable legacy details."""
    day = iso_date(departure_date)
    if isinstance(day, str):
        day = date.fromisoformat(day)
    run = store.get_run(run_id)
    if run["task_id"] != task_id:
        raise NotFound("unknown run")
    spec = TaskSpec.model_validate(run["snapshot"])
    if spec.mode != "detail":
        raise NotFound("no detail search")
    scope = scope or spec.fare_scope
    selected = scope == spec.fare_scope
    if not selected and (not spec.retain_connecting or fresh_at is not None):
        raise NotFound("uncollected scope")
    inactive_round = (
        not selected and run["status"] in ("partial", "failed")
        and run["error"] is None and run["completed"] == run["planned"]
    )
    covered = {}
    offers = []
    candidates = []
    statuses = dict.fromkeys(spec.sources, "unknown")
    eligible = run["status"] in ("succeeded", "empty", "partial", "scope_gap") or inactive_round
    if (
        not run["cancel_requested"]
        and (eligible or run["status"] == "failed")
        and run["finished_at"] and run["started_at"]
    ):
        finished = datetime.fromisoformat(run["finished_at"])
        start, end = spec.run_dates(
            datetime.fromisoformat(run["created_at"]), datetime.fromisoformat(run["started_at"])
        )
        rows = store.list_prices(
            task_id, day, day, run_id=run_id, origin=spec.origin,
            destination=spec.destination, allowed_sources=spec.sources,
            mode="detail", currency="TWD", scope=scope,
        ) if start <= day <= end else []
        for row in rows:
            if row["selected"] != selected:
                continue
            source = row["source"]
            statuses[source] = _receipt(row)
            if statuses[source] in ("unavailable", "unknown") or not eligible:
                continue
            if not spec.alert_fresh(row, finished):
                continue
            if fresh_at is not None and not spec.alert_fresh(row, fresh_at):
                continue
            if row["status"] == "sold_out" and row["complete"] and not spec.retain_connecting:
                covered[source] = row["observed_at"]
            elif row["status"] == "price" and row.get("offers"):
                try:
                    valid = _checked_offers(row, spec, scope, day)
                except (ValueError, TypeError, OverflowError):
                    continue
                if not valid:
                    continue
                if not row["complete"]:
                    if fresh_at is None:
                        candidates.extend(dict(item, observed_at=row["observed_at"]) for item in valid)
                    continue
                offers.extend(dict(item, observed_at=row["observed_at"]) for item in valid)
                covered[source] = row["observed_at"]

    for source in covered:
        statuses[source] = "complete"
    # Stable sorting preserves the source's original order at a tied price.
    offers.sort(key=itemgetter("price_minor", "source"))
    # A gap elsewhere in the run cannot invalidate a fully covered day.
    settled = run["status"] in ("succeeded", "empty", "scope_gap") or inactive_round
    result = dict(
        task_id=task_id, run_id=run_id, departure_date=day.isoformat(),
        direct_only=scope == "direct", sources=list(spec.sources),
        received_sources=sorted(s for s, v in statuses.items() if v not in ("unknown", "unavailable")),
        source_status=statuses,
        candidates=sorted(candidates, key=itemgetter("source", "price_minor")),
        covered_sources=sorted(covered),
        complete=settled and set(covered) == set(spec.sources),
        offers=offers[:3],
    )
    if fresh_at is not None:
        if telegram_limit <= 3 or result["complete"]:
            result["offers"] = _telegram_offers(store, run, spec, day, offers, telegram_limit)
        # Notification-only lookup, including winners displaced from the top three.
        result["source_winners"] = {}
        for offer in offers:
            result["source_winners"].setdefault(offer["source"], offer)
        # The send gate must recheck sold-out or lower-ranked sources too.
        result["coverage"] = [
            dict(departure_date=day.isoformat(), observed_at=stamp)
            for stamp in covered.values()
        ]
    return result
