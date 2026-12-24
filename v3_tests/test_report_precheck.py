"""Count history reads and slot writes during ineligible report polls."""

from contextlib import contextmanager
from datetime import timedelta
import json
import re
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event

from backend import reports
from backend.channels import Channels, ConfigUnavailable
from backend.contracts import TaskSpec
from backend.store import Store, migrate
from backend.worker import Worker
from v3_tests.test_reports import HOUR, NOW, Telegram, _edit, create, record

TAIPEI = ZoneInfo("Asia/Taipei")
# Anything the report path would only touch after the precheck lets it through.
REPORT_TABLES = (
    "runs",
    "price_observations",
    "notification_events",
    "deliveries",
    "legacy_baselines",
    "pending_evaluations",
    "detail_progress",
    "fare_catalogs",
    "fare_catalog_entries",
    "catalog_policy",
)


@contextmanager
def reopened_store(path):
    db = Store(path)
    try:
        yield db
    finally:
        db.engine.dispose()


@contextmanager
def capture_history_sql(db):
    history_sql = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        if touched_history(statement):
            history_sql.append(statement)

    try:
        yield history_sql
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    with reopened_store(path) as db:
        yield db


def touched_history(statement):
    lowered = statement.lower()
    return any(re.search(rf"\b{table}\b", lowered) for table in REPORT_TABLES)


def assert_idle(monkeypatch, store, channel, when):
    with monkeypatch.context() as patch, reopened_store(store.path) as reopened:
        reads = Mock(wraps=reports.samples)
        writes = Mock(wraps=reports.atomic_write_json)
        patch.setattr(reports, "samples", reads)
        patch.setattr(reports, "atomic_write_json", writes)
        before = list(channel.messages)
        with capture_history_sql(reopened) as history_sql:
            assert reports.send_reports(reopened, channel, when) == 0
        assert not history_sql
        assert channel.messages == before
        writes.assert_not_called()
        reads.assert_not_called()


def save_slots(store, slots):
    store.path.with_name("reports.json").write_text(
        json.dumps({"version": 1, "slots": slots})
    )


def daily_key(task_id, when):
    return f"daily:{task_id}:{when.astimezone(TAIPEI).date()}"


