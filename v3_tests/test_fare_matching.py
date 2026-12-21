"""Only synthetic, process-local placeholders. No provider requests."""
from datetime import date
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

import scraper
from backend.detail import StopQuery
from backend.fare_matching import FareMatching
from backend.maintenance import legacy_price_minor
from v3_tests.test_detail import response


def offer(amount):
    return dict(price=amount, remarkId=uuid4().hex, routeSearchToken=uuid4().hex)


def route(number, *items):
    return dict(
        flightNo=number, departureTime="2030-10-12T14:00", arrivalTime="2030-10-12T16:00",
        departureAirportCode="AAA", arrivalAirportCode="BBB", prices=list(items),
        isDirectFlight=True,
    )


def collect(monkeypatch, match, source, *routes):
    monkeypatch.setattr(scraper.requests, "post", Mock(return_value=response(list(routes))))
    result = scraper.query_detail(
        date(2030, 10, 12), source, origin="AAA", destination="BBB", direct_only=True,
        matching=match, to_minor=lambda price: legacy_price_minor(price, 2**63 - 1),
    )
    assert result[0]
    return dict(status="price", complete=True, offers=result.offers)


def expanded(item, tag="無免費託運行李"):
    return dict(item, routeSearchToken=uuid4().hex, engineType="Example",
                farePenalties={"baggageTag": tag, "refundTag": "不可退票"})


def test_selected_fares_same_segment_joined_by_identity_only(monkeypatch):
    match = FareMatching()
    first, other, skip, second = [offer(n) for n in [110, 160, 170, 120]]
    rows = {
        "Ct": collect(monkeypatch, match, "Ct", route("AB1", first, other), route("AB2", skip)),
        "EzTravel": collect(monkeypatch, match, "EzTravel", route("AB1", second)),
    }
    post = Mock(side_effect=[
        [expanded(other, "成人20KG"), expanded(first)],
        {"rebookTag": "TWD20起"}, None, [expanded(second)], None,
    ])
    match.enrich(rows, post)
    assert post.call_count == 5
    endpoint, data = post.call_args_list[0].args
    assert endpoint == "prices" and data["outboundDate"] == "12/10/2030"
    assert data["ctripToken"] == first["routeSearchToken"]
    assert "eztravelToken" not in data
    endpoint, data = post.call_args_list[3].args
    assert endpoint == "prices" and "ctripToken" not in data
    assert data["eztravelToken"] == second["routeSearchToken"]
    assert "resourceType" not in data and data["isDirectFlight"]
    for call, item, source in zip(post.call_args_list[1:3] + post.call_args_list[4:],
                                  [first, other, second], ["Ct", "Ct", "EzTravel"]):
        assert call.args == ("penalties", dict(remarkid=item["remarkId"], engineType="Example",
                                               resourceType=source, scroll=True))
    a, b, c = rows["Ct"]["offers"]
    assert a["change_fee_minor"] == 2000 and b["baggage_kg"] == 20 and "refundable" not in c
    ez = rows["EzTravel"]["offers"][0]
    assert ez["refundable"] is False and "change_fee_minor" not in ez
    assert all(name not in json.dumps(rows) for name in ("remarkId", "Token", "engineType"))
    match.enrich(rows, post)
    assert post.call_count == 5


@pytest.mark.parametrize("case", ["list_duplicate", "duplicate", "missing", "changed",
                                   "invalid", "wrong_currency", "tax_change", "identical_display"])
def test_no_guessing(monkeypatch, case):
    match = FareMatching()
    first = offer(130)
    prices = [first]
    if case == "list_duplicate":
        prices.append(dict(first, price=200))
    if case == "identical_display":
        prices.append(offer(130))
    item = expanded(first)
    data = [item]
    if case == "duplicate":
        data.append(item)
    if case == "missing":
        del item["remarkId"]
    if case == "changed":
        item["price"] = 155
    if case == "invalid":
        data = {"unknown": True}
    if case == "tax_change":
        item["priceWithTax"] = 150
    if case == "wrong_currency":
        item["currency"] = "USD"
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB3", *prices))}
    post = Mock(return_value=data)
    match.enrich(rows, post)
    assert post.call_count <= 1
    assert "refundable" not in rows["Ct"]["offers"][0]


def test_stop_preserves_prices_conditions_for_all_selected(monkeypatch):
    match = FareMatching()
    a, b = offer(300), offer(500)
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB4", a, b))}
    post = Mock(side_effect=[[expanded(a), expanded(b)], StopQuery("rate_limited", 1)])
    with pytest.raises(StopQuery):
        match.enrich(rows, post)
    assert "eztravelToken" not in post.call_args_list[0].args[1]
    assert all(row["refundable"] is False for row in rows["Ct"]["offers"])
    match.enrich(rows, post)
    assert post.call_count == 2


def test_reused_route_handle_cannot_identify_flight(monkeypatch):
    match = FareMatching()
    a = offer(100)
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", a), route("AB2", a))}
    post = Mock()
    match.enrich(rows, post)
    post.assert_not_called()


