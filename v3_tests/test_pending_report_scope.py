"""Observation reports must survive edits, outages and process restarts."""

from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.channels import ConfigUnavailable
from backend.reports import send_reports
from backend.services import MonitorService
from backend.store import FlightFilterConflict, Store, migrate
from notification_util import send_notification
from v3_tests.test_reports import Telegram, _edit
from v3_tests.test_scoped_best import NOW, record, spec, switch

MINUTE = timedelta(minutes=1)
END = NOW + 4 * MINUTE


@pytest.fixture
def observed(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    store = MonitorService(tmp_path)
    key = store.create_task(spec(observe=True, observe_until=END), NOW)["id"]
    record(store, key, 0, 100000)
    return store, key, Telegram()


def blocked(store, key, minute):
    before = store.get_task(key)
    with pytest.raises(FlightFilterConflict, match="pending"):
        switch(store, key, "connecting", minute=minute)
    assert store.get_task(key) == before


@pytest.mark.parametrize("attempts", [(), (5,), (5, 6)])
def test_failed_summary_survives_switch_attempts_and_restart(observed, attempts):
    store, key, telegram = observed
    telegram.success = False
    assert not send_reports(store, telegram, END)
    path = store.path.with_name("reports.json")
    state = json.loads(path.read_text())
    slot, = state["slots"].values()
    assert slot["attempt"] == 1 and slot["retry"] == (END + 5 * MINUTE).isoformat()
    for minute in attempts:
        blocked(Store(store.path), key, minute)
    assert json.loads(path.read_text()) == state
    telegram.success = True
    assert not send_reports(Store(store.path), telegram, END + 4 * MINUTE)
    assert send_reports(Store(store.path), telegram, END + 5 * MINUTE) == 1
    assert len(telegram.messages) == 2
    assert all("直飛" in text and "4,082" in text and "1,000" not in text for text in telegram.messages)
    switch(store, key, "connecting", minute=10)
    switch(store, key, "direct", minute=11)
    assert not send_reports(store, telegram, END + 8 * MINUTE)


@pytest.mark.parametrize("extend", [True, False], ids=["extend", "observation-off"])
@pytest.mark.parametrize("roundtrip", [False, True], ids=["control", "switch-back"])
def test_retry_resumes_when_original_deadline_and_scope_return(observed, extend, roundtrip):
    store, key, telegram = observed
    telegram.success = False
    assert not send_reports(store, telegram, END)
    path = store.path.with_name("reports.json")
    saved = path.read_bytes()
    _edit(store, key, NOW + 5 * MINUTE, observe=extend,
          observe_until=END + 30 * MINUTE if extend else None)
    if roundtrip:
        switch(store, key, "connecting", minute=6)
        switch(store, key, "direct", minute=7)
    _edit(store, key, NOW + 8 * MINUTE, observe=True, observe_until=END)
    telegram.success = True
    restored = Store(store.path)
    assert not send_reports(restored, telegram, NOW + 8 * MINUTE)
    assert path.read_bytes() == saved
    blocked(restored, key, 8)
    assert send_reports(restored, telegram, NOW + 9 * MINUTE) == 1
    original, retry = telegram.messages
    assert retry == original and "直飛" in retry and "4,082" in retry
    switch(restored, key, "connecting", minute=10)
    switch(restored, key, "direct", minute=11)
    assert not send_reports(Store(store.path), telegram, NOW + 12 * MINUTE)


def test_suspended_retry_requires_original_scope_deadline_and_recipient(observed):
    store, key, telegram = observed
    values = {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"}
    store.channels.update("telegram", True, values)
    telegram.revision = store.channels.enabled_revisions()["telegram"]
    telegram.success = False
    assert not send_reports(store, telegram, END)
    path = store.path.with_name("reports.json")
    saved = path.read_bytes()
    _edit(store, key, NOW + 5 * MINUTE, observe_until=END + 30 * MINUTE)
    telegram.success = True
    assert not send_reports(store, telegram, NOW + 9 * MINUTE)
    switch(store, key, "connecting", minute=10)
    _edit(store, key, NOW + 11 * MINUTE, observe_until=END)
    assert not send_reports(Store(store.path), telegram, NOW + 12 * MINUTE)
    store.channels.update("telegram", True, values | {"TELEGRAM_CHAT_ID": "5678"})
    telegram.revision = store.channels.enabled_revisions()["telegram"]
    switch(store, key, "direct", minute=13)
    assert not send_reports(Store(store.path), telegram, NOW + 14 * MINUTE)
    assert path.read_bytes() == saved and len(telegram.messages) == 1
    switch(store, key, "connecting", minute=15)


@pytest.mark.parametrize("minute", [4, 9, 39])
@pytest.mark.parametrize("reason", ["reschedule", "settings"])
def test_local_abort_before_telegram_post_preserves_attempt(observed, monkeypatch, minute, reason):
    store, key, _ = observed
    channels = store.channels
    values = {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"}
    channels.update("telegram", True, values)
    sent = []
    success = False

    def post(url, *, json):
        sent.append(json["text"])
        return SimpleNamespace(status_code=200, json=lambda: {"ok": success})

    monkeypatch.setattr("notification_util._http_post", post)
    schedule = (4, 9, 39)
    attempts = schedule.index(minute)
    for prior in schedule[:attempts]:
        assert not send_reports(store, channels, NOW + prior * MINUTE)
    path = store.path.with_name("reports.json")
    revision = channels.enabled_revisions()["telegram"]
    saved = json.loads(path.read_text()) if attempts else None
    assert len(sent) == attempts
    due = NOW + minute * MINUTE
    success = True

    def interrupt(*args, **kwargs):
        if reason == "settings":
            with patch.object(channels, "_read", side_effect=PermissionError):
                return send_notification(*args, **kwargs)
        _edit(Store(store.path), key, due, observe_until=END + 60 * MINUTE)
        return send_notification(*args, **kwargs)

    with patch("backend.channels.send_notification", interrupt):
        assert not send_reports(store, channels, due)
    assert len(sent) == attempts
    current = json.loads(path.read_text())
    if attempts:
        assert current == saved
    else:
        slot, = current["slots"].values()
        assert slot == {"status": "unsent", "revision": revision}
    if reason == "reschedule":
        _edit(store, key, due + MINUTE, observe_until=END)
    blocked(store, key, minute + 1)
    assert send_reports(Store(store.path), channels, due + 2 * MINUTE) == 1
    assert len(sent) == attempts + 1 and sent[-1] == sent[0]
    assert not send_reports(Store(store.path), channels, due + 3 * MINUTE)


def test_disabled_over_deadline_then_restored(observed):
    store, key, telegram = observed
    _edit(store, key, END - MINUTE, enabled=False)
    assert not send_reports(store, telegram, END)
    blocked(store, key, 4)
    _edit(store, key, END + MINUTE, enabled=True)
    blocked(store, key, 6)
    assert send_reports(store, telegram, END + 3 * MINUTE) == 1
    switch(store, key, "connecting", minute=8)
    assert not send_reports(store, telegram, END + 5 * MINUTE)


def test_no_telegram_revision_until_after_deadline(observed):
    store, key, telegram = observed
    telegram.revision = None
    assert not send_reports(store, telegram, END)
    blocked(store, key, 5)
    telegram.revision = "configured"
    assert send_reports(store, telegram, END + 2 * MINUTE) == 1
    switch(store, key, "connecting", minute=7)


def test_inflight_failure_retains_retry(observed):
    store, key, telegram = observed

    class InFlight(Telegram):
        def send_bound(self, channel, message, *, revision, fresh):
            assert fresh()
            blocked(Store(store.path), key, 4)
            return False

    assert not send_reports(store, InFlight(), END)
    blocked(store, key, 5)
    assert send_reports(Store(store.path), telegram, END + 5 * MINUTE) == 1


def test_automatic_deadline_uses_first_leg_time(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    store = MonitorService(tmp_path)
    start = NOW - timedelta(days=5) + timedelta(hours=4)
    key = store.create_task(spec(observe=True), start)["id"]
    record(store, key, 0, 100000, start=start)
    end = start + timedelta(days=1)
    with pytest.raises(FlightFilterConflict, match="pending"):
        _edit(store, key, end, direct_only=False, connecting_only=True)
    assert send_reports(store, Telegram(), end) == 1
    _edit(store, key, end + MINUTE, direct_only=False, connecting_only=True)


@pytest.mark.parametrize("unsent", [False, True])
def test_rotated_recipient_cannot_inherit_report_or_lock_scope(observed, unsent):
    store, key, telegram = observed
    values = {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"}
    store.channels.update("telegram", True, values)
    telegram.revision = store.channels.enabled_revisions()["telegram"]
    telegram.success = False
    if unsent:
        with patch.object(telegram, "send_bound", side_effect=ConfigUnavailable):
            assert not send_reports(store, telegram, END)
    else:
        assert not send_reports(store, telegram, END)
    blocked(store, key, 5)
    store.channels.update("telegram", True, values | {"TELEGRAM_CHAT_ID": "5678"})
    telegram.revision = store.channels.enabled_revisions()["telegram"]
    telegram.success = True
    assert not send_reports(Store(store.path), telegram, END + 5 * MINUTE)
    assert len(telegram.messages) == (0 if unsent else 1)
    switch(store, key, "connecting", minute=10)


def test_editor_pending_at_deadline_and_after_send(observed, monkeypatch):
    store, key, telegram = observed
    now = END - MINUTE

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("backend.services.datetime", Clock)
    assert not store.fare_scopes(key)["pending"]
    now = END
    summary = store.fare_scopes(key)
    assert summary["pending"] and summary["report_pending"]
    assert send_reports(store, telegram, now) == 1
    assert not store.fare_scopes(key)["pending"]


def test_retry_exhaustion_releases_switch_guard(observed):
    store, key, telegram = observed
    telegram.success = False
    for minute in (4, 9, 39):
        blocked(store, key, minute)
        assert not send_reports(Store(store.path), telegram, NOW + minute * MINUTE)
    assert len(telegram.messages) == 3
    switch(store, key, "connecting", minute=40)


def test_legacy_unscoped_retry_stays_with_original_scope(observed):
    store, key, telegram = observed
    slot = f"end:{key}:{END.isoformat()}"
    due = END + 5 * MINUTE
    retry = {"revision": telegram.revision, "attempt": 1, "retry": due.isoformat()}
    store.path.with_name("reports.json").write_text(json.dumps({"version": 1, "slots": {slot: retry}}))
    blocked(store, key, 5)
    assert send_reports(Store(store.path), telegram, due) == 1
    switch(store, key, "connecting", minute=10)
    assert not send_reports(store, telegram, due + MINUTE)


@pytest.mark.parametrize("corrupt", [
    {"revision": 42},
    {"revision": ""},
    {"revision": "v1:" + "a" * 63},
    {"revision": "a" * 31},
    {"attempt": True},
    {"attempt": 0},
    {"status": "unsent"},
    {"attempt": 3},
    {"retry": "not-a-timestamp"},
    {"retry": END.replace(tzinfo=None).isoformat()},
])
def test_corrupt_retry_is_not_authorization_to_send_or_switch(observed, corrupt):
    store, key, telegram = observed
    values = {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"}
    store.channels.update("telegram", True, values)
    telegram.revision = store.channels.enabled_revisions()["telegram"]
    telegram.success = False
    assert not send_reports(store, telegram, END)
    path = store.path.with_name("reports.json")
    state = json.loads(path.read_text())
    slot, = state["slots"].values()
    slot.update(corrupt)
    path.write_text(json.dumps(state))
    telegram.success = True
    assert not send_reports(Store(store.path), telegram, END + 6 * MINUTE)
    assert len(telegram.messages) == 1
    assert json.loads(path.read_text()) == state
    blocked(Store(store.path), key, 10)
