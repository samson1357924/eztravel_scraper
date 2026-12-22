"""The catalog's storage cap is independent of the original top-three join."""
import pytest

from backend.alerts import deliver_due, evaluate_run
from v3_tests.test_catalog_worker import worker as worker, http as http, run, task
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_fare_matching import expanded, offer
from v3_tests.test_scoped_collection import direct
from v3_tests.test_transient_cache import used
from v3_tests.test_worker_expansion import reply


@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("policy", ["never", "notify", "always", "manual"])
def test_capped_list_keeps_top_three_conditions(worker, http, tmp_path, catalog, policy):
    worker.collect_catalog = catalog
    key = task(worker, enrichment=policy, notify_baggage=policy != "manual",
               notify_first=True, target_price_minor=500000)
    prices = [offer(4000 + i) for i in range(501)]
    http.side_effect = [
        response([dict(direct(), prices=prices)]),
        reply([expanded(p, "成人20KG") for p in prices[:3]]),
        reply(None), reply(None), reply(None),
    ]
    rid = run(worker, key)["id"]
    assert worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0) == (None, 0)
    if policy == "manual":
        assert worker.supplement(key, rid, DAY, version=1)[1] == 4
    else:
        evaluate_run(worker.store, rid, NOW, ["line", "telegram"])
        sent = []
        deliver_due(worker.store, NOW, lambda _, text: sent.append(text) or True,
                    supplement=worker.supplement)
        assert len(sent) == 2 and all("4,000" in text and "20 kg" in text for text in sent)
    saved, = worker.store.list_prices(key)
    assert [item["baggage_kg"] for item in saved["offers"]] == [20] * 3
    assert used(tmp_path) == http.call_count == (2 if policy == "never" else 5)


@pytest.mark.parametrize("case", ["pagination", "cached", "too_many"])
def test_cap_does_not_bypass_join_guards(worker, http, case):
    key = task(worker, enrichment="always")
    count = 2049 if case == "too_many" else 501
    prices = [offer(4000 + i) for i in range(count)]
    listing = response([dict(direct(), prices=prices)])
    if case == "pagination":
        listing.json.return_value["data"]["hasMore"] = True
    http.side_effect = [listing, reply(None)]
    run(worker, key)
    if case == "cached":
        run(worker, key, elapsed=1)
        assert http.call_count == 2
    else:
        assert http.call_count == 1


def test_interrupted_capped_enrichment_never_replays_prices(worker, http, tmp_path):
    key = task(worker, enrichment="always")
    prices = [offer(4000 + i) for i in range(501)]
    http.side_effect = [
        response([dict(direct(), prices=prices)]),
        reply([expanded(p, "成人20KG") for p in prices[:3]]), response(status=429),
    ]
    done = run(worker, key)
    assert done["status"] == "succeeded" and done["requests"] == 3
    assert worker.expand(key, done["id"], DAY, version=1, source="Ct", ordinal=0) == (None, 0)
    saved, = worker.store.list_prices(key)
    assert saved["complete"] and saved["price_minor"] == 400000
    assert [item["baggage_kg"] for item in saved["offers"]] == [20] * 3
    assert used(tmp_path) == http.call_count == 3
