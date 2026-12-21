"""Real isolated worker and ledger, synthetic supplier exchanges."""
from datetime import timedelta
import json

import pytest

from backend.worker import Worker
from v3_tests.test_catalog_worker import worker as worker, http as http, run, task
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_fare_matching import expanded, offer
from v3_tests.test_scoped_collection import direct
from v3_tests.test_transient_cache import used


def reply(data):
    result = response()
    result.iter_content.return_value = [json.dumps(dict(head=dict(code=0), data=data)).encode()]
    return result


@pytest.mark.parametrize("policy", ["always", "manual", "notify"])
def test_shared(worker, http, tmp_path, policy):
    key = task(worker, enrichment=policy)
    price = offer(4000)
    http.side_effect = [response([dict(direct(), prices=[price])]), reply([expanded(price)]), reply(None)]
    rid = run(worker, key)["id"]
    options = dict(version=1, source="Ct", ordinal=0)
    if policy != "always":
        assert http.call_count == 1
        result, count = worker.expand(key, rid, DAY, **options)
        assert count == 2 and result["total"] == 1
        kwargs = dict(version=1) if policy == "manual" else dict(guard=lambda: True)
        assert worker.supplement(key, rid, DAY, **kwargs)[1] == 0
    result, count = worker.expand(key, rid, DAY, **options)
    assert count == 0 and result["quotes"][0]["status"] == "verified"
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 3
    assert worker.store.list_prices(key)[0]["offers"][0]["checked_baggage"] is False
    restarted = Worker(tmp_path, channels=worker.channels, now=lambda: NOW)
    assert restarted.expand(key, rid, DAY, **options) == (None, 0)
    worker.now = lambda: NOW + timedelta(minutes=15)
    assert worker.expand(key, rid, DAY, **options) == (None, 0)
    assert http.call_count == 3


def test_shared_across_sources_stop_and_guard(worker, http, tmp_path):
    from v3_tests.test_scoped_round import task_spec

    key = worker.store.create_task(task_spec(enrichment="manual"), NOW)["id"]
    a, b = offer(4200), offer(4300)
    http.side_effect = [
        response([dict(direct(), prices=[a])]), response([dict(direct(), prices=[b])]),
        reply([expanded(a), expanded(b)]), reply(None), response(status=429),
    ]
    rid = run(worker, key)["id"]
    options = dict(version=1, source="Ct", ordinal=0)
    assert worker.expand(key, rid, DAY, **options, guard=lambda: False) == (None, 0)
    assert worker.expand(key, rid, DAY, **dict(options, version=2)) == (None, 0)
    result, count = worker.expand(key, rid, DAY, **options)
    assert count == 3 and result["status"] == "partial"
    assert result["quotes"][1]["offer"]["checked_baggage"] is False
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 5
    payload = http.call_args_list[2].kwargs["json"]["data"]
    assert payload["ctripToken"] == a["routeSearchToken"]
    assert payload["eztravelToken"] == b["routeSearchToken"]
    assert "resourceType" not in payload


def test_cached_sibling_and_eviction(worker, http):
    key = task(worker, enrichment="manual")
    http.return_value = response([dict(direct(), prices=[offer(4000)])])
    first = run(worker, key)
    hit = run(worker, key, 1)
    options = dict(version=1, source="Ct", ordinal=0)
    assert worker.expand(key, hit["id"], DAY, **options) == (None, 0)
    worker._expansions.MAX_BYTES = 1
    assert worker.expand(key, first["id"], DAY, **options) == (None, 0)
    assert http.call_count == 1


@pytest.mark.parametrize("supplement", [False, True])
def test_repeated_id_revokes_saved_result(worker, http, tmp_path, supplement):
    from backend import expansion_jobs as jobs

    key = task(worker, enrichment="manual")
    a, b = offer(4200), offer(4300)
    first = dict(direct(), prices=[a])
    second = dict(direct(), prices=[b])
    second["sectors"][0]["flightNo"] = "XX5678"
    http.side_effect = [
        response([first, second]), reply([expanded(a)]), reply(None), reply([expanded(a)]),
    ]
    rid = run(worker, key)["id"]
    args = (tmp_path, key, rid, DAY.isoformat(), 1, "Ct", 0, 0, NOW)
    jobs.enqueue(*args)
    job = jobs.claim(tmp_path, NOW)
    result, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0)
    assert result["quotes"][0]["status"] == "verified"
    jobs.finish(tmp_path, job, "complete", count, NOW, result)
    assert jobs.lookup(*args)["result"]
    if supplement:
        assert worker.supplement(key, rid, DAY, version=1)[1] == 1
        assert worker.store.list_prices(key)[0]["offers"][0]["condition_status"] == "unmatched"
    else:
        result, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=1)
        assert count == 1 and result["quotes"][0]["status"] == "ambiguous"
    saved = jobs.lookup(*args)
    assert saved["status"] == "unavailable" and saved["result"] is None and saved["requests"] == 2
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 4


def test_legacy_direct_day_keeps_original_join(tmp_path, monkeypatch):
    from v3_tests.test_worker_conditions import setup, listings, prices, ranked, result

    monkeypatch.setenv("EZTRAVEL_FARE_CATALOG", "1")
    worker, http, execute = setup(tmp_path, monkeypatch)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    http.side_effect = [*listings(rows), prices(rows), result(None), result(None), prices(rows), result(None)]
    done = execute()
    assert http.call_count == done["requests"] == 7
    assert all(row["checked_baggage"] is not None for row in ranked(worker, done))
