"""Bounded, sanitized list-response candidates, independent of alert rankings."""

import json
import re
from datetime import datetime

from .contracts import FareOffer, validate_scope

MAX_CATALOG_OFFERS = 500
MAX_CATALOG_BYTES = 4 * 1024 * 1024
MAX_OFFER_BYTES = 8192


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def validate_catalog(value, source, spec, day):
    """Validate every candidate; never silently discard invalid or oversized data."""
    if (spec.mode != 'detail' or source not in spec.sources
            or not isinstance(value, dict) or value.keys() != {'offers', 'truncated'}
            or type(value['truncated']) is not bool or not isinstance(value['offers'], list)
            or len(value['offers']) > MAX_CATALOG_OFFERS):
        raise ValueError('invalid catalog')
    rows = {}
    total = 0
    for item in value['offers']:
        row = FareOffer.model_validate(item).model_dump(exclude_none=True)
        if row['source'] != source:
            raise ValueError('inconsistent catalog source')
        flight = row.get('flight', {})
        for key, pattern in (('airline', r'[A-Z0-9]{2,3}'),
                             ('flight_number', r'(?:[A-Z0-9]{2,3})?[0-9]{1,4}[A-Z]?')):
            if key in flight and not re.fullmatch(pattern, flight[key]):
                raise ValueError('invalid flight identifier')
        for key in ('departure', 'arrival'):
            if key in flight:
                try:
                    parsed = datetime.fromisoformat(flight[key])
                    if parsed.isoformat() != flight[key]:
                        raise ValueError('noncanonical flight time')
                except ValueError as exc:
                    raise ValueError('invalid flight time') from exc
        if flight.get('departure') and flight['departure'][:10] != day:
            raise ValueError('inconsistent catalog date')
        if spec.retain_connecting and not row.get('itinerary'):
            raise ValueError('scoped catalog requires itinerary evidence')
        if 'itinerary' in row:
            scope = 'all' if spec.retain_connecting else spec.fare_scope
            validate_scope(scope, {'status': 'price', 'complete': True,
                                   'price_minor': row['price_minor'], 'flight': row.get('flight'),
                                   'offers': [row]}, source, spec, day)
        encoded = _json(row)
        size = len(encoded.encode('utf-8'))
        total += size
        if size > MAX_OFFER_BYTES or total > MAX_CATALOG_BYTES:
            raise ValueError('catalog too large')
        rows[encoded] = row
    return {'offers': sorted(rows.values(), key=lambda row: (row['price_minor'], _json(row))),
            'truncated': value['truncated']}


def _check_ranking(row, candidates, cutoff, *, legacy):
    """Compare summary identities and prices, allowing supplier-order ties."""
    # Dedicated all-flight summaries can collapse several routes to the same
    # public offer. The catalog additionally distinguishes their verified legs.
    summary = row.get('offers') or []
    collapsed = legacy and not any('itinerary' in item for item in summary)
    if collapsed:
        distinct = {}
        for offer in candidates:
            label = {k: v for k, v in offer.items() if k != 'itinerary'}
            distinct[_json(label)] = label
        candidates = list(distinct.values())

    elif legacy:
        # In a structured all-flight summary a verified route takes the
        # place of its bare public alias. Keep all distinct verified legs
        # and leave the exact catalog (including the alias) untouched.
        verified = {
            _json({k: v for k, v in item.items() if k != 'itinerary'})
            for item in candidates if 'itinerary' in item
        }
        candidates = [
            item for item in candidates
            if 'itinerary' in item or _json(item) not in verified
        ]

    amounts = [item['price_minor'] for item in summary] or [row['price_minor']]
    for index, amount in enumerate(amounts):
        # At the global cap, an entire narrower ranking may be displaced.
        # Ties use different orderings in summaries and catalog entries.
        if index < len(candidates):
            if amount != candidates[index]['price_minor']:
                raise ValueError('inconsistent catalog price')
        elif cutoff is None or amount < cutoff['price_minor']:
            raise ValueError('missing catalog price')
        if cutoff is not None and amount >= cutoff['price_minor']:
            # A displaced tied row must sort after the final retained key.
            # Legacy summaries without legs cannot reconstruct that key.
            if (amount > cutoff['price_minor'] or collapsed or not summary
                    or _json(summary[index]) > _json(cutoff)):
                continue
        if summary and summary[index] not in candidates:
            raise ValueError('missing catalog offer')
        if not summary and row.get('flight') and not any(
            item['price_minor'] == amount and item.get('flight') == row['flight']
            for item in candidates
        ):
            raise ValueError('inconsistent catalog flight')


