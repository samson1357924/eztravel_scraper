from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import os
import time
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend import detail, stops
from backend.channels import Channels
from backend.contracts import TaskSpec
from backend.store import Store, migrate
from backend.worker import Worker
from v3_tests import test_api
import scraper
import state_util

data = test_api.data
client = test_api.client
URL = "/api/v1/stop"


def block(root, marker="http_403", wait=-5):
    now = time.time()
    state = dict(request_blocked=marker, rate_limit_until=now+wait, rate_limit_issued_at=now-300,
                 notified={"private-marker": 1}, rate_limit_extended=False)
    state["detail_stop"] = dict(id=uuid4().hex, reason=marker, issued=now-300, until=now+wait,
                                source="Ct", retry_after_evidence="parsed", clamped=False, clock_unavailable=False)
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
    assert before["detail_stop"]["id"] not in status.text
    assert status.json()["releasable"] and status.json()["wait_verified"]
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
    del before["detail_stop"]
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


def assert_unreleasable(root):
    path = root / stops.STATE
    before = path.read_bytes()
    status = stops.report(root)
    assert status.kind == "blocked" and not status.releasable and not status.wait_verified
    with pytest.raises(stops.Refused, match="unavailable"):
        stops.release(root, request(root))
    assert path.read_bytes() == before
    assert not list(root.glob(".stop-backup-*"))


@pytest.mark.parametrize("change", [None, {"id": None}, {"issued": 100}, {"until": 100},
                                    {"reason": "http_401"}, {"clamped": None}, {"clock_unavailable": 0}])
def test_legacy_and_mismatched_events_cannot_release(tmp_path, change):
    state = block(tmp_path)
    if change is None:
        del state["detail_stop"]
    else:
        state["detail_stop"].update(change)
    state_util.atomic_write_json(tmp_path / stops.STATE, state)
    assert_unreleasable(tmp_path)


unreadable = object()


def write_stop(root, monkeypatch, route, code, retry, *, no_clock=False):
    path = root / stops.STATE
    previous = block(root)
    del previous["request_blocked"]
    state_util.atomic_write_json(path, previous)
    headers = {} if retry is None else {"Retry-After": retry}
    if retry is unreadable:
        headers = Mock()
        headers.get.side_effect = ValueError("private-token")
    response = Mock(status_code=code, headers=headers)
    monkeypatch.setattr("requests.post", Mock(return_value=response))
    if no_clock:
        monkeypatch.setattr(scraper, "_retry_after_cooldown_info", lambda *_: None)
    if route == "cli":
        monkeypatch.setattr(scraper, "STATE_FILE", str(path))
        day = datetime.now(UTC).date()
        with pytest.raises(scraper._RateLimitedError) as exc:
            scraper.query_detail(day, "EzTravel", origin="TPE", destination="BKI")
        scraper._persist_http_stop(exc.value, day)
    else:
        spec = TaskSpec(name="offline", origin="TPE", destination="BKI", rolling_days=1)
        with detail.DetailProvider(root, allow_live=True) as provider, pytest.raises(detail.StopQuery, match="rate_limited"):
            now = datetime.now(UTC)
            if route == "list":
                provider.fetch(spec, now.date(), "EzTravel", now)
            else:
                provider.prepare_conditions(spec)
                provider.post(route, {"eztravelToken": "private-token"} if route == "prices"
                              else {"resourceType": "EzTravel", "remarkid": "private-token"})
    assert "private-token" not in path.read_text()
    event = json.loads(path.read_text())["detail_stop"]
    assert event["id"] != previous["detail_stop"]["id"] and event["reason"] == f"http_{code}"
    status = stops.current(root)
    assert status.source == "EzTravel" and status.incident_id == event["id"]
    return status


@pytest.mark.parametrize("route", ["list", "cli", "prices", "penalties"])
def test_clock_failure_cannot_inherit_old_wait_or_source(tmp_path, monkeypatch, route):
    status = write_stop(tmp_path, monkeypatch, route, 403, "10", no_clock=True)
    assert status.issued is status.until is None
    # Even the CLI's conservative fallback deadline has now expired.
    future = time.time() + 600
    monkeypatch.setattr(time, "time", lambda: future)
    assert_unreleasable(tmp_path)
    state_util.update_state_strict(tmp_path / stops.STATE, lambda state: dict(state, unrelated=True))
    after = stops.current(tmp_path)
    assert after.revision != status.revision and after.incident_id == status.incident_id


@pytest.mark.parametrize("route", ["list", "cli", "prices"])
@pytest.mark.parametrize("code", [401, 403])
def test_clamped_denial_not_releasable_even_after_cap(tmp_path, monkeypatch, route, code):
    cap = scraper.RATE_LIMIT_MAX_COOLDOWN_SECONDS
    status = write_stop(tmp_path, monkeypatch, route, code, str(cap + 300))
    assert status.until is None
    future = time.time() + cap + 1
    monkeypatch.setattr(time, "time", lambda: future)
    assert_unreleasable(tmp_path)


