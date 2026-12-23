"""Count history reads and slot writes during ineligible report polls."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from backend import reports
from backend.store import Store, migrate
from v3_tests.test_reports import HOUR, NOW, Telegram, create, record


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    return Store(path)


def assert_idle(monkeypatch, store, channel, when):
    with monkeypatch.context() as patch:
        reads = Mock(wraps=reports.samples)
        writes = Mock(wraps=reports.atomic_write_json)
        patch.setattr(reports, "samples", reads)
        patch.setattr(reports, "atomic_write_json", writes)
        before = list(channel.messages)
        reopened = Store(store.path)
        history_sql = []

        @event.listens_for(reopened.engine, "before_cursor_execute")
        def capture(conn, cursor, statement, parameters, context, executemany):
            if "price_observations" in statement.lower():
                history_sql.append(statement)

        try:
            assert reports.send_reports(reopened, channel, when) == 0
        finally:
            event.remove(reopened.engine, "before_cursor_execute", capture)
        assert not history_sql
        assert channel.messages == before
        writes.assert_not_called()
        reads.assert_not_called()


def test_daily_waits_for_telegram(store, monkeypatch):
    out = create(store)
    back = create(store, out)
    record(store, out, NOW, 10000)
    record(store, back, NOW, 20000)
    channel = Telegram()
    with monkeypatch.context() as patch:
        patch.setattr(channel, "enabled_revisions", lambda: {})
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
        assert reports.send_reports(Store(store.path), channel, NOW + timedelta(minutes=5)) == 0
        assert len(channel.messages) == 2
        assert_idle(monkeypatch, store, channel, NOW + timedelta(minutes=34))
        channel.success = True
        assert reports.send_reports(Store(store.path), channel, NOW + timedelta(minutes=35)) == 1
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
