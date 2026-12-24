from types import SimpleNamespace

import pytest
from backend.channels import Channels, TEST_TEXT

LINE = {"LINE_CHANNEL_ACCESS_TOKEN": "fake-key", "LINE_USER_ID": "private-recipient"}


@pytest.mark.parametrize("ok, sent", [(True, True), ("false", False), (1, False)])
def test_telegram_delivery_requires_boolean_success(tmp_path, monkeypatch, ok, sent):
    settings = Channels(tmp_path)
    settings.update(
        "telegram",
        True,
        {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"},
    )
    response = SimpleNamespace(status_code=200, json=lambda: {"ok": ok})
    monkeypatch.setattr("notification_util._http_post", lambda *a, **kw: response)
    assert settings.send("telegram", TEST_TEXT) is sent


def test_mask_and_queue_worker_only(tmp_path, monkeypatch):
    settings = Channels(tmp_path)
    sent = []

    def deliver(provider, text, *, subject, send_gate, rich=None):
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

    def change(provider, text, *, subject, send_gate, rich=None):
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
        Channels,
        "send",
        lambda self, channel, text, *, revision: sent.append(text) is None,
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
    monkeypatch.setattr(settings, "send", lambda *args, revision: calls.append(args))
    run = dict(id="abc", status="failed", error="provider", completed=0, planned=2)
    for minutes in (0, 1, 4, 5):
        settings.warn_failure(run, now + timedelta(minutes=minutes))
    assert len(calls) == 2


def test_disabled_and_reenabled_channel_invalidates_queued_sends(tmp_path, monkeypatch):
    from backend.channels import RecipientChanged

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    original = settings.enabled_revisions()["line"]
    settings.update("line", True)
    assert settings.enabled_revisions()["line"] == original
    settings.update("line", False)
    settings.update("line", True)
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda *a, **kw: pytest.fail("delivery survived disable"),
    )
    with pytest.raises(RecipientChanged):
        settings.send_bound("line", "old message", revision=original)


def test_partial_channel_corruption_cannot_bypass_revision_check(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    settings.update(
        "telegram", True, dict(TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="chat")
    )
    settings.queue_test("line")
    rows = settings._read()
    rows["line"]["revision"] = ""
    settings._write(rows)
    sent = []

    def capture(provider, text, **kwargs):
        sent.append(vars(provider()))
        return SimpleNamespace(line="sent", telegram="sent")

    monkeypatch.setattr("backend.channels.send_notification", capture)
    settings.send_tests()
    run = dict(id="abc", status="failed", error="provider", completed=0, planned=2)
    settings.warn_failure(run, datetime.now(UTC))
    assert sent == [rows["telegram"]["values"]]
    assert settings.enabled() == ["telegram"]
    with pytest.raises(ValueError):
        settings.queue_test("line")


@pytest.mark.parametrize("requested", [42, "2028-09-01T00:00:00"])
def test_invalid_cooldown_is_a_validation_error(tmp_path, requested):
    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    rows = settings._read()
    rows["line"]["requested"] = requested
    settings._write(rows)
    with pytest.raises(ValueError):
        settings.queue_test("line")


def test_warning_uses_recipient_snapshot(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from state_util import atomic_write_json

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)

    def rotate(path, state):
        atomic_write_json(path, state)
        if path.name == ".worker-alert.json":
            settings.update("line", True, {**LINE, "LINE_USER_ID": "different"})

    monkeypatch.setattr("backend.channels.atomic_write_json", rotate)
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda *a, **kw: pytest.fail("warning sent to replacement recipient"),
    )
    run = dict(id="abc", status="failed", error="provider", completed=0, planned=2)
    settings.warn_failure(run, datetime.now(UTC))


