"""Generated supplier responses and local post callbacks only."""
from decimal import Decimal
import json
from unittest.mock import Mock

import pytest

from backend import expansion
from backend.expansion import Expansion
from backend.fare_matching import NO_REQUEST, REQUEST_FAILED
from v3_tests.test_fare_matching import expanded, offer
from v3_tests.test_itinerary import classify, nonstop, via


def capture(cache, source, *prices, sectors=None, day="2030-01-01"):
    itinerary = classify(sectors or [nonstop()])
    segment = cache.route(dict(resourceType=source, date=day), dict(prices=prices),
                          eligible=True, itinerary=itinerary)
    rows = []
    for item in prices:
        row = dict(source=source, price_minor=item["price"] * 100, itinerary=itinerary)
        if item.get("priceWithTax") == item["price"]:
            row["tax_included"] = True
        cache.capture(segment, row, item)
        rows.append(row)
    return rows


def test_mixed_response_pagination_and_same_round_reuse():
    cache = Expansion()
    a, b, c, d = [offer(n) for n in (100, 100, 120, 130)]
    first, missing = capture(cache, "Ct", a, c)
    second, = capture(cache, "EzTravel", b)
    items = [expanded(b), dict(expanded(a), price=Decimal("100.00")),
             expanded(d), dict(expanded(offer(140)), resourceType="Ct")]
    post = Mock(side_effect=[items, None, REQUEST_FAILED, {"rebookTag": "TWD100起"}])
    assert cache.detail(first, post, penalties=False)["checked_baggage"] is False
    assert post.call_count == 1
    page = cache.expand(second, post)
    assert post.call_count == 3
    assert post.call_args_list[0].args == ("prices", dict(date="2030-01-01",
        ctripToken=a["routeSearchToken"], eztravelToken=b["routeSearchToken"]))
    assert [call.args[1]["resourceType"] for call in post.call_args_list[1:]] == ["EzTravel", "Ct"]
    assert page["has_more"] and page["total"] == 4 and page["status"] == "partial"
    assert [c["status"] for c in page["candidates"]] == ["verified", "missing", "verified"]
    assert [q["status"] for q in page["quotes"]] == ["verified", "verified", "unknown_source"]
    unknown = page["quotes"][2]["offer"]
    assert "source" not in unknown and unknown["checked_baggage"] is False
    assert cache.detail(missing, post) is None
    assert cache.detail(second, post)["penalties_status"] == "unavailable"
    assert cache.detail(first, post)["checked_baggage"] is False
    assert cache.expand(first, post) == page
    more = cache.expand(first, post, page=1)
    assert not more["has_more"] and more["quotes"][0]["status"] == "new"
    assert more["quotes"][0]["offer"]["change_tag"] == "TWD100起"
    assert post.call_count == 4
    for item in items:
        assert item["remarkId"] not in json.dumps([page, more])
    cache.clear()
    assert not cache.retained_bytes and cache.expand(first, post)["status"] == "unmatched"


@pytest.mark.parametrize("change", [
    dict(price=101), dict(priceWithTax=101), dict(currency="USD"),
    dict(price=True), dict(price=Decimal("100.0001")), dict(resourceType="EzTravel"),
])
def test_changed_association_or_amount_never_attached(change):
    cache = Expansion()
    a = offer(100)
    first, = capture(cache, "Ct", a)
    post = Mock(return_value=[dict(expanded(a), **change)])
    assert cache.detail(first, post) is None
    assert cache.expand(first, post)["candidates"][0]["status"] == "changed"
    assert post.call_count == 1


def test_equal_size_replacement_and_new_round():
    cache = Expansion()
    a, b = offer(100), offer(120)
    first, other = capture(cache, "Ct", a, b)
    post = Mock(side_effect=[[expanded(a), expanded(offer(110))], {"rebookTag": "TWD100起"},
                             [expanded(a)], {"rebookTag": "TWD200起"}])
    page = cache.expand(first, post, penalties=False)
    assert [q["status"] for q in page["quotes"]] == ["verified", "new"]
    assert cache.detail(other, post) is None
    summary = {k: v for k, v in first.items() if k != "itinerary"}
    assert cache.detail(summary, post)["change_fee_minor"] == 10000
    cache.clear()
    capture(cache, "Ct", a)
    assert cache.detail(summary, post)["change_fee_minor"] == 20000


