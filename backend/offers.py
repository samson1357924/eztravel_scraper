"""Rank comparable quotes from one search only. Never fetch or infer a missing offer."""

from datetime import date, datetime
from operator import itemgetter

from .contracts import TaskSpec, iso_date, validate_offers
from .database import NotFound


def comparison(store, task_id, run_id, departure_date, *, fresh_at=None):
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
    covered = {}
    offers = []
    if (
        not run["cancel_requested"]
        and run["status"] in ("succeeded", "empty", "partial")
        and run["finished_at"]
    ):
        finished = datetime.fromisoformat(run["finished_at"])
        rows = store.list_prices(
            task_id, day, day, run_id=run_id, origin=spec.origin,
            destination=spec.destination, allowed_sources=spec.sources,
            mode="detail", currency="TWD",
        )
        for row in rows:
            if not row["complete"] or not spec.alert_fresh(row, finished):
                continue
            if fresh_at is not None and not spec.alert_fresh(row, fresh_at):
                continue
            source = row["source"]
            if row["status"] == "sold_out":
                covered[source] = row["observed_at"]
            elif row["status"] == "price" and row.get("offers"):
                try:
                    valid = validate_offers(row["offers"], source, row["price_minor"])
                except ValueError:
                    continue
                if valid[0].get("flight") != row.get("flight"):
                    continue
                offers.extend(dict(item, observed_at=row["observed_at"]) for item in valid)
                covered[source] = row["observed_at"]

    # Stable sorting preserves the source's original order at a tied price.
    offers.sort(key=itemgetter("price_minor", "source"))
    result = dict(
        task_id=task_id, run_id=run_id, departure_date=day.isoformat(),
        direct_only=spec.direct_only, sources=list(spec.sources),
        covered_sources=sorted(covered),
        complete=run["status"] in ("succeeded", "empty") and set(covered) == set(spec.sources),
        offers=offers[:3],
    )
    if fresh_at is not None:
        # The send gate must recheck sold-out or lower-ranked sources too.
        result["coverage"] = [
            dict(departure_date=day.isoformat(), observed_at=stamp)
            for stamp in covered.values()
        ]
    return result
