"""Volatile, single-worker cache. Never persist supplier handles."""
from datetime import timedelta
from hashlib import sha256
from time import monotonic

from .expansion import Expansion
from .fare_matching import _key, select_offers


class DayExpansion(Expansion):
    def __init__(self, spec):
        super().__init__()
        self.spec = spec
        self.started = monotonic()
        self.oldest = None
        self.snapshots = {}
        self.has_itinerary = False
        self.catalog_capped = False

    def observe(self, source, observed, row):
        catalog = row.get("catalog")
        # Only storage was truncated. The summary join saw the full source list.
        if catalog and catalog["truncated"] and row.get("complete"):
            self.catalog_capped = True
        if (not catalog or catalog["truncated"] or row.get("diagnostic", {}).get("cached")
                or source in self.snapshots):
            self._disable()
            return
        self.oldest = observed if self.oldest is None else min(self.oldest, observed)
        self.has_itinerary |= any(item.get("itinerary") for item in catalog["offers"])
        self.snapshots[source] = [sha256(_key(item).encode()).digest() for item in catalog["offers"]]

    def matches(self, source, ordinal, offer):
        items = self.snapshots.get(source, ())
        return (type(ordinal) is int and 0 <= ordinal < len(items)
                and items[ordinal] == sha256(_key(offer).encode()).digest())

    def fresh(self, now):
        return (not self.disabled and self.oldest is not None
                and self.snapshots.keys() == set(self.spec.sources)
                and 0 <= monotonic() - self.started < 900
                and timedelta() <= now - self.oldest < timedelta(minutes=15))

    def enrich(self, rows, post, *, penalties=True, targets=(), only=None,
               allow_budget_retry=False, matching=None):
        offers = [item for row in rows.values() for item in row.get("offers", ())]
        if only is not None:
            allowed_ids = {id(item) for item in offers}
            chosen = [item for item in only if id(item) in allowed_ids]
        else:
            chosen = select_offers(offers, targets)
        flat = []
        attempted = []
        failed = None
        try:
            for offer in chosen:
                if "condition_status" in offer:
                    continue
                if matching is not None and matching.is_legacy_offer(offer) and not self.resolve(offer):
                    flat.append(offer)
                    continue
                attempted.append(offer)
                failed = offer
                self.detail(offer, post, penalties=penalties, allow_budget_retry=allow_budget_retry)
                failed = None
            if flat:
                matching.enrich(rows, post, penalties=penalties, only=flat, expansion=self)
        finally:
            # A later segment may revoke an earlier match. Only project the
            # final evidence, retaining prices even when penalties stopped.
            for offer in attempted:
                detail = self.detail(offer, post, penalties=False)
                if detail:
                    offer.update(detail)
                    continue
                entry = self._index.get(_key(offer))
                segment, candidate = entry if entry else (None, None)
                group_status = self._groups[segment].status if segment else None
                if group_status == "skipped":
                    status = "skipped"
                elif offer is failed:
                    status = "failed"
                elif group_status == "unavailable":
                    status = "unavailable"
                elif candidate and candidate.status == "unavailable":
                    status = "unavailable"
                else:
                    status = "unmatched"
                offer.update({"condition_status": status})


class PendingExpansions:
    MAX_BYTES = 32 * 1024 * 1024
    MAX_DAYS = 64

    def __init__(self):
        self._days = {}

    def expire(self, now, *, discard_run=None):
        for key, entry in list(self._days.items()):
            if key[1] == discard_run or not entry.fresh(now):
                self._days.pop(key).clear()
        while (len(self._days) > self.MAX_DAYS or
               sum(day.retained_bytes for day in self._days.values()) > self.MAX_BYTES):
            self._days.pop(next(iter(self._days))).clear()

    def remember(self, key, entry, now):
        previous = self._days.pop(key, None)
        if previous:
            previous.clear()
            entry.clear()
        elif entry.fresh(now) and entry.retained_bytes:
            self._days[key] = entry
        self.expire(now)

    def get(self, key, spec, oldest, now):
        self.expire(now)
        entry = self._days.get(key)
        if entry and entry.spec == spec and entry.oldest == oldest:
            return entry
