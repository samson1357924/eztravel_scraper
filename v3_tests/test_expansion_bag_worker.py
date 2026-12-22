"""Guarded notification lookups with synthetic responses and an isolated ledger."""
import pytest

from v3_tests.test_catalog_worker import worker as worker, http as http, run, task
from v3_tests.test_detail import DAY, response
from v3_tests.test_fare_matching import expanded, offer
from v3_tests.test_scoped_collection import direct
from v3_tests.test_transient_cache import used
from v3_tests.test_worker_expansion import reply


@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("policy,checked,expected", [
    ("never", False, 0), ("never", True, 1), ("notify", True, 3), ("always", True, 3),
])
def test_baggage_attempts(worker, http, tmp_path, catalog, policy, checked, expected):
    worker.collect_catalog = catalog
    key = task(worker, enrichment=policy, notify_baggage=checked)
    a, b = offer(4000), offer(4200)
    http.side_effect = [
        response([dict(direct(), prices=[a, b])]),
        reply([expanded(b), expanded(a)]), reply(None), reply(None),
    ]
    rid = run(worker, key)["id"]
    assert worker.supplement(key, rid, DAY, guard=lambda: False)[1] == 0
    assert worker.supplement(key, rid, DAY, version=1)[1] == 0
    if policy == "never":
        assert worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0) == (None, 0)
    assert http.call_count == (4 if policy == "always" else 1)
    attempts = [worker.supplement(key, rid, DAY, guard=lambda: True)[1] for _ in range(3)]
    assert attempts == [0 if policy == "always" else expected, 0, 0]
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == expected + 1
    if expected:
        assert http.call_args_list[1].args[0].endswith("/prices")
        saved = worker.store.list_prices(key)[0]["offers"]
        assert [item["checked_baggage"] for item in saved] == [False, False]


@pytest.mark.parametrize("catalog", [False, True])
def test_missing_prices_consumes_one_attempt(worker, http, tmp_path, catalog):
    worker.collect_catalog = catalog
    key = task(worker, enrichment="never", notify_baggage=True)
    http.side_effect = [response([dict(direct(), prices=[offer(4000)])]), reply(None)]
    rid = run(worker, key)["id"]
    for expected in (1, 0, 0):
        assert worker.supplement(key, rid, DAY, guard=lambda: True)[1] == expected
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 2
    assert worker.store.list_prices(key)[0]["offers"][0]["price_minor"] == 400000