@pytest.mark.parametrize("duplicate", ["response", "hidden", "source", "segment"])
def test_ambiguous_handles(duplicate):
    cache = Expansion()
    a = offer(100)
    first, = capture(cache, "Ct", a)
    if duplicate == "hidden":
        cache.route(dict(resourceType="Ct", date="2030-01-01"), dict(prices=[a]),
                    eligible=False, itinerary=None)
    elif duplicate == "source":
        capture(cache, "EzTravel", a)
    elif duplicate == "segment":
        capture(cache, "Ct", dict(offer(100), remarkId=a["remarkId"]), sectors=via())
    post = Mock(return_value=[expanded(a)] * (2 if duplicate == "response" else 1))
    assert cache.detail(first, post) is None
    assert post.call_count <= 1


@pytest.mark.parametrize("failure,status", [(NO_REQUEST, "skipped"), (REQUEST_FAILED, "failed"),
                                             (None, "unavailable")])
def test_attempt_reused(failure, status):
    cache = Expansion()
    first, = capture(cache, "Ct", offer(100))
    post = Mock(return_value=failure)
    assert cache.expand(first, post)["status"] == status
    assert cache.detail(first, post) is None
    assert post.call_count == 1


def test_bounds_and_search_mismatch(monkeypatch):
    cache = Expansion()
    first, = capture(cache, "Ct", offer(100))
    capture(cache, "EzTravel", offer(100), day="2030-01-02")
    assert cache.disabled and cache.resolve(first) is None
    cache.clear()
    monkeypatch.setattr(expansion, "MAX_BYTES", 50)
    capture(cache, "Ct", offer(100))
    assert cache.disabled and not cache.retained_bytes


@pytest.mark.parametrize("extra", [dict(price=-1), dict(resourceType=["Ct"]),
                                    dict(flightNo="ZZ987"), dict(sectors=via()),
                                    dict(isDirectFlight=False), dict(isDirectFlight=1),
                                    dict(stopCount=2), dict(stopCount=False), dict(transitType=1),
                                    dict(transferStayMinutes=150), dict(stopList=[{}]), dict(stopList={}),
                                    dict(itinerary=classify(via()))])
def test_malformed_sibling_does_not_hide_verified_quote(extra):
    cache = Expansion()
    a, b = offer(100), offer(120)
    first, second = capture(cache, "Ct", a, b)
    post = Mock(side_effect=[[dict(expanded(a), **extra), expanded(b)], None])
    assert cache.detail(first, post) is None
    assert cache.detail(second, post)["checked_baggage"] is False
    assert post.call_count == 2


def test_reused_new_handle_is_never_polled_across_segments():
    cache = Expansion()
    first, = capture(cache, "Ct", offer(100))
    second, = capture(cache, "Ct", offer(100), sectors=via())
    summary = dict(source="Ct", price_minor=10000)
    assert cache.captured(summary) and cache.resolve(summary) is None
    post = Mock(return_value=[expanded(offer(120))])
    assert cache.expand(first, post, penalties=False)["quotes"][0]["status"] == "new"
    assert cache.expand(second, post)["quotes"][0]["status"] == "ambiguous"
    assert cache.expand(first, post)["quotes"][0]["status"] == "ambiguous"
    assert post.call_count == 2


def test_stop_during_penalties_preserves_prices_and_records_attempt():
    from backend.detail import StopQuery

    cache = Expansion()
    item = offer(100)
    first, = capture(cache, "Ct", item)
    post = Mock(side_effect=[[expanded(item, "成人20KG")], StopQuery("rate_limit")])
    with pytest.raises(StopQuery):
        cache.expand(first, post)
    assert cache.detail(first, post)["baggage_kg"] == 20
    assert post.call_count == 2


