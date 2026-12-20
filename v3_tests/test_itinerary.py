"""Synthetic list sectors only. No provider requests or raw fixtures."""

import pytest

import scraper


def leg(origin, destination, start, end, wait=0, **kwargs):
    return {
        "departureCityCode": origin, "arrivalCityCode": destination,
        "departureAirportCode": origin, "arrivalAirportCode": destination,
        "goTime": start, "toTime": end, "departureDate": start[:10],
        "arrivalDate": end[:10], "transitType": int(bool(wait)), "transferStayMinutes": wait,
        "stopList": [], "flightNo": "XX1234", "airlineCode": "XX",
        **kwargs,
    }


def nonstop():
    return leg("BKI", "TPE", "2030-01-01 23:30:00", "2030-01-02 02:30:00")


def via():
    return [
        leg("BKI", "KUL", "2030-01-01 21:00", "2030-01-01 23:00"),
        leg("KUL", "TPE", "2030-01-02 01:30", "2030-01-02 06:00", 150),
    ]


def classify(sectors, **header):
    return scraper.classify_itinerary(dict(sectors=sectors, **header), "BKI", "TPE", "2030-01-01")


def test_direct_boundaries_and_legacy_gate(monkeypatch):
    sector = dict(nonstop(), flightNo="secret!", airlineCode=None, remarkId="secret")
    result = classify([sector], departureDate="1月1日", token="secret")
    assert result == {"kind": "direct", "legs": [{
        "departure_city": "BKI", "departure_airport": "BKI",
        "arrival_city": "TPE", "arrival_airport": "TPE",
        "departure": "2030-01-01T23:30:00", "arrival": "2030-01-02T02:30:00",
        "stop_count": 0,
    }]}
    monkeypatch.setattr(scraper, "_direct_status", lambda *args: None)
    assert classify([sector])["kind"] == "unknown"


def test_stops_and_codeshares():
    sector = dict(nonstop(), stopList=[{"text": "secret"}], operatingFlightNo="YY13")
    result = classify([sector], isDirectFlight=False)
    assert result["kind"] == "stopover"
    assert result["legs"][0]["stop_count"] == 1
    assert result["legs"][0]["flight_number"] == "XX1234"
    assert "YY13" not in str(result) and "secret" not in str(result)


@pytest.mark.parametrize("before", [True, False])
def test_transfer_across_midnight(before):
    sectors = via()
    sectors[0]["stopList"] = [{}]
    if before:
        sectors[0].update(transitType=1, transferStayMinutes=150)
        sectors[1].update(transitType=0, transferStayMinutes=0)
    result = classify(sectors)
    assert result["kind"] == "connecting"
    first, second = result["legs"]
    assert first["stop_count"] == 1 and "transfer_minutes" not in first
    assert second["transfer_minutes"] == 150
    assert first["arrival_airport"] == second["departure_airport"] == "KUL"
    assert first["flight_number"] == second["flight_number"]


def test_three_legs_local_date_and_explicit_offsets():
    sectors = [
        leg("BKI", "KUL", "2030-01-01T21:00+08:00", "2030-01-01T23:00+08:00"),
        leg("KUL", "NRT", "2030-01-02T01:30+08:00", "2030-01-02T09:00+09:00", 150,
            arrivalCityCode="TYO"),
        leg("NRT", "TPE", "2030-01-02T10:00+09:00", "2030-01-02T12:00+08:00", 60,
            departureCityCode="TYO"),
    ]
    result = classify(sectors)
    assert result["kind"] == "connecting"
    assert [x.get("transfer_minutes") for x in result["legs"]] == [None, 150, 60]
    sectors[-1]["goTime"] = "2030-01-02T10:00+08:00"
    assert classify(sectors)["kind"] == "unknown"


@pytest.mark.parametrize("change", [
    {"departureAirportCode": "KIX"}, {"departureCityCode": "XXX"},
    {"transitType": True}, {"transitType": 0}, {"transferStayMinutes": 151},
    {"arrivalAirportCode": None}, {"departureDate": "2030-01-01"},
    {"goTime": "2030-01-02T01:30+08:00"}, {"arrivalTime": "21:11"},
    {"stopList": [{}] * 9}, {"stopCount": 2}, {"stopList": None},
])
def test_unknown_transfer(change):
    sectors = via()
    sectors[-1].update(change)
    assert classify(sectors) == {"kind": "unknown", "legs": []}


@pytest.mark.parametrize("header", [
    {"departureAirportCode": "KIX"}, {"departureDate": "1月2日"}, {"segments": []},
    {"isDirectFlight": False}, {"transitType": 1}, {"stopCount": True},
    {"stopList": [{}]}, {"transferStayMinutes": 1}, {"arrivalDate": "2030-01-01"},
])
def test_contradictory_header(header):
    assert classify([nonstop()], **header)["kind"] == "unknown"


def test_incomplete_routes_do_not_become_direct():
    for sectors in ([], [None], [{}], [nonstop()] * 5, [dict(nonstop(), transferStayMinutes=30)]):
        assert classify(sectors)["kind"] == "unknown"
    for key in ("departureAirportCode", "arrivalCityCode", "goTime", "toTime", "stopList", "transitType"):
        sector = nonstop()
        del sector[key]
        assert classify([sector])["kind"] == "unknown"
    assert classify(via(), isDirectFlight=True)["kind"] == "unknown"


@pytest.mark.parametrize("start,end,expected", [
    ("2030-01-01T20:00:00", "2029-12-31T18:00:00", "unknown"),
    ("2030-01-01T20:00:00", "2030-01-05T20:01:00", "unknown"),
    ("2030-01-01T20:00:00", "2030-01-01T08:00:00", "direct"),
    ("2030-01-01T20:00:00+12:00", "2030-01-01T08:00:00-10:00", "direct"),
    ("2030-01-01T20:00:00+12:00", "2030-01-05T08:00:00-10:00", "unknown"),
])
def test_sector_elapsed_bounds(start, end, expected):
    flight = leg("NAN", "HNL", start, end)
    result = scraper.classify_itinerary({"sectors": [flight]}, "NAN", "HNL", "2030-01-01")
    assert result["kind"] == expected


@pytest.mark.parametrize("next_start,last_arrival,wait", [
    ("2030-01-01 03:30", "2029-12-31 06:00", 150),
    ("2030-01-01 03:30", "2029-12-31 19:00", 150),
    ("2030-01-01 16:00", "2030-01-01 01:00", 900),
])
def test_connections_cannot_accumulate_multiple_date_line_allowances(next_start, last_arrival, wait):
    # Every leg individually falls within the 26-hour difference between civil clocks.
    sectors = [
        leg("BKI", "KUL", "2030-01-01 21:00", "2030-01-01 01:00"),
        leg("KUL", "TPE", next_start, last_arrival, wait),
    ]
    assert classify(sectors)["kind"] == "unknown"


def test_consistent_date_line_connection():
    sectors = [
        leg("BKI", "NAN", "2030-01-01 21:00", "2030-01-02 08:00"),
        leg("NAN", "HNL", "2030-01-02 10:30", "2030-01-01 18:00", 150),
    ]
    assert scraper.classify_itinerary(
        {"sectors": sectors}, "BKI", "HNL", "2030-01-01"
    )["kind"] == "connecting"
