"""Unranked incomplete offers are visible only through the read-only comparison."""

from copy import deepcopy

import pytest

from backend.contracts import TaskSpec
from backend.offers import comparison
from backend.schema import price_observations
from v3_tests import test_api
from v3_tests.test_api import API, browser, error
from v3_tests.test_offer_api import setup_run
from v3_tests.test_scope_record import DAY, NOW, nonstop, projection, via

data = test_api.data
client = test_api.client


def seed(store, second="incomplete"):
    spec = TaskSpec(
        name="demo", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        direct_only=True, retain_connecting=True,
    )
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    for source, amount in (("Ct", 419700), ("EzTravel", 461700)):
        state = second if source == "EzTravel" else "incomplete"
        if state == "unavailable":
            store.record_price(rid, DAY, source, NOW, "error", complete=False,
                               diagnostic={"cached": False, "reason": "read_timeout"})
            continue
        if state == "scope_gap":
            gap = {"status": "scope_gap", "price_minor": None, "complete": False}
            store.record_price(rid, DAY, source, NOW, **gap, other_scopes={"all": gap, "connecting": gap})
            continue
        direct = projection([nonstop()], amount)
        transfer = projection(via(), amount + 5000)
        for row in (direct, transfer):
            row["complete"] = state == "complete"
            row["offers"][0]["source"] = source
        combined = deepcopy(direct)
        combined["offers"].extend(transfer["offers"])
        store.record_price(
            rid, DAY, source, NOW, **direct,
            other_scopes={"all": combined, "connecting": transfer},
        )
    store.finish(rid, "partial", NOW, completed=2)
    return key, rid, f"{API}/tasks/{key}/offers?run_id={rid}&departure_date={DAY}"


@pytest.mark.parametrize("second", ["incomplete", "complete", "scope_gap", "unavailable"])
def test_candidate_coverage_and_rank_are_separate(client, second):
    store = client.app.state.monitor
    key, rid, url = seed(store, second)
    result = client.get(url).json()
    assert result["source_status"] == {"Ct": "incomplete", "EzTravel": second}
    assert result["received_sources"] == (["Ct"] if second == "unavailable" else ["Ct", "EzTravel"])
    assert result["covered_sources"] == (["EzTravel"] if second == "complete" else [])
    assert [o["source"] for o in result["offers"]] == result["covered_sources"]
    prices = [419700, 461700] if second == "incomplete" else [419700]
    assert [o["price_minor"] for o in result["candidates"]] == prices
    assert not result["complete"]
    transfer = client.get(url + "&scope=connecting").json()
    assert [o["price_minor"] for o in transfer["candidates"]] == [p + 5000 for p in prices]
    assert comparison(store, key, rid, DAY, fresh_at=NOW)["candidates"] == []
    assert not store.list_prices(key, source="Ct", audit=True)[0]["comparison_eligible"]
    assert not store.list_events(key)


def test_candidates_require_access_and_matching_itinerary(client, data):
    store = client.app.state.monitor
    key, _, url = seed(store)
    with browser(data) as anon:
        error(anon.get(url), 401)
    other, _, _ = seed(store)
    error(client.get(url.replace(key, other)), 404)
    changed = projection([nonstop()], 419700)["offers"]
    changed[0]["itinerary"]["legs"][0].update(arrival_airport="KIX", arrival_city="OSA")
    with store.write() as conn:
        p = price_observations
        conn.execute(p.update().where(p.c.source == "Ct", p.c.task_id == key).values(offers=changed))
    result = client.get(url).json()
    assert [o["source"] for o in result["candidates"]] == ["EzTravel"]
    assert not result["offers"]


def test_legacy_missing_details_are_not_guessed(client):
    url, _ = setup_run(client.app.state.monitor, legacy=True)
    result = client.get(url).json()
    assert result["source_status"]["Ct"] == "no_details"
    assert not result["candidates"]


def test_dedicated_candidates_require_route_proof(client):
    store = client.app.state.monitor
    spec = TaskSpec(name="demo", origin="BKI", destination="TPE", start_date=DAY,
                    end_date=DAY, direct_only=True, sources=("Ct",))
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    row = projection([nonstop()], 419700)
    row["complete"] = False
    leg = row["offers"][0]["itinerary"]["legs"][0]
    leg.update(arrival_airport="HND", arrival_city="TYO")
    with pytest.raises(ValueError):
        store.record_price(rid, DAY, "Ct", NOW, **row)
    leg.update(arrival_airport="TSA", arrival_city="TPE")
    row["offers"].append(dict(price_minor=469700, source="Ct"))
    store.record_price(rid, DAY, "Ct", NOW, **row)
    store.finish(rid, "partial", NOW, completed=1)
    result = comparison(store, key, rid, DAY)
    assert not result["offers"]
    candidate, = result["candidates"]
    assert candidate["itinerary"]["legs"][0]["arrival_airport"] == "TSA"
