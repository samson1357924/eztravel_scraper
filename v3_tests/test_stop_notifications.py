import json
import os
import stat
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from backend import stops
from backend.channels import Channels
import state_util


def test_legacy_incident_survives_unrelated_state_rewrite_and_restart(tmp_path, monkeypatch):
    path = tmp_path / stops.STATE
    state = {'request_blocked': 'http_403'}
    state_util.atomic_write_json(path, state)
    send = Mock(return_value=True)
    monkeypatch.setattr(Channels, 'enabled_revisions', lambda self, **kw: {'telegram': 'fake'})
    monkeypatch.setattr(Channels, '_send_once', send)
    assert Channels(tmp_path).warn_stop(stops.current(tmp_path))
    state['notified'] = {'other': 1}
    state_util.atomic_write_json(path, state)
    assert Channels(tmp_path).warn_stop(stops.current(tmp_path))
    assert send.call_count == 1


def test_generic_rate_limit_warning_only_suppressed_when_covered(tmp_path, monkeypatch):
    channels = Channels(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(channels, 'enabled_revisions', lambda **kw: {'telegram': 'fake'})
    monkeypatch.setattr(channels, '_send_once', send)
    run = {'id': 'r', 'status': 'failed', 'error': 'rate_limited', 'completed': 0, 'planned': 1}
    now = datetime.now(UTC)
    channels.warn_failure(run, now, stop_covered=True)
    assert send.call_count == 0
    channels.warn_failure(run, now, stop_covered=False)
    assert send.call_count == 1
    channels.warn_failure(run, now, stop_covered=False)
    assert send.call_count == 1


def test_same_event_changed_revision_and_new_incident(tmp_path, monkeypatch):
    from v3_tests.test_stop_management import block

    channels = Channels(tmp_path)
    send = Mock(return_value=False)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(channels, "_send_once", send)
    state = block(tmp_path)
    status = stops.current(tmp_path)
    state["notified"] = {}
    state_util.atomic_write_json(tmp_path / stops.STATE, state)
    assert channels.warn_stop(status)
    assert channels.warn_stop(stops.current(tmp_path))
    assert send.call_count == 1
    state["detail_stop"]["id"] = "1" * 32
    state_util.atomic_write_json(tmp_path / stops.STATE, state)
    assert channels.warn_stop(stops.current(tmp_path))
    assert send.call_count == 2


def test_reservation_write_failure_before_and_after_publish(tmp_path, monkeypatch):
    from backend import channels as module
    from v3_tests.test_stop_management import block

    block(tmp_path)
    channels = Channels(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(channels, "_send_once", send)
    status = stops.current(tmp_path)
    monkeypatch.setattr(module, "atomic_write_json", Mock(side_effect=OSError))
    assert not channels.warn_stop(status)

    def published(*args, **kwargs):
        state_util.atomic_write_json(*args, **kwargs)
        raise OSError

    monkeypatch.setattr(module, "atomic_write_json", published)
    assert channels.warn_stop(status)
    assert channels.warn_stop(status)
    send.assert_not_called()


def test_recheck_before_claim(tmp_path, monkeypatch):
    from backend.contracts import TaskSpec
    from backend.store import migrate
    from backend.worker import Worker
    from v3_tests.test_stop_management import block

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path)
    worker.store.create_task(TaskSpec(name="offline", origin="TPE", destination="BKI", rolling_days=1), worker.now())
    monkeypatch.setattr(worker.channels, "send_tests", lambda: block(tmp_path))
    assert worker.tick() is None
    assert [r["status"] for r in worker.store.list_runs()] == ["queued"]


def test_worker_fallback_on_local_clock_and_unreadable_state(tmp_path, monkeypatch):
    from backend.store import migrate
    from backend.worker import Worker

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(worker.channels, "_send_once", send)
    run = dict(id="r", status="failed", error="rate_limited", completed=0, planned=1)
    for _ in range(2):
        worker._warn(run, worker._notify_stop(stops.Status(kind="clear")))
    assert send.call_count == 1
    assert "執行失敗" in send.call_args.args[1]
    for _ in range(2):
        worker._warn(run, worker._notify_stop(stops.Status(kind="unknown")))
    assert send.call_count == 2
    assert "無法驗證" in send.call_args.args[1]


def test_partial_threshold_does_not_repeat_dedicated_notice(tmp_path, monkeypatch):
    from backend.store import migrate
    from backend.worker import Worker
    from backend.contracts import TaskSpec

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path)
    worker.partial_warning_threshold = 1
    task = worker.store.create_task(TaskSpec(name="offline", origin="TPE", destination="BKI", rolling_days=1), worker.now())
    send = Mock(return_value=True)
    monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(worker.channels, "_send_once", send)
    monkeypatch.setattr(worker.store, "partial_streak", lambda *a: 1)
    run = dict(id="r", task_id=task["id"], task_version=1, status="partial", error="rate_limited", completed=1, planned=2)
    worker._warn(run, True)
    send.assert_not_called()
    worker._warn(run, False)
    assert send.call_count == 1


