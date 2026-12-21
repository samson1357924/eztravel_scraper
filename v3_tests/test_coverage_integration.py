"""Independent itinerary coverage through offline worker, history and alerts."""

from datetime import timedelta

import pytest

from backend.best_fare import samples
from backend.offers import comparison
from backend.services import MonitorService
from v3_tests import test_detail, test_scope_gap
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_itinerary import nonstop, via
from v3_tests.test_scoped_round import task_spec

worker = test_scope_gap.worker
post = test_detail.post


def listing(broken, direct=4197, connecting=3600):
    transfer = via()
    transfer[-1]["arrivalAirportCode"] = "TSA"
    routes = {
        "direct": dict(sectors=[nonstop()], prices=[{"price": direct}]),
        "connecting": dict(
            sectors=transfer, arrivalCityCode="TPE", arrivalAirportCode="TSA",
            prices=[{"price": connecting}],
        ),
    }
    if broken:
        routes[broken]["prices"].append({"price": "broken"})
    return response(list(routes.values()))


def collect(worker, key, now):
    worker.now = lambda: now
    store = worker.store
    store.enqueue(key, now)
    done = worker.run_one(store.claim(now))
    assert not store.unfinished_evaluations(task_id=key)
    return done


@pytest.mark.parametrize("selected,broken", [("direct", "connecting"), ("connecting", "direct")])
@pytest.mark.parametrize("best", [False, True])
def test_clean_scope_retains_prices_alerts_and_cache(worker, post, tmp_path, selected, broken, best):
    store = worker.store
    spec = task_spec(
        retain_connecting=True, direct_only=selected == "direct", connecting_only=selected == "connecting",
        best_fare=best, rules={}, notify_first=True,
    )
    key = store.create_task(spec, NOW)["id"]
    post.side_effect = [listing(broken), listing(broken, 4617, 3800)]
    first = collect(worker, key, NOW)
    assert first["status"] == "succeeded" and first["requests"] == 2
    coverage = comparison(store, key, first["id"], DAY)
    assert coverage["complete"] and coverage["covered_sources"] == ["Ct", "EzTravel"]
    expected = 419700 if selected == "direct" else 360000
    assert coverage["offers"][0]["price_minor"] == expected
    last = coverage["offers"][0]["itinerary"]["legs"][-1]
    assert last["arrival_city"] == "TPE"
    assert last["arrival_airport"] == ("TPE" if selected == "direct" else "TSA")
    for scope in ("all", "direct", "connecting"):
        row, = store.list_prices(key, source="Ct", scope=scope, audit=True)
        assert row["complete"] == row["comparison_eligible"] == (scope == selected)
        facts = row["diagnostic"]
        assert facts.get("reason") == (None if scope == selected else "invalid_response")
        detail = facts["coverage"][scope]
        assert detail["affected_routes"] == detail["affected_offers"] == int(scope != selected)
        assert detail["issues"].get("price", 0) == int(scope != selected)
    again = collect(worker, key, NOW + timedelta(seconds=5))
    assert again["status"] == "succeeded" and again["requests"] == 0
    events = store.list_events(key)
    assert sorted(event["payload"]["source"] for event in events) == (["Ct"] if best else ["Ct", "EzTravel"])
    assert post.call_count == 2
    report = MonitorService(tmp_path).reliability(key, NOW, NOW + timedelta(minutes=1), None, None, None)
    for source in report.sources:
        assert source.fresh == source.cached == source.price == source.attempts == 1
        assert source.errors == source.incomplete == 0


@pytest.mark.parametrize("best", [False, True])
def test_partial_selected_source_still_requires_complete_cross_source_winner(worker, post, best):
    spec = task_spec(retain_connecting=True, direct_only=True, best_fare=best, rules={}, notify_first=True)
    post.side_effect = [listing("direct"), listing("connecting", 4617)]
    key, run = test_scope_gap.run(worker, spec)
    assert run["status"] == "partial"
    coverage = comparison(worker.store, key, run["id"], DAY)
    assert not coverage["complete"] and coverage["covered_sources"] == ["EzTravel"]
    assert not list(samples(worker.store, key, spec))
    events = worker.store.list_events(key)
    assert [event["payload"]["source"] for event in events] == ([] if best else ["EzTravel"])


def test_switch_uses_only_complete_inactive_history(worker, post):
    store = worker.store
    spec = task_spec(
        retain_connecting=True, connecting_only=True, best_fare=True, rules={}, notify_first=True,
        history_low=True,
    )
    key = store.create_task(spec, NOW)["id"]
    post.side_effect = [
        listing("connecting"), listing("connecting", 4617),
        listing(None, 4300), listing(None, 4600),
        listing(None, 4100), listing(None, 4500),
    ]
    assert collect(worker, key, NOW)["status"] == "partial"
    assert not store.list_events(key)
    assert not list(samples(store, key, spec))
    direct = spec.model_copy(update={"connecting_only": False, "direct_only": True})
    store.update_task(key, direct, 1, NOW + timedelta(minutes=1))
    inactive, = samples(store, key, direct)
    assert not inactive["selected"] and inactive["price_minor"] == 419700
    assert collect(worker, key, NOW + timedelta(hours=1))["status"] == "succeeded"
    assert not store.list_events(key)
    assert collect(worker, key, NOW + timedelta(hours=2))["status"] == "succeeded"
    event, = store.list_events(key)
    assert event["rule"] == "history_low"
    assert event["payload"]["baseline_minor"] == 419700
    assert event["payload"]["price_minor"] == 410000
    assert post.call_count == 6


@pytest.mark.parametrize("broken,requests", [("connecting", 3), ("direct", 1)])
def test_only_clean_selected_scope_permits_supplements(worker, post, broken, requests):
    from v3_tests.test_fare_matching import expanded, offer
    from v3_tests.test_worker_conditions import result

    spec = task_spec(retain_connecting=True, direct_only=True, sources=("Ct",), enrich_conditions=True)
    payload = listing(broken)
    direct = offer(4197)
    payload.json.return_value["data"]["routings"][0]["prices"][0] = direct
    post.side_effect = [payload, result([expanded(direct, "成人20KG")]), result(None)]
    key, run = test_scope_gap.run(worker, spec)
    assert run["requests"] == post.call_count == requests
    row, = worker.store.list_prices(key)
    assert row["offers"][0].get("baggage_kg") == (20 if broken == "connecting" else None)
