"""Opt-in list parsing, using only locally generated responses."""

from io import BytesIO
import json
from unittest.mock import Mock

import pytest
import requests

import scraper
from backend.catalog import validate_catalog
from backend.maintenance import legacy_price_minor
from v3_tests.test_detail import DAY, response
from v3_tests.test_itinerary import nonstop
from v3_tests.test_scoped_collection import TASK, connecting, direct


@pytest.fixture
def post(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(requests, "post", fake)
    return fake


def query(post, routes, *, source="Ct", enabled=True, metadata=None, **kwargs):
    post.return_value = response(routes)
    if metadata:
        post.return_value.json.return_value["data"].update(metadata)
    return scraper.query_detail(
        DAY, source, origin="BKI", destination="TPE",
        to_minor=lambda n: legacy_price_minor(n, 2**63 - 1), collect_catalog=enabled, **kwargs,
    )


@pytest.mark.parametrize("scope", [None, "direct", "connecting", "all"])
def test_catalog_includes_all_kinds_once_and_preserves_matching(post, scope):
    stop = dict(sectors=[dict(nonstop(), stopList=[dict(secret="private")])], prices=[dict(price=4099)])
    routes = [direct(), connecting(0), connecting(1), stop]
    routes[0]["prices"].append(dict(routes[0]["prices"][0], remarkId="private2"))
    match = Mock(disabled=False)
    original = query(post, routes, enabled=False, matching=match, fare_scope=scope)
    assert not hasattr(original, "catalog")
    calls = match.mock_calls
    match.reset_mock()
    actual = query(post, routes, matching=match, fare_scope=scope)
    assert post.call_count == 2 and calls == match.mock_calls
    assert actual == original and actual.offers == original.offers
    assert len(actual.offers) <= 3 and not actual.causes
    assert getattr(actual, "other_scopes", None) == getattr(original, "other_scopes", None)
    assert not actual.catalog["truncated"] and "private" not in str(actual.catalog)
    offers = actual.catalog["offers"]
    assert [item["itinerary"]["kind"] for item in offers] == [
        "connecting", "connecting", "direct", "direct", "stopover", "direct", "direct",
    ]
    assert [item["refundable"] for item in offers[2:4]] == [False, True]
    assert len(offers[0]["itinerary"]["legs"]) == 2 and "flight" not in offers[0]
    spec = TASK.model_copy(update={"retain_connecting": bool(scope), "direct_only": scope == "direct"})
    assert validate_catalog(actual.catalog, "Ct", spec, DAY.isoformat()) == actual.catalog
    for route in routes:
        route["prices"].reverse()
    other = query(post, routes[::-1], fare_scope=scope)
    assert other.catalog == actual.catalog
    actual.offers[0]["condition_status"] = "skipped"
    assert "condition_status" not in str(actual.catalog)


def test_dedicated_direct_preserves_filter_and_matching_budget(post):
    route = direct()
    route["prices"] = [dict(price=100 + i) for i in range(8)]
    match = Mock(disabled=False)
    result = query(post, [route, connecting(0)], direct_only=True, matching=match)
    assert post.call_count == 1 and post.call_args.kwargs["json"]["data"]["isDirectFlight"]
    assert match.capture.call_count == len(result.offers) == 3
    assert len(result.catalog["offers"]) == 8
    assert all(item["itinerary"]["kind"] == "direct" for item in result.catalog["offers"])


@pytest.mark.parametrize("scope", [None, "direct"])
def test_late_low_price_and_duplicates_at_cap(post, scope):
    route = direct()
    route["prices"] = [dict(price=n) for n in range(2, 502)] + [dict(price=501, remarkId="private")]
    full = query(post, [route], fare_scope=scope)
    assert len(full.catalog["offers"]) == 500 and not full.catalog["truncated"] and not full.causes
    route["prices"].append(dict(price=1))
    capped = query(post, [route], fare_scope=scope)
    assert capped[1] == 100 and capped.causes and not capped.partial_candidates
    assert capped.catalog["truncated"]
    assert [o["price_minor"] for o in capped.catalog["offers"]] == list(range(100, 50100, 100))
    if scope:
        assert not any(r["complete"] for r in capped.other_scopes.values())
        assert all(r["issues"] == {"truncated": 1} for r in capped.diagnostic["coverage"].values())
    route["prices"].reverse()
    assert query(post, [route], fare_scope=scope).catalog == capped.catalog


def test_preserves_scope_gap_and_empty_catalog(post):
    result = query(post, [connecting(0)], fare_scope="direct")
    assert result == (True, None, None) and not result.causes and not result.offers
    assert result.catalog["offers"][0]["itinerary"]["kind"] == "connecting"
    empty = query(post, None)
    assert empty == (True, None, None) and empty.catalog == {"offers": [], "truncated": False}


@pytest.mark.parametrize("scope", [None, "direct"])
@pytest.mark.parametrize("metadata,recoverable", [
    ({"hasMore": True}, True), ({"page": 3, "offset": 1}, False),
])
def test_pagination_evidence_is_not_reclassified(post, scope, metadata, recoverable):
    result = query(post, [direct()], fare_scope=scope, metadata=metadata)
    assert result.catalog["truncated"] and len(result.catalog["offers"]) == 4
    assert result.causes and result.partial_candidates is recoverable


def test_partial_candidates_filter_invalid_and_redact_unstructured_rows(post):
    routes = [dict(prices=[
        dict(price=99, currency="USD"), dict(price="invalid"), dict(price="123.45", remarkId="private"),
    ], flightNo="XX234", token="private"), dict(
        prices=[dict(price=1)], departureTime="2030-01-02T00:00:00",
    )]
    result = query(post, routes, source="EzTravel")
    assert result.causes and not result.partial_candidates
    assert result.catalog == dict(truncated=False, offers=[
        dict(price_minor=12345, source="EzTravel", flight={"flight_number": "XX234"}),
    ])
    cli = scraper.query_detail(DAY, "Ct", origin="BKI", destination="TPE", collect_catalog=True)
    assert not hasattr(cli, "catalog") and not cli.offers


@pytest.mark.parametrize("routes", [
    [dict(prices=[])] * 5001,
    [dict(prices=[dict(price=1)] * 12501)] * 2,
])
def test_excessive_list_counts_fail_closed_before_matching(post, routes):
    match = Mock(disabled=False)
    result = query(post, routes, matching=match)
    assert post.call_count == 1 and not match.mock_calls
    assert result == (False, None, "invalid_response")
    assert result.catalog == dict(offers=[], truncated=True)


def test_stream_size_guard_and_decimal_precision(post, monkeypatch):
    payload = json.dumps(dict(head=dict(code=0), data=dict(routings=[
        dict(prices=[dict(price=1234.01)]),
    ]))).encode()
    monkeypatch.setattr(scraper, "_MAX_LIST_BYTES", len(payload))
    for extra in (b"", b" "):
        reply = requests.Response()
        reply.status_code = 200
        reply.raw = BytesIO(payload + extra)
        post.return_value = reply
        result = scraper.query_detail(
            DAY, "Ct", origin="BKI", destination="TPE", collect_catalog=True,
            to_minor=lambda n: legacy_price_minor(n, 2**63 - 1),
        )
        if extra:
            assert result == (False, None, "invalid_response")
            assert result.catalog == {"offers": [], "truncated": True}
        else:
            assert result.catalog == {"offers": [dict(source="Ct", price_minor=123401)], "truncated": False}
    assert post.call_count == 2


def test_cutoff_ties_use_public_terms_instead_of_supplier_order(post):
    prices = [dict(price=42, freeBaggage=i % 100, baggageKg=i // 100 + 1) for i in range(502)]
    first = query(post, [dict(prices=prices)])
    second = query(post, [dict(prices=prices[::-1])])
    assert first.offers != second.offers
    assert first.catalog == second.catalog
    assert first.catalog["truncated"] and len(first.catalog["offers"]) == 500


def test_oversized_stream_stops_consumption_and_closes(post, monkeypatch):
    def chunks(chunk_size):
        yield b"123456"
        yield b"789"
        pytest.fail("consumed stream past limit")

    monkeypatch.setattr(scraper, "_MAX_LIST_BYTES", 8)
    reply = requests.Response()
    reply.status_code = 200
    reply.iter_content = chunks
    reply.close = Mock()
    post.return_value = reply
    result = scraper.query_detail(
        DAY, "Ct", origin="BKI", destination="TPE", collect_catalog=True, to_minor=lambda n: n * 100,
    )
    reply.close.assert_called_once()
    assert result == (False, None, "invalid_response")
    assert result.catalog == {"offers": [], "truncated": True}


def test_deadline_stops_trickling_stream_and_closes(post, monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr(scraper.time, "monotonic", now)

    def trickle(size, *, decode_content):
        assert decode_content
        now.return_value += 1
        if now.return_value > 2:
            pytest.fail("continued reading after deadline")
        return b" "

    reply = requests.Response()
    reply.status_code = 200
    reply.raw = Mock(read1=Mock(side_effect=trickle))
    reply.close = Mock()
    post.return_value = reply
    result = scraper.query_detail(
        DAY, "Ct", origin="BKI", destination="TPE", collect_catalog=True,
        to_minor=lambda n: n * 100, deadline=2,
    )
    assert reply.raw.read1.call_count == 2
    reply.close.assert_called_once()
    assert result.deadline_timed_out and not result[0] and not hasattr(result, "catalog")


@pytest.mark.parametrize("fields", [b'"price":2,"price":3', b'"price":2,"hidden":NaN'])
def test_stream_rejects_ambiguous_json(post, fields):
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = BytesIO(b'{"head":{"code":0},"data":{"routings":[{"prices":[{' + fields + b'}]}]}}')
    post.return_value = reply
    result = scraper.query_detail(
        DAY, "Ct", origin="BKI", destination="TPE", collect_catalog=True, to_minor=lambda n: n * 100,
    )
    assert result == (False, None, "invalid_response") and not hasattr(result, "catalog")


@pytest.mark.parametrize("damage", ["endpoint", "day", "header", "connection"])
def test_unscoped_contradictory_routes_do_not_become_legacy_prices(post, damage):
    bad = connecting(1)
    if damage == "endpoint":
        bad = direct()
        bad["sectors"][0].update(departureCityCode="KUL", departureAirportCode="KUL")
    elif damage == "day":
        bad["sectors"][0].update(goTime="2030-01-02 21:00", departureDate="2030-01-02")
    elif damage == "header":
        bad = dict(departureCityCode="KUL", departureAirportCode="KUL")
    else:
        bad["sectors"][1].update(transferStayMinutes=42)
    bad["prices"] = [dict(price=1)]
    for routes in ([bad, direct()], [direct(), bad]):
        result = query(post, routes)
        assert result[1] == 408200 and result.causes and not result.partial_candidates
        assert len(result.catalog["offers"]) == 4
        assert result.catalog["offers"][0]["price_minor"] == 408200
    assert query(post, [bad]) == (False, None, "invalid_response")


@pytest.mark.parametrize("unknown", [
    dict(prices=[dict(price=4)]),
    dict(isDirectFlight=True, departureTime="2030-01-01T24:00:00", prices=[dict(price=4)]),
    dict(isDirectFlight=True, departureTime="2030-01-02T00:00:00", prices=[dict(price=4)]),
])
def test_missing_direct_proof_never_hides_later_candidates(post, unknown):
    cheaper = dict(sectors=[nonstop()], prices=[dict(price=10)])
    routes = [direct(), unknown, cheaper]
    result = query(post, routes, direct_only=True)
    assert result == (False, None, "invalid_response") and not result.offers
    assert result.catalog["truncated"] and len(result.catalog["offers"]) == 5
    assert result.catalog["offers"][0]["price_minor"] == 1000
    spec = TASK.model_copy(update={"retain_connecting": False})
    assert validate_catalog(result.catalog, "Ct", spec, DAY.isoformat()) == result.catalog
    assert query(post, routes[::-1], direct_only=True).catalog == result.catalog
    assert query(post, [unknown, direct(), cheaper], direct_only=True).catalog == result.catalog
