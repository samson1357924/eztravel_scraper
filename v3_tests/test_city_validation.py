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


def full_route(city, airport, price=45):
    result = route(city, airport, price)
    result["sectors"][0].update(goTime="2030-03-30 08:00:00", toTime="2030-03-30 12:00:00")
    return result


def fetch(tmp_path, monkeypatch, destination, *routes, origin="SPK", source="Ct", direct_only=True):
    post = Mock(return_value=response(list(routes)))
    monkeypatch.setattr("requests.post", post)
    task = TaskSpec(name="test", origin=origin, destination=destination,
                    rolling_days=1, direct_only=direct_only)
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


@pytest.mark.parametrize("direct_only", [True, False])
@pytest.mark.parametrize("city,airport", [
    ("SEL", "ICN"), ("SEL", "GMP"),
    ("LON", "LHR"), ("LON", "LGW"), ("LON", "STN"), ("LON", "LCY"),
    ("BKK", "BKK"), ("BKK", "DMK"), ("LAX", "LAX"), ("LAX", "ONT"),
    ("SYD", "SYD"), ("SYD", "WSI"),
])
def test_observed_city_airports(tmp_path, monkeypatch, city, airport, direct_only):
    row = fetch(tmp_path, monkeypatch, city, full_route(city, airport), direct_only=direct_only)
    assert row["complete"] and row["price_minor"] == 4500


@pytest.mark.parametrize("direct_only", [True, False])
def test_bangkok_sibling_airport_can_set_city_minimum(tmp_path, monkeypatch, direct_only):
    row = fetch(tmp_path, monkeypatch, "BKK", route("BKK", "BKK", 100),
                full_route("BKK", "DMK", 40), direct_only=direct_only)
    assert row["complete"] and row["price_minor"] == 4000
    assert row["offers"][0]["itinerary"]["legs"][-1]["arrival_airport"] == "DMK"


@pytest.mark.parametrize("city,sibling", [("BKK", "DMK"), ("LAX", "ONT"), ("SYD", "WSI")])
def test_sibling_query_excludes_primary_airport(tmp_path, monkeypatch, city, sibling):
    row = fetch(tmp_path, monkeypatch, sibling, route(city, city, 1), route(city, sibling))
    assert row["complete"] and row["price_minor"] == 4500


@pytest.mark.parametrize("city,sibling", [("BKK", "DMK"), ("LAX", "ONT"), ("SYD", "WSI")])
def test_dual_use_city_conflicting_leg_evidence_blocks_alert(tmp_path, monkeypatch, city, sibling):
    bad = route(city, sibling, 1, arrivalCityCode="OSA")
    row = fetch(tmp_path, monkeypatch, city, route(city, city), bad)
    assert row["status"] == "error" and not row["complete"]
    assert row["price_minor"] is None


def test_unknown_route_with_prices_does_not_claim_prices_missing(tmp_path, monkeypatch, capsys):
    row = fetch(tmp_path, monkeypatch, "ZZZ", route("ZZZ", "YYY"), direct_only=False)
    assert row["status"] == "error" and not row["complete"]
    diagnostic = capsys.readouterr().out
    assert "無任何 prices 清單" not in diagnostic
    assert "有 prices 清單但無法驗證行程" in diagnostic


def test_unknown_london_airport_requires_exact_query(tmp_path, monkeypatch):
    bad = full_route("LON", "LTN")
    row = fetch(tmp_path, monkeypatch, "LON", bad)
    assert row["status"] == "error" and not row["complete"]
    row = fetch(tmp_path, monkeypatch, "LTN", bad)
    assert row["complete"] and row["price_minor"] == 4500


@pytest.mark.parametrize("city,sibling", [("BKK", "DMK"), ("LAX", "ONT"), ("SYD", "WSI")])
@pytest.mark.parametrize("direct_only", [True, False])
def test_dual_use_city_needs_complete_itinerary(tmp_path, monkeypatch, city, sibling, direct_only):
    row = fetch(tmp_path, monkeypatch, city, route(city, sibling), direct_only=direct_only)
    assert row["status"] == "error" and not row["complete"]

@pytest.mark.parametrize("city,sibling", [("TPE", "TSA"), ("BKK", "DMK"), ("LAX", "ONT"), ("SYD", "WSI")])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("prices", [(40, 100), (100, 40), (40, 40)])
def test_mixed_airports_catalog_survives_store_and_cache(tmp_path, monkeypatch, city, sibling, reverse, prices):
    routes = [full_route(city, city, prices[0]), full_route(city, sibling, prices[1])]
    if reverse:
        for item in routes:
            for part in (item, item["sectors"][0]):
                for field in ("CityCode", "AirportCode"):
                    a, b = "departure" + field, "arrival" + field
                    part[a], part[b] = part[b], part[a]
    post = Mock(return_value=response(routes))
    monkeypatch.setattr("requests.post", post)
    task = TaskSpec(name="test", origin=city if reverse else "SPK",
                    destination="SPK" if reverse else city, rolling_days=1, direct_only=False)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.collect_catalog = True
        row = provider.fetch(task, NOW.date(), "Ct", NOW)
        cached = provider.fetch(task, NOW.date(), "Ct", NOW)
    post.assert_called_once()
    assert row["complete"] and row["price_minor"] == min(prices) * 100
    assert len(row["catalog"]["offers"]) == 2
    assert cached["catalog"] == row["catalog"]
    assert cached["offers"] == row["offers"]
    _persist_catalog(tmp_path, task, row, 2)


