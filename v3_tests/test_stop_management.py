from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import os
import time
from unittest.mock import Mock

import pytest

from backend import stops
from backend.channels import Channels
from backend.contracts import TaskSpec
from backend.store import Store, migrate
from backend.worker import Worker
from v3_tests import test_api
import state_util

data = test_api.data
client = test_api.client
URL = "/api/v1/stop"


def block(root, marker="http_403", wait=-5):
    now = time.time()
    state = dict(request_blocked=marker, rate_limit_until=now+wait, rate_limit_issued_at=now-300,
                 notified={"private-marker": 1}, rate_limit_extended=False)
    state_util.atomic_write_json(root / stops.STATE, state)
    return state


def request(root):
    return stops.Release(revision=stops.current(root).revision, permission_confirmed=True)


def test_admin_backup_and_csrf(data, client, monkeypatch):
    before = block(data)
    ledger = data / ".request_ledger.json"
    ledger.write_text("untouched")
    monkeypatch.setattr("requests.post", Mock(side_effect=AssertionError))
    status = client.get(URL)
    assert "private-marker" not in status.text
    payload = dict(revision=status.json()["revision"], permission_confirmed=True)
    with test_api.browser(data) as anon:
        assert anon.get(URL).status_code == 401
        assert anon.post(URL + "/release", json=payload).status_code == 401
    assert client.post(URL + "/release", json=payload, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert client.post(URL + "/release", json=dict(payload, permission_confirmed=False)).status_code == 409
    assert client.post(URL + "/release", json=payload).status_code == 200
    backup, = data.glob(".stop-backup-*.json")
    assert backup.stat().st_mode & 0o777 == 0o600
    assert json.loads(backup.read_text()) == before
    del before["request_blocked"]
    assert json.loads((data / stops.STATE).read_text()) == before
    assert ledger.read_text() == "untouched"
    status = client.get(URL)
    assert status.json()["kind"] == "clear"
    assert [a["result"] for a in status.json()["actions"]] == ["released", "unconfirmed"]
    assert "private-marker" not in status.text
    assert not Store(data/"monitor.sqlite3").list_runs()


@pytest.mark.parametrize("marker,wait", [("http_403", 60), ("detail_in_flight", -2),
                                         ("clock_unavailable", -1), ("private", -1)])
def test_protected_states(tmp_path, marker, wait):
    before = block(tmp_path, marker, wait)
    with pytest.raises(stops.Refused):
        stops.release(tmp_path, stops.Release(revision=stops.current(tmp_path).revision or "a"*64,
                                             permission_confirmed=True))
    assert json.loads((tmp_path / stops.STATE).read_text()) == before
    assert not list(tmp_path.glob(".stop-backup-*"))


def test_busy_changed_and_concurrent(data):
    block(data)
    stale = request(data)
    before = block(data, "http_401")
    with pytest.raises(stops.Refused, match="changed"):
        stops.release(data, stale)
    body = request(data)
    with Store(data / "monitor.sqlite3").worker_lock(datetime.now(UTC)):
        with pytest.raises(stops.Refused, match="busy"):
            stops.release(data, body)
    fd = state_util.try_acquire_lock(data / stops.STATE)
    try:
        with pytest.raises(stops.Refused, match="busy"):
            stops.release(data, body)
    finally:
        os.close(fd)
    assert json.loads((data / stops.STATE).read_text()) == before

    def attempt(_):
        try:
            stops.release(data, body)
            return True
        except stops.Refused:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(attempt, range(2))) == 1
    assert len(list(data.glob(".stop-backup-*"))) == 1


def test_backup_write_failure(data, client, monkeypatch):
    before = block(data)
    write = state_util.atomic_write_json

    def fail(path, *args, **kwargs):
        if ".stop-backup-" in path.name:
            raise OSError("private-marker")
        write(path, *args, **kwargs)

    monkeypatch.setattr(state_util, "atomic_write_json", fail)
    response = client.post(URL + "/release", json=request(data).model_dump())
    assert response.status_code == 503 and "private-marker" not in response.text
    assert stops.report(data).actions[0].result == "backup_failed"
    assert json.loads((data / stops.STATE).read_text()) == before


