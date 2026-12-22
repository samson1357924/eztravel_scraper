"""Rank comparable quotes from one search only. Never fetch or infer a missing offer."""

from datetime import date, datetime
from operator import itemgetter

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


def comparison(store, task_id, run_id, departure_date, *, fresh_at=None, scope=None):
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
