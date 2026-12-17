from types import SimpleNamespace

import pytest
from backend.channels import Channels, TEST_TEXT

LINE = {"LINE_CHANNEL_ACCESS_TOKEN": "fake-key", "LINE_USER_ID": "private-recipient"}


def test_mask_and_queue_worker_only(tmp_path, monkeypatch):
    settings = Channels(tmp_path)
    sent = []

    def deliver(provider, text, *, subject, send_gate):
        assert vars(provider()) == LINE and send_gate()
        sent.append(text)
        return SimpleNamespace(line="sent")

    monkeypatch.setattr("backend.channels.send_notification", deliver)
    settings.update("line", True, LINE)
    assert settings.enabled() == ["line"]
    assert settings.path.stat().st_mode & 0o777 == 0o600
    assert not any(v in str(settings.summary()) for v in LINE.values())
    settings.queue_test("line")
    settings.queue_test("line")
    assert not sent
    Channels(tmp_path).send_tests()
    settings.send_tests()
    assert sent == [TEST_TEXT] and settings.summary()[0]["test"] == "sent"
    with pytest.raises(ValueError):
        settings.queue_test("line")
    settings.update("line", False)
    assert not settings.send("line", "hello")
    assert sent == [TEST_TEXT]


def test_bad_permissions_or_changed_settings_block_delivery(tmp_path, monkeypatch):
    settings = Channels(tmp_path)
    with pytest.raises(ValueError):
        settings.update("email", True, LINE)
    settings.update("line", True, LINE)

    def change(provider, text, *, subject, send_gate):
        settings.update("line", False)
        assert not send_gate()
        return SimpleNamespace(line="disabled")

    monkeypatch.setattr("backend.channels.send_notification", change)
    assert not settings.send("line", "message")
    settings.path.chmod(0o644)
    assert not settings.enabled() and not settings.send("line", "message")
    with pytest.raises(PermissionError):
        settings.update("line", True)


def test_rotation_does_not_reset_test_cooldown(tmp_path, monkeypatch):
    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    settings.queue_test("line")
    settings.update("line", True, {**LINE, "LINE_USER_ID": "new-id"})
    with pytest.raises(ValueError, match="cooldown"):
        settings.queue_test("line")
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda *a, **kw: pytest.fail("old test went to new recipient"),
    )
    settings.send_tests()


def test_worker_failure_alert_cooldown_persists(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    now = datetime(2028, 1, 1, tzinfo=UTC)
    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    sent = []
    monkeypatch.setattr(
        Channels, "send", lambda self, channel, text: sent.append(text) is None
    )
    run = dict(id="abc", status="failed", error="provider", completed=0, planned=2)
    settings.warn_failure(run, now)
    Channels(tmp_path).warn_failure(run, now + timedelta(hours=5))
    assert len(sent) == 1
    settings.warn_failure(run, now + timedelta(hours=6))
    assert len(sent) == 2


def test_oversize_padding_does_not_break_settings(tmp_path):
    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    with pytest.raises(ValueError):
        settings.update("line", True, {**LINE, "LINE_USER_ID": "x" + " " * 262144})
    assert settings.enabled() == ["line"]


def test_failed_warning_has_shorter_cooldown(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    now = datetime(2028, 1, 1, tzinfo=UTC)
    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    calls = []
    monkeypatch.setattr(settings, "send", lambda *args: calls.append(args))
    run = dict(id="abc", status="failed", error="provider", completed=0, planned=2)
    for minutes in (0, 1, 4, 5):
        settings.warn_failure(run, now + timedelta(minutes=minutes))
    assert len(calls) == 2