@pytest.mark.parametrize("excluded", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_nonfirst_token_on_another_route_blocks_submission(excluded, reverse):
    cache = Expansion()
    item, other = offer(100), offer(200)
    duplicate = dict(offer(300), routeSearchToken=item["routeSearchToken"])

    def register_other():
        if excluded:
            cache.route(dict(resourceType="Ct", date="2030-01-01"),
                        dict(prices=[other, duplicate]), eligible=False)
        else:
            capture(cache, "Ct", other, duplicate, sectors=via())

    if reverse:
        register_other()
    first, _ = capture(cache, "Ct", item, offer(110))
    if not reverse:
        register_other()
    post = Mock(return_value=[expanded(offer(130))])
    assert not cache.expand(first, post)["quotes"]
    post.assert_not_called()


def test_nonfirst_token_counts_towards_budget(monkeypatch):
    cache = Expansion()
    monkeypatch.setattr(expansion, "MAX_BYTES", 5000)
    cache.route(dict(resourceType="Ct"), dict(prices=[
        offer(100), dict(offer(120), routeSearchToken="X" * 6000),
    ]), eligible=False)
    assert cache.disabled


@pytest.mark.parametrize("reverse", [True, False])
def test_unverified_row_blocks_only_summary_alias(reverse):
    cache = Expansion()
    item = offer(100)
    summary = dict(source="Ct", price_minor=10000)
    if reverse:
        cache.capture(None, summary, offer(100))
    first, = capture(cache, "Ct", item)
    if not reverse:
        cache.capture(None, summary, offer(100))
    post = Mock(return_value=[expanded(item)])
    assert cache.captured(summary) and cache.detail(summary, post) is None
    post.assert_not_called()
    assert cache.detail(first, post, penalties=False)["checked_baggage"] is False


@pytest.mark.parametrize("endpoint", ["prices", "penalties"])
def test_oversize_terms_cannot_hide_a_late_conflict(endpoint):
    cache = Expansion()
    item = offer(100)
    first, = capture(cache, "Ct", item)

    def bag(value):
        return dict(segmentNo=1, passengerType="成人", checkIn={"text": value})

    terms = dict(baggageFormats=[bag("20KG")] * 32 + [bag("30KG")])
    price = dict(expanded(item), farePenalties=terms if endpoint == "prices" else {})
    post = Mock(side_effect=[[price], terms if endpoint == "penalties" else None])
    result = cache.detail(first, post)
    if endpoint == "prices":
        assert result is None
        assert cache.expand(first, post)["status"] == "partial"
    else:
        assert result["penalties_status"] == "failed"
        assert "baggage_kg" not in result


@pytest.mark.parametrize("already_requested", [False, True])
def test_repeated_prices_identity_revokes_earlier_verification(already_requested):
    cache = Expansion()
    item = offer(100)
    first, = capture(cache, "Ct", item)
    second, = capture(cache, "Ct", offer(120), sectors=via())
    answers = [[expanded(item)]]
    if already_requested:
        answers.append({"rebookTag": "TWD100起"})
    answers.append([expanded(item)])
    post = Mock(side_effect=answers)
    assert cache.detail(first, post, penalties=already_requested) is not None
    assert cache.expand(second, post)["quotes"][0]["status"] == "ambiguous"
    assert cache.detail(first, post) is None
    page = cache.expand(first, post)
    assert page["status"] == "partial"
    assert page["candidates"][0]["status"] == page["quotes"][0]["status"] == "ambiguous"
    assert "change_tag" not in page["quotes"][0]["offer"]
    assert post.call_count == len(answers)


@pytest.mark.parametrize("sectors, direct, stops, wait", [
    ([nonstop()], True, 0, 0),
    ([dict(nonstop(), stopList=[{}])], False, 1, 0),
    (via(), False, 0, 150),
])
def test_matching_route_headers_without_sectors(sectors, direct, stops, wait):
    cache = Expansion()
    a = offer(100)
    first, = capture(cache, "Ct", a, sectors=sectors)
    item = dict(expanded(a), isDirectFlight=direct, stopCount=stops, stopList=[{}] * stops,
                transitType=int(bool(wait)), transferStayMinutes=wait)
    post = Mock(side_effect=[[item], None])
    assert cache.expand(first, post)["candidates"][0]["status"] == "verified"
    assert post.call_count == 2


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("where", ["routing", "price", "sibling"])
def test_list_source_conflict_blocks_entire_route(legacy, where):
    from backend.fare_matching import FareMatching
    from v3_tests.test_fare_matching import route

    cache = FareMatching() if legacy else Expansion()
    a, b = offer(100), offer(110)
    routing = route("AB1", a, b)
    {"routing": routing, "price": a, "sibling": b}[where]["resourceType"] = "EzTravel"
    itinerary = classify([nonstop()])
    segment = cache.route(dict(resourceType="Ct", date="2030-01-01"), routing, itinerary=itinerary)
    row = dict(source="Ct", price_minor=100, itinerary=itinerary)
    cache.capture(segment, row, a)
    post = Mock()
    if legacy:
        cache.enrich({0: dict(status="price", complete=True, offers=[row])}, post)
        assert row["condition_status"] == "unmatched"
    else:
        capture(cache, "EzTravel", offer(120))
        assert cache.captured(row)
        assert cache.detail(row, post) is None
    post.assert_not_called()


@pytest.mark.parametrize("claim", [
    dict(flightNo="ZZ999"), dict(departureAirportCode="CCC"), dict(arrivalAirportCode="CCC"),
    dict(departureCityCode="CCC"), dict(arrivalTime="2030-10-12T17:00"),
    dict(isDirectFlight=False), dict(stopCount=1), dict(transferStayMinutes=90), dict(sectors=via()),
])
def test_compacted_legacy_route_conflict_never_attaches_terms(monkeypatch, claim):
    from backend.fare_matching import FareMatching
    from v3_tests.test_fare_matching import collect, route

    cache = FareMatching()
    a = offer(100)
    rows = {"Ct": collect(monkeypatch, cache, "Ct", route("AB1", a))}
    cache.compact(rows)
    post = Mock(return_value=[dict(expanded(a), **claim)])
    cache.enrich(rows, post)
    row, = rows["Ct"]["offers"]
    assert row["condition_status"] == "unmatched"
    assert "checked_baggage" not in row and "refundable" not in row
    assert post.call_count == 1


@pytest.mark.parametrize("wait, matched", [(150, True), (90, False)])
def test_compacted_matching_checks_entire_itinerary(wait, matched):
    from backend.fare_matching import FareMatching

    cache = FareMatching()
    a = offer(100)
    row, = capture(cache, "Ct", a, sectors=via())
    rows = {"Ct": dict(status="price", complete=True, offers=[row])}
    cache.compact(rows)
    post = Mock(side_effect=[[dict(expanded(a), transferStayMinutes=wait)], None])
    cache.enrich(rows, post)
    assert ("checked_baggage" in row) is matched
    assert post.call_count == (2 if matched else 1)


@pytest.mark.parametrize("position", [0, 500, "both", "bytes", "non_list"])
def test_over_limit_prices_still_revokes_previous_match(monkeypatch, position):
    cache = Expansion()
    a = offer(100)
    first, = capture(cache, "Ct", a)
    second, = capture(cache, "Ct", offer(120), sectors=via())
    filler = expanded(offer(300))
    if position == "non_list":
        oversized = {"unexpected": True}
    elif position == "bytes":
        oversized = [expanded(a)]
    else:
        oversized = [dict(filler, remarkId=f"filler-{i}") for i in range(501)]
        if position in (0, "both"):
            oversized[0] = expanded(a)
        if position in (500, "both"):
            oversized[500] = expanded(a)
    post = Mock(side_effect=[[expanded(a)], oversized])
    assert cache.detail(first, post, penalties=False) is not None
    if position == "bytes":
        monkeypatch.setattr(expansion, "MAX_BYTES", cache.retained_bytes + 100)
    assert cache.expand(second, post, penalties=False)["status"] == "failed"
    assert cache.revoked and len(cache.revoked_offers) == 1
    assert cache.detail(first, post) is None
    page = cache.expand(first, post)
    assert page["status"] == "partial"
    assert page["candidates"][0]["status"] == page["quotes"][0]["status"] == "ambiguous"
    assert post.call_count == 2


@pytest.mark.parametrize("catalog_mode", [False, True])
@pytest.mark.parametrize("endpoint", ["prices", "penalties"])
def test_legacy_33rd_item_conflict_rejected(monkeypatch, catalog_mode, endpoint):
    from backend.fare_matching import FareMatching
    from v3_tests.test_fare_matching import collect, route

    def bag(value):
        return dict(segmentNo=1, passengerType="成人", checkIn={"text": value})

    terms = dict(baggageFormats=[bag("20KG")] * 32 + [bag("30KG")])
    item = offer(100)
    if catalog_mode:
        cache = Expansion()
        first, = capture(cache, "Ct", item)
        price = dict(expanded(item), farePenalties=terms if endpoint == "prices" else {})
        post = Mock(side_effect=[[price], terms if endpoint == "penalties" else None])
        result = cache.detail(first, post)
        if endpoint == "prices":
            assert result is None
            assert cache.expand(first, post)["candidates"][0]["status"] == "ambiguous"
            assert post.call_count == 1
        else:
            assert result["penalties_status"] == "failed"
            assert "baggage_kg" not in result
            assert post.call_count == 2
        return

    cache = FareMatching()
    rows = {"Ct": collect(monkeypatch, cache, "Ct", route("AB1", item))}
    price = dict(expanded(item), farePenalties=terms if endpoint == "prices" else {})
    post = Mock(side_effect=[[price], terms if endpoint == "penalties" else None])
    cache.enrich(rows, post, penalties=(endpoint == "penalties"))
    saved, = rows["Ct"]["offers"]
    assert saved["price_minor"] == 10000
    assert "baggage_kg" not in saved
    assert "checked_baggage" not in saved
    if endpoint == "prices":
        assert saved["condition_status"] == "unmatched"
        assert post.call_count == 1
    else:
        assert saved["condition_status"] == "failed"
        assert saved["penalties_status"] == "failed"
        assert post.call_count == 2


@pytest.mark.parametrize("stage", ["prices_stop", "prices_deferred", "penalties"])
def test_unsent_general_budget_stop_allows_later_notification_retry(stage):
    from backend.detail import StopQuery
    from backend.fare_matching import BUDGET_DEFERRED

    cache = Expansion()
    item = offer(100)
    first, = capture(cache, "Ct", item)
    if stage == "prices_stop":
        post = Mock(side_effect=[StopQuery("budget", 0), [expanded(item)]])
        with pytest.raises(StopQuery):
            cache.detail(first, post, penalties=False)
        # Non-notification call must not retry.
        assert cache.detail(first, post, penalties=False, allow_budget_retry=False) is None
        assert post.call_count == 1
        # Eligible notification with reserved quota can proceed.
        result = cache.detail(first, post, penalties=False, allow_budget_retry=True)
        assert result["checked_baggage"] is False
        assert post.call_count == 2
    elif stage == "prices_deferred":
        post = Mock(side_effect=[BUDGET_DEFERRED, [expanded(item)]])
        assert cache.detail(first, post, penalties=False) is None
        assert cache.detail(first, post, penalties=False, allow_budget_retry=False) is None
        assert post.call_count == 1
        result = cache.detail(first, post, penalties=False, allow_budget_retry=True)
        assert result["checked_baggage"] is False
        assert post.call_count == 2
    else:
        post = Mock(side_effect=[[expanded(item)], BUDGET_DEFERRED, {"rebookTag": "TWD100起"}])
        assert cache.detail(first, post)["penalties_status"] == "skipped"
        assert cache.detail(first, post)["penalties_status"] == "skipped"
        assert post.call_count == 2
        result = cache.detail(first, post, allow_budget_retry=True)
        assert result["penalties_status"] == "provided"
        assert result["change_tag"] == "TWD100起"
        assert post.call_count == 3


def test_request_failed_does_not_revoke_unrelated_verified_quote():
    cache = Expansion()
    a = offer(100)
    first, = capture(cache, "Ct", a)
    second, = capture(cache, "Ct", offer(120), sectors=via())
    post = Mock(side_effect=[[expanded(a)], REQUEST_FAILED])
    assert cache.detail(first, post, penalties=False) is not None
    assert cache.expand(second, post, penalties=False)["status"] == "failed"
    assert not cache.revoked and not cache.revoked_offers
    assert cache.detail(first, post, penalties=False) is not None


def test_day_expansion_budget_stop_emits_skipped_before_failed():
    from backend.detail import StopQuery
    from backend.pending_expansions import DayExpansion
    from v3_tests.test_scoped_round import task_spec

    entry = DayExpansion(task_spec(sources=("Ct",)))
    item = offer(100)
    itinerary = classify([nonstop()])
    row = dict(source="Ct", price_minor=10000, itinerary=itinerary)
    seg = entry.route(dict(resourceType="Ct", date="2030-01-01"), dict(prices=[item]),
                      eligible=True, itinerary=itinerary)
    entry.capture(seg, row, item)
    with pytest.raises(StopQuery):
        entry.enrich({"Ct": {"offers": [row]}}, Mock(side_effect=StopQuery("budget", 0)), penalties=False)
    assert row["condition_status"] == "skipped"
