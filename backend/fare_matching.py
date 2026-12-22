"""One search day's temporary joins. No upstream handles enter observations."""

from collections import Counter, defaultdict
from datetime import datetime
import json
from operator import itemgetter

import scraper
from .conditions import bounded_terms, merge_conditions
from .maintenance import legacy_price_minor


# Beyond this bound we cannot safely retain all joins and detect collisions.
MAX_DAILY_QUOTES = 2048
MAX_QUOTES = 500
_MAX_SCAN_ITEMS = 100_000
REQUEST_FAILED = object()
NO_REQUEST = object()
BUDGET_DEFERRED = object()


def select_offers(offers, targets=()):
    """Pick up to 3 offers, prioritizing triggered eligible (source, price_minor) winners."""
    ranked = sorted(offers, key=itemgetter("price_minor", "source"))
    if not targets:
        return ranked[:3]
    wanted = set(targets)
    selected = []
    seen_ids = set()
    matched = set()
    for offer in ranked:
        key = (offer.get("source"), offer.get("price_minor"))
        if key in wanted and key not in matched:
            matched.add(key)
            selected.append(offer)
            seen_ids.add(id(offer))
            if len(selected) >= 3:
                return selected
    for offer in ranked:
        if len(selected) >= 3:
            break
        if id(offer) not in seen_ids:
            selected.append(offer)
            seen_ids.add(id(offer))
    return selected


def _handle(value):
    return value if (
        isinstance(value, str) and 0 < len(value) <= 8192
        and value.isascii() and value.isprintable() and not any(c.isspace() for c in value)
    ) else None


def _segment(routing, itinerary=None):
    if itinerary is not None:
        # A token identifies the whole route. Never join itineraries on just
        # the first leg, and never expand an unidentifiable connection.
        legs = itinerary["legs"]
        if not legs or any(not leg.get("flight_number") for leg in legs):
            return None
        return tuple(tuple(sorted(leg.items())) for leg in legs)
    flight = scraper._flight_info(routing)
    if not flight or not all(flight.get(k) for k in ("flight_number", "departure", "arrival")):
        return None
    legs = routing.get("sectors") or routing.get("segments")
    leg = legs[0] if legs else routing
    endpoints = []
    for key in ("departureAirportCode", "arrivalAirportCode"):
        airport = leg.get(key, routing.get(key))
        if not _handle(airport) or routing.get(key, airport) != airport:
            return None
        endpoints.append(airport)
    return (*endpoints, flight.get("airline"), flight["flight_number"],
            flight["departure"], flight["arrival"])


def _consistent_route(item, itinerary):
    """A prices row may omit the route, but explicit claims must agree."""
    first, last = itinerary["legs"][0], itinerary["legs"][-1]
    if item.get("itinerary", itinerary) != itinerary:
        return False
    if "sectors" in item or "segments" in item:
        actual = scraper.classify_itinerary(item, first["departure_city"], last["arrival_city"],
                                            first["departure"][:10])
        if actual != itinerary:
            return False
    else:
        # Mirror classify_itinerary's header checks against the verified list legs.
        legs = itinerary["legs"]
        stops = sum(leg["stop_count"] for leg in legs)
        if "isDirectFlight" in item and item["isDirectFlight"] is not (itinerary["kind"] == "direct"):
            return False
        for key, expected in (
            ("stopCount", stops), ("transitType", int(len(legs) > 1)),
            ("transferStayMinutes", sum(leg.get("transfer_minutes", 0) for leg in legs)),
        ):
            if key in item and (type(item[key]) is not int or item[key] != expected):
                return False
        if "stopList" in item and (not isinstance(item["stopList"], list) or len(item["stopList"]) != stops):
            return False
    for key, expected in (
        ("flightNo", first.get("flight_number")), ("airlineCode", first.get("airline")),
        ("departureAirportCode", first["departure_airport"]), ("arrivalAirportCode", last["arrival_airport"]),
        ("departureCityCode", first["departure_city"]), ("arrivalCityCode", last["arrival_city"]),
    ):
        if key in item and item[key] != expected:
            return False
    for prefix, leg in (("departure", first), ("arrival", last)):
        if not scraper._itinerary_times_match(item, prefix, datetime.fromisoformat(leg[prefix]), header=True):
            return False
    return True


