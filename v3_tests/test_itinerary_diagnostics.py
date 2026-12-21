"""Opt-in city searches require consistent airport evidence and retain the actual airport."""

import pytest

import scraper
from v3_tests.test_itinerary import classify, leg, nonstop, via


@pytest.mark.parametrize("sectors,kind", [([nonstop()], "direct"), (via(), "connecting")])
def test_taipei_arrival(sectors, kind):
    endpoint = dict(arrivalCityCode="TPE", arrivalAirportCode="TSA")
    sectors = [*sectors[:-1], dict(sectors[-1], **endpoint)]
    result = classify(sectors, **endpoint)
    assert result["kind"] == kind
    assert result["legs"][-1]["arrival_airport"] == "TSA"
    for header in ({}, {"arrivalCityCode": "TPE"}, {"arrivalAirportCode": "TSA"},
                   dict(endpoint, arrivalAirportCode="TPE"), dict(endpoint, arrivalCityCode="TSA")):
        assert classify(sectors, **header)["kind"] == "unknown"


def test_taipei_departure_and_exact_airport_search():
    codes = dict(departureCityCode="TPE", departureAirportCode="TSA", arrivalCityCode="TYO", arrivalAirportCode="HND")
    sector = leg("TSA", "HND", "2030-01-01 09:00", "2030-01-01 13:00", **codes)
    route = dict(sectors=[sector], **codes)
    for origin in ("TPE", "TSA"):
        result = scraper.classify_itinerary(route, origin, "TYO", "2030-01-01")
        assert result["kind"] == "direct" and result["legs"][0]["departure_airport"] == "TSA"
    assert scraper._direct_status(route, "TPE", "TYO", "2030-01-01") is None
    assert scraper._direct_status(route, "TSA", "TYO", "2030-01-01") is True
    assert scraper.classify_itinerary(route, "TPE", "NRT", "2030-01-01")["kind"] == "unknown"


@pytest.mark.parametrize("changes,issue", [
    ({"arrivalCityCode": None}, "city_airport"),
    ({"arrivalAirportCode": "TSA!"}, "city_airport"),
    ({"arrivalAirportCode": "KHH"}, "city_airport"),
    ({"arrivalAirportCode": "KHH", "arrivalCityCode": "KHH"}, "endpoint"),
    ({"departureAirportCode": "CGK"}, "airport_change"),
    ({"transferStayMinutes": 149}, "time"),
    ({"arrivalDate": "bad"}, "time"),
    ({"stopList": "bad"}, "segments"),
])
def test_unknown_reports_one_safe_cause_per_routing(changes, issue):
    issues = []
    sectors = via()
    sectors[-1].update(changes)
    result = scraper.classify_itinerary({"sectors": sectors}, "BKI", "TPE", "2030-01-01", issues=issues)
    assert result == {"kind": "unknown", "legs": []}
    assert issues == [issue]


@pytest.mark.parametrize("outbound", [True, False])
@pytest.mark.parametrize("source", ["Ct", "EzTravel"])
def test_dedicated_direct_taipei_city(tmp_path, monkeypatch, outbound, source):
    from v3_tests.test_city_validation import fetch

    origin, destination = ("TPE", "TYO") if outbound else ("TYO", "TPE")
    start, end = ("TSA", "HND") if outbound else ("HND", "TSA")
    codes = dict(departureCityCode=origin, departureAirportCode=start,
                 arrivalCityCode=destination, arrivalAirportCode=end)
    sector = leg(start, end, "2030-03-30 09:00", "2030-03-30 13:00", **codes)
    route = dict(sectors=[sector], prices=[{"price": 123}], **codes)
    row = fetch(tmp_path, monkeypatch, destination, route, origin=origin, source=source)
    assert row["complete"] and row["price_minor"] == 12300
    itinerary = row["offers"][0]["itinerary"]
    assert itinerary["kind"] == "direct"
    assert itinerary["legs"][0]["departure_airport"] == start
    assert itinerary["legs"][0]["arrival_airport"] == end


@pytest.mark.parametrize("changes", [
    {"arrivalAirportCode": "TPE"}, {"arrivalCityCode": None}, {"toTime": None},
    {"stopCount": 1}, {"arrivalDate": "2030-03-29"},
])
def test_dedicated_city_still_requires_full_proof(tmp_path, monkeypatch, changes):
    from v3_tests.test_city_validation import fetch

    codes = dict(arrivalCityCode="TPE", arrivalAirportCode="TSA")
    sector = leg("BKI", "TSA", "2030-03-30 09:00", "2030-03-30 13:00", **codes)
    route = dict(sectors=[dict(sector, **changes)], prices=[{"price": 123}], **codes)
    row = fetch(tmp_path, monkeypatch, "TPE", route, origin="BKI")
    assert row["status"] == "error" and not row["complete"] and row["price_minor"] is None


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("location", ["body", "head", "data"])
@pytest.mark.parametrize("routes", [None, [], [{"isDirectFlight": True, "prices": [{"price": 12}]}]])
def test_dedicated_truncation_never_proves_lowest_or_sold_out(tmp_path, monkeypatch, direct, location, routes):
    from backend.detail import DetailProvider
    from v3_tests.test_detail import DAY, NOW, TASK, response

    reply = response(routes)
    body = reply.json.return_value
    (body if location == "body" else body[location])["hasMore"] = True
    if location == "body" and routes is None:
        body["data"] = None
    monkeypatch.setattr("requests.post", lambda *args, **kwargs: reply)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"direct_only": direct}), DAY, "Ct", NOW)
    assert not row["complete"]
    assert row["status"] == ("price" if routes else "error")
    assert row["price_minor"] == (1200 if routes else None)
