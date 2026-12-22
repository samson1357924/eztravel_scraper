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


def query(post, routes, *, source="Ct", destination="TPE", enabled=True, metadata=None, **kwargs):
    post.return_value = response(routes)
    if metadata:
        post.return_value.json.return_value["data"].update(metadata)
    return scraper.query_detail(
        DAY, source, origin="BKI", destination=destination,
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
    match = Mock(disabled=False)
    original = query(post, [route], enabled=False, fare_scope=scope, matching=match)
    calls = match.mock_calls
    match.reset_mock()
    capped = query(post, [route], fare_scope=scope, matching=match)
    assert capped == original == (True, 100, None)
    assert not capped.causes and capped.partial_candidates == original.partial_candidates
    assert capped.offers == original.offers and match.mock_calls == calls
    assert capped.catalog["truncated"]
    assert [o["price_minor"] for o in capped.catalog["offers"]] == list(range(100, 50100, 100))
    if scope:
        assert capped.other_scopes == original.other_scopes
        assert capped.other_scopes["all"]["complete"]
        assert capped.other_scopes["connecting"]["status"] == "scope_gap"
        assert capped.diagnostic["coverage"] == original.diagnostic["coverage"]
    route["prices"].reverse()
    assert query(post, [route], fare_scope=scope).catalog == capped.catalog
    partial = query(post, [route], fare_scope=scope, metadata={"hasMore": True})
    assert partial.causes and partial.partial_candidates
    assert partial.catalog == capped.catalog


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


@pytest.mark.parametrize("damage", ["endpoint", "day", "header", "connection", "arrival", "stops"])
def test_unscoped_contradictory_routes_do_not_become_legacy_prices(post, damage):
    bad = connecting(1)
    if damage == "endpoint":
        bad = direct()
        bad["sectors"][0].update(departureCityCode="KUL", departureAirportCode="KUL")
    elif damage == "day":
        bad["sectors"][0].update(goTime="2030-01-02 21:00", departureDate="2030-01-02")
    elif damage == "header":
        bad = dict(departureCityCode="KUL", departureAirportCode="KUL")
    elif damage in ("arrival", "stops"):
        bad = direct()
        bad["sectors"][0].update({"arrivalDate": "2030-01-01"} if damage == "arrival" else {"stopCount": 2})
    else:
        bad["sectors"][1].update(transferStayMinutes=42)
    bad["prices"] = [dict(price=1)]
    for routes in ([bad, direct()], [direct(), bad]):
        original = query(post, routes, enabled=False)
        result = query(post, routes)
        assert result == original and result.offers == original.offers and original.causes == result.causes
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


@pytest.mark.parametrize("direct_only", [False, True])
@pytest.mark.parametrize("sector", [False, True])
def test_missing_optional_time_preserves_legacy_price(post, direct_only, sector):
    if sector:
        route = direct()
        del route["sectors"][0]["toTime"]
    else:
        route = dict(isDirectFlight=True, departureTime="12:34", arrivalTime="16:34")
    route["prices"] = [dict(price=99)]
    match = Mock(disabled=False)
    original = query(post, [route], enabled=False, direct_only=direct_only, matching=match)
    calls = match.mock_calls
    match.reset_mock()
    actual = query(post, [route], direct_only=direct_only, matching=match)
    assert actual == original == (True, 9900, None)
    assert actual.causes == original.causes == set()
    assert actual.offers == original.offers and actual.flight == original.flight
    assert match.mock_calls == calls and match.capture.call_count == 1
    assert actual.catalog == {"offers": original.offers, "truncated": False}
    assert "itinerary" not in actual.catalog["offers"][0]


@pytest.mark.parametrize("scope", [None, "direct"])
@pytest.mark.parametrize("step", ["classify_itinerary", "_fare_offer"])
def test_deadline_during_catalog_scan_aborts_without_partial_ranking(post, monkeypatch, scope, step):
    now = Mock(return_value=0)
    monkeypatch.setattr(scraper.time, "monotonic", now)
    original = getattr(scraper, step)

    def expire(*args, **kwargs):
        now.return_value = 2
        return original(*args, **kwargs)

    scan = Mock(side_effect=expire)
    monkeypatch.setattr(scraper, step, scan)
    result = query(post, [direct(), direct()], fare_scope=scope, deadline=2)
    assert scan.call_count == post.call_count == 1
    assert result.deadline_timed_out and not result[0] and not result.offers
    assert not hasattr(result, "catalog")


@pytest.mark.parametrize("routes", [None, []])
def test_scoped_empty_list_preserves_scope_gap(post, routes):
    result = query(post, routes, fare_scope="direct")
    assert result == (True, None, None) and not result.causes
    assert all(r["status"] == "scope_gap" for r in result.other_scopes.values())
    assert result.catalog == {"offers": [], "truncated": False}
    partial = query(post, routes, fare_scope="direct", metadata={"hasMore": True})
    assert not partial[0] and partial.causes and partial.catalog == {"offers": [], "truncated": True}


@pytest.mark.parametrize("key", ["segments", "sectors"])
def test_legacy_connection_missing_arrival_remains_eligible(post, key):
    legs = connecting(0)["sectors"]
    del legs[-1]["toTime"]
    route = {key: legs, "prices": [dict(price=42)]}
    original = query(post, [route], enabled=False)
    actual = query(post, [route])
    assert actual == original == (True, 4200, None)
    assert actual.causes == original.causes == set()
    assert actual.offers == original.offers == actual.catalog["offers"]
    assert "itinerary" not in actual.offers[0]
    legs[1]["arrivalCityCode"] = legs[1]["arrivalAirportCode"] = "NRT"
    assert query(post, [route], enabled=False) == query(post, [route]) == (False, None, "invalid_response")


def test_scoped_null_data_respects_pagination_outside_data(post):
    reply = response()
    reply.json.return_value["data"] = None
    post.side_effect = [reply, reply]
    clean = query(post, [], fare_scope="all")
    assert clean == (True, None, None) and not clean.causes
    assert clean.catalog == {"offers": [], "truncated": False}
    assert all(row["status"] == "scope_gap" for row in clean.other_scopes.values())
    reply.json.return_value["hasMore"] = True
    partial = query(post, [], fare_scope="all")
    assert not partial[0] and partial.causes and partial.catalog == {"offers": [], "truncated": True}


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("direct_only", [False, True])
@pytest.mark.parametrize("target,field,bad_value", [
    ("header", "arrivalTime", "2030-01-01T01:00:00"),
    ("header", "arrivalDate", "2030-01-01"),
    ("header", "departureTime", "2030-01-01T22:00:00"),
    ("header", "departureDate", "1月2日"),
    ("header", "goTime", "2030-01-01 22:00:00"),
    ("header", "toTime", "2030-01-02 01:00:00"),
    ("sector", "arrivalTime", "2030-01-01T01:00:00"),
    ("sector", "arrivalDate", "2030-01-01"),
    ("sector", "departureTime", "2030-01-01T22:00:00"),
    ("sector", "departureDate", "2030-01-02"),
    ("sector", "stopCount", 2),
])
@pytest.mark.parametrize("variant", ["absent", "null", "empty", "blank", "mismatch"])
def test_optional_legacy_fields_matrix(post, enabled, direct_only, target, field, bad_value, variant):
    route = direct()
    route["sectors"][0]["stopList"] = []
    owner = route if target == "header" else route["sectors"][0]
    if variant == "absent":
        owner.pop(field, None)
    elif variant == "null":
        owner[field] = None
    elif variant == "empty":
        owner[field] = ""
    elif variant == "blank":
        owner[field] = "   "
    else:
        owner[field] = bad_value

    result = query(post, [route], enabled=enabled, direct_only=direct_only)
    strict_direct_required = direct_only and (
        (target == "sector" and field == "departureDate" and variant in ("absent", "null", "empty", "blank"))
        or (target == "sector" and field == "stopCount" and variant in ("null", "empty", "blank"))
        or (target == "header" and field in ("departureDate", "goTime") and variant in ("null", "empty", "blank"))
    )
    should_accept = variant != "mismatch" and not strict_direct_required
    if should_accept:
        assert result == (True, 408200, None)
        assert not result.causes
    else:
        assert result == (False, None, "invalid_response")
        assert result.causes


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("direct_only", [False, True])
@pytest.mark.parametrize("stop_count,non_direct_ok", [(None, True), (0, False), (False, False)])
def test_legacy_stop_count_with_nonempty_stoplist(post, enabled, direct_only, stop_count, non_direct_ok):
    route = direct()
    route["sectors"][0]["stopList"] = [{}]
    route["sectors"][0]["stopCount"] = stop_count
    result = query(post, [route], enabled=enabled, direct_only=direct_only)
    if not direct_only and non_direct_ok:
        assert result == (True, 408200, None)
        assert not result.causes
    else:
        assert result == (False, None, "invalid_response")
        assert result.causes


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("direct_only", [False, True])
@pytest.mark.parametrize("value,expected_ok", [("1月1日", True), ("1月2日", False)])
def test_legacy_header_localized_departure_date(post, enabled, direct_only, value, expected_ok):
    route = direct()
    route["departureDate"] = value
    result = query(post, [route], enabled=enabled, direct_only=direct_only)
    if expected_ok:
        assert result == (True, 408200, None)
        assert not result.causes
    else:
        assert result == (False, None, "invalid_response")
        assert result.causes


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("direct_only", [False, True])
def test_flat_legacy_route_keeps_malformed_optional_flight_metadata(post, enabled, direct_only):
    route = {
        "stopCount": 0, "airlineCode": "A\nK", "flightNo": "9" * 500,
        "arrivalTime": "2030-02-30T12:45", "departureTime": "hidden",
        "prices": [{"price": 5000}],
    }
    result = query(post, [route], enabled=enabled, direct_only=direct_only)
    assert result == (True, 500000, None)
    assert not result.causes
    assert result.flight is None


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("direct_only", [False, True])
def test_tpe_tsa_legacy_fallback_respects_direct_only(post, enabled, direct_only):
    leg = dict(
        nonstop(),
        departureCityCode="TPE", departureAirportCode="TSA",
        arrivalCityCode="BKI", arrivalAirportCode="BKI",
    )
    del leg["toTime"]
    route = {
        "departureCityCode": "TPE", "departureAirportCode": "TSA",
        "arrivalCityCode": "BKI", "arrivalAirportCode": "BKI",
        "sectors": [leg], "prices": [{"price": 4200}],
    }
    post.return_value = response([route])
    result = scraper.query_detail(
        DAY, "Ct", origin="TPE", destination="BKI",
        to_minor=lambda n: legacy_price_minor(n, 2**63 - 1),
        direct_only=direct_only, collect_catalog=enabled,
    )
    if direct_only:
        assert result == (False, None, "invalid_response")
        assert result.causes
    else:
        assert result == (True, 420000, None)
        assert not result.causes


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("waits,expected_ok", [
    ((0, 0), True),
    ((0, 42), False),
    ((42, 0), False),
    ((0, -10), False),
    ((0, 42, 0), False),
    ((42, 0, 0), False),
    ((0, 120, 0), True),
])
def test_legacy_transfer_stay_minutes_zero_sentinel(post, enabled, waits, expected_ok):
    from v3_tests.test_itinerary import leg as make_leg

    if len(waits) == 2:
        route = connecting(1)
    else:
        route = {
            "sectors": [
                make_leg("BKI", "KUL", "2030-01-01 18:00", "2030-01-01 20:00"),
                make_leg("KUL", "HKG", "2030-01-01 22:00", "2030-01-02 01:00"),
                make_leg("HKG", "TPE", "2030-01-02 03:30", "2030-01-02 05:30"),
            ],
            "prices": [{"price": 3834}],
        }
    for leg, wait in zip(route["sectors"], waits):
        leg["transferStayMinutes"] = wait
    # Force legacy fallback while keeping all leg timestamps valid.
    del route["sectors"][-1]["stopList"]
    result = query(post, [route], enabled=enabled)
    if expected_ok:
        assert result == (True, route["prices"][0]["price"] * 100, None)
        assert not result.causes
    else:
        assert result == (False, None, "invalid_response")
        assert result.causes


def test_request_failure_classifies_urllib3_stream_errors_and_catalog_has_no_deadline():
    from urllib3.exceptions import DecodeError, ProtocolError, SSLError

    assert scraper._request_failure(DecodeError("bad gzip")) == "invalid_response"
    assert scraper._request_failure(ProtocolError("disconnected")) == "network_error"
    assert scraper._request_failure(SSLError("bad tls")) == "network_error"
    assert not hasattr(scraper._OfferCatalog(), "deadline")


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("waits,expected_ok", [
    ((False, 42), False), (("0", 42), False), ((0.0, 42), False),
    ((42, False), False), ((0, "150"), False), ((150.0, 0), False),
    ((-1, 150), False), ((150, -1), False), ((None, -1), False),
    ((None, None), True), (("", " "), True), ((None, 0), True), ((0, None), True),
])
def test_legacy_wait_claims_checked_even_without_a_sentinel(post, enabled, waits, expected_ok):
    route = connecting(1)
    for sector, wait in zip(route["sectors"], waits):
        sector["transferStayMinutes"] = wait
    result = query(post, [route], enabled=enabled)
    if expected_ok:
        assert result == (True, 383400, None) and not result.causes
    else:
        assert result == (False, None, "invalid_response") and result.causes


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("wait", [0, None, "absent"])
@pytest.mark.parametrize("arrival,departure,expected_ok", [
    ("2030-01-01 23:00", "2030-01-01 22:59", False),
    ("2030-01-01 23:00", "2030-01-02 01:30", True),
    ("2030-01-01 23:00+08:00", "2030-01-01 23:30+09:00", False),
    ("2030-01-01 23:00+08:00", "2030-01-01 22:30+07:00", True),
    ("2030-01-01 23:00", "2030-01-01 22:30+07:00", True),
])
def test_legacy_connection_order_independent_of_wait(post, enabled, wait, arrival, departure, expected_ok):
    route = connecting(1)
    first, second = route["sectors"]
    first.update(toTime=arrival)
    second.update(goTime=departure, departureDate=departure[:10])
    for sector in route["sectors"]:
        if wait == "absent":
            del sector["transferStayMinutes"]
        else:
            sector["transferStayMinutes"] = wait
    result = query(post, [route], enabled=enabled)
    if expected_ok:
        assert result == (True, 383400, None) and not result.causes
    else:
        assert result == (False, None, "invalid_response") and result.causes


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("representation", ["segments", "sectors"])
@pytest.mark.parametrize("clock_label", [True, False])
def test_legacy_connection_order_applies_beyond_four_legs(post, enabled, representation, clock_label):
    from v3_tests.test_itinerary import leg as make_leg

    airports = ["BKI", "KUL", "SIN", "HKG", "MFM", "TPE"]
    legs = [
        make_leg(origin, destination, f"2030-01-01 {2*i:02}:00", f"2030-01-01 {2*i+1:02}:00")
        for i, (origin, destination) in enumerate(zip(airports, airports[1:]))
    ]
    if representation == "segments" or clock_label:
        for leg in legs:
            leg["departureTime"] = leg.pop("goTime")
            leg["arrivalTime"] = leg.pop("toTime")
            if clock_label:
                leg.update(goTime=leg["departureTime"][-5:], toTime=leg["arrivalTime"][-5:])
    route = {representation: legs, "prices": [dict(price=42)]}
    assert query(post, [route], enabled=enabled) == (True, 4200, None)
    legs[-1]["departureTime" if "departureTime" in legs[-1] else "goTime"] = "2030-01-01 06:59"
    if clock_label:
        legs[-1]["goTime"] = "06:59"
    assert query(post, [route], enabled=enabled) == (False, None, "invalid_response")


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("representation", ["sectors", "segments"])
@pytest.mark.parametrize("departure,arrival,expected_ok", [
    ("2030-01-01 21:00+08:00", "2030-01-01 21:30+09:00", False),
    ("2030-01-01 21:00+08:00", "2030-01-01 22:00+09:00", False),
    ("2030-01-01 21:00+08:00", "2030-01-01 20:30+07:00", True),
    ("2030-01-01 21:00", "2030-01-01 20:30", True),
    ("2030-01-01 21:00+08:00", "2030-01-01 20:30", True),
])
def test_transfer_order_cannot_hide_invalid_leg_duration(post, enabled, representation, departure, arrival, expected_ok):
    route = connecting(1)
    first, second = route["sectors"]
    first.update(goTime=departure, toTime=arrival)
    second["transferStayMinutes"] = 0
    if representation == "segments":
        route["segments"] = route.pop("sectors")
        first.update(departureTime=departure, arrivalTime=arrival, goTime=departure[11:16], toTime=arrival[11:16])
    result = query(post, [route], enabled=enabled)
    if expected_ok:
        assert result == (True, 383400, None) and not result.causes
    else:
        assert result == (False, None, "invalid_response") and result.causes
        ranked = query(post, [route, direct()], enabled=enabled)
        assert ranked[1] == 408200 and ranked.causes
        if enabled:
            assert ranked.catalog["offers"][0]["price_minor"] == 408200


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("direct_only", [False, True])
@pytest.mark.parametrize("shape", ["flat", "sector", "split"])
def test_unambiguous_nonpositive_direct_duration_is_rejected(post, enabled, direct_only, shape):
    route = dict(isDirectFlight=True, prices=[dict(price=42)])
    departure, arrival = "2030-01-01T14:00+08:00", "2030-01-01T06:00Z"
    if shape == "flat":
        route.update(departureTime=departure, arrivalTime=arrival)
    else:
        leg = dict(nonstop(), goTime=departure, arrivalDate=DAY.isoformat())
        route.update(sectors=[leg])
        if shape == "split":
            del leg["toTime"]
            route.update(arrivalTime=arrival)
        else:
            leg.update(toTime=arrival)
    result = query(post, [route], enabled=enabled, direct_only=direct_only)
    assert result == (False, None, "invalid_response") and result.causes