def _matches_segment(item, segment, query, offer):
    itinerary = offer.get("itinerary")
    if itinerary:
        return _segment({}, itinerary) == segment and _consistent_route(item, itinerary)
    if len(segment) != 6:
        return False
    # Legacy flat routes establish endpoints and local times. Only a verified
    # direct search establishes topology. Never infer legs from a flat label.
    if any(key in item for key in ("itinerary", "sectors", "segments")):
        return False
    if query.get("isDirectFlight") is not True and any(key in item for key in (
        "isDirectFlight", "stopCount", "transitType", "transferStayMinutes", "stopList"
    )):
        return False
    origin, destination, airline, number, departure, arrival = segment
    leg = dict(departure_airport=origin, arrival_airport=destination,
               departure_city=query.get("fromCityCode"), arrival_city=query.get("toCityCode"),
               departure=departure, arrival=arrival, airline=airline, flight_number=number,
               stop_count=0)
    return _consistent_route(item, {"kind": "direct", "legs": [leg]})


def _key(offer):
    return json.dumps(offer, sort_keys=True)


def _same_quote(item, offer):
    if scraper._price_entry_currency_status(item) != "domestic":
        return False
    for field in ("price", "priceWithTax"):
        if field == "priceWithTax" and not offer.get("tax_included") and field not in item:
            continue
        amount = scraper.parse_price(
            item.get(field), to_minor=lambda price: legacy_price_minor(price, 2**63 - 1)
        )
        if amount != offer["price_minor"]:
            return False
    return True


class _SourceConflicts:
    """A contradictory list route cannot establish ownership under either source."""

    def __init__(self):
        self.segments = set()
        self.tokens = set()
        self.remarks = set()

    def observe(self, source, routing, segment):
        prices = routing["prices"]
        if routing.get("resourceType", source) == source and all(
            p.get("resourceType", source) == source for p in prices if isinstance(p, dict)
        ):
            return
        if segment:
            self.segments.add(segment)
        for price in prices:
            if isinstance(price, dict):
                self.tokens.add(_handle(price.get("routeSearchToken")))
                self.remarks.add(_handle(price.get("remarkId")))


class _SummaryPrices:
    """Only the three selected list IDs can acquire terms in a consume-once join."""

    def __init__(self, groups):
        self.owners = defaultdict(set)
        self.projections = defaultdict(list)
        self.prices_blocked = False
        for (segment, _), selected in groups.items():
            for remark in selected:
                self.owners[remark].add(segment)

    def track_legacy(self, remark, original, offer):
        self.projections[remark].append((original, offer))

    def _revoke(self, remark):
        self.owners.pop(remark)
        for original, offer in self.projections.pop(remark, ()):
            offer.clear()
            offer.update(original, condition_status="unmatched")

    def block_prices(self):
        self.prices_blocked = True
        for remark in list(self.owners):
            self._revoke(remark)

    def observe_legacy(self, items, segment, matches_route):
        # Mixed-source replies may repeat IDs on the same flight. A shared
        # list ID can retain flight-specific evidence on its listed routes,
        # never when an unrelated route also returns it.
        if not isinstance(items, list) or len(items) > _MAX_SCAN_ITEMS:
            return self.block_prices()
        seen = set()
        for item in items:
            remark = _handle(item.get("remarkId")) if isinstance(item, dict) else None
            if remark not in self.owners:
                continue
            if (len(items) > MAX_QUOTES or remark in seen
                    or segment not in self.owners[remark] or not matches_route(item)):
                self._revoke(remark)
            seen.add(remark)
        return self.owners.keys() if len(items) <= MAX_QUOTES else None