def configured_channels(store, **damage):
    channels = Channels(store.path.parent)
    channels.update(
        "telegram",
        True,
        {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"},
    )
    rows = json.loads(channels.path.read_text())
    rows.update(damage)
    channels.path.write_text(json.dumps(rows))
    channels.path.chmod(0o600)
    return channels


def test_daily_waits_for_telegram(store, monkeypatch):
    out = create(store)
    back = create(store, out)
    record(store, out, NOW, 10000)
    record(store, back, NOW, 20000)
    channel = Telegram()
    with monkeypatch.context() as patch:
        patch.setattr(channel, "enabled_revisions", lambda *, warnings=False, only=None: {})
        assert_idle(monkeypatch, store, channel, NOW)
    assert reports.send_reports(store, channel, NOW + timedelta(minutes=1)) == 1
    assert_idle(monkeypatch, store, channel, NOW + timedelta(minutes=2))


@pytest.mark.parametrize("pair", [False, True])
def test_explicit_window_blocks_end_and_paired_daily(store, monkeypatch, pair):
    out = create(store, observe=True, observe_until=NOW + HOUR)
    record(store, out, NOW, 10000)
    if pair:
        create(store, out)
    channel = Telegram()
    assert_idle(monkeypatch, store, channel, NOW)
    assert reports.send_reports(store, channel, NOW + HOUR) == (2 if pair else 1)
    assert any("1 筆" in message for message in channel.messages)


@pytest.mark.parametrize("daily", [False, True])
@pytest.mark.parametrize("success", [False, True])
def test_retry_wait_and_closed_slots(store, monkeypatch, daily, success):
    if daily:
        create(store, create(store))
    else:
        create(store, observe=True, observe_until=NOW)
    channel = Telegram()
    channel.success = success
    assert reports.send_reports(store, channel, NOW) == int(success)
    assert len(channel.messages) == 1
    assert_idle(monkeypatch, store, channel, NOW + timedelta(minutes=4))
    if not success:
        with reopened_store(store.path) as reopened:
            assert reports.send_reports(reopened, channel, NOW + timedelta(minutes=5)) == 0
        assert len(channel.messages) == 2
        assert_idle(monkeypatch, store, channel, NOW + timedelta(minutes=34))
        channel.success = True
        with reopened_store(store.path) as reopened:
            assert reports.send_reports(reopened, channel, NOW + timedelta(minutes=35)) == 1
        assert_idle(monkeypatch, store, channel, NOW + HOUR)


def test_outbound_window_does_not_block_inbound_end(store):
    out = create(store, observe=True, observe_until=NOW + HOUR)
    create(store, out, observe=True, observe_until=NOW)
    channel = Telegram()
    assert reports.send_reports(store, channel, NOW) == 1
    assert "票價觀察期結束" in channel.messages[0]
    assert "TPE → KIX" in channel.messages[0]
    assert reports.send_reports(store, channel, NOW + HOUR) == 2


def test_recipient_disabled_during_history_read(store, monkeypatch):
    create(store, observe=True, observe_until=NOW)
    channel = Telegram()
    original = reports.samples

    def disable(*args, **kwargs):
        channel.revision = None
        return original(*args, **kwargs)

    monkeypatch.setattr(reports, "samples", disable)
    assert reports.send_reports(store, channel, NOW) == 0
    assert channel.revision is None
    assert not channel.messages
    assert not store.path.with_name("reports.json").exists()


def test_automatic_indicator_retry_not_due_is_idle(store, monkeypatch):
    key = create(store, observe=True)
    end = f"end:{key}:{NOW.isoformat()}"
    save_slots(store, {
        f"auto:{key}": end,
        end: {"revision": "binding", "attempt": 1, "retry": (NOW + HOUR).isoformat()},
    })
    assert_idle(monkeypatch, store, Telegram(), NOW)


@pytest.mark.parametrize("slot", [
    {"revision": "binding", "attempt": True},
    {"revision": "binding", "attempt": 1, "retry": "not-a-timestamp"},
    {"status": "closed"},
    [],
])
def test_corrupt_slot_is_idle(store, monkeypatch, slot):
    key = create(store, observe=True, observe_until=NOW)
    save_slots(store, {f"end:{key}:{NOW.isoformat()}": slot})
    assert_idle(monkeypatch, store, Telegram(), NOW + HOUR)


def test_preexisting_recipient_mismatch_is_idle(store, monkeypatch):
    key = create(store, observe=True, observe_until=NOW)
    save_slots(store, {
        f"end:{key}:{NOW.isoformat()}": {
            "revision": "other",
            "attempt": 1,
            "retry": (NOW - HOUR).isoformat(),
        },
    })
    assert_idle(monkeypatch, store, Telegram(), NOW)


@pytest.mark.parametrize("daily", ["closed", "retry"])
def test_blocked_daily_still_sends_end(store, daily):
    out = create(store)
    key = create(store, out, observe=True, observe_until=NOW)
    slot = daily_key(key, NOW)
    value = (
        "closed"
        if daily == "closed"
        else {"revision": "binding", "attempt": 1, "retry": (NOW + HOUR).isoformat()}
    )
    save_slots(store, {slot: value})
    channel = Telegram()
    with reopened_store(store.path) as reopened:
        assert reports.send_reports(reopened, channel, NOW) == 1
    (message,) = channel.messages
    assert "票價觀察期結束" in message
    assert json.loads(store.path.with_name("reports.json").read_text())["slots"][slot] == value


def test_daily_and_end_retries_not_due_is_idle(store, monkeypatch):
    out = create(store)
    key = create(store, out, observe=True, observe_until=NOW)
    retry = {"revision": "binding", "attempt": 1, "retry": (NOW + HOUR).isoformat()}
    save_slots(store, {
        daily_key(key, NOW): retry,
        f"end:{key}:{NOW.isoformat()}": retry,
    })
    assert_idle(monkeypatch, store, Telegram(), NOW)


def test_late_scope_switch_expires_end_slot(store, monkeypatch):
    key = create(store, observe=True, observe_until=NOW)
    assert reports.send_reports(store, Telegram(), NOW) == 1
    _edit(store, key, NOW + HOUR, direct_only=False)
    assert_idle(monkeypatch, store, Telegram(), NOW + 2 * HOUR)


def test_invalid_pairing_is_idle(store, monkeypatch):
    out = create(store)
    create(store, out)
    task = store.get_task(out)
    spec = TaskSpec.model_validate(task["spec"]).model_copy(update={"timezone": "UTC"})
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET spec=? WHERE id=?",
            (spec.model_dump_json(), out),
        )
    assert_idle(monkeypatch, store, Telegram(), NOW)


def test_cross_day_daily_slot_starts_over(store, monkeypatch):
    create(store, create(store))
    channel = Telegram()
    assert reports.send_reports(store, channel, NOW) == 1
    # A new local date before 20:00 is idle even though the old slot is closed.
    assert_idle(monkeypatch, store, channel, NOW + 4 * HOUR)
    with reopened_store(store.path) as reopened:
        assert reports.send_reports(reopened, channel, NOW + 24 * HOUR) == 1
    assert len(channel.messages) == 2


