"""Process-local joins for one list search. Callers serialize access and enforce expiry."""

import json
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, field

import scraper
from .conditions import bounded_terms as _terms, merge_conditions, unattributed_conditions
from .contracts import FareOffer
from .fare_matching import (
    BUDGET_DEFERRED,
    MAX_DAILY_QUOTES,
    NO_REQUEST,
    REQUEST_FAILED,
    _SourceConflicts,
    _consistent_route,
    _handle,
    _key,
    _same_quote,
    _segment,
)
from .maintenance import legacy_price_minor

MAX_BYTES = 8 * 1024 * 1024
MAX_QUOTES = 500
_MAX_SCAN_ITEMS = 100_000
TOKENS = {"Ct": "ctripToken", "EzTravel": "eztravelToken"}


def _unsent_budget_stop(exc):
    return (
        type(exc).__name__ == "StopQuery"
        and getattr(exc, "reason", None) == "budget"
        and getattr(exc, "requests", None) == 0
    )


@dataclass(repr=False)
class _Candidate:
    offer: dict
    remark: str | None
    status: str = "unavailable"
    quote: "_Quote | None" = None


@dataclass(repr=False)
class _Quote:
    status: str
    original: dict
    terms: dict
    remark: str | None
    engine: str | None
    leg_count: int
    attempted: bool = False
    budget_blocked: bool = False
    offer: dict = field(default_factory=dict)

    def reconcile(self, rules, status):
        if "source" not in self.original:
            self.offer = unattributed_conditions(self.original, self.terms, self.leg_count)
            return
        self.offer = merge_conditions(self.original, self.terms, rules, penalties_status=status,
                                      legacy_leg_count=self.leg_count)

    def enrich(self, post, *, allow_budget_retry=False):
        if not self.engine or (self.attempted and not (self.budget_blocked and allow_budget_retry)):
            return
        self.attempted = True
        self.budget_blocked = False
        self.reconcile(None, "failed")
        try:
            rules = post("penalties", dict(remarkid=self.remark, engineType=self.engine,
                                           resourceType=self.original["source"], scroll=True))
        except Exception as exc:
            if _unsent_budget_stop(exc):
                self.budget_blocked = True
                self.reconcile(None, "skipped")
            raise
        if rules is BUDGET_DEFERRED:
            self.budget_blocked = True
            self.reconcile(None, "skipped")
        elif rules is NO_REQUEST:
            self.reconcile(None, "skipped")
        elif rules is None or isinstance(rules, dict) and not rules:
            self.reconcile(None, "unavailable")
        elif isinstance(rules, dict):
            try:
                terms = _terms(rules)
            except ValueError:
                return  # Keep the prices evidence and failed penalties status.
            self.reconcile(terms, "provided")


@dataclass(repr=False)
class _Group:
    tokens: dict = field(default_factory=dict)
    candidates: list = field(default_factory=list)
    quotes: list = field(default_factory=list)
    status: str | None = None
    budget_blocked: bool = False


