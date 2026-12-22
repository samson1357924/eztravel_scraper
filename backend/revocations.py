"""Project pending condition withdrawals before SQLite cleanup succeeds."""

from .database import Conflict
from .expansion_jobs import list_revocations

ENRICHMENT_FIELDS = frozenset({
    "checked_baggage", "baggage_kg", "refundable", "change_fee_minor",
    "condition_status", "baggage_evidence", "penalties_status",
    "change_currency", "baggage", "penalties", "refund_tag", "change_tag",
})


def pending_db(db, task_id):
    """Snapshot before SELECT: an ack after SELECT could hide a just-committed withdrawal."""
    try:
        entries = list_revocations(db.path.parent)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return None  # Unreadable evidence makes all supplemental terms suspect.
    pending = {}
    for entry in entries:
        if entry["task_id"] == task_id and entry["db_pending"]:
            key = entry["run_id"], entry["departure_date"]
            pending.setdefault(key, []).extend(entry["offers"])
    # The worker may also have a withdrawal that could not be journaled.
    for (task, run, day, _), pairs in getattr(db, "local_revocations", {}).items():
        if task == task_id and pairs:
            pending.setdefault((run, day), []).extend(pairs)
    return pending


def restore_offers(source, offers, pairs):
    """Reverse only exact additive projections, retaining list facts and their order."""
    updated = []
    for offer in offers:
        matches = []
        for pair in pairs:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                continue
            original, enriched = pair
            if not isinstance(original, dict) or not isinstance(enriched, dict):
                continue
            if original.get("source") != source:
                continue
            # The unscoped summary may omit the catalog itinerary.
            if "itinerary" not in offer:
                original = {k: v for k, v in original.items() if k != "itinerary"}
                enriched = {k: v for k, v in enriched.items() if k != "itinerary"}
            if (enriched == offer and not (enriched.keys() - original.keys() - ENRICHMENT_FIELDS)
                    and original.items() <= enriched.items() and original not in matches):
                matches.append(original)
        if len(matches) > 1:
            raise Conflict("ambiguous original offer")
        updated.append(matches[0] if matches else offer)
    if any(updated.count(item) > 1 for item in updated):
        raise Conflict("revocation would merge distinct offers")
    return updated


def mask_pending(rows, pending):
    if pending == {}:
        return rows
    for row in rows:
        offers = row.get("offers")
        if not offers or not row["selected"]:
            continue
        if pending is not None:
            pairs = pending.get((row["run_id"], row["departure_date"]))
            if not pairs:
                continue
            try:
                row["offers"] = restore_offers(row["source"], offers, pairs)
                continue
            except Conflict:
                pass  # Ambiguous withdrawal: keep it pending and hide unproven conditions.
        visible = []
        for item in offers:
            facts = {k: v for k, v in item.items() if k not in ENRICHMENT_FIELDS}
            if facts not in visible:
                visible.append(facts)
        row["offers"] = visible
    return rows
