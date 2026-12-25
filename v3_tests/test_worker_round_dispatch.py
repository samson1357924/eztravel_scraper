"""The worker must not spend a run waiting for local stop release."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

import state_util
from backend import detail, stops
from backend.calendar_guard import CalendarGuard
from backend.contracts import TaskSpec
from backend.store import migrate
from backend.worker import Worker
from v3_tests.test_stop_management import block, request
from v3_tests.test_worker_live_calendar import MARCH, NOW, window


def setup_worker(root, monkeypatch, calendar):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr("requests.Session.request", Mock(side_effect=AssertionError))
    migrate(root / "monitor.sqlite3")
    worker = Worker(root, now=lambda: NOW)
    spec = TaskSpec(
        name="scheduled", origin="SPK", destination="TPE", direct_only=True,
        start_date=MARCH, end_date=MARCH, sources=("EzTravel",),
        mode="calendar" if calendar else "detail", live_calendar=calendar,
    )
    worker.store.create_task(spec, NOW)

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


@pytest.mark.parametrize("calendar", [False, True])
def test_release_holds_round_after_state_replace(tmp_path, monkeypatch, calendar):
    worker = setup_worker(tmp_path, monkeypatch, calendar)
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
            assert not resume.wait(0.3)
            assert worker.tick() is None
            queued, = worker.store.list_runs()
            assert queued["status"] == "queued" and queued["requests"] == 0
            assert not (tmp_path / ".request_ledger.json").exists()
            worker._warn.assert_not_called()
        finally:
            resume.set()
        future.result()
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
    from datetime import timedelta
    from backend.schema import runs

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