def _persist_catalog(tmp_path, task, row, count):
    from backend.database import migrate
    from backend.store import Store
    from v3_tests.test_catalog_store import stored

    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    key = store.create_task(task, NOW)["id"]
    store.enqueue(key, NOW)
    run = store.claim(NOW)["id"]
    saved = store.record_price(
        run, NOW.date(), "Ct", NOW, status=row["status"], complete=row["complete"],
        price_minor=row["price_minor"], flight=row.get("flight"), offers=row["offers"], catalog=row["catalog"],
    )
    headers, entries = stored(store)
    assert saved["price_minor"] == row["price_minor"]
    assert len(headers) == 1 and len(entries) == count


@pytest.mark.parametrize("case", ["legacy", "cutoff", "duplicate"])
def test_mixed_city_catalog_ranking_edges(tmp_path, monkeypatch, case):
    from backend.catalog import MAX_CATALOG_OFFERS

    primary = full_route("BKK", "BKK", 40)
    alternate = full_route("BKK", "DMK", 40)
    routes = [alternate, primary]
    if case == "legacy":
        routes.insert(0, route("BKK", "BKK", 30))
    elif case == "cutoff":
        primary["prices"] += [{"price": 41 + i} for i in range(MAX_CATALOG_OFFERS)]
    else:
        routes.insert(0, primary)
    post = Mock(return_value=response(routes))
    monkeypatch.setattr("requests.post", post)
    task = TaskSpec(name="test", origin="SPK", destination="BKK", rolling_days=1, direct_only=False)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.collect_catalog = True
        row = provider.fetch(task, NOW.date(), "Ct", NOW)
    post.assert_called_once()
    assert row["complete"] and row["price_minor"] == (3000 if case == "legacy" else 4000)
    assert row["catalog"]["truncated"] == (case == "cutoff")
    assert len(row["offers"]) == (2 if case == "duplicate" else 3)
    _persist_catalog(tmp_path, task, row, {"legacy": 3, "cutoff": MAX_CATALOG_OFFERS, "duplicate": 2}[case])


def test_unverified_empty_prices_is_not_sold_out(tmp_path, monkeypatch, capsys):
    rejected = route("ZZZ", "YYY")
    rejected["prices"] = []
    row = fetch(tmp_path, monkeypatch, "ZZZ", rejected, direct_only=False)
    assert row["status"] == "error" and not row["complete"]
    assert "prices 清單為空" in capsys.readouterr().out


@pytest.mark.parametrize("legacy_first", [False, True])
@pytest.mark.parametrize("collect_catalog", [False, True])
def test_legacy_alias_does_not_displace_distinct_flights_in_cache_and_store(
    tmp_path, monkeypatch, legacy_first, collect_catalog
):
    from backend.database import migrate
    from backend.store import Store
    from v3_tests.test_itinerary import leg

    sector = leg("BKI", "TPE", "2030-03-30 08:00:00", "2030-03-30 12:00:00")
    verified = {"sectors": [sector], "prices": [{"price": 4099, "routeSearchToken": "a"}]}
    legacy = dict(sector, departureTime=sector["goTime"], arrivalTime=sector["toTime"],
                  prices=[{"price": 4099, "routeSearchToken": "b"}])
    routes = [legacy, verified] if legacy_first else [verified, legacy]
    for number, price in [("XX1235", 4200), ("XX1236", 4300)]:
        routes.append({"sectors": [dict(sector, flightNo=number)], "prices": [{"price": price}]})
    post = Mock(return_value=response(routes))
    monkeypatch.setattr("requests.post", post)
    task = TaskSpec(name="test", origin="BKI", destination="TPE", rolling_days=1, direct_only=False)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.collect_catalog = collect_catalog
        row = provider.fetch(task, NOW.date(), "Ct", NOW)
        cached = provider.fetch(task, NOW.date(), "Ct", NOW)
    post.assert_called_once()
    assert row["complete"] and row["price_minor"] == 409900
    assert [offer["price_minor"] for offer in row["offers"]] == [409900, 420000, 430000]
    assert row["offers"][0]["itinerary"]["legs"][0]["flight_number"] == "XX1234"
    assert cached["offers"] == row["offers"]
    if collect_catalog:
        assert len(row["catalog"]["offers"]) == 4
        assert cached["catalog"] == row["catalog"]
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    key = store.create_task(task, NOW)["id"]
    store.enqueue(key, NOW)
    run = store.claim(NOW)["id"]
    saved = store.record_price(run, NOW.date(), "Ct", NOW, status=row["status"],
                               complete=row["complete"], price_minor=row["price_minor"],
                               flight=row.get("flight"), offers=row["offers"], catalog=row.get("catalog"))
    assert saved["price_minor"] == 409900


def test_equal_price_and_time_verified_airports_remain_distinct(tmp_path, monkeypatch):
    routes = [full_route("BKK", airport, 40) for airport in ("BKK", "DMK")]
    for item in routes:
        item["sectors"][0]["flightNo"] = "XX1234"
    row = fetch(tmp_path, monkeypatch, "BKK", *routes, direct_only=False)
    assert row["complete"]
    assert [offer["price_minor"] for offer in row["offers"]] == [4000, 4000]
    assert {offer["itinerary"]["legs"][-1]["arrival_airport"] for offer in row["offers"]} == {"BKK", "DMK"}
