"""Dedicated direct searches preserve itinerary evidence from collection to reuse."""

import json

import pytest

from backend.auth import set_password
from backend.detail import DetailProvider
from backend.offers import comparison
from v3_tests import test_detail, test_scope_gap
from v3_tests.test_api import API, PASSWORD, browser, login
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_itinerary import leg, nonstop
from v3_tests.test_scoped_round import task_spec

worker = test_scope_gap.worker
post = test_detail.post


def route(airport, price):
    codes = dict(arrivalCityCode="TPE", arrivalAirportCode=airport)
    return dict(sectors=[dict(nonstop(), **codes)], prices=[{"price": price}], **codes)


def direct_spec():
    return task_spec(direct_only=True, sources=("Ct",), rules={}, target_price_minor=500000)


@pytest.mark.parametrize("damage", ["airport", "empty", "null", "flight", "day", "price"])
def test_damaged_dedicated_evidence_cannot_trigger_alert(worker, post, tmp_path, damage):
    spec = direct_spec()
    post.return_value = response([route("TSA", 4197)])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(spec, DAY, "Ct", NOW)
    path = tmp_path / ".scraper_state.json.detail"
    cache = json.loads(path.read_text())
    entry, = cache["entries"].values()
    winner, = entry["offers"]
    sector, = winner["itinerary"]["legs"]
    if damage == "airport":
        sector["arrival_airport"] = "KHH"
    elif damage == "empty":
        winner["itinerary"] = {}
    elif damage == "null":
        winner["itinerary"] = None
    elif damage == "flight":
        entry["flight"]["flight_number"] = "XX9999"
    elif damage == "day":
        sector["departure"] = "2029-12-31T23:30:00"
    else:
        winner["price_minor"] += 1
    path.write_text(json.dumps(cache))

    key, done = test_scope_gap.run(worker, spec)
    assert done["status"] == "failed" and done["error"] == "provider"
    assert done["requests"] == 0 and post.call_count == 1
    assert not worker.store.list_prices(key, audit=True)
    assert not worker.store.list_events(key)


@pytest.mark.parametrize("summary_only", [True, False])
def test_dedicated_cache_preserves_legacy_direct_summary(worker, post, tmp_path, summary_only):
    spec = direct_spec()
    post.return_value = response([{"isDirectFlight": True, "prices": [{"price": 4197}]}])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(spec, DAY, "Ct", NOW)
    if summary_only:
        path = tmp_path / ".scraper_state.json.detail"
        cache = json.loads(path.read_text())
        entry, = cache["entries"].values()
        del entry["offers"]
        path.write_text(json.dumps(cache))
    key, done = test_scope_gap.run(worker, spec)
    assert done["status"] == "succeeded" and done["requests"] == 0
    assert post.call_count == 1
    row, = worker.store.list_prices(key, audit=True)
    assert row["comparison_eligible"] and row["price_minor"] == 419700
    assert all("itinerary" not in offer for offer in row["offers"] or [])
    assert len(worker.store.list_events(key)) == 1


@pytest.mark.parametrize("taipei", [False, True])
def test_incomplete_direct_search_preserves_verified_candidates(worker, post, tmp_path, taipei):
    spec = direct_spec()
    if taipei:
        routes = [route("TPE", 4197), route("TSA", 4700)]
        expected = [(419700, "TPE"), (470000, "TSA")]
    else:
        spec = spec.model_copy(update={"origin": "KIX", "destination": "HND"})
        sector = leg("KIX", "HND", "2030-01-01 09:00", "2030-01-01 10:30",
                     departureCityCode="OSA", arrivalCityCode="TYO")
        routes = [dict(sectors=[sector], prices=[{"price": 4197}])]
        expected = [(419700, "HND")]
    for item in routes:
        item["prices"].append({"price": "broken"})
    # An explicit legacy direct flag gives no evidence about the actual airport.
    routes.append({"isDirectFlight": True, "prices": [{"price": 4800}]})
    post.return_value = response(routes)
    key, done = test_scope_gap.run(worker, spec)
    assert done["status"] == "partial" and post.call_count == 1
    rid = done["id"]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        hit = provider.fetch(spec, DAY, "Ct", NOW)
    assert hit["requests"] == 0 and not hit["complete"]
    assert hit["offers"] == worker.store.list_prices(key)[0]["offers"]
    set_password(tmp_path, PASSWORD)
    with browser(tmp_path) as client:
        login(client)
        result = client.get(f"{API}/tasks/{key}/offers", params={"run_id": rid, "departure_date": DAY})
        assert result.status_code == 200
        data = result.json()
    assert not data["complete"] and not data["offers"] and not data["covered_sources"]
    assert [
        (item["price_minor"], item["itinerary"]["legs"][0]["arrival_airport"])
        for item in data["candidates"]
    ] == expected
    assert not comparison(worker.store, key, rid, DAY, fresh_at=NOW)["candidates"]
    assert not worker.store.list_prices(key, audit=True)[0]["comparison_eligible"]
    assert not worker.store.list_events(key)