@pytest.mark.parametrize("amount", [90, 130])
def test_shared_remark_preserves_only_flight_specific_terms(monkeypatch, amount):
    match = FareMatching()
    a = offer(100)
    b = dict(offer(amount), remarkId=a["remarkId"])
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", a), route("AB2", b))}

    def respond(endpoint, data):
        if endpoint == "penalties":
            return {"rebookTag": "TWD500起"}
        if data["ctripToken"] == a["routeSearchToken"]:
            return [expanded(a)]
        return [expanded(b, "成人20KG")]

    post = Mock(side_effect=respond)
    match.enrich(rows, post)
    assert [call.args[0] for call in post.call_args_list] == ["prices", "prices"]
    offers = rows["Ct"]["offers"]
    assert all("change_tag" not in item for item in offers)
    assert {item["price_minor"]: item["checked_baggage"] for item in offers} == {
        10000: False, amount * 100: True,
    }


@pytest.mark.parametrize("case", ["nonwinner", "filtered", "unidentified"])
def test_collisions_include_all_list_results(monkeypatch, case):
    match = FareMatching()
    a = offer(100)
    b = dict(offer(500), remarkId=a["remarkId"])
    other = route("AB2", b)
    if case == "filtered":
        other["isDirectFlight"] = False
    if case == "unidentified":
        del other["flightNo"]
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", a, offer(200), offer(300)), other)}
    post = Mock(return_value=[expanded(a)])
    match.enrich(rows, post)
    assert [call.args[0] for call in post.call_args_list] == ["prices"]
    assert rows["Ct"]["offers"][0]["checked_baggage"] is False


def test_excessive_list_drops_all_handles_without_affecting_ranking(monkeypatch):
    from backend import fare_matching

    monkeypatch.setattr(fare_matching, "MAX_DAILY_QUOTES", 3)
    match = FareMatching()
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", offer(100), offer(200), offer(300)),
                          route("AB2", offer(500), offer(50)))}
    assert match.disabled
    assert [item["price_minor"] for item in rows["Ct"]["offers"]] == [5000, 10000, 20000]
    post = Mock()
    match.enrich(rows, post)
    post.assert_not_called()
    assert not match.disabled


def test_penalties_reconcile_with_original_quote_not_provisional_summary(monkeypatch):
    match = FareMatching()
    a = offer(100)
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", a))}
    post = Mock(side_effect=[[expanded(a)], {"baggageTag": "成人20KG", "refundTag": "可退票"}])
    match.enrich(rows, post)
    quote, = rows["Ct"]["offers"]
    assert not quote.keys() & {"checked_baggage", "baggage_kg", "refundable"}


def test_wrong_source_same_id_and_amount_is_unmatched(monkeypatch):
    match = FareMatching()
    a = offer(100)
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", a))}
    post = Mock(return_value=[dict(expanded(a), resourceType="EzTravel")])
    match.enrich(rows, post)
    assert post.call_count == 1
    assert rows["Ct"]["offers"][0]["condition_status"] == "unmatched"


def test_shared_remark_is_scoped_to_source_after_compaction(monkeypatch):
    match = FareMatching()
    item = offer(100)
    rows = {src: collect(monkeypatch, match, src, route("AB1", item)) for src in ("Ct", "EzTravel")}
    match.compact(rows)
    post = Mock(side_effect=[
        [dict(expanded(item), resourceType="Ct")], {"refundTag": "不可退票"},
        [dict(expanded(item), resourceType="EzTravel")], {"baggageTag": "無免費託運行李"},
    ])
    match.enrich(rows, post)
    assert post.call_count == 4
    assert rows["Ct"]["offers"][0]["condition_status"] == "matched"
    assert rows["EzTravel"]["offers"][0]["condition_status"] == "partial"


@pytest.mark.parametrize("direct_only", [True, False])
def test_legacy_baggage_requires_verified_leg_count(monkeypatch, direct_only):
    match = FareMatching()
    item = offer(100)
    routing = route("AB1", item)
    if not direct_only:
        del routing["isDirectFlight"]
    monkeypatch.setattr(scraper.requests, "post", Mock(return_value=response([routing])))
    result = scraper.query_detail(
        date(2030, 10, 12), "Ct", origin="AAA", destination="BBB", direct_only=direct_only,
        matching=match, to_minor=lambda price: legacy_price_minor(price, 2**63 - 1),
    )
    row, = result.offers
    assert "itinerary" not in row
    terms = {"baggageFormats": [
        dict(segmentNo=n, passengerType="成人", checkIn={"text": "20KG"}) for n in (1, 2, 99)
    ]}
    post = Mock(side_effect=[[dict(expanded(item), farePenalties=terms)], terms])
    match.enrich({"Ct": dict(status="price", complete=True, offers=result.offers)}, post)
    assert post.call_count == 2
    assert [bag["segment"] for bag in row.get("baggage", ())] == ([1] if direct_only else [])
    assert row.get("baggage_kg") == (20 if direct_only else None)
