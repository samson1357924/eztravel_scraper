from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import os
import time
from threading import Event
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


@pytest.fixture
def idle_worker(data):
    with Store(data / "monitor.sqlite3").worker_lock(datetime.now(UTC)):
        yield


def test_admin_backup_and_csrf(data, client, monkeypatch, idle_worker):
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


@pytest.fixture
def round_clock(monkeypatch):
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100.0

    def advance(seconds):
        assert 0 < seconds <= 0.1
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(stops, "time", clock)
    return clock


@pytest.mark.parametrize("changed", [False, True])
def test_wait_for_round_rechecks_revision(data, client, idle_worker, round_clock, changed):
    block(data)
    payload = request(data).model_dump()
    fd = state_util.try_acquire_lock(data / stops.STATE)

    def finish_round(seconds):
        nonlocal fd
        if changed:
            with state_util.state_lock(data / stops.STATE):
                block(data, "http_401")
        os.close(fd)
        fd = None

    round_clock.sleep.side_effect = finish_round
    try:
        response = client.post(URL + "/release", json=payload)
    finally:
        if fd is not None:
            os.close(fd)
    round_clock.sleep.assert_called_once()
    if changed:
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "stop_conflict"
        assert stops.current(data).reason == "http_401"
        assert not list(data.glob(".stop-backup-*"))
    else:
        assert response.status_code == 200
        assert stops.current(data).kind == "clear"


def test_round_ends_after_wait_deadline(data, client, idle_worker, round_clock):
    before = block(data)
    payload = request(data).model_dump()
    fd = state_util.try_acquire_lock(data / stops.STATE)

    def oversleep(seconds):
        nonlocal fd
        round_clock.monotonic.return_value += 3.1
        os.close(fd)
        fd = None

    round_clock.sleep.side_effect = oversleep
    try:
        response = client.post(URL + "/release", json=payload)
    finally:
        if fd is not None:
            os.close(fd)
    round_clock.sleep.assert_called_once()
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stop_busy"
    assert json.loads((data / stops.STATE).read_text()) == before
    assert not list(data.glob(".stop-backup-*"))


def test_active_provider_refuses_online_release(data, client, idle_worker, round_clock):
    before = block(data)
    payload = request(data).model_dump()
    with detail.DetailProvider(data):
        response = client.post(URL + "/release", json=payload)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "stop_busy"
        assert round_clock.monotonic() == pytest.approx(103.0)
        assert "查價或停查管理程序忙碌中" in response.text
        assert stops.report(data).actions[0].result == "busy"
        assert not list(data.glob(".stop-backup-*"))
        assert json.loads((data / stops.STATE).read_text()) == before
    assert client.post(URL + "/release", json=payload).status_code == 200


def test_busy_and_changed(data, idle_worker, round_clock):
    block(data)
    stale = request(data)
    before = block(data, "http_401")
    with pytest.raises(stops.Refused, match="changed"):
        stops.release(data, stale)
    body = request(data)
    fd = state_util.try_acquire_lock(data / stops.STATE)
    try:
        with pytest.raises(stops.Refused, match="busy"):
            stops.release(data, body)
    finally:
        os.close(fd)
    assert json.loads((data / stops.STATE).read_text()) == before


def test_concurrent_release(data, idle_worker, monkeypatch):
    block(data)
    body = request(data)
    first_locked = Event()
    contended = Event()
    acquire = state_util.try_acquire_state_lock

    def track_contention(path):
        fd = acquire(path)
        if path == data / stops.HISTORY:
            if fd is None:
                contended.set()
            elif not first_locked.is_set():
                first_locked.set()
                if not contended.wait(2):
                    os.close(fd)
                    pytest.fail("second release did not contend for the audit lock")
        return fd

    monkeypatch.setattr(state_util, "try_acquire_state_lock", track_contention)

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


@pytest.mark.parametrize("budget, reason", [(None, "provider"), (0.04, "timeout")])
@pytest.mark.parametrize("calendar", [True, False])
def test_provider_bounds_clear_contention(data, monkeypatch, round_clock, budget, reason, calendar):
    monkeypatch.setattr(detail, "time", round_clock)
    deadline = None if budget is None else round_clock.monotonic() + budget
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    fd = state_util.try_acquire_lock(data / stops.STATE)
    assert fd is not None
    try:
        with state_util.state_lock(data / stops.HISTORY):
            # Catch a blocking lock attempt without hanging the test.
            monkeypatch.setattr(state_util, "state_lock", Mock(side_effect=AssertionError))
            with pytest.raises(detail.StopQuery) as error:
                if calendar:
                    from scripts import live_calendar
                    live_calendar.capture(data, Mock(), deadline=deadline)
                else:
                    with Worker(data)._provider(Mock(mode="detail"), None, None, None, deadline):
                        pytest.fail("entered a busy round")
            assert error.value.reason == reason
            assert round_clock.monotonic() == pytest.approx(100 + (budget or 0.25))
    finally:
        os.close(fd)


def test_uncertain_release_stays_protected(data, client, idle_worker, monkeypatch):
    before = block(data)
    write = state_util.atomic_write_json

    def fail_after_replace(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if path == data / stops.STATE:
            raise OSError("private-marker")

    monkeypatch.setattr(state_util, "atomic_write_json", fail_after_replace)
    response = client.post(URL + "/release", json=request(data).model_dump())
    assert response.status_code == 503 and "private-marker" not in response.text
    assert "查價可能已恢復。請重新讀取停查狀態與操作紀錄" in response.json()["error"]["message"]
    status = stops.report(data)
    assert status.kind == "unknown" and status.actions[0].result == "uncertain"
    assert json.loads(next(data.glob(".stop-backup-*")).read_text()) == before
    with pytest.raises(detail.StopQuery):
        with detail.DetailProvider(data):
            pytest.fail("unconfirmed release")


def test_provider_refuses_unpublished_release(data, idle_worker, monkeypatch):
    block(data)
    written, finish = Event(), Event()
    write = state_util.atomic_write_json

    def pause_before_audit(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if path == data / stops.STATE:
            written.set()
            assert finish.wait(5)

    monkeypatch.setattr(state_util, "atomic_write_json", pause_before_audit)
    with ThreadPoolExecutor(1) as pool:
        releasing = pool.submit(stops.release, data, request(data))
        try:
            assert written.wait(5)
            assert stops.current(data).kind == "unknown"
            with pytest.raises(detail.StopQuery):
                with detail.DetailProvider(data):
                    pytest.fail("entered before audit")
        finally:
            finish.set()
        releasing.result()
    assert stops.current(data).kind == "clear"
    with detail.DetailProvider(data):
        assert state_util.try_acquire_lock(data / stops.STATE) is None


def test_release_during_reserved_telegram_send(data, idle_worker, monkeypatch):
    block(data)
    status = stops.current(data)
    channels = Channels(data)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    sending, finish = Event(), Event()
    messages = []

    def delayed_send(channel, text, recipient):
        messages.append(text)
        sending.set()
        assert finish.wait(5)
        return True

    monkeypatch.setattr(channels, "_send_once", delayed_send)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(channels.warn_stop, status)
        try:
            assert sending.wait(5)
            stops.release(data, request(data))
            assert stops.current(data).kind == "clear"
        finally:
            finish.set()
        assert future.result()
    channels.warn_stop(status)
    message, = messages
    assert status.issued.isoformat() in message
    assert "通知可能延遲" in message and "以管理頁為準" in message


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