def validate_observation_catalog(value, source, spec, day, projections, *, coverage=None):
    """Check a catalog against the validated projections from its one list request."""
    catalog = validate_catalog(value, source, spec, day)
    offers, truncated = catalog['offers'], catalog['truncated']
    cutoff = offers[-1] if truncated and len(offers) == MAX_CATALOG_OFFERS else None
    paginated = False
    if coverage is not None:
        valid = {scope: facts['offers'] - facts['affected_offers'] for scope, facts in coverage.items()}
        # A missing supplier page blocks all projections. The independent
        # storage cap only limits history after every price was ranked.
        if valid['all'] <= MAX_CATALOG_OFFERS:
            cutoff = None
        paginated = 'truncated' in coverage['all']['issues']
        if truncated != (paginated or cutoff is not None):
            raise ValueError('inconsistent catalog coverage')
        # Stopovers have no separate ranking. Only valid classified quotes
        # contribute, since unknown routes affect all three scope counts.
        stopovers = valid['all'] - valid['direct'] - valid['connecting']
        retained = sum(item['itinerary']['kind'] == 'stopover' for item in offers)
        if retained > stopovers or (stopovers and not retained and cutoff is None):
            raise ValueError('inconsistent catalog stopover coverage')
    for scope, row in projections.items():
        candidates = offers
        if spec.retain_connecting and scope != 'all':
            candidates = [item for item in offers if item['itinerary']['kind'] == scope]
        if coverage is not None and len(candidates) > valid[scope]:
            raise ValueError('inconsistent catalog coverage')
        status = row['status']
        if paginated and (row['complete'] or status == 'scope_gap'):
            raise ValueError('truncated catalog cannot prove coverage')
        if truncated and cutoff is None and (row['complete'] or status == 'scope_gap'):
            raise ValueError('truncated catalog cannot prove coverage')
        if status == 'price':
            _check_ranking(row, candidates, cutoff, legacy=not spec.retain_connecting and scope == 'all')
        elif status in ('scope_gap', 'sold_out'):
            if candidates:
                raise ValueError('unexpected catalog offers')
        elif status != 'error' or row['complete']:
            raise ValueError('invalid catalog observation')
    return catalog


def catalog_rows(observation_id, catalog):
    """Encode validated list facts independently of mutable summary enrichment."""
    entries = [
        dict(observation_id=observation_id, ordinal=index, price_minor=item['price_minor'],
             kind=item.get('itinerary', {}).get('kind', 'unknown'), payload=_json(item).encode('utf-8'))
        for index, item in enumerate(catalog['offers'])
    ]
    header = dict(observation_id=observation_id, offer_count=len(entries),
                  detail_bytes=sum(len(entry['payload']) for entry in entries),
                  truncated=catalog['truncated'], pruned=False)
    return header, entries


def matches_original(offer, candidate):
    # Same additive fields as observations._enrich_offers.
    conditions = {
        "checked_baggage",
        "baggage_kg",
        "refundable",
        "change_fee_minor",
        "condition_status",
        "baggage_evidence",
        "penalties_status",
        "change_currency",
        "baggage",
        "penalties",
        "refund_tag",
        "change_tag",
    }
    if offer.keys() - candidate.keys() - conditions:
        return False
    return all(offer.get(key) == value for key, value in candidate.items())
