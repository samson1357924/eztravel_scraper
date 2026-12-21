"""Only synthetic, isolated worker requests, never the live service."""

from datetime import timedelta
import sqlite3

import pytest

import request_ledger
from backend import enrichment_jobs
from backend.contracts import TaskSpec
from backend.worker import Worker
from v3_tests.test_worker_conditions import (
    DAY, NOW, Channels, check_count, listings, offer, prices, ranked, result, setup,
)


def collected(tmp_path, monkeypatch, mode="notify"):
    worker, http, _ = setup(tmp_path, monkeypatch, enabled=False)
    spec = TaskSpec(name="deferred", origin="AAA", destination="BBB", direct_only=True,
                    start_date=DAY, end_date=DAY, enrichment=mode, enabled=False)
    task = worker.store.create_task(spec, NOW)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    http.side_effect = [
        *listings(rows), prices(rows), result({"rebookTag": "TWD30起"}),
        result({"rebookTag": "TWD20起"}), prices(rows), result(None),
    ]
    worker.store.enqueue(task["id"], NOW)
    done = worker.run_one(worker.store.claim(NOW))
    assert done["status"] == "succeeded"
    check_count(tmp_path, http, done, 7 if mode == "always" else 2)
    return worker, http, done


def test_notify_once_across_replay(tmp_path, monkeypatch):
    worker, http, done = collected(tmp_path, monkeypatch)
    args = done["task_id"], done["id"], DAY
    assert worker.supplement(*args, guard=lambda: False) == ("unavailable", 0)
    assert worker.supplement(*args, guard=lambda: True) == ("partial", 5)
    assert worker.supplement(*args, guard=lambda: True) == ("unavailable", 0)
    assert [o["condition_status"] for o in ranked(worker, done)] == ["matched", "partial", "matched"]
    check_count(tmp_path, http, worker.store.get_run(done["id"]), 7)
    assert not worker.store.list_events(done["task_id"])


@pytest.mark.parametrize("case", ["cache", "restart", "expired", "disabled", "always"])
def test_deferred_no_repeat(tmp_path, monkeypatch, case):
    worker, http, done = collected(tmp_path, monkeypatch, "always" if case == "always" else "notify")
    if case == "cache":
        worker.store.enqueue(done["task_id"], NOW)
        done = worker.run_one(worker.store.claim(NOW))
    elif case == "restart":
        worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    elif case == "expired":
        worker.now = lambda: NOW + timedelta(days=1)
    elif case == "disabled":
        worker.live_enabled = False
    assert worker.supplement(done["task_id"], done["id"], DAY, guard=lambda: True)[1] == 0
    assert http.call_count == (7 if case == "always" else 2)
    if case in ("cache", "restart"):
        assert all(o["condition_status"] == "skipped" for o in ranked(worker, done))


def test_manual_does_not_re_evaluate(tmp_path, monkeypatch):
    worker, http, done = collected(tmp_path, monkeypatch, "manual")
    args = done["task_id"], done["id"], DAY
    assert worker.supplement(*args, guard=lambda: True) == ("unavailable", 0)
    job = enrichment_jobs.enqueue(tmp_path, *args, 1, NOW)
    worker._manual_job()
    worker._manual_job()
    saved = enrichment_jobs.lookup(tmp_path, *args, NOW)
    assert saved == dict(job, status="partial", requests=5)
    check_count(tmp_path, http, worker.store.get_run(done["id"]), 7)
    assert not worker.store.list_events(done["task_id"])
    assert len(worker.store.list_prices(done["task_id"])) == 2


def test_manual_task_changed_during_final_response_keeps_usage_only(tmp_path, monkeypatch):
    worker, http, done = collected(tmp_path, monkeypatch, "manual")
    task_id, run_id = done["task_id"], done["id"]
    old = worker.store.get_task(task_id)
    changed = TaskSpec.model_validate(dict(old["spec"], name="renamed"))
    before = worker.store.list_prices(task_id)
    replies = http.side_effect

    def reply(*args, **kwargs):
        response = next(replies)
        if http.call_count == 7:
            worker.store.update_task(task_id, changed, 1, NOW)
        return response

    http.side_effect = reply
    job = enrichment_jobs.enqueue(tmp_path, task_id, run_id, DAY, 1, NOW)
    worker._manual_job()
    assert worker.store.get_task(task_id)["version"] == 2
    assert enrichment_jobs.lookup(tmp_path, task_id, run_id, DAY, NOW) == dict(job, status="unavailable", requests=5)
    assert worker.store.list_prices(task_id) == before
    check_count(tmp_path, http, worker.store.get_run(run_id), 7)