def test_worker_deduplicates_and_preserves_other_work(tmp_path, monkeypatch):
    migrate(tmp_path / "monitor.sqlite3")
    now = datetime.now(UTC)
    send = Mock(return_value=True)
    monkeypatch.setattr(Channels, "enabled_revisions", lambda *a, **kw: {"telegram": "fake"})
    monkeypatch.setattr(Channels, "_send_once", send)
    store = Store(tmp_path / "monitor.sqlite3")
    spec = TaskSpec(name="offline", origin="TPE", destination="BKI", rolling_days=1)
    task = store.create_task(spec, now)
    store.enqueue(task["id"], now)
    run = store.claim(now)
    store.finish(run["id"], "failed", now, error="rate_limited", requests=1)
    block(tmp_path)
    for _ in range(2):
        worker = Worker(tmp_path, now=lambda: now)
        assert worker.tick() is None
        now += timedelta(hours=2)
    assert send.call_count == 1 and "HTTP 403" in send.call_args.args[1]
    assert "private-marker" not in str(send.call_args)
    assert len(store.list_runs()) == 1
    block(tmp_path, "http_401")
    worker.tick()
    assert send.call_count == 2
    store.create_task(spec.model_copy(update={"mode": "calendar", "sources": ("EzTravel",)}), now)
    store.enqueue_due(now, pause_detail=True)
    assert store.claim(now, pause_detail=True)["snapshot"]["mode"] == "calendar"


def test_cooldown_and_source(tmp_path):
    from backend.detail import _save_cooldown
    from scraper import _RateLimitedError

    path = tmp_path / stops.STATE
    block(tmp_path, "detail_in_flight")
    now = time.time()
    err = _RateLimitedError("stop", 429, list_source="Ct", retry_after_seconds=60, retry_after_issued_at=now,
                            retry_after_deadline=now+60)
    _save_cooldown(path, err)
    status = stops.current(tmp_path)
    assert (status.kind, status.reason, status.source) == ("cooldown", "http_429", "Ct")
    assert status.until > status.now


def test_queued_schedule_waits_while_calendar_continues(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    store = Store(tmp_path / "monitor.sqlite3")
    now = datetime.now(UTC)
    for mode in ("detail", "calendar"):
        store.create_task(TaskSpec(name=mode, origin="TPE", destination="BKI", rolling_days=1,
                                   mode=mode, sources=("EzTravel",)), now)
    store.enqueue_due(now)
    calendar = store.claim(now, pause_detail=True)
    assert calendar["snapshot"]["mode"] == "calendar"
    store.finish(calendar["id"], "cancelled", now)
    assert store.claim(now, pause_detail=True) is None
    assert store.claim(now)["snapshot"]["mode"] == "detail"


def test_unknown_state_and_backup_are_never_public(data, client):
    path = data / stops.STATE
    path.write_text('{"request_blocked":"private-marker","rate_limit_until":"bad"}')
    response = client.get(URL)
    assert response.json()["kind"] == "unknown"
    assert "private-marker" not in response.text
    path.unlink()
    path.symlink_to(data / "monitor.sqlite3")
    assert client.get(URL).json()["kind"] == "unknown"


def test_telegram_is_reserved_before_io_and_cannot_repeat_after_failure(tmp_path, monkeypatch):
    block(tmp_path)
    channels = Channels(tmp_path)
    send = Mock(return_value=False)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(channels, "_send_once", send)
    status = stops.current(tmp_path)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(channels.warn_stop, [status, status]))
    assert send.call_count == 1
    assert "private-marker" not in (tmp_path / ".stop-telegram.json").read_text()