def test_upgrade_missing_revisions_and_ignore_disabled_damage(tmp_path):
    from backend.store import migrate

    db = tmp_path / "monitor.sqlite3"
    migrate(db, "0004")
    settings = Channels(tmp_path)
    settings._write(
        {
            "line": dict(enabled=True, values=LINE),
            "telegram": dict(
                enabled=True,
                values=dict(TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="chat"),
                test="pending",
            ),
            "email": dict(enabled=False),
        }
    )
    migrate(db)
    settings.update("line", True, LINE)
    revisions = settings.enabled_revisions()
    assert set(revisions) == {"line", "telegram"}
    assert settings.summary()[1]["test"] is None
    settings.queue_test("telegram")
    assert settings.summary()[1]["test"] == "pending"
    settings.update("line", False)
    settings.update("telegram", False)
    assert not settings.enabled_revisions()


def test_warning_retries_failed_cooldown_update(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from state_util import atomic_write_json

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    writes = 0
    calls = []

    def fail_second(path, data):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("unavailable")
        atomic_write_json(path, data)

    monkeypatch.setattr("backend.channels.atomic_write_json", fail_second)
    monkeypatch.setattr(settings, "send", lambda *args, revision: calls.append(args))
    run = dict(id="abc", status="failed", error="provider", completed=0, planned=2)
    for minutes in (0, 4, 5):
        settings.warn_failure(
            run, datetime(2028, 1, 1, tzinfo=UTC) + timedelta(minutes=minutes)
        )
    assert len(calls) == 2


def test_reject_ambiguous_or_hardlinked_recipient_settings(tmp_path, monkeypatch):
    from unittest.mock import Mock

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    post = Mock()
    monkeypatch.setattr("backend.channels.send_notification", post)
    raw = settings.path.read_text()
    alias = tmp_path / "copy"
    alias.hardlink_to(settings.path)
    assert not settings.send("line", "test")
    alias.unlink()
    settings.path.write_text(
        raw.replace('"LINE_USER_ID":', '"LINE_USER_ID":"other","LINE_USER_ID":')
    )
    with pytest.raises(ValueError, match="invalid channel file"):
        settings.summary()
    assert not settings.send("line", "test")
    post.assert_not_called()


@pytest.mark.parametrize("field", list(LINE))
def test_manual_change_blocks_test_and_warning_until_replaced(
    tmp_path, monkeypatch, field
):
    from datetime import UTC, datetime
    import json

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    settings.queue_test("line")
    rows = settings._read()
    rows["line"]["values"][field] = "replacement"
    settings.path.write_text(json.dumps(rows))
    sent = []

    def capture(provider, text, *, subject, send_gate, rich=None):
        assert send_gate()
        sent.append(vars(provider()))
        return SimpleNamespace(line="sent")

    monkeypatch.setattr("backend.channels.send_notification", capture)
    Channels(tmp_path).send_tests()
    assert settings._read()["line"]["test"] == "failed"
    with pytest.raises(ValueError):
        settings.queue_test("line")
    run = dict(id="abc", status="failed", error="provider", completed=0, planned=2)
    settings.warn_failure(run, datetime.now(UTC))
    assert not sent
    replacement = rows["line"]["values"]
    settings.update("line", True, replacement)
    assert settings.send_bound(
        "line", "new", revision=settings.enabled_revisions()["line"]
    )
    assert sent == [replacement]


def test_manual_change_at_send_gate_blocks_delivery(tmp_path, monkeypatch):
    from backend.channels import RecipientChanged

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)

    def change(provider, text, *, subject, send_gate, rich=None):
        rows = settings._read()
        rows["line"]["values"]["LINE_USER_ID"] = "replacement"
        settings._write(rows)
        assert not send_gate()
        return SimpleNamespace(line="disabled")

    monkeypatch.setattr("backend.channels.send_notification", change)
    with pytest.raises(RecipientChanged):
        settings.send_bound(
            "line", "old", revision=settings.enabled_revisions()["line"]
        )