def test_manual_version_and_deadline(tmp_path, monkeypatch):
    worker, http, done = collected(tmp_path, monkeypatch, "manual")
    args = done["task_id"], done["id"], DAY
    old = worker.store.get_task(done["task_id"])
    changed = TaskSpec.model_validate(dict(old["spec"], name="renamed"))
    worker.store.update_task(done["task_id"], changed, 1, NOW)
    assert worker.supplement(*args, version=2) == ("unavailable", 0)
    assert worker.supplement(*args, version=1) == ("unavailable", 0)
    assert http.call_count == 2


def test_almost_expired_notify_has_no_supplement(tmp_path, monkeypatch):
    worker, http, done = collected(tmp_path, monkeypatch)
    args = done["task_id"], done["id"], DAY
    worker.now = lambda: NOW + timedelta(days=1, seconds=-5)
    assert worker.supplement(*args, guard=lambda: True) == ("unavailable", 0)
    assert http.call_count == 2


@pytest.mark.parametrize("case", ["rollback", "stop", "version"])
def test_notify_preflight_after_collection(tmp_path, monkeypatch, case):
    worker, http, done = collected(tmp_path, monkeypatch)
    if case == "rollback":
        worker.now = lambda: NOW - timedelta(seconds=1)
    elif case == "stop":
        worker.stop.set()
    else:
        old = worker.store.get_task(done["task_id"])
        changed = TaskSpec.model_validate(dict(old["spec"], name="renamed"))
        worker.store.update_task(done["task_id"], changed, 1, NOW)
    assert worker.supplement(
        done["task_id"], done["id"], DAY, guard=lambda: True,
    ) == ("unavailable", 0)
    assert http.call_count == 2


def test_deferred_network_releases_db_and_checks_stop_between_posts(tmp_path, monkeypatch):
    worker, http, done = collected(tmp_path, monkeypatch)
    checks = []
    replies = http.side_effect

    def first_request(*args, **kwargs):
        with sqlite3.connect(worker.store.path, timeout=0) as db:
            db.execute("BEGIN IMMEDIATE")
            checks.append(True)
        worker.stop.set()
        return next(replies)

    http.side_effect = first_request
    args = done["task_id"], done["id"], DAY
    assert worker.supplement(*args, guard=lambda: True)[1] == 1
    assert checks == [True]
    check_count(tmp_path, http, worker.store.get_run(done["id"]), 3)


@pytest.mark.parametrize("mode", ["manual", "notify"])
def test_only_guarded_notification_can_spend_last_slot(tmp_path, monkeypatch, mode):
    worker, http, done = collected(tmp_path, monkeypatch, mode)
    ledger = tmp_path / request_ledger.LEDGER_FILENAME
    request_ledger.update_policy(
        ledger, version=request_ledger.read_policy(ledger)["version"],
        daily_limit=3, warning_percent=80, reserve_percent=34,
    )
    args = done["task_id"], done["id"], DAY
    assert worker.supplement(*args, guard=lambda: False) == ("unavailable", 0)
    check_count(tmp_path, http, worker.store.get_run(done["id"]), 2)
    if mode == "manual":
        assert worker.supplement(*args, version=1)[1] == 0
    else:
        assert worker.supplement(*args, guard=lambda: True)[1] == 1
    check_count(tmp_path, http, worker.store.get_run(done["id"]), 2 + int(mode == "notify"))


