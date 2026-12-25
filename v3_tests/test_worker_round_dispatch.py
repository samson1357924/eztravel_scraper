"""The worker must not spend a run waiting for local stop release."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import os
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

import state_util
from backend import detail, stops
from backend.calendar_guard import CalendarGuard
from backend.contracts import TaskSpec
from backend.schema import runs
from backend.store import migrate, utc
from backend.worker import Worker
from v3_tests.test_stop_management import block, request
from v3_tests.test_worker_live_calendar import MARCH, NOW, window


def setup_worker(root, monkeypatch, calendar, *, promotion=None):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr("requests.Session.request", Mock(side_effect=AssertionError))
    migrate(root / "monitor.sqlite3")
    worker = Worker(root, now=lambda: NOW)
    spec = TaskSpec(
        name="scheduled", origin="SPK", destination="TPE", direct_only=True,
        start_date=MARCH, end_date=MARCH, sources=("EzTravel",),
        mode="calendar" if calendar else "detail", live_calendar=calendar, promotion=promotion,
    )
    worker.store.create_task(spec, NOW - timedelta(hours=1) if promotion else NOW)

    def fetch(self, spec, day, source, now):
        assert state_util.try_acquire_lock(root / stops.STATE) is None
        return dict(status="price", price_minor=2000, complete=True,
                    verified=False, observed_at=now, requests=0)

    def capture(root, *args, **kwargs):
        with CalendarGuard(root):
            assert state_util.try_acquire_lock(root / stops.STATE) is None
            kwargs["on_attempt"]()
            return window(), 1

    monkeypatch.setattr(detail.DetailProvider, "fetch", fetch)
    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    monkeypatch.setattr(worker, "_warn", Mock())
    return worker


@contextmanager
def pending_release(tmp_path, monkeypatch, *, hold=0):
    block(tmp_path)
    replaced, resume = Event(), Event()
    replace = os.replace

    def pause(src, dst):
        replace(src, dst)
        if Path(dst) == tmp_path / stops.STATE:
            replaced.set()
            assert resume.wait(10)

    monkeypatch.setattr(os, "replace", pause)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(stops.release, tmp_path, request(tmp_path))
        try:
            assert replaced.wait(5)
            if hold:
                assert not resume.wait(hold)

            def complete():
                resume.set()
                future.result(timeout=5)

            yield complete
        finally:
            resume.set()
        future.result()


@pytest.mark.parametrize("during_send", [False, True])
@pytest.mark.parametrize("calendar, accelerated", [(False, False), (True, False), (False, True)])
def test_release_completes_between_stop_snapshot_and_enqueue(tmp_path, monkeypatch, calendar, accelerated, during_send):
    promotion = dict(
        start_at=NOW - timedelta(minutes=5), end_at=NOW + timedelta(minutes=5),
        timezone="Asia/Taipei", interval_minutes=5,
    ) if accelerated else None
    worker = setup_worker(tmp_path, monkeypatch, calendar, promotion=promotion)
    if accelerated:
        initial, = worker.store.enqueue_due(NOW - timedelta(hours=1))
        worker.store.cancel(initial["id"], NOW - timedelta(hours=1))
        advance, = worker.store.enqueue_due(promotion["start_at"])
        with worker.store.write() as conn:
            assert conn.scalar(runs.select().with_only_columns(runs.c.promotion_normal_due_at).where(
                runs.c.id == advance["id"])) == utc(NOW)
    else:
        assert not worker.store.list_runs()
    if during_send:
        block(tmp_path)
        monkeypatch.setattr(worker, "now", lambda: NOW - timedelta(seconds=1))
        monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})

        def release_during_send(channel, text, recipient):
            assert stops.current(tmp_path).kind == "blocked"
            stops.release(tmp_path, request(tmp_path))
            assert stops.current(tmp_path).kind == "clear"
            monkeypatch.setattr(worker, "now", lambda: NOW)
            return True

        send = Mock(side_effect=release_during_send)
        monkeypatch.setattr(worker.channels, "_send_once", send)
        finished = worker.tick()
        send.assert_called_once()
    else:
        notify = worker._notify_orphan
        with pending_release(tmp_path, monkeypatch) as complete:
            def finish_after_snapshot(status):
                notify(status)
                assert status.kind == "unknown"
                assert state_util.release_pending(tmp_path / stops.STATE)
                complete()
                assert stops.current(tmp_path).kind == "clear"

            monkeypatch.setattr(worker, "_notify_orphan", finish_after_snapshot)
            finished = worker.tick()
    assert finished and finished["status"] == "succeeded"
    if accelerated:
        assert finished["id"] == advance["id"]
    else:
        only, = worker.store.list_runs()
        assert only["id"] == finished["id"]


def test_pending_release_preserves_unknown_warning_for_real_failure(tmp_path, monkeypatch):
    worker = setup_worker(tmp_path, monkeypatch, False)
    send = Mock(return_value=True)
    monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(worker.channels, "_send_once", send)
    throttle = tmp_path / ".stop-telegram.json.unknown"
    with pending_release(tmp_path, monkeypatch):
        assert worker.tick() is None
        send.assert_not_called()
        assert not throttle.exists()
    assert stops.current(tmp_path).kind == "clear"
    state_util.atomic_write_json(tmp_path / stops.PENDING, {"id": "interrupted"})
    assert worker.tick() is None
    send.assert_called_once()
    assert all(part in send.call_args.args[1] for part in ("無法驗證", "偵測時間", "通知可能延遲"))
    assert "偵測時間" in send.call_args.args[1] and "通知可能延遲" in send.call_args.args[1]
    assert throttle.exists()
    assert worker.tick() is None
    send.assert_called_once()


@pytest.mark.parametrize("calendar", [False, True])
def test_release_holds_round_after_state_replace(tmp_path, monkeypatch, calendar):
    worker = setup_worker(tmp_path, monkeypatch, calendar)
    with pending_release(tmp_path, monkeypatch, hold=0.3):
        assert worker.tick() is None
        queued, = worker.store.list_runs()
        assert queued["status"] == "queued" and queued["requests"] == 0
        assert not (tmp_path / ".request_ledger.json").exists()
        worker._warn.assert_not_called()
    finished = worker.tick()
    assert finished["id"] == queued["id"] and finished["status"] == "succeeded"


@pytest.mark.parametrize("calendar", [False, True])
def test_clear_but_busy_round_is_reserved_before_claim(tmp_path, monkeypatch, calendar):
    worker = setup_worker(tmp_path, monkeypatch, calendar)
    fd = state_util.try_acquire_lock(tmp_path / stops.STATE)
    try:
        assert worker.tick() is None
        queued, = worker.store.list_runs()
        assert queued["status"] == "queued" and queued["requests"] == 0
        worker._warn.assert_not_called()
    finally:
        os.close(fd)

    run_one = worker.run_one

    def check_reservation(run):
        assert state_util.try_acquire_lock(tmp_path / stops.STATE) is None
        return run_one(run)

    monkeypatch.setattr(worker, "run_one", check_reservation)
    finished = worker.tick()
    assert finished["id"] == queued["id"] and finished["status"] == "succeeded"
    os.close(state_util.try_acquire_lock(tmp_path / stops.STATE))


@pytest.mark.parametrize("duplicate", [False, True])
def test_unavailable_online_round_does_not_starve_offline_calendar(tmp_path, monkeypatch, duplicate):

    worker = setup_worker(tmp_path, monkeypatch, False)
    store = worker.store
    store.enqueue_due(NOW)
    online, = store.list_runs()
    later = NOW + timedelta(seconds=1)
    offline = store.create_task(TaskSpec(
        name="offline", origin="TPE", destination="BKI", rolling_days=1,
        mode="calendar", sources=("EzTravel",),
    ), later)
    expected = store.enqueue(offline["id"], later)
    if duplicate:
        # SQLite sees the first mode while Python's default decoder sees the last.
        import json
        with store.write() as conn:
            raw = '{"mode":"calendar",' + json.dumps(online["snapshot"], default=str)[1:]
            conn.exec_driver_sql("UPDATE runs SET snapshot=? WHERE id=?", (raw, online["id"]))
        acquire = Mock(side_effect=[False, AssertionError("reselected a damaged snapshot")])
        claimed = store.claim(later, reserve_round=acquire)
        assert acquire.call_count == 0
        with store.write() as conn:
            assert conn.scalar(runs.select().with_only_columns(runs.c.status).where(
                runs.c.id == online["id"])) == "config_error"
    else:
        (tmp_path / (stops.STATE + ".run.lock")).mkdir()
        with detail.reserve_round(tmp_path) as acquire:
            claimed = store.claim(later, reserve_round=acquire)
        assert store.get_run(online["id"])["status"] == "queued"
    assert claimed["id"] == expected["id"]


def test_interlock_probe_error_never_dispatches(tmp_path, monkeypatch):
    worker = setup_worker(tmp_path, monkeypatch, False)
    state_util.atomic_write_json(tmp_path / stops.PENDING, {"id": "interrupted"})
    monkeypatch.setattr(state_util, "try_acquire_state_lock", Mock(side_effect=OSError))
    assert stops.worker_status(tmp_path).kind == "unknown"
    assert worker.tick() is None
    assert not worker.store.list_runs()
