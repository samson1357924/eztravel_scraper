from datetime import timedelta

import pytest

from backend import expansion_jobs as jobs
from backend.worker import Worker
from v3_tests.test_catalog_worker import worker as worker, http as http, run, task
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_fare_matching import expanded, offer
from v3_tests.test_scoped_collection import direct
from v3_tests.test_transient_cache import used
from v3_tests.test_worker_expansion import reply


@pytest.fixture(autouse=True)
def isolate_schedule(monkeypatch):
    from backend.store import Store

    monkeypatch.setattr(Store, "enqueue_due", lambda *_, **kw: None)


def queue(worker, http, *penalties, queued_at=NOW):
    price = offer(4000)
    responses = [reply([expanded(price)]), *penalties]
    key = task(worker, enrichment="manual")
    http.side_effect = [response([dict(direct(), prices=[price])]), *responses]
    rid = run(worker, key)["id"]
    args = (worker.data_dir, key, rid, DAY.isoformat(), 1, "Ct", 0, 0, queued_at)
    jobs.enqueue(*args)
    return args


@pytest.mark.parametrize("limited", [False, True])
def test_dispatch(worker, http, tmp_path, limited):
    args = queue(worker, http, response(status=429) if limited else reply(None))
    more = (*args[:-2], 1, NOW)
    jobs.enqueue(*more)
    worker.tick()
    saved = jobs.lookup(*args)
    assert saved["status"] == ("partial" if limited else "complete")
    assert saved["requests"] == 2
    quote = saved["result"]["quotes"][0]
    assert quote["status"] == "verified" and quote["offer"]["checked_baggage"] is False
    assert jobs.lookup(*more)["status"] == "queued"
    worker.tick()
    assert jobs.lookup(*more)["requests"] == 0
    assert jobs.lookup(*more)["result"]["quotes"] == []
    assert http.call_count == used(tmp_path) == worker.store.get_run(args[2])["requests"] == 3


@pytest.mark.parametrize("reason", ["restart", "expired", "offline"])
def test_unavailable(worker, http, tmp_path, reason):
    args = queue(worker, http, queued_at=NOW + timedelta(minutes=15) if reason == "expired" else NOW)
    if reason == "restart":
        worker = Worker(tmp_path, channels=worker.channels, now=lambda: NOW)
    elif reason == "offline":
        worker.live_enabled = False
    else:
        worker.now = lambda: NOW + timedelta(minutes=15)
    worker.tick()
    saved = jobs.lookup(*args)
    assert saved["status"] == "unavailable" and saved["requests"] == 0
    assert http.call_count == 1


def test_full_result_not_replayed(worker, http, monkeypatch):
    args = queue(worker, http, reply(None))
    monkeypatch.setattr(jobs, "_MAX_BYTES", 512)
    worker.tick()
    worker.tick()
    saved = jobs.lookup(*args)
    assert saved["status"] == "failed" and saved["requests"] == 2 and saved["result"] is None
    assert http.call_count == 3


def test_collision_after_always(worker, http, tmp_path):
    key = task(worker, enrichment="always")
    prices = [offer(4000 + n) for n in range(4)]
    other = dict(direct(), prices=prices[3:])
    other["sectors"][0]["flightNo"] = "XX5678"
    http.side_effect = [
        response([dict(direct(), prices=prices[:3]), other]),
        reply([expanded(prices[0])]), reply(None), reply([expanded(prices[0])]),
    ]
    rid = run(worker, key)["id"]
    assert worker.store.list_prices(key)[0]["offers"][0]["checked_baggage"] is False
    args = (tmp_path, key, rid, DAY.isoformat(), 1, "Ct", 3, 0, NOW)
    jobs.enqueue(*args)
    worker.tick()
    assert jobs.lookup(*args)["requests"] == 1
    assert worker.store.list_prices(key)[0]["offers"][0].get("checked_baggage") is None
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 4


@pytest.mark.parametrize("ledger_corrupt", [False, True])
def test_mailbox_failure_dispatches_expansion_only_when_shared_state_verifiable(
    worker, http, tmp_path, monkeypatch, ledger_corrupt
):
    from unittest.mock import Mock
    from backend.alerts import DeliveryMailboxError

    args = queue(worker, http, reply(None))
    if ledger_corrupt:
        (tmp_path / ".request_ledger.json").write_text("{corrupt")
    monkeypatch.setattr("backend.alerts.deliver_due", Mock(side_effect=DeliveryMailboxError))
    worker.tick()
    saved = jobs.lookup(*args)
    if ledger_corrupt:
        assert saved["status"] == "queued"
        assert http.call_count == 1
    else:
        assert saved["status"] == "complete"
        assert saved["requests"] == 2
        assert http.call_count == 3


@pytest.mark.parametrize("code", [401, 403])
def test_expansion_denial_preserves_base_and_logs_once(worker, http, capsys, code):
    import json

    args = queue(worker, http, response(status=code))
    worker.tick()
    assert jobs.lookup(*args)["status"] == "partial"
    assert worker.store.get_run(args[2])["status"] == "succeeded"
    events = map(json.loads, capsys.readouterr().err.splitlines())
    event, = [row for row in events if row["event"] == "access_denied"]
    assert event["http_status"] == code and event["origin"] == "response"