class FareMatching:
    """Group a single day by concrete flight; resolve a quote only via unique IDs."""

    def __init__(self):
        self.clear()

    def clear(self):
        self._search = None
        self._conflicts = _SourceConflicts()
        self._tokens = defaultdict(dict)
        self._remarks = defaultdict(Counter)
        self._token_segments = {}
        self._source_remarks = Counter()
        self._quote_count = 0
        self.disabled = False
        self._legacy_only = False
        self._legacy_keys = set()
        self._itineraries = {}
        self._matches = {}

    @property
    def legacy_only(self):
        return self._legacy_only

    def is_legacy_offer(self, offer):
        return _key(offer) in self._legacy_keys

    def route(self, query, routing, *, eligible=True, itinerary=None):
        prices = routing["prices"]
        self._quote_count += len(prices)
        if self.disabled or self._quote_count > MAX_DAILY_QUOTES:
            self.clear()
            self.disabled = True
            return None
        common = dict(query)
        source = common.pop("resourceType")
        if self._search is None:
            self._search = common
        elif common != self._search:
            return None
        # The penalties endpoint has no flight identifier. Even an excluded
        # or unidentifiable flight can make its request ambiguous.
        remarks = [_handle(p.get("remarkId")) for p in prices if isinstance(p, dict)]
        self._source_remarks.update((source, remark) for remark in remarks if remark)
        segment = _segment(routing, itinerary)
        self._conflicts.observe(source, routing, segment)
        first = prices[0]
        token = _handle(first.get("routeSearchToken")) if isinstance(first, dict) else None
        if token:
            owner = self._token_segments.setdefault((source, token), segment)
            if owner != segment:
                if owner is not None:
                    self._tokens[owner][source] = None
                token = None
        if not eligible or segment is None:
            return None
        tokens = self._tokens[segment]
        tokens[source] = token if source not in tokens else None
        # Include non-winners too. A collision anywhere in this segment
        # makes the source ambiguous even when only one quote ranked.
        self._remarks[segment].update((source, remark) for remark in remarks)
        return segment

    def capture(self, segment, offer, price, *, itinerary=None):
        if self.disabled:
            return
        key = _key(offer)
        # Distinct hidden identities may collapse to one publicly displayed offer.
        if key not in self._matches and segment:
            self._matches[key] = (segment, _handle(price.get("remarkId")))
            if itinerary is None and not isinstance(segment[0], tuple):
                self._legacy_keys.add(key)
            elif itinerary is not None:
                self._itineraries[key] = itinerary
        else:
            self._matches[key] = None
            self._legacy_keys.discard(key)
            self._itineraries.pop(key, None)

    def _conflicted(self, segment, source, remark):
        return (segment in self._conflicts.segments or remark in self._conflicts.remarks
                or self._tokens[segment].get(source) in self._conflicts.tokens)

    def compact(self, rows, *, legacy_only=False):
        """Drop unrelated handles, keeping original collision counts even for hidden offers."""
        # PendingFares may compact a mixed day again before deferring it.
        legacy_only = legacy_only or self._legacy_only
        keys = {
            _key(o): o["source"]
            for row in rows.values()
            for o in row.get("offers") or []
            if not legacy_only or _key(o) in self._legacy_keys
        }
        self._legacy_only = legacy_only
        self._matches = {k: v for k, v in self._matches.items() if k in keys}
        self._legacy_keys &= self._matches.keys()
        tokens = defaultdict(dict)
        remarks = defaultdict(Counter)
        counts = Counter()
        for key, match in self._matches.items():
            if match:
                segment, remark = match
                if self._conflicted(segment, keys[key], remark):
                    self._matches[key] = None
                    self._legacy_keys.discard(key)
                    continue
                tokens[segment] = self._tokens[segment]
                pair = (keys[key], remark)
                remarks[segment][pair] = self._remarks[segment][pair]
                counts[pair] = self._source_remarks[pair]
        self._tokens, self._remarks, self._source_remarks = tokens, remarks, counts
        self._itineraries = {k: v for k, v in self._itineraries.items() if self._matches.get(k)}
        self._token_segments.clear()
        self._conflicts = _SourceConflicts()

    def enrich(self, rows, post, *, penalties=True, targets=(), only=None, expansion=None):
        """Enrich selected offers in place. A stop retains all earlier evidence."""
        try:
            offers = [
                item for row in rows.values()
                if row["status"] == "price" and row["complete"]
                for item in row.get("offers", ())
            ]
            if only is not None:
                allowed_ids = {id(item) for item in offers}
                chosen = [item for item in only if id(item) in allowed_ids]
            else:
                chosen = select_offers(offers, targets)
            if self._legacy_only:
                chosen = [item for item in chosen if _key(item) in self._legacy_keys]
            groups = defaultdict(dict)
            itineraries = {}
            for offer in chosen:
                if "condition_status" in offer:
                    continue
                key = _key(offer)
                match = self._matches.get(key)
                offer["condition_status"] = "unmatched" if key in self._matches else "skipped"
                if not match:
                    continue
                segment, remark = match
                if self._conflicted(segment, offer["source"], remark):
                    continue
                if (remark and self._remarks[segment][offer["source"], remark] == 1
                        and self._tokens[segment].get(offer["source"])):
                    offer["condition_status"] = "skipped"
                    groups[segment, offer["source"]][remark] = offer
                    if key in self._itineraries:
                        itineraries[id(offer)] = self._itineraries[key]
            prices = expansion if expansion is not None else _SummaryPrices(groups)
            # Only selected supplier/flight identities can retain extra evidence.
            evidence = {
                (segment, source, remark): (offer, {})
                for (segment, source), selected in groups.items()
                for remark, offer in selected.items()
            }
            for (segment, source), selected in groups.items():
                self._enrich_segment(segment, source, selected, post, penalties, itineraries, prices, evidence)
        finally:
            self.clear()

    def _enrich_segment(self, segment, source, selected, post, fetch_penalties, itineraries, prices, evidence):
        # A mixed response may include extra quotes from the other source
        # with the same ID and price. Send exactly one source token per
        # group, bounded by the three selected offers.
        data = dict(self._search)
        field = {"Ct": "ctripToken", "EzTravel": "eztravelToken"}[source]
        data[field] = self._tokens[segment][source]
        if prices.prices_blocked:
            return
        for offer in selected.values():
            offer["condition_status"] = "failed"
        try:
            result = post("prices", data)
        except Exception as exc:
            if getattr(exc, "unscannable_prices", False):
                prices.block_prices()
            raise
        if result in (NO_REQUEST, BUDGET_DEFERRED) or result is None:
            for offer in selected.values():
                offer["condition_status"] = "skipped" if result in (NO_REQUEST, BUDGET_DEFERRED) else "unavailable"
            return
        if result is REQUEST_FAILED:
            return
        # Every member of this group has the same route. Check extra prices
        # rows against it too, before accepting IDs for any supplier.
        sample = next(iter(selected.values()))
        group_probe = {"itinerary": itineraries.get(id(sample), sample.get("itinerary"))}

        def matches_route(item):
            if not _matches_segment(item, segment, self._search, group_probe):
                return False
            supplier = item.get("resourceType", source)
            if supplier not in ("Ct", "EzTravel"):
                return False
            key = segment, supplier, _handle(item.get("remarkId"))
            if key not in evidence:
                return True
            listed, previous = evidence[key]
            if not _same_quote(item, listed):
                return False
            raw = item.get("farePenalties")
            if isinstance(raw, dict):
                try:
                    terms = bounded_terms(raw)
                except ValueError:
                    return False
                # Different representations of the same benefit cannot safely
                # corroborate one another by comparing only common field names.
                for fields in ({"baggageTag", "baggageFormats"}, {"refundTag", "penaltyFormat"}, {"rebookTag", "penaltyFormat"}):
                    old, new = previous.keys() & fields, terms.keys() & fields
                    if old and new and old != new:
                        return False
                if any(previous[k] != terms[k] for k in previous.keys() & terms.keys()):
                    return False
                previous.update(terms)
            return True

        eligible = prices.observe_legacy(result, segment, matches_route)
        if eligible is None:
            return
        matches = {}
        for item in result:
            if not isinstance(item, dict):
                continue
            remark = _handle(item.get("remarkId"))
            if remark in selected and remark in eligible:
                matches[remark] = item if remark not in matches else None
        # Direct-only collection verified each accepted legacy route. In an
        # unrestricted search a flat flight label alone proves no leg count.
        legacy_leg_count = 1 if self._search.get("isDirectFlight") is True else 0

        def reconcile(original, terms, penalties, status, leg_count):
            return merge_conditions(original, terms, penalties, penalties_status=status,
                                    legacy_leg_count=leg_count)

        pending = []
        for remark, offer in selected.items():
            item = matches.get(remark)
            itinerary = itineraries.get(id(offer))
            probe = offer if itinerary is None or "itinerary" in offer else dict(offer, itinerary=itinerary)
            if (not item or item.get("resourceType", source) != source or not _same_quote(item, offer)
                    or not _matches_segment(item, segment, self._search, probe)):
                offer["condition_status"] = "unmatched"
                continue
            raw_terms = item.get("farePenalties")
            if isinstance(raw_terms, dict):
                try:
                    terms = bounded_terms(raw_terms)
                except ValueError:
                    offer["condition_status"] = "unmatched"
                    continue
            else:
                terms = {}
            leg_count = len(itinerary["legs"]) if itinerary is not None else legacy_leg_count
            original = {k: v for k, v in offer.items() if k != "condition_status"}
            offer.update(reconcile(original, terms, None, "skipped", leg_count))
            prices.track_legacy(remark, original, offer)
            engine = _handle(item.get("engineType"))
            if fetch_penalties and engine and self._source_remarks[offer["source"], remark] == 1:
                pending.append((offer, original, remark, engine, terms, leg_count))
        for offer, original, remark, engine, terms, leg_count in pending:
            offer.update(reconcile(original, terms, None, "failed", leg_count))
            penalties = post("penalties", dict(
                remarkid=remark, engineType=engine, resourceType=offer["source"], scroll=True,
            ))
            # Reconcile both responses against the list, not the provisional
            # prices projection retained above in case of an early stop.
            if penalties in (NO_REQUEST, BUDGET_DEFERRED):
                status = "skipped"
            elif penalties is None or isinstance(penalties, dict) and not penalties:
                status = "unavailable"
            elif isinstance(penalties, dict):
                try:
                    penalties = bounded_terms(penalties)
                except ValueError:
                    penalties = None
                    status = "failed"
                else:
                    status = "provided"  # Validated against retained rules during reconciliation.
            else:
                status = "failed"
            merged = reconcile(original, terms, penalties, status, leg_count)
            offer.clear()
            offer.update(merged)
