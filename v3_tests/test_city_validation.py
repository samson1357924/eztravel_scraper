"""Synthetic city/airport evidence only. No network requests."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from backend.contracts import TaskSpec
from backend.detail import DetailProvider
from v3_tests.test_detail import response


NOW = datetime(2030, 3, 30, tzinfo=UTC)


def route(city, airport, price=45, **changes):
    codes = dict(departureCityCode="SPK", departureAirportCode="CTS",
                 arrivalCityCode=city, arrivalAirportCode=airport)
    leg = dict(codes, departureDate="2030-03-30", stopList=[],
               transferStayMinutes=0, transitType=0)
    leg.update(changes)
    return dict(codes, departureDate="3月30日", sectors=[leg], prices=[{"price": price}])


def fetch(tmp_path, monkeypatch, destination, *routes, origin="SPK", source="Ct"):
    post = Mock(return_value=response(list(routes)))
    monkeypatch.setattr("requests.post", post)
    task = TaskSpec(name="test", origin=origin, destination=destination,
                    rolling_days=1, direct_only=True)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(task, NOW.date(), source, NOW)
    post.assert_called_once()
    return row


@pytest.mark.parametrize("source", ["Ct", "EzTravel"])
def test_unrelated_airport_does_not_undercut_city(tmp_path, monkeypatch, source):
    row = fetch(tmp_path, monkeypatch, "OSA", route("UKB", "UKB", 1),
                route("OSA", "KIX"), source=source)
    assert row["complete"] and row["price_minor"] == 4500


@pytest.mark.parametrize("destination", ["TYO", "NRT"])
def test_matching_airport_and_city(tmp_path, monkeypatch, destination):
    row = fetch(tmp_path, monkeypatch, destination, route("TYO", "NRT"), origin="CTS")
    assert row["complete"] and row["price_minor"] == 4500


@pytest.mark.parametrize(("bad", "reason"), [
    (route("TYO", "HND"), "arrival_code"),
    (route("TYO", "NRT", arrivalAirportCode="HND"), "arrival_code"),
    (route("TYO", "NRT", arrivalAirportCode="secret_token"), "arrival_code"),
    (route("TYO", "NRT", arrivalCityCode="OSA"), "arrival_code"),
    (route("TYO", "NRT", departureAirportCode=["CTS"]), "departure_code"),
    (route("TYO", "NRT", departureDate="2030-03-31"), "date"),
    (route("TYO", "NRT", stopList=None), "evidence"),
    (route("TYO", "NRT", transferStayMinutes=False), "evidence"),
    (route("TYO", "NRT", stopCount=1), "evidence"),
])
def test_unverifiable_response_blocks_alerts(tmp_path, monkeypatch, bad, reason, capsys):
    row = fetch(tmp_path, monkeypatch, "NRT", route("TYO", "NRT"), bad)
    assert row["status"] == "error" and not row["complete"]
    assert row["price_minor"] is None
    diagnostic = capsys.readouterr().out
    assert "reason=" + reason in diagnostic and "secret_token" not in diagnostic


def test_only_unrelated_is_not_sold_out(tmp_path, monkeypatch, capsys):
    row = fetch(tmp_path, monkeypatch, "OSA", route("UKB", "UKB"))
    assert row["status"] == "error" and not row["complete"]
    assert "reason=no_matching_route" in capsys.readouterr().out


@pytest.mark.parametrize(("query", "airport"), [
    ("NRT", "HND"), ("HND", "NRT"), ("KIX", "ITM"), ("ITM", "KIX"), ("CTS", "OKD"),
])
def test_airport_query_cannot_match_echoed_city(tmp_path, monkeypatch, query, airport):
    row = fetch(tmp_path, monkeypatch, query, route(query, airport))
    assert row["status"] == "error" and not row["complete"]
    assert row["price_minor"] is None


@pytest.mark.parametrize("prefix,city,airport", [
    ("departure", "SPK", "CTS"), ("arrival", "TYO", "NRT"),
])
def test_header_alone_cannot_explain_other_city(tmp_path, monkeypatch, prefix, city, airport):
    header = {
        prefix + "CityCode": city, prefix + "AirportCode": airport,
        "isDirectFlight": True, "prices": [{"price": 1}],
    }
    row = fetch(tmp_path, monkeypatch, "NRT", route("TYO", "NRT"), header, origin="CTS")
    assert row["status"] == "error" and not row["complete"]
    assert row["price_minor"] is None


@pytest.mark.parametrize("bad", [
    route("OSA", "NRT", 1, arrivalCityCode="NRT"),
    route("NRT", "NRT", 1, arrivalCityCode="TYO"),
    route("TYO", "NRT", 1, departureCityCode="CTS"),
])
def test_airport_repeated_in_city_cannot_hide_conflict(tmp_path, monkeypatch, bad):
    row = fetch(tmp_path, monkeypatch, "NRT", route("TYO", "NRT"), bad, origin="CTS")
    assert row["status"] == "error" and not row["complete"]
    assert row["price_minor"] is None


@pytest.mark.parametrize("query,airport", [
    ("JFK", "EWR"), ("TPE", "TSA"), ("ABCD", "XYZ"), ("OSA", "NRT"),
])
def test_unverified_city_airport_pair_cannot_undercut_match(tmp_path, monkeypatch, query, airport):
    row = fetch(tmp_path, monkeypatch, query, route(query, query), route(query, airport, 1))
    assert row["status"] == "error" and not row["complete"]
    assert row["price_minor"] is None


def test_explicit_other_endpoint_excluded_for_airport_query(tmp_path, monkeypatch):
    row = fetch(tmp_path, monkeypatch, "NRT", route("HND", "HND", 1), route("TYO", "NRT"))
    assert row["complete"] and row["price_minor"] == 4500


@pytest.mark.parametrize("bad", [None, {"isDirectFlight": True}])
def test_malformed_routing_is_not_a_route_mismatch(tmp_path, monkeypatch, bad, capsys):
    row = fetch(tmp_path, monkeypatch, "OSA", bad)
    assert row["status"] == "error" and not row["complete"]
    assert "reason=structure" in capsys.readouterr().out


@pytest.mark.parametrize("city,airport,query", [
    ("TYO", "HND", "TYO"), ("OSA", "ITM", "OSA"), ("SPK", "OKD", "SPK"),
    ("NYC", "JFK", "JFK"), ("OSA", "KIX", "OSA"),
])
def test_supported_city_or_exact_leg_airport(tmp_path, monkeypatch, city, airport, query):
    good = route(city, airport)
    for part in (good, good["sectors"][0]):
        part.update(departureCityCode="TPE", departureAirportCode="TPE")
    row = fetch(tmp_path, monkeypatch, query, good, origin="TPE")
    assert row["complete"] and row["price_minor"] == 4500


@pytest.mark.parametrize("bad", [
    route("OSA", "NRT", 1),
    dict(route("TYO", "NRT", 1), segments=[{"arrivalCityCode": "TYO"}]),
    route("UKB", "UKB", 1, departureDate="2030-03-31"),
    route("UKB", "UKB", 1, isDirectFlight=False),
])
def test_unverified_leg_or_contradictory_evidence_blocks_match(tmp_path, monkeypatch, bad):
    row = fetch(tmp_path, monkeypatch, "NRT", route("TYO", "NRT"), bad)
    assert row["status"] == "error" and not row["complete"]
    assert row["price_minor"] is None


def test_legacy_header_exact_airport_without_city(tmp_path, monkeypatch):
    header = {"arrivalAirportCode": "NRT", "isDirectFlight": True, "prices": [{"price": 1}]}
    row = fetch(tmp_path, monkeypatch, "NRT", route("TYO", "NRT"), header)
    assert row["complete"] and row["price_minor"] == 100