def test_precheck_config_unavailable_stops_before_history(store, monkeypatch):
    create(store, observe=True, observe_until=NOW)

    class Broken(Telegram):
        def enabled_revisions(self, *, warnings=False, only=None):
            raise ConfigUnavailable

    with monkeypatch.context() as patch, capture_history_sql(store) as history_sql:
        reads = Mock(wraps=reports.samples)
        writes = Mock(wraps=reports.atomic_write_json)
        patch.setattr(reports, "samples", reads)
        patch.setattr(reports, "atomic_write_json", writes)
        with pytest.raises(ConfigUnavailable):
            reports.send_reports(store, Broken(), NOW)
        reads.assert_not_called()
        writes.assert_not_called()
    assert not history_sql


def test_broken_other_channel_does_not_defer_telegram(store, monkeypatch):
    create(store, observe=True, observe_until=NOW + HOUR)
    channels = configured_channels(store, line={"enabled": True})
    calls = []
    original = channels.enabled_revisions

    def spy(**kwargs):
        result = original(**kwargs)
        calls.append((kwargs, result))
        return result

    with monkeypatch.context() as patch, capture_history_sql(store) as history_sql:
        reads = Mock(wraps=reports.samples)
        patch.setattr(channels, "enabled_revisions", spy)
        patch.setattr(reports, "samples", reads)
        assert reports.send_reports(store, channels, NOW) == 0
        reads.assert_not_called()
    assert not history_sql
    assert len(calls) == 1
    assert calls[0][0] == {"only": "telegram"}
    assert set(calls[0][1]) == {"telegram"}


def test_worker_does_not_log_report_error_for_other_channel_damage(tmp_path, monkeypatch, capsys):
    migrate(tmp_path / "monitor.sqlite3")
    with reopened_store(tmp_path / "monitor.sqlite3") as store:
        create(store, observe=True, observe_until=NOW + HOUR)
        channels = configured_channels(store, line={"enabled": True})
        with store.write() as conn:
            conn.exec_driver_sql(
                "UPDATE monitor_tasks SET next_run_at=?",
                ((NOW + HOUR).isoformat(),),
            )
    calls = []
    original = channels.enabled_revisions

    def spy(**kwargs):
        result = original(**kwargs)
        calls.append((kwargs, result))
        return result

    monkeypatch.setattr(channels, "enabled_revisions", spy)
    worker = Worker(tmp_path, channels=channels, now=lambda: NOW)
    try:
        worker.tick()
    finally:
        worker.store.engine.dispose()
    assert "report_error" not in capsys.readouterr().err
    assert len(calls) == 1
    assert calls[0][0] == {"only": "telegram"}
    assert set(calls[0][1]) == {"telegram"}


def test_corrupt_telegram_channel_fails_before_history(store, monkeypatch):
    create(store, observe=True, observe_until=NOW)
    channels = configured_channels(store, telegram={"enabled": True})
    with monkeypatch.context() as patch, capture_history_sql(store) as history_sql:
        reads = Mock(wraps=reports.samples)
        writes = Mock(wraps=reports.atomic_write_json)
        patch.setattr(reports, "samples", reads)
        patch.setattr(reports, "atomic_write_json", writes)
        with pytest.raises(ConfigUnavailable):
            reports.send_reports(store, channels, NOW)
        reads.assert_not_called()
        writes.assert_not_called()
    assert not history_sql
    assert not store.path.with_name("reports.json").exists()


def test_due_report_still_checks_every_channel(store, monkeypatch):
    create(store, observe=True, observe_until=NOW)
    channels = configured_channels(store, line={"enabled": True})
    calls = []
    original = channels.enabled_revisions

    def spy(**kwargs):
        try:
            result = original(**kwargs)
        except Exception as exc:
            calls.append((kwargs, exc))
            raise
        calls.append((kwargs, result))
        return result

    with monkeypatch.context() as patch:
        reads = Mock(wraps=reports.samples)
        sends = Mock(wraps=channels.send_bound)
        patch.setattr(channels, "enabled_revisions", spy)
        patch.setattr(reports, "samples", reads)
        patch.setattr(channels, "send_bound", sends)
        # The precheck resolves Telegram, but the send gate validates all rows.
        with pytest.raises(ConfigUnavailable):
            reports.send_reports(store, channels, NOW)
    assert len(calls) == 2
    assert calls[0][0] == {"only": "telegram"}
    assert isinstance(calls[0][1], dict) and set(calls[0][1]) == {"telegram"}
    reads.assert_called()
    assert calls[1][0] == {}
    assert isinstance(calls[1][1], ConfigUnavailable)
    sends.assert_not_called()
    assert not store.path.with_name("reports.json").exists()