@pytest.mark.parametrize(
    "channel,values",
    [
        (
            "email",
            {
                "GMAIL_USER": "sender@example.invalid",
                "GMAIL_PASSWORD": "fixture",
                "TO_EMAIL": "one@example.invalid,two@example.invalid",
            },
        ),
        ("telegram", {"TELEGRAM_BOT_TOKEN": "fixture", "TELEGRAM_CHAT_ID": "1234"}),
        ("line", LINE),
    ],
)
def test_each_legacy_channel_binds_all_fields(tmp_path, monkeypatch, channel, values):
    from backend.channels import RecipientChanged

    settings = Channels(tmp_path)
    previous = "b" * 32
    settings._write(
        {channel: dict(enabled=True, revision=previous, values=values, test="pending")}
    )
    binding = settings.enabled_revisions()[channel]
    row = settings._read()[channel]
    assert "test" not in row and binding not in (row["revision"], previous)
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda *a, **kw: pytest.fail("unexpected delivery"),
    )
    with pytest.raises(RecipientChanged):
        settings.send_bound(channel, "legacy", revision=previous)
    for field in values:
        changed = {
            **values,
            field: "other@example.invalid" if field == "TO_EMAIL" else "replacement",
        }
        settings._write({channel: {**row, "values": changed}})
        assert not settings.enabled()
        with pytest.raises(RecipientChanged):
            settings.send_bound(channel, "old", revision=binding)