def test_manual_job_survives_delivery_read_error(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend.alerts import DeliveryReadError

    worker, http, done = collected(tmp_path, monkeypatch, "manual")
    args = done["task_id"], done["id"], DAY
    enrichment_jobs.enqueue(tmp_path, *args, 1, NOW)
    monkeypatch.setattr("backend.alerts.deliver_due", Mock(side_effect=DeliveryReadError))
    worker.tick()
    assert enrichment_jobs.lookup(tmp_path, *args, NOW)["status"] == "partial"
    assert http.call_count == 7


def test_manual_queue_bounded_batch_and_error_recovery(tmp_path, monkeypatch):
    from unittest.mock import Mock

    worker, _, done = collected(tmp_path, monkeypatch, "manual")
    log = Mock()
    monkeypatch.setattr("backend.worker._log", log)
    worker._manual_job()
    assert not (tmp_path / ".enrichment-jobs.json.lock").exists()
    path = tmp_path / ".enrichment-jobs.json"
    path.write_text("bad")
    worker._manual_job()
    worker._manual_job()
    log.assert_called_once_with("manual_supplement_error")
    path.unlink()
    for i in range(5):
        enrichment_jobs.enqueue(tmp_path, done["task_id"], done["id"], DAY + timedelta(days=i), 1, NOW)
    worker.supplement = Mock(return_value=("unavailable", 0))
    worker._manual_job()
    assert worker.supplement.call_count == 4
    worker._manual_job()
    assert worker.supplement.call_count == 5
    path.write_text("bad")
    worker._manual_job()
    assert log.call_count == 2


@pytest.mark.parametrize("failure", ["defer", "write", "unknown"])
def test_manual_work_only_continues_for_isolated_outbox_failures(tmp_path, monkeypatch, failure):
    from unittest.mock import Mock
    from backend.alerts import DeliveryDeferError

    worker, http, done = collected(tmp_path, monkeypatch, "manual")
    args = done["task_id"], done["id"], DAY
    enrichment_jobs.enqueue(tmp_path, *args, 1, NOW)
    busy = sqlite3.OperationalError("busy")
    if failure == "write":
        worker._pending_result.update(delivery_id="pending")
        monkeypatch.setattr(worker.store, "record_delivery", Mock(side_effect=busy))
    error = DeliveryDeferError() if failure == "defer" else busy
    monkeypatch.setattr("backend.alerts.deliver_due", Mock(side_effect=error))
    worker.tick()
    job = enrichment_jobs.lookup(tmp_path, *args, NOW)
    if failure == "unknown":
        assert job["status"] == "queued" and http.call_count == 2
    else:
        assert job["status"] == "partial" and http.call_count == 7
    if failure == "write":
        assert worker._pending_result == {"delivery_id": "pending"}


@pytest.mark.parametrize("expired", [False, True])
def test_unsent_manual_job_keeps_original_deadline_during_shared_db_failure(tmp_path, monkeypatch, expired):
    from unittest.mock import Mock

    worker, http, done = collected(tmp_path, monkeypatch, "manual")
    args = done["task_id"], done["id"], DAY
    original = enrichment_jobs.enqueue(tmp_path, *args, 1, NOW)
    worker._pending_result.update(delivery_id="pending")
    worker.now = lambda: NOW + timedelta(seconds=5)
    with monkeypatch.context() as patch:
        for name in ("record_delivery", "get_task"):
            patch.setattr(worker.store, name, Mock(side_effect=sqlite3.OperationalError("busy")))
        worker.tick()
        assert sum(call.args == (args[0],) for call in worker.store.get_task.call_args_list) == 1
    assert enrichment_jobs.lookup(tmp_path, *args, worker.now()) == original
    assert http.call_count == 2
    if expired:
        worker.now = lambda: NOW + timedelta(minutes=10)
    worker._manual_job()
    saved = enrichment_jobs.lookup(tmp_path, *args, worker.now())
    assert saved["status"] == ("unavailable" if expired else "partial")
    assert http.call_count == (2 if expired else 7)


def test_failed_write_after_dispatch_never_requeues_manual_claim(tmp_path, monkeypatch):
    from unittest.mock import Mock

    worker, http, done = collected(tmp_path, monkeypatch, "manual")
    args = done["task_id"], done["id"], DAY
    enrichment_jobs.enqueue(tmp_path, *args, 1, NOW)
    monkeypatch.setattr(worker.store, "enrich_offers_batch", Mock(side_effect=sqlite3.OperationalError("busy")))
    worker._manual_job()
    worker._manual_job()
    job = enrichment_jobs.lookup(tmp_path, *args, NOW)
    assert job["status"] == "failed" and job["requests"] == 5
    assert http.call_count == 7