def test_alternate_reservation_survives_primary_write_failure(tmp_path, monkeypatch):
    from backend import channels as module
    from v3_tests.test_stop_management import block

    block(tmp_path)
    channels = Channels(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(channels, "_send_once", send)

    def fail_primary(path, *args, **kwargs):
        if path.name == ".stop-telegram.json":
            raise OSError
        state_util.atomic_write_json(path, *args, **kwargs)

    status = stops.current(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(module, "atomic_write_json", fail_primary)
        assert channels.warn_stop(status)
    assert channels.warn_stop(status)
    assert send.call_count == 1


def test_general_reservation_prevents_later_dedicated_duplicate(tmp_path, monkeypatch):
    from backend import channels as module
    from v3_tests.test_stop_management import block

    block(tmp_path)
    channels = Channels(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(channels, "_send_once", send)

    def fail_both(path, *args, **kwargs):
        if path.name.startswith(".stop-telegram"):
            raise OSError
        state_util.atomic_write_json(path, *args, **kwargs)

    status = stops.current(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(module, "atomic_write_json", fail_both)
        assert not channels.warn_stop(status)
        channels.warn_failure(dict(id="r", status="failed", error="rate_limited", completed=0, planned=1),
                              datetime.now(UTC))
    assert channels.warn_stop(status)
    assert send.call_count == 1 and "執行失敗" in send.call_args.args[1]


def test_corrupt_reservation_is_not_replaced(tmp_path, monkeypatch):
    from backend.store import migrate
    from backend.worker import Worker
    from v3_tests.test_stop_management import block

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path)
    block(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(worker.channels, "_send_once", send)
    path = tmp_path / ".stop-telegram.json"
    for bad in ("{", "{}"):
        path.write_text(bad)
        assert not worker._notify_stop(stops.current(tmp_path))
        assert path.read_text() == bad
    send.assert_not_called()


@pytest.mark.parametrize("partial", [False, True])
def test_general_claim_directory_sync_failure(tmp_path, monkeypatch, capsys, partial):
    from backend import channels as module
    from v3_tests.test_stop_management import block

    block(tmp_path)
    channels = Channels(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(channels, "_send_once", send)
    fsync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("private")
        fsync(fd)

    def fail_dedicated(path, *args, **kwargs):
        if path.name.startswith(".stop-telegram"):
            raise OSError("private")
        state_util.atomic_write_json(path, *args, **kwargs)

    status = stops.current(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(module, "atomic_write_json", fail_dedicated)
        patch.setattr(os, "fsync", fail_directory)
        assert not channels.warn_stop(status)
        run = dict(id="r", status="partial" if partial else "failed", error="rate_limited", completed=1, planned=2)
        if partial:
            channels.warn_partial(run, datetime.now(UTC), 1)
        else:
            channels.warn_failure(run, datetime.now(UTC))
    assert json.loads(capsys.readouterr().err) == {"event": "stop_reservation_failed"}
    path = tmp_path / (".worker-partial-alert.json" if partial else ".worker-alert.json")
    claim = path.read_bytes()
    assert json.loads(claim)["incident"] == status.incident_id
    assert channels.warn_stop(status)
    assert path.read_bytes() == claim
    send.assert_not_called()


def test_unknown_failed_send_is_logged_and_throttled(tmp_path, monkeypatch, capsys):
    channels = Channels(tmp_path)
    send = Mock(return_value=False)
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: {"telegram": "private"})
    monkeypatch.setattr(channels, "_send_once", send)
    assert channels.warn_stop(stops.Status(kind="unknown"))
    assert channels.warn_stop(stops.Status(kind="blocked", incident_unknown=True))
    send.assert_called_once()
    assert json.loads(capsys.readouterr().err) == {"event": "stop_telegram_failed", "kind": "unknown"}


@pytest.mark.parametrize("bad", ["{", "{}"])
def test_corrupt_unknown_claim_preserved(tmp_path, monkeypatch, bad):
    from backend.store import migrate
    from backend.worker import Worker

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path)
    path = tmp_path / ".stop-telegram.json.unknown"
    path.write_text(bad)
    send = Mock()
    monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake"})
    monkeypatch.setattr(worker.channels, "_send_once", send)
    assert not worker._notify_stop(stops.Status(kind="unknown"))
    assert path.read_text() == bad
    send.assert_not_called()


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("error", [OSError, ValueError])
def test_unreadable_general_claim_blocks_only_telegram(tmp_path, monkeypatch, partial, error):
    from backend import channels as module
    from backend.store import migrate
    from backend.worker import Worker
    from v3_tests.test_stop_management import block

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path)
    block(tmp_path)
    status = stops.current(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake", "line": "fake"})
    monkeypatch.setattr(worker.channels, "_send_once", send)
    path = tmp_path / (".worker-partial-alert.json" if partial else ".worker-alert.json")
    now = datetime.now(UTC)
    state_util.atomic_write_json(path, {"incident": status.incident_id, "sent": now.isoformat()})
    original = path.read_bytes()
    read = module._read_dict_strict

    def unavailable(target, **kwargs):
        if target == path:
            raise error("private")
        return read(target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(module, "_read_dict_strict", unavailable)
        assert not worker._notify_stop(status)
        run = dict(id="r", error="rate_limited", completed=1, planned=2)
        if partial:
            worker.channels.warn_failure(dict(run, status="failed"), now)
        else:
            worker.channels.warn_partial(dict(run, status="partial"), now, 1)
    assert worker._notify_stop(status)
    assert path.read_bytes() == original
    assert not (tmp_path / ".stop-telegram.json").exists()
    send.assert_called_once()
    assert send.call_args.args[0] == "line"


@pytest.mark.parametrize("partial", [False, True])
def test_expired_invalid_incident_preserved_with_both_channels(tmp_path, monkeypatch, partial):
    from backend.store import migrate
    from backend.worker import Worker
    from v3_tests.test_stop_management import block

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path)
    block(tmp_path)
    status = stops.current(tmp_path)
    send = Mock(return_value=True)
    monkeypatch.setattr(worker.channels, "enabled_revisions", lambda **kw: {"telegram": "fake", "line": "fake"})
    monkeypatch.setattr(worker.channels, "_send_once", send)
    path = tmp_path / (".worker-partial-alert.json" if partial else ".worker-alert.json")
    state_util.atomic_write_json(path, {"incident": None, "sent": "2000-01-01T00:00:00+00:00"})
    original = path.read_bytes()
    assert not worker._notify_stop(status)
    run = dict(id="r", error="rate_limited", completed=1, planned=2)
    if partial:
        worker.channels.warn_partial(dict(run, status="partial"), datetime.now(UTC), 1)
    else:
        worker.channels.warn_failure(dict(run, status="failed"), datetime.now(UTC))
    assert path.read_bytes() == original
    assert not worker._notify_stop(status)
    send.assert_not_called()


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_stop_fallback_logs_telegram_failure_per_channel(tmp_path, monkeypatch, capsys, partial, mixed):
    from backend import channels as module
    from v3_tests.test_stop_management import block

    block(tmp_path)
    channels = Channels(tmp_path)
    recipients = {"telegram": "private"}
    if mixed:
        recipients["line"] = "private"
    send = Mock(side_effect=lambda channel, *_: channel == "line")
    monkeypatch.setattr(channels, "enabled_revisions", lambda **kw: dict(recipients))
    monkeypatch.setattr(channels, "_send_once", send)

    def fail_dedicated(path, *args, **kwargs):
        if path.name.startswith(".stop-telegram"):
            raise OSError("private")
        state_util.atomic_write_json(path, *args, **kwargs)

    monkeypatch.setattr(module, "atomic_write_json", fail_dedicated)
    status = stops.current(tmp_path)
    assert not channels.warn_stop(status)
    run = dict(id="private", status="partial" if partial else "failed", error="rate_limited", completed=1, planned=2)
    if partial:
        channels.warn_partial(run, datetime.now(UTC), 1)
    else:
        channels.warn_failure(run, datetime.now(UTC))
    assert json.loads(capsys.readouterr().err) == {"event": "stop_telegram_failed"}
    claim = json.loads((tmp_path / (".worker-partial-alert.json" if partial else ".worker-alert.json")).read_text())
    assert claim["incident"] == status.incident_id
    assert bool(claim.get("failed")) == (not mixed)
    assert channels.warn_stop(status)
    assert [call.args[0] for call in send.call_args_list] == list(recipients)