class Expansion:
    def __init__(self):
        self.clear()

    def clear(self):
        self.revoked = False
        self.revoked_offers = []
        self._search = None
        self._conflicts = _SourceConflicts()
        self._groups = defaultdict(_Group)
        self._owners = {}
        self._remarks = Counter()
        self._expanded = {}
        self._index = {}
        self._count = 0
        self.disabled = False
        self.retained_bytes = 0

    def _disable(self):
        self.clear()
        self.disabled = True

    def route(self, query, routing, *, eligible=True, itinerary=None):
        prices = routing["prices"]
        if self.disabled or not prices:
            return None
        self._count += len(prices)
        common = deepcopy(query)
        source = common.pop("resourceType")
        if (self._count > MAX_DAILY_QUOTES or source not in TOKENS
                or self._search is not None and common != self._search):
            return self._disable()
        self._search = common
        segment = _segment(routing, itinerary) if eligible and itinerary else None
        handles = [_handle(p.get("routeSearchToken")) if isinstance(p, dict) else None
                   for p in prices]
        remarks = [_handle(p.get("remarkId")) for p in prices if isinstance(p, dict)]
        self.retained_bytes += len(_key([common, segment, handles, remarks])) + 128 * len(prices)
        if self.retained_bytes > MAX_BYTES:
            return self._disable()
        self._conflicts.observe(source, routing, segment)
        self._remarks.update((source, r) for r in remarks if r)
        # Every handle is evidence of ownership, including excluded routes.
        # Only the first handle is eligible for submission, even after a collision.
        for token in handles:
            if not token:
                continue
            key = (source, token)
            owner = self._owners.setdefault(key, segment)
            if owner != segment:
                if owner and self._groups[owner].tokens.get(source) == token:
                    self._groups[owner].tokens[source] = None
                self._owners[key] = None
        if segment:
            tokens = self._groups[segment].tokens
            first = handles[0]
            tokens[source] = first if source not in tokens and self._owners.get((source, first)) == segment else None
        return segment

    def capture(self, segment, offer, price):
        """A missing segment still blocks resolution via its public summary."""
        if self.disabled:
            return
        row = FareOffer.model_validate(offer).model_dump(exclude_none=True)
        summary = row.copy()
        itinerary = summary.pop("itinerary", None)
        if not itinerary or _segment({}, itinerary) != segment:
            segment = None
        candidate = _Candidate(row, _handle(price.get("remarkId")))
        keys = {_key(row), _key(summary)}
        self.retained_bytes += 3 * len(_key(row)) + len(candidate.remark or "") + 512
        if self.retained_bytes > MAX_BYTES:
            return self._disable()
        for key in keys:
            self._index[key] = (segment, candidate) if segment and key not in self._index else None
        if segment:
            self._groups[segment].candidates.append(candidate)

    def captured(self, offer):
        return _key(offer) in self._index

    def resolve(self, offer):
        entry = self._index.get(_key(offer))
        return entry[0] if entry else None

    def _revoke_remark(self, remark):
        owner, previous = self._expanded[remark]
        if previous and previous.status in ("verified", "new"):
            self.revoked = True
            owner.status = "partial"
            for candidate in owner.candidates:
                if candidate.quote is previous:
                    candidate.status = "ambiguous"
                    if candidate.offer != previous.offer:
                        self.revoked_offers.append((candidate.offer, previous.offer))
                    candidate.quote = None
            previous.status = "ambiguous"
            previous.engine = None
            # Discard any inherited list facts and penalties.
            previous.original = {k: v for k, v in previous.original.items()
                                 if k in ("source", "price_minor")}
            previous.reconcile(None, "skipped")

    def _revoke_all_expanded(self):
        for remark in list(self._expanded):
            self._revoke_remark(remark)

    def _revoke_collisions(self, items):
        if not self._expanded:
            return
        if not isinstance(items, list) or len(items) > _MAX_SCAN_ITEMS:
            self._revoke_all_expanded()
            return
        try:
            for item in items:
                if isinstance(item, dict):
                    remark = _handle(item.get("remarkId"))
                    if remark and remark in self._expanded:
                        self._revoke_remark(remark)
        except (TypeError, ValueError, RecursionError, OverflowError):
            self._revoke_all_expanded()

    def _load(self, segment, post, *, allow_budget_retry=False):
        group = self._groups[segment]
        if group.status:
            if not (group.status == "skipped" and group.budget_blocked and allow_budget_retry):
                return group
            group.budget_blocked = False
        group.status = "failed"
        if segment in self._conflicts.segments:
            return group
        sources = {s for s, token in group.tokens.items() if token and token not in self._conflicts.tokens}
        if not sources or len(group.candidates) > MAX_QUOTES:
            return group
        payload = dict(self._search)
        payload.update({TOKENS[s]: group.tokens[s] for s in sources})
        try:
            items = post("prices", payload)
        except Exception as exc:
            if _unsent_budget_stop(exc):
                group.status = "skipped"
                group.budget_blocked = True
            raise
        if items is BUDGET_DEFERRED:
            group.status = "skipped"
            group.budget_blocked = True
            return group
        if items is None or items is NO_REQUEST:
            group.status = "skipped" if items is NO_REQUEST else "unavailable"
            return group
        if items is REQUEST_FAILED:
            return group
        if not isinstance(items, list) or len(items) > MAX_QUOTES:
            self._revoke_collisions(items)
            return group
        # Reserve space for each final sanitized projection before following
        # any penalties links. Do not truncate a response before counting IDs.
        try:
            size = len(json.dumps(items, default=str)) + 12288 * len(items)
        except (ValueError, TypeError, RecursionError, OverflowError):
            self._revoke_collisions(items)
            return group
        if size + self.retained_bytes > MAX_BYTES:
            self._revoke_collisions(items)
            return group
        self.retained_bytes += size
        counts = Counter(_handle(i.get("remarkId")) for i in items if isinstance(i, dict))
        index = defaultdict(list)
        for candidate in group.candidates:
            index[candidate.remark].append(candidate)
            source = candidate.offer["source"]
            if source in sources and candidate.remark:
                candidate.status = "missing" if self._unique(candidate) else "ambiguous"
        partial = len(sources) != len(group.tokens)
        for item in items:
            if not isinstance(item, dict):
                partial = True
                continue
            remark = _handle(item.get("remarkId"))
            candidates = index.get(remark, []) if remark else []
            # New prices IDs have no list owners. A later segment may
            # reveal a collision before either penalties request is made.
            count = counts[remark]
            if remark and remark in self._expanded:
                count += 1
                self._revoke_remark(remark)
            quote = self._match(item, remark, candidates, sources, count,
                                group.candidates[0].offer["itinerary"])
            if remark:
                self._expanded.setdefault(remark, (group, quote))
            if quote:
                group.quotes.append(quote)
            if not quote or quote.status not in ("verified", "new"):
                partial = True
        group.status = "partial" if partial else "ok"
        return group

    def _unique(self, candidate):
        return (self._remarks[candidate.offer["source"], candidate.remark] == 1
                and self._index.get(_key(candidate.offer)) is not None)

    def _match(self, item, remark, candidates, sources, count, itinerary):
        amount = scraper.parse_price(item.get("price"),
                                     to_minor=lambda p: legacy_price_minor(p, 2**63 - 1))
        valid = amount and _same_quote(item, {"price_minor": amount}) and _consistent_route(item, itinerary)
        source = item.get("resourceType")
        if "resourceType" not in item:
            if len(sources) == 1:
                source = next(iter(sources))
            elif remark and sum(self._remarks[s, remark] for s in TOKENS) == 1 and candidates:
                source = candidates[0].offer["source"]
        if not isinstance(source, str) or source not in sources:
            source = None
        candidate = candidates[0] if len(candidates) == 1 else None
        if not remark or remark in self._conflicts.remarks or count != 1 or len(candidates) > 1:
            status = "ambiguous"
        elif candidate:
            if not self._unique(candidate):
                status = "ambiguous"
            elif source != candidate.offer["source"] or not valid or not _same_quote(item, candidate.offer):
                status = "changed"
            else:
                status = "verified"
        elif any(self._remarks[s, remark] for s in TOKENS):
            status = "ambiguous"
        else:
            status = "new" if source else "unknown_source"
        for row in candidates:
            row.status = status
        if not valid:
            return None
        original = dict(price_minor=amount)
        if "priceWithTax" in item:
            original["tax_included"] = True
        if source:
            original["source"] = source
        engine = _handle(item.get("engineType")) if status in ("verified", "new") else None
        raw = item.get("farePenalties")
        try:
            terms = _terms(raw) if isinstance(raw, dict) else {}
        except ValueError:
            terms = {}
            engine = None
            status = "ambiguous"
            for row in candidates:
                row.status = status
        if status == "verified":
            original = candidate.offer
        quote = _Quote(status, original, terms, remark, engine, len(itinerary["legs"]))
        quote.reconcile(None, "skipped")
        if status == "verified":
            candidate.quote = quote
        return quote

    def detail(self, offer, post, *, penalties=True, allow_budget_retry=False):
        entry = self._index.get(_key(offer))
        if not entry:
            return None
        segment, candidate = entry
        self._load(segment, post, allow_budget_retry=allow_budget_retry)
        if not candidate.quote:
            return None
        if penalties:
            candidate.quote.enrich(post, allow_budget_retry=allow_budget_retry)
        result = deepcopy(candidate.quote.offer)
        if "itinerary" not in offer:
            result.pop("itinerary", None)
        return result

    def expand(self, offer, post, *, page=0, penalties=True, allow_budget_retry=False):
        if type(page) is not int or page < 0:
            raise ValueError("invalid page")
        segment = self.resolve(offer)
        group = self._load(segment, post, allow_budget_retry=allow_budget_retry) if segment else _Group(status="unmatched")
        quotes = group.quotes[3 * page:3 * page + 3]
        if penalties:
            for quote in quotes:
                quote.enrich(post, allow_budget_retry=allow_budget_retry)
        status = group.status
        if status == "ok" and any(q.status == "ambiguous" or q.offer.get("penalties_status") == "failed"
                                  for q in quotes):
            status = "partial"
        return deepcopy(dict(
            status=status, page=page, total=len(group.quotes), has_more=3 * (page + 1) < len(group.quotes),
            candidates=[dict(status=c.status, offer=c.offer) for c in group.candidates],
            quotes=[dict(status=q.status, offer=q.offer) for q in quotes],
        ))
