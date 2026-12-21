"""Rank comparable quotes from one search only. Never fetch or infer a missing offer."""

from datetime import date, datetime
from operator import itemgetter

from .contracts import TaskSpec, iso_date, validate_offers
from .database import NotFound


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
    if (
        not run["cancel_requested"]
        and (run["status"] in ("succeeded", "empty", "partial", "scope_gap") or inactive_round)
        and run["finished_at"]
    ):
        finished = datetime.fromisoformat(run["finished_at"])
        rows = store.list_prices(
            task_id, day, day, run_id=run_id, origin=spec.origin,
            destination=spec.destination, allowed_sources=spec.sources,
            mode="detail", currency="TWD", scope=scope,
        )
        for row in rows:
            if row["selected"] != selected or not row["complete"] or not spec.alert_fresh(row, finished):
                continue
            if fresh_at is not None and not spec.alert_fresh(row, fresh_at):
                continue
            source = row["source"]
            if row["status"] == "sold_out" and not spec.retain_connecting:
                covered[source] = row["observed_at"]
            elif row["status"] == "price" and row.get("offers"):
                try:
                    valid = validate_offers(row["offers"], source, row["price_minor"])
                except ValueError:
                    continue
                if valid[0].get("flight") != row.get("flight"):
                    continue
                if spec.retain_connecting:
                    kinds = {"direct", "connecting", "stopover"} if scope == "all" else {scope}
                    if any((offer.get("itinerary") or {}).get("kind") not in kinds for offer in valid):
                        continue
                offers.extend(dict(item, observed_at=row["observed_at"]) for item in valid)
                covered[source] = row["observed_at"]

    # Stable sorting preserves the source's original order at a tied price.
    offers.sort(key=itemgetter("price_minor", "source"))
    # A gap elsewhere in the run cannot invalidate a fully covered day.
    settled = run["status"] in ("succeeded", "empty", "scope_gap") or inactive_round
    result = dict(
        task_id=task_id, run_id=run_id, departure_date=day.isoformat(),
        direct_only=scope == "direct", sources=list(spec.sources),
        covered_sources=sorted(covered),
        complete=settled and set(covered) == set(spec.sources),
        offers=offers[:3],
    )
    if fresh_at is not None:
        # The send gate must recheck sold-out or lower-ranked sources too.
        result["coverage"] = [
            dict(departure_date=day.isoformat(), observed_at=stamp)
            for stamp in covered.values()
        ]
    return result