@pytest.mark.parametrize("route", ["list", "cli", "penalties"])
def test_real_denial_releasable_only_after_full_wait(tmp_path, monkeypatch, route):
    status = write_stop(tmp_path, monkeypatch, route, 401, "180")
    assert status.wait_verified and not status.releasable
    future = time.time() + 181
    monkeypatch.setattr(time, "time", lambda: future)
    assert stops.current(tmp_path).releasable
    stops.release(tmp_path, request(tmp_path))
    assert stops.current(tmp_path).kind == "clear"
    state_util.update_state_strict(tmp_path / stops.STATE, lambda state: dict(state, request_blocked="http_401"))
    assert not stops.current(tmp_path).releasable
    with pytest.raises(stops.Refused, match="unavailable"):
        stops.release(tmp_path, request(tmp_path))


def test_cli_cooldown_keeps_own_reason_and_source(tmp_path, monkeypatch):
    status = write_stop(tmp_path, monkeypatch, "cli", 429, "30")
    assert status.kind == "cooldown" and status.reason == "http_429" and not status.releasable


@pytest.mark.parametrize("bad", ["{", "{}", '{"actions":{}}', "symlink"])
def test_bad_history_degrades_read_only(data, client, bad):
    before = block(data)
    path = data / stops.HISTORY
    if bad == "symlink":
        path.symlink_to(data / stops.STATE)
    else:
        path.write_text(bad)
    response = client.get(URL)
    assert response.status_code == 200
    status = response.json()
    assert status["kind"] == "blocked" and status["reason"] == "http_403"
    assert status["wait_verified"] and not status["history_available"] and not status["releasable"]
    assert client.post(URL + "/release", json=request(data).model_dump()).status_code == 503
    assert json.loads((data / stops.STATE).read_text()) == before
    assert path.is_symlink() if bad == "symlink" else path.read_text() == bad


def test_history_retries_concurrent_replace(tmp_path, monkeypatch):
    path = tmp_path / stops.HISTORY
    state_util.atomic_write_json(path, {"actions": []})
    action = stops.Action(id=uuid4().hex, at=datetime.now(UTC), result="busy")
    original = state_util._read_dict_strict

    def replacing(file):
        data = original(file)
        if file == path and not data["actions"]:
            state_util.atomic_write_json(path, {"actions": [action.model_dump(mode="json")]})
        return data

    monkeypatch.setattr(state_util, "_read_dict_strict", replacing)
    status = stops.report(tmp_path)
    assert status.history_available and status.actions == [action]


@pytest.mark.parametrize("route", ["list", "cli", "prices", "penalties"])
@pytest.mark.parametrize("retry", [unreadable, "3600, 86400", "garbage", "", "Sun, 06 Nov 1994 08:49:37 GMT, 86400", None])
def test_retry_after_evidence(tmp_path, monkeypatch, route, retry):
    status = write_stop(tmp_path, monkeypatch, route, 403, retry)
    assert status.wait_verified is (retry is None)
    assert status.wait_source == ("local" if retry is None else None)
    future = time.time() + 600
    monkeypatch.setattr(time, "time", lambda: future)
    if retry is None:
        assert stops.current(tmp_path).releasable
        stops.release(tmp_path, request(tmp_path))
    else:
        assert_unreleasable(tmp_path)


def test_legacy_wait_without_parse_evidence(tmp_path):
    state = block(tmp_path)
    del state["detail_stop"]["retry_after_evidence"]
    state_util.atomic_write_json(tmp_path / stops.STATE, state)
    assert not stops.current(tmp_path).wait_verified
    with pytest.raises(stops.Refused, match="unavailable"):
        stops.release(tmp_path, request(tmp_path))


@pytest.mark.parametrize("change", [{"issued": 1}, {"until": 1}, {"id": "bad"}, {"reason": "http_401"}])
def test_malformed_incident_identity(tmp_path, change):
    state = block(tmp_path)
    state["detail_stop"].update(change)
    state_util.atomic_write_json(tmp_path / stops.STATE, state)
    status = stops.current(tmp_path)
    assert status.incident_unknown and status.incident_id is None
    assert not status.releasable


@pytest.mark.parametrize("route", ["list", "cli", "prices", "penalties"])
def test_retry_after_date(tmp_path, monkeypatch, route):
    from email.utils import formatdate

    status = write_stop(tmp_path, monkeypatch, route, 403, formatdate(time.time() + 600, usegmt=True))
    assert status.wait_source == "provider" and status.wait_verified and not status.releasable
