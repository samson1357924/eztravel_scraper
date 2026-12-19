"""Per-run offer coverage and exact money over the authenticated API."""

from datetime import timedelta

import pytest

from backend.contracts import TaskSpec
from v3_tests import test_api
from v3_tests.test_api import API, DAY, NOW, browser, error

data = test_api.data
client = test_api.client


def setup_run(store, *, status="succeeded", legacy=False, amount=50000):
    spec = TaskSpec(
        origin="TPE", destination="KIX", start_date=DAY, end_date=DAY,
        name="test", direct_only=True,
    )
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    offers = [
        dict(price_minor=amount, source="Ct", overseas=True, ticketing_minutes=60),
        dict(price_minor=amount, source="Ct", overseas=True, ticketing_minutes=5),
        dict(price_minor=amount + 10, source="Ct"),
    ]
    store.record_price(
        rid, NOW.date(), "Ct", NOW, "price", amount, offers=None if legacy else offers
    )
    if status == "partial":
        store.record_price(rid, NOW.date(), "EzTravel", NOW, "error", complete=False)
    elif status == "sold_out":
        store.record_price(rid, NOW.date(), "EzTravel", NOW, "sold_out")
        status = "succeeded"
    else:
        store.record_price(
            rid, NOW.date(), "EzTravel", NOW, "price", amount,
            offers=[dict(price_minor=amount, source="EzTravel",
                         change_currency="TWD", change_fee_minor=amount)],
        )
    store.finish(rid, status, NOW, completed=2)
    return f"{API}/tasks/{key}/offers?run_id={rid}&departure_date={DAY}", key


def test_ranked_offers_exact_amount_and_order(client, data):
    amount = 2**54 + 1
    path, _ = setup_run(client.app.state.monitor, amount=amount)
    with browser(data) as anon:
        error(anon.get(path), 401)
    response = client.get(path + "&version=1")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["complete"] and result["direct_only"]
    assert result["covered_sources"] == result["sources"] == ["Ct", "EzTravel"]
    a, b, c = result["offers"]
    assert a["ticketing_minutes"] == 60 and b["ticketing_minutes"] == 5
    assert c["source"] == "EzTravel" and c["overseas"] is None
    assert c["price_minor"] == c["change_fee_minor"] == str(amount)
    assert c["observed_at"].startswith(DAY)
    error(client.get(path + "&version=2"), 409)
    error(client.get(path.replace(DAY, "bad")), 422)
    assert not client.get(path.replace(DAY, "2031-04-02")).json()["offers"]


@pytest.mark.parametrize("status,legacy,expected,complete", [
    ("sold_out", False, ["Ct", "EzTravel"], True),
    ("partial", False, ["Ct"], False),
    ("succeeded", True, ["EzTravel"], False),
])
def test_coverage(client, status, legacy, expected, complete):
    path, _ = setup_run(client.app.state.monitor, status=status, legacy=legacy)
    result = client.get(path).json()
    assert result["complete"] is complete
    assert result["covered_sources"] == expected
    assert {row["source"] for row in result["offers"]} == ({"EzTravel"} if legacy else {"Ct"})


def test_other_task_and_changed_sources(client):
    store = client.app.state.monitor
    path, key = setup_run(store)
    _, other = setup_run(store)
    error(client.get(path.replace(key, other)), 404)
    spec = TaskSpec.model_validate(store.get_task(key)["spec"] | {"sources": ["Ct"]})
    store.update_task(key, spec, 1, NOW)
    error(client.get(path), 404)


@pytest.mark.parametrize("age,parsed,cross_midnight,covered", [
    (59, True, False, ["Ct", "EzTravel"]),
    (60, True, False, ["EzTravel"]),
    (61, True, False, ["EzTravel"]),
    (1, False, False, ["EzTravel"]),
    (1, True, True, []),
])
def test_coverage_uses_completed_observations_and_run_snapshot(
    client, age, parsed, cross_midnight, covered
):
    store = client.app.state.monitor
    spec = TaskSpec(
        name="trip", origin="TPE", destination="KIX", start_date=DAY, end_date=DAY,
        alert_ttl_minutes=1, timezone="Asia/Taipei",
    )
    finished = NOW.replace(hour=16) if cross_midnight else NOW + timedelta(minutes=1)
    started = finished - timedelta(seconds=age)
    key = store.create_task(spec, started)["id"]
    rid = store.enqueue(key, started)["id"]
    store.claim(started)
    for source, stamp, amount in (("Ct", started, 100), ("EzTravel", finished, 200)):
        store.record_price(
            rid, NOW.date(), source, stamp, "price", amount,
            complete=parsed or source != "Ct",
            offers=[dict(source=source, price_minor=amount)],
        )
    store.finish(rid, "succeeded" if parsed else "partial", finished, completed=2)
    # A subsequent edit cannot make an expired observation comparable again.
    store.update_task(
        key, spec.model_copy(update={"alert_ttl_minutes": 10}), 1, finished + timedelta(days=1)
    )
    result = client.get(f"{API}/tasks/{key}/offers?run_id={rid}&departure_date={DAY}").json()
    assert result["covered_sources"] == covered
    assert [offer["source"] for offer in result["offers"]] == covered
    assert result["complete"] is (len(covered) == 2)