def test_partial_warning_has_independent_persistent_cooldown(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    now = datetime(2028, 1, 1, tzinfo=UTC)
    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    sent = []
    monkeypatch.setattr(
        Channels,
        "send",
        lambda self, channel, text, *, revision: sent.append(text) is None,
    )
    run = dict(id="abc", status="partial", error=None, completed=1, planned=2)
    settings.warn_partial(run, now, threshold=3)
    Channels(tmp_path).warn_partial(run, now + timedelta(hours=5), threshold=3)
    settings.warn_failure({**run, "status": "failed", "error": "provider"}, now)
    settings.warn_partial(
        {**run, "error": "budget"}, now + timedelta(hours=7), threshold=3
    )
    assert len(sent) == 2
    settings.warn_partial(run, now + timedelta(hours=6), threshold=3)
    assert len(sent) == 3


@pytest.mark.parametrize("kind", ["fifo", "symlink", "oversized", "duplicate"])
@pytest.mark.parametrize("partial", [True, False])
def test_unsafe_warning_state_blocks_only_its_warning(tmp_path, monkeypatch, kind, partial):
    import os
    from datetime import UTC, datetime
    from unittest.mock import Mock

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    path = tmp_path / (".worker-partial-alert.json" if partial else ".worker-alert.json")
    old = '"sent":"2020-01-01T00:00:00+00:00"'
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "symlink":
        path.symlink_to(tmp_path / "absent")
    elif kind == "duplicate":
        path.write_text("{" + old + "," + old + "}")
    else:
        path.write_text("{" + old + "}" + " " * 4096)
    send = Mock(return_value=True)
    monkeypatch.setattr(settings, "send", send)
    run = dict(id="abc", status="partial", error=None, completed=1, planned=2)
    now = datetime(2028, 1, 1, tzinfo=UTC)
    failed = {**run, "status": "failed"}
    if partial:
        settings.warn_partial(run, now, threshold=3)
        send.assert_not_called()
        settings.warn_failure(failed, now)
    else:
        settings.warn_failure(failed, now)
        send.assert_not_called()
        settings.warn_partial(run, now, threshold=3)
    send.assert_called_once()


def test_invalid_warning_diagnostics_are_rate_limited_and_independent(tmp_path, monkeypatch, capsys):
    import json
    from datetime import UTC, datetime
    from unittest.mock import Mock
    import backend.channels as channels

    settings = Channels(tmp_path)
    settings.update("line", True, LINE)
    send = Mock(return_value=True)
    monkeypatch.setattr(settings, "send", send)
    current = [100.0]
    monkeypatch.setattr(channels.time, "monotonic", lambda: current[0])
    now = datetime(2028, 1, 1, tzinfo=UTC)
    partial = dict(id="private", status="partial", error=None, completed=1, planned=2)
    failed = {**partial, "status": "failed"}
    path = tmp_path / ".worker-partial-alert.json"
    path.write_text('{"secret":"do-not-log", "sent": null}')
    settings.warn_partial(partial, now, threshold=3)
    settings.warn_partial(partial, now, threshold=3)
    entries = capsys.readouterr().err.splitlines()
    assert len(entries) == 1
    entry = json.loads(entries[0])
    assert entry["event"] == "warning_state_invalid" and entry["kind"] == "partial"
    assert "secret" not in entries[0] and str(tmp_path) not in entries[0]
    settings.warn_failure(failed, now)
    send.assert_called_once()
    current[0] += 300
    settings.warn_partial(partial, now, threshold=3)
    assert len(capsys.readouterr().err.splitlines()) == 1
    (tmp_path / ".worker-alert.json").write_text("invalid")
    settings.warn_failure(failed, now)
    failure = json.loads(capsys.readouterr().err)
    assert failure["event"] == "warning_state_invalid" and failure["kind"] == "failure"
    # A valid state within its cooldown clears the diagnostic suppression.
    path.write_text(json.dumps({"sent": now.isoformat()}))
    settings.warn_partial(partial, now, threshold=3)
    path.write_text("invalid")
    settings.warn_partial(partial, now, threshold=3)
    assert len(capsys.readouterr().err.splitlines()) == 1


@pytest.mark.parametrize("only", ["", "telegam", "TELEGRAM", ["telegram"], 123])
def test_enabled_revisions_rejects_invalid_only(tmp_path, only):
    settings = Channels(tmp_path)
    with pytest.raises(ValueError, match="invalid channel"):
        settings.enabled_revisions(only=only)


def test_enabled_revisions_only_ignores_other_row_damage(tmp_path):
    import json
    from backend.channels import ConfigUnavailable

    settings = Channels(tmp_path)
    settings.update(
        "telegram",
        True,
        {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"},
    )
    binding = settings.enabled_revisions()["telegram"]
    rows = json.loads(settings.path.read_text())
    rows["line"] = {"enabled": True}
    settings.path.write_text(json.dumps(rows))
    settings.path.chmod(0o600)

    assert settings.enabled_revisions(only="telegram") == {"telegram": binding}
    assert settings.enabled_revisions(warnings=True, only="telegram") == {
        "telegram": binding
    }
    with pytest.raises(ConfigUnavailable):
        settings.enabled_revisions(only="line")

    rows["telegram"] = {"enabled": True}
    settings.path.write_text(json.dumps(rows))
    settings.path.chmod(0o600)
    assert settings.enabled_revisions(warnings=True, only="telegram") == {}
    with pytest.raises(ConfigUnavailable):
        settings.enabled_revisions(only="telegram")


@pytest.mark.parametrize("disabled", [True, False], ids=["disabled", "missing"])
def test_enabled_revisions_only_returns_empty_when_target_unavailable(
    tmp_path, disabled
):
    import json

    settings = Channels(tmp_path)
    if disabled:
        settings.update(
            "telegram",
            False,
            {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"},
        )
        rows = json.loads(settings.path.read_text())
    else:
        rows = {}
    rows["line"] = {"enabled": True}
    settings.path.write_text(json.dumps(rows))
    settings.path.chmod(0o600)
    assert settings.enabled_revisions(only="telegram") == {}


@pytest.mark.parametrize(
    "case,expected",
    [
        ("malformed", ValueError),
        ("unknown_key", ValueError),
        ("permissions", PermissionError),
        ("empty_configured", "ConfigUnavailable"),
    ],
)
def test_enabled_revisions_only_still_validates_whole_file(tmp_path, case, expected):
    import json
    from backend.channels import ConfigUnavailable

    settings = Channels(tmp_path)
    settings.update(
        "telegram",
        True,
        {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"},
    )
    if case == "malformed":
        settings.path.write_text("{bad")
        settings.path.chmod(0o600)
    elif case == "unknown_key":
        settings.path.write_text(json.dumps({"bogus": {}}))
        settings.path.chmod(0o600)
    elif case == "permissions":
        settings.path.chmod(0o644)
    elif case == "empty_configured":
        settings.path.write_text("{}")
        settings.path.chmod(0o600)
    exc = ConfigUnavailable if expected == "ConfigUnavailable" else expected
    with pytest.raises(exc):
        settings.enabled_revisions(only="telegram")
