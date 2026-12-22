"""Alert rules and delivery use only local SQLite and fake senders."""

from datetime import UTC, date, datetime, timedelta
import json

import pytest

from backend.alerts import deliver_due, evaluate_run, fare_view, format_alert
from backend.contracts import TaskSpec
from backend.maintenance import import_legacy
from backend.store import Store, migrate

NOW = datetime(2027, 1, 1, 14, tzinfo=UTC)
DAY = date(2027, 3, 1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    return Store(path)


def task(store, days=1, **rules):
    spec = TaskSpec(
        name="never echo this secret",
        origin="TPE",
        destination="KIX",
        start_date=DAY,
        end_date=DAY + (days - 1) * timedelta(days=1),
        **rules,
    )
    return store.create_task(spec, NOW)["id"]


def collect(
    store,
    key,
    at,
    *amounts,
    source="EzTravel",
    complete=True,
    status=None,
    channels=("line",),
    observed=None,
):
    now = NOW + at * HOUR
    run_id = store.enqueue(key, now)["id"]
    run = store.claim(now)
    if status is None:
        status = "succeeded" if run["planned"] == len(amounts) else "partial"
    for i, amount in enumerate(amounts):
        store.record_price(
            run_id,
            DAY + timedelta(days=i),
            source,
            observed or now,
            amount if isinstance(amount, str) else "price",
            amount if isinstance(amount, int) else None,
            complete=complete,
        )
    store.finish(run_id, status, now, completed=len(amounts))
    return evaluate_run(store, run_id, now, channels)


def test_merges_per_date_rules_and_never_calls_a_drop_a_sale(store):
    key = task(store, history_low=True, relative_drop_pct=5, target_price_minor=470000)
    assert collect(store, key, 0, 600000) == []
    (event,) = collect(store, key, 1, 480000)
    payload = event["payload"]
    assert payload["reasons"] == ["history_low", "relative_drop"]
    assert payload["baseline_minor"] == 600000
    text = format_alert(payload)
    view = fare_view(payload)
    lines = text.splitlines()
    assert lines[0] == view.route_date
    assert lines[1] == view.price == f"{view.amount}　{view.source_mode}"
    assert lines[2] == ""
    assert lines[-1] == view.url
    assert "&direct=false&adults=1&cabintype=any" in text
    for fragment in (
        "TPE → KIX",
        "2027-03-01",
        "TWD 4,800.00",
        "TWD 6,000.00",
        "TWD 1,200.00",
        "20.00%",
        "EzTravel",
        "明細價",
        "尚未驗證",
        "未保證可下單",
        "outbounddate=01%2F03%2F2027",
        payload["observed_at"],
    ):
        assert fragment in text
    assert not any(s in text for s in ("促銷", "secret", "特價"))
    assert not collect(store, key, 2, 500000)
    (event,) = collect(Store(store.path), key, 3, 470000)
    assert event["rule"] == "history_low,relative_drop,target"
    assert event["payload"]["baseline_minor"] == 480000
    assert not collect(store, key, 4, 470000)
    assert len(store.list_events(key)) == 2


def test_invalid_data_never_establishes_price_or_issues_warning(store):
    key = task(store, history_low=True)
    assert not collect(store, key, 0, 700000, status="failed")
    assert not collect(store, key, 1, 650000, complete=False, status="partial")
    assert not collect(store, key, 2, "sold_out")
    assert not collect(store, key, 3, "stale", status="failed")
    assert not collect(store, key, 4, 600000)
    assert not collect(store, key, 5, 300000, observed=NOW)
    (event,) = collect(store, key, 6, 500000, status="partial")
    assert event["payload"]["baseline_minor"] == 600000


def test_isolated_by_source_route_and_price_meaning(store):
    key = task(store, history_low=True)
    assert not collect(store, key, 0, 600000, source="Ct")
    assert not collect(store, key, 1, 550000)
    spec = store.get_task(key)["spec"]
    for version, updates in enumerate(
        [dict(origin="TSA"), dict(mode="calendar", sources=["EzTravel"])], 1
    ):
        spec.update(updates)
        store.update_task(key, TaskSpec(**spec), version, NOW)
        assert not collect(store, key, version + 1, 550000 - version)
    (event,) = collect(store, key, 4, 450000)
    assert "日曆參考價" in format_alert(event["payload"])
    rid = store.enqueue(key, NOW + 5 * HOUR)["id"]
    store.claim(NOW + 5 * HOUR)
    with pytest.raises(ValueError, match="currency"):
        store.record_price(
            rid, DAY, "EzTravel", NOW + 5 * HOUR, "price", 100, currency="USD"
        )


def test_first_cooldown_rebound_is_durable(store):
    key = task(
        store,
        notify_first=True,
        target_price_minor=500000,
        rearm_pct=5,
        cooldown_minutes=120,
    )
    (first,) = collect(store, key, 0, 480000)
    assert first["rule"] == "first,target"
    assert not collect(store, key, 1, 470000)
    assert not collect(store, key, 2, 503999)
    assert not collect(store, key, 3, 480000)
    assert not collect(store, key, 4, 504000)
    (again,) = collect(Store(store.path), key, 5, 480000)
    assert again["rule"] == "rearm,target"
    assert again["payload"]["generation"] == 1
    assert not evaluate_run(store, again["run_id"], NOW + 5 * HOUR, ["line"])
    assert not collect(store, key, 7, 480000)


def test_absolute_and_percent_are_both_required_within_seven_days(store):
    key = task(store, relative_drop_pct=10, min_drop_minor=50000)
    assert not collect(store, key, 0, 600000)
    assert not collect(store, key, 1, 550000)
    assert not collect(store, key, 200, 400000)
    assert not collect(store, key, 201, 350001)
    (event,) = collect(store, key, 202, 300001)
    assert event["rule"] == "relative_drop"
    assert "TWD 3,000.01" in format_alert(event["payload"])


def test_range_minimum_is_for_current_run_and_needs_coverage(store):
    key = task(store, days=2, range_lowest=True)
    assert not collect(store, key, 0, 300000, 400000)
    (event,) = collect(store, key, 1, 350000, 450000)
    assert event["payload"]["price_minor"] == 350000
    assert "本輪區間最低" in format_alert(event["payload"])
    assert not collect(store, key, 2, 350000, 440000)
    assert not collect(store, key, 3, 340000, "error", status="partial")
    assert not collect(store, key, 4, 330000, status="partial")
    (event,) = collect(store, key, 5, 320000, 320000)
    assert event["payload"]["departure_date"] == DAY.isoformat()


def test_older_sold_out_does_not_complete_range_coverage(store):
    key = task(store, days=2, range_lowest=True, notify_first=True)
    assert collect(store, key, 2, "error", "sold_out", status="partial") == []
    assert collect(store, key, 3, 300000, "sold_out", observed=NOW + HOUR) == []
    (event,) = collect(store, key, 4, 300000, "sold_out")
    assert event["rule"] == "range_lowest"


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_unsuccessful_sold_out_does_not_advance_time(store, status):
    key = task(store, history_low=True)
    assert not collect(store, key, 0, 10000)
    assert not collect(store, key, 2, "sold_out", status=status)
    (event,) = collect(store, key, 3, 5000, observed=NOW + HOUR)
    assert event["rule"] == "history_low"


def test_daily_summary_merges_and_deduplicates_by_local_day_and_source(store):
    key = task(
        store, days=2, notify_first=True, target_price_minor=300000, daily_summary=True
    )
    (first,) = collect(store, key, 0, 300000, 400000)
    assert first["rule"] == "first,summary,target"
    assert not collect(store, key, 1, 410000, 350000)
    (other,) = collect(store, key, 1, 450000, 350000, source="Ct")
    assert other["rule"] == "summary"
    (second,) = collect(Store(store.path), key, 2, 410000, 350000)
    assert second["payload"]["summary_date"] == "2027-01-02"
    assert second["payload"]["summary_count"] == 2
    assert not evaluate_run(store, second["run_id"], NOW + 2 * HOUR, ["line"])
    assert not collect(store, key, 3, 340000, 450000)
    (next_day,) = collect(store, key, 26, 410000, 350000)
    assert next_day["rule"] == "summary"


def test_imported_price_only_suppresses_legacy_target(store, tmp_path):
    key = task(store, target_price_minor=500000, history_low=True, notify_first=True)
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"notified": {"TPE->KIX|2027-03-01": 4800}}))
    import_legacy(
        store,
        legacy,
        confirm_single_source=True,
        task_id=key,
        origin="TPE",
        destination="KIX",
        source="EzTravel",
        now=NOW,
    )
    assert not collect(store, key, 0, 480000)
    (other,) = collect(store, key, 1, 490000, source="Ct")
    assert other["rule"] == "first,target"
    (lower,) = collect(store, key, 2, 470000)
    assert lower["rule"] == "history_low,target"


def test_per_channel_bounded_retries_across_restarts(store, caplog):
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 460000, channels=["line", "telegram", "email"])
    attempts = []

    def send(channel, text):
        attempts.append(channel)
        if channel == "line":
            raise ValueError("secret-url")
        return channel == "email" or attempts.count(channel) > 1

    assert len(deliver_due(store, NOW, send, limit=2)) == 2
    assert len(deliver_due(store, NOW, send, limit=2)) == 1
    assert not deliver_due(store, NOW, send)
    assert len(deliver_due(Store(store.path), NOW + MINUTE, send)) == 2
    assert not deliver_due(store, NOW + 5 * MINUTE, send)
    assert len(deliver_due(store, NOW + 6 * MINUTE, send)) == 1
    assert not deliver_due(store, NOW + 10 * HOUR, send)
    rows = store.list_deliveries(event["id"])
    assert [(r["channel"], r["status"], r["attempts"]) for r in rows] == [
        ("email", "sent", 1),
        ("line", "failed", 3),
        ("telegram", "sent", 2),
    ]
    assert "secret-url" not in caplog.text + str(rows)


def test_range_skips_days_expired_while_queued_in_taipei(store):
    spec = TaskSpec(
        name="rolling",
        origin="TPE",
        destination="KIX",
        rolling_days=3,
        sources=["Ct"],
        range_lowest=True,
        notify_first=True,
    )
    key = store.create_task(spec, NOW)["id"]
    run_id = store.enqueue(key, NOW)["id"]
    started = NOW + 2 * HOUR  # Midnight in Taipei
    store.claim(started)
    store.record_price(run_id, date(2027, 1, 2), "Ct", started, "price", 350000)
    store.record_price(run_id, date(2027, 1, 3), "Ct", started, "price", 450000)
    store.finish(run_id, "succeeded", started, completed=2)
    (event,) = evaluate_run(store, run_id, started, ["email"])
    assert event["payload"]["departure_date"] == "2027-01-02"
    assert event["rule"] == "first,range_lowest"


def test_absolute_threshold_without_percent_and_without_channels(store):
    key = task(store, min_drop_minor=10000)
    assert not collect(store, key, 0, 600000, channels=[])
    assert not collect(store, key, 1, 590001)
    (event,) = collect(store, key, 2, 580001)
    assert event["rule"] == "relative_drop"


def test_cached_export_can_supply_new_daily_summary_but_not_another_alert(store):
    key = task(
        store,
        notify_first=True,
        mode="calendar",
        daily_summary=True,
        target_price_minor=500000,
    )
    (first,) = collect(store, key, 0, 420000)
    assert first["rule"] == "first,summary,target"
    assert not collect(store, key, 1, 420000, observed=NOW)
    (second,) = collect(store, key, 2, 420000, observed=NOW)
    assert second["rule"] == "summary"
    assert not collect(store, key, 3, 420000, observed=NOW)


def test_unverified_legacy_price_cannot_suppress_target(tmp_path):
    from backend.schema import legacy_baselines

    path = tmp_path / "old.db"
    migrate(path, "0003")
    old = Store(path)
    key = task(old, target_price_minor=500000, notify_first=True)
    mapping = dict(task_id=key, origin="TPE", destination="KIX", source="EzTravel")
    with old.write() as conn:
        conn.execute(
            legacy_baselines.insert().values(
                **mapping,
                departure_date=DAY.isoformat(),
                price_minor=100,
                imported_at=NOW.isoformat(),
            )
        )
    old.engine.dispose()
    migrate(path)
    store = Store(path)
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"notified": {"TPE->KIX|2027-03-01": 4800}}))
    with pytest.raises(ValueError):
        import_legacy(store, legacy, **mapping, now=NOW)
    (event,) = collect(store, key, 0, 490000)
    assert event["rule"] == "first,target"
    import_legacy(store, legacy, **mapping, now=NOW, confirm_single_source=True)
    with store.engine.connect() as conn:
        row = conn.execute(legacy_baselines.select()).one()
        assert row.source_confirmed and row.price_minor == 480000


@pytest.mark.parametrize("legacy", [True, False])
def test_worker_blocks_unbound_and_rotated(store, tmp_path, monkeypatch, legacy):
    from backend.worker import Worker

    worker = Worker(tmp_path, now=lambda: NOW)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: None)
    settings = worker.channels
    values = dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="original")
    settings.update("line", True, values)
    channels = ["line"] if legacy else settings.enabled_revisions()
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 460000, channels=channels)
    settings.update("line", True, {**values, "LINE_USER_ID": "other"})
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda *a, **kw: pytest.fail("wrong recipient"),
    )
    worker.tick()
    (row,) = store.list_deliveries(event["id"])
    assert row["status"] == "failed"
    assert "channel_revision" not in str(store.list_events(include_deliveries=True))


def test_worker_recovers_evaluation_and_retries_after_completion(
    store, tmp_path, monkeypatch
):
    from backend.worker import Worker

    now = NOW
    worker = Worker(tmp_path, now=lambda: now)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: None)
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 460000, channels=[])
    settings = worker.channels
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="original")
    )
    data = settings.path.read_bytes()
    settings.path.write_bytes(b"{")
    worker.tick()
    assert store.unfinished_evaluations()
    settings.path.write_bytes(data)
    calls = []

    def slow(channel, text, *, revision, fresh, rich=None):
        nonlocal now
        calls.append(revision)
        now += 2 * MINUTE
        return False

    monkeypatch.setattr(settings, "send", slow)
    worker.tick()
    worker.tick()
    assert calls == [settings.enabled_revisions()["line"]]
    assert not store.unfinished_evaluations()
    now += MINUTE
    worker.tick()
    assert len(calls) == 2


def test_heartbeat_failure_after_send_cannot_requeue(store, tmp_path, monkeypatch):
    from backend.worker import Worker
    from unittest.mock import Mock

    adapter = Mock()
    adapter.enabled.return_value = ["line"]
    adapter.send.return_value = True
    worker = Worker(tmp_path, channels=adapter, now=lambda: NOW)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: None)
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 460000)

    def heartbeat(now, **kwargs):
        if adapter.send.called:
            assert store.list_deliveries(event["id"])[0]["status"] == "sent"
            raise OSError("unavailable")

    monkeypatch.setattr(worker.store, "heartbeat", heartbeat)
    worker.tick()
    worker.tick()
    adapter.send.assert_called_once()


def test_delivery_busy_scope(store, monkeypatch):
    import sqlite3
    from unittest.mock import Mock
    from backend.alerts import DeliveryReadError

    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 460000)
    send = Mock(return_value=True)
    busy = Mock(side_effect=sqlite3.OperationalError("busy"))
    with monkeypatch.context() as patch:
        patch.setattr(store.engine, "connect", busy)
        with pytest.raises(DeliveryReadError):
            deliver_due(store, NOW, send)
    send.assert_not_called()
    monkeypatch.setattr(store, "record_delivery", busy)
    with pytest.raises(sqlite3.OperationalError):
        deliver_due(store, NOW, send)
    send.assert_called_once()


def test_deferred_run_precedes_new_price(store, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend.worker import Worker

    adapter = Mock()
    adapter.enabled.side_effect = [OSError("temporary"), ["line"], ["line"]]
    adapter.send.return_value = True
    worker = Worker(tmp_path, channels=adapter, now=lambda: NOW + HOUR)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: None)
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels=[])
    (first,) = store.unfinished_evaluations()
    worker.evaluate(first)
    collect(store, key, 1, 450000, channels=[])
    _, second = store.unfinished_evaluations()
    worker.evaluate(second)
    assert not store.list_events()
    assert store.unfinished_evaluations() == [first, second]
    worker.tick()
    assert not store.unfinished_evaluations()
    assert any(event["run_id"] == first for event in store.list_events())


def test_pending_ties_and_task_head_beyond_batch(store, tmp_path):
    from unittest.mock import Mock
    from backend.worker import Worker

    adapter = Mock()
    adapter.enabled.return_value = []
    worker = Worker(tmp_path, channels=adapter, now=lambda: NOW)
    key = task(store)
    ids = []
    for _ in range(22):
        rid = store.enqueue(key, NOW)["id"]
        store.claim(NOW)
        store.record_price(rid, DAY, "Ct", NOW, "price", 450)
        store.finish(rid, "partial", NOW, completed=1)
        ids.append(rid)
    assert store.unfinished_evaluations() == ids[:20]
    for rid in ids[:20]:
        store.evaluation_complete(rid)
    worker.evaluate(ids[-1])
    adapter.enabled.assert_not_called()
    assert store.unfinished_evaluations() == ids[-2:]


def test_deferred_evaluation_excludes_later_runs_when_clocks_tie(store, tmp_path):
    from unittest.mock import Mock
    from backend.worker import Worker

    adapter = Mock()
    adapter.enabled.return_value = ["line"]
    worker = Worker(tmp_path, channels=adapter, now=lambda: NOW)
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels=[])
    collect(store, key, 0, 450000, channels=[])
    first, second = store.unfinished_evaluations()
    worker.evaluate(first)
    worker.evaluate(second)
    (event,) = store.list_events(key)
    assert event["run_id"] == first
    assert event["payload"]["price_minor"] == 400000


@pytest.mark.parametrize("failure", ["missing", "permission", "gate"])
def test_no_provider_attempt_without_settings(store, tmp_path, monkeypatch, failure):
    from backend.channels import Channels
    from types import SimpleNamespace

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="fake")
    )
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000, channels=settings.enabled_revisions())
    good = settings.path.read_bytes()
    calls = []

    def send(provider, text, *, subject, send_gate, rich=None):
        if failure == "gate":
            settings.path.unlink()
        if send_gate():
            calls.append(text)
            return SimpleNamespace(line="sent")
        return SimpleNamespace(line="disabled")

    monkeypatch.setattr("backend.channels.send_notification", send)
    for i in range(4):
        if failure == "missing":
            settings.path.unlink(missing_ok=True)
        if failure == "permission":
            settings.path.chmod(0o644)
        assert not deliver_due(store, NOW + i * MINUTE, Channels(tmp_path))
        (row,) = store.list_deliveries(event["id"])
        assert (row["status"], row["attempts"]) == ("pending", 0)
        settings.path.write_bytes(good)
        settings.path.chmod(0o600)
    assert not calls
    failure = None
    (row,) = deliver_due(Store(store.path), NOW + 4 * MINUTE, Channels(tmp_path))
    assert row["status"] == "sent" and row["attempts"] == len(calls) == 1


def test_damage_defers_only_unavailable_channel(store, tmp_path, monkeypatch):
    from backend.worker import Worker
    from unittest.mock import Mock

    now = NOW
    worker = Worker(tmp_path, now=lambda: now)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: None)
    settings = worker.channels
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="fake")
    )
    settings.update(
        "telegram", True, dict(TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="fake")
    )
    original = settings._read()
    broken = settings._read()
    broken["line"]["values"] = {}
    settings._write(broken)
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels=[])
    send = Mock(return_value=True)
    monkeypatch.setattr(settings, "send", send)
    worker.tick()
    (event,) = store.list_events()
    assert [
        (r["channel"], r["status"], r["attempts"])
        for r in store.list_deliveries(event["id"])
    ] == [("line", "pending", 0), ("telegram", "sent", 1)]
    settings._write(original)
    now += MINUTE
    worker.tick()
    assert [call.args[0] for call in send.call_args_list] == ["telegram", "line"]
    assert len(store.list_events()) == 1


def test_blocked_task_does_not_starve_recovery(store, tmp_path, monkeypatch, capsys):
    from backend.worker import Worker
    from backend.store import Conflict
    from unittest.mock import Mock

    channels = Mock()
    channels.enabled.return_value = ["line"]
    channels.send.return_value = True
    worker = Worker(tmp_path, channels=channels, now=lambda: NOW + 30 * HOUR)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: None)
    bad = task(store, notify_first=True, target_price_minor=500000)
    healthy = task(store, notify_first=True, target_price_minor=500000)
    for i in range(22):
        collect(store, bad, i, 400000, channels=[])
    collect(store, healthy, 23, 400000, channels=[])
    collect(store, healthy, 24, 300000, channels=[])
    first = store.unfinished_evaluations(task_id=bad)[0]

    def evaluate(store, run_id, *args):
        if run_id == first:
            raise Conflict("secret")
        return evaluate_run(store, run_id, *args)

    monkeypatch.setattr("backend.alerts.evaluate_run", evaluate)
    worker.tick()
    assert not store.unfinished_evaluations(task_id=healthy)
    assert store.unfinished_evaluations(task_id=bad) == [first]
    assert channels.send.call_count == len(store.list_events(healthy)) == 2
    log = capsys.readouterr().err
    assert "evaluation_deferred" in log and "secret" not in log


def test_clock_rollback_does_not_reorder_pending(store):
    key = task(store)
    collect(store, key, 1, 300000, channels=[])
    first = store.unfinished_evaluations()
    collect(store, key, 0, 400000, channels=[])
    assert store.unfinished_evaluations(task_id=key) == first


def test_busy_after_delivery_retries_only_local_write(store, tmp_path, monkeypatch):
    from backend.worker import Worker
    from unittest.mock import Mock
    import sqlite3

    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000)
    adapter = Mock()
    adapter.enabled.return_value = ["line"]
    adapter.send.return_value = True
    worker = Worker(tmp_path, channels=adapter, now=lambda: NOW)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: None)
    with monkeypatch.context() as patch:
        patch.setattr(
            worker.store,
            "record_delivery",
            Mock(side_effect=sqlite3.OperationalError("busy")),
        )
        worker.tick()
    worker.tick()
    adapter.send.assert_called_once()
    assert store.list_deliveries(event["id"])[0]["status"] == "sent"


@pytest.mark.parametrize("retry", [True, False])
def test_downgrade_0005_rejects_pending_or_retry_and_clean_succeeds(tmp_path, retry):
    from alembic import command
    from alembic.config import Config
    from backend.database import MIGRATIONS

    path = tmp_path / "v5.sqlite3"
    migrate(path)
    old = Store(path)
    key = task(
        old,
        mode="calendar",
        sources=["EzTravel"],
        notify_first=True,
        target_price_minor=500000,
    )
    collect(old, key, 0, 400000, channels={"line": "a" * 32})
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    # Generate the delivery with the current schema, then recreate a v5 queue.
    with old.write() as conn:
        conn.exec_driver_sql("UPDATE deliveries SET status='sent'")
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET spec=json_remove(spec, '$.alert_ttl_minutes')"
        )
        conn.exec_driver_sql(
            "UPDATE runs SET snapshot=json_remove(snapshot, '$.alert_ttl_minutes')"
        )
        config.attributes["connection"] = conn
        command.downgrade(config, "0005")
        conn.exec_driver_sql(
            "UPDATE deliveries SET status=?", ("retry" if retry else "pending",)
        )
    with (
        pytest.raises(RuntimeError, match="cannot remove recipient binding with pending"),
        old.write() as conn,
    ):
        config.attributes["connection"] = conn
        command.downgrade(config, "0004")
    with old.write() as conn:
        conn.exec_driver_sql("UPDATE deliveries SET status='sent'")
        config.attributes["connection"] = conn
        command.downgrade(config, "0004")
    with old.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").one() == (
            "0004",
        )
        cols = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA table_info(deliveries)").all()
        }
        assert "channel_revision" not in cols


@pytest.mark.parametrize(
    "blocker",
    ["pending", "retry", "recovered_sent", "recovered_failed", "task_ttl", "run_ttl"],
)
def test_downgrade_0006_guards(store, blocker):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import select
    from backend.database import MIGRATIONS
    from backend.schema import deliveries, monitor_tasks

    if blocker in ("pending", "retry", "recovered_sent", "recovered_failed"):
        key = task(store, notify_first=True, target_price_minor=500000)
        (event,) = collect(store, key, 0, 400000, channels={"line": "a" * 32})
        if blocker == "retry":
            deliver_due(store, NOW, lambda *args: False)
        elif blocker in ("recovered_sent", "recovered_failed"):
            deliver_due(store, NOW, lambda *args: blocker == "recovered_sent")
            with store.write() as conn:
                conn.execute(
                    deliveries.update()
                    .where(deliveries.c.event_id == event["id"])
                    .values(recovered_at=NOW.isoformat())
                )
    else:
        key = task(store, notify_first=True, target_price_minor=500000)
        collect(store, key, 0, 400000, channels=[])
        if blocker == "run_ttl":
            with store.write() as conn:
                row = conn.execute(select(monitor_tasks.c.spec)).scalar_one()
                row.pop("alert_ttl_minutes", None)
                conn.execute(monitor_tasks.update().values(spec=row))
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    with pytest.raises(RuntimeError), store.write() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0005")
    assert store.schema_ready()


def test_downgrade_0006_to_0005_clean_succeeds(store):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import select
    from backend.database import MIGRATIONS
    from backend.schema import monitor_tasks, runs

    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels={"line": "a" * 32})
    deliver_due(store, NOW, lambda *args: True)
    with store.write() as conn:
        for table, col in ((monitor_tasks, "spec"), (runs, "snapshot")):
            payload = dict(conn.execute(select(getattr(table.c, col))).scalar_one())
            payload.pop("alert_ttl_minutes", None)
            conn.execute(table.update().values(**{col: payload}))
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    with store.write() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0005")
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").one() == (
            "0005",
        )
        cols = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA table_info(deliveries)").all()
        }
        assert {"failure_reason", "recovered_at"}.isdisjoint(cols)
    migrate(store.path)
    assert store.schema_ready()


def test_downgrade_0006_short_circuits_invalid_json(store):
    from alembic import command
    from alembic.config import Config
    from backend.database import MIGRATIONS

    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000, channels={"line": "a" * 32})
    deliver_due(store, NOW, lambda *args: True)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET spec = '{' WHERE id = ?", (key,)
        )
        conn.exec_driver_sql(
            "UPDATE runs SET snapshot = '{' WHERE id = ?", (event["run_id"],)
        )
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    with store.write() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0005")
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").one() == (
            "0005",
        )


@pytest.mark.parametrize("retry", [False, True])
def test_manual_recipient_change_rejects_old_delivery_only(
    store, tmp_path, monkeypatch, retry
):
    from types import SimpleNamespace
    from backend.channels import Channels
    from backend.schema import deliveries

    settings = Channels(tmp_path)
    line = dict(LINE_CHANNEL_ACCESS_TOKEN="private-token", LINE_USER_ID="original-user")
    telegram = dict(TELEGRAM_BOT_TOKEN="private-bot", TELEGRAM_CHAT_ID="unchanged")
    settings.update("line", True, line)
    settings.update("telegram", True, telegram)
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 460000, channels=settings.enabled_revisions())
    calls = []

    def capture(provider, text, *, subject, send_gate, rich=None):
        assert send_gate()
        calls.append(vars(provider()))
        return SimpleNamespace(line="failed", telegram="sent")

    monkeypatch.setattr("backend.channels.send_notification", capture)
    if retry:
        deliver_due(store, NOW, settings)
        assert store.list_deliveries(event["id"])[0]["status"] == "retry"
    rows = settings._read()
    with store.engine.connect() as conn:
        saved = str(conn.execute(deliveries.select()).all())
    for row in rows.values():
        assert row["revision"] not in saved
        assert all(v not in saved for v in row["values"].values())
        assert row["binding"] not in str(store.list_events(include_deliveries=True))
    rows["line"]["values"]["LINE_USER_ID"] = "new-user"
    settings.path.write_text(json.dumps(rows))
    deliver_due(Store(store.path), NOW + MINUTE, Channels(tmp_path))
    assert [r["status"] for r in store.list_deliveries(event["id"])] == [
        "failed",
        "sent",
    ]
    assert calls.count(telegram) == 1
    assert [v for v in calls if v != telegram] == ([line] if retry else [])


def test_legacy_revision_cannot_authorize_a_send(store, tmp_path, monkeypatch):
    from backend.channels import Channels

    settings = Channels(tmp_path)
    previous = "a" * 32
    line = dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="old-user")
    settings._write(
        {"line": dict(enabled=True, values=line, revision=previous, test="pending")}
    )
    assert settings.enabled() == ["line"]
    assert settings.summary()[0]["test"] is None
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 460000, channels={"line": previous})
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda *args, **kw: pytest.fail("legacy request sent"),
    )
    (result,) = deliver_due(store, NOW, settings)
    assert result["status"] == "failed"
    settings.send_tests()
    assert settings.summary()[0]["test"] is None
    assert settings._read()["line"]["revision"] != previous
    assert settings.enabled_revisions()["line"] != previous
    settings.queue_test("line")
    assert settings.summary()[0]["test"] == "pending"


def test_deferred_stale_price_is_only_a_baseline(store):
    key = task(store, notify_first=True, history_low=True, daily_summary=True)
    collect(store, key, 0, 500000, channels=[])
    (rid,) = store.unfinished_evaluations()
    assert not evaluate_run(store, rid, NOW + 72 * HOUR, ["line"])
    assert not store.list_events()
    (event,) = collect(store, key, 73, 490000)
    assert "history_low" in event["payload"]["reasons"]
    assert event["payload"]["baseline_minor"] == 500000


def test_original_age_and_expiration_in_slow_batch(store):
    from unittest.mock import Mock

    key = task(
        store, notify_first=True, target_price_minor=500000, alert_ttl_minutes=61
    )
    collect(store, key, 1, 400000, observed=NOW, channels=["line", "email"])
    clock = Mock(return_value=NOW + HOUR)

    def slow(*args):
        clock.return_value += MINUTE
        return True

    sent, skipped = deliver_due(store, NOW + HOUR, slow, clock=clock)
    assert sent["status"] == "sent"
    assert (skipped["status"], skipped["failure_reason"], skipped["attempts"]) == (
        "failed",
        "expired",
        0,
    )


def test_expiry_at_final_send_gate(store, tmp_path, monkeypatch):
    from backend.channels import Channels
    from types import SimpleNamespace

    key = task(store, notify_first=True, target_price_minor=500000, alert_ttl_minutes=5)
    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    collect(store, key, 0, 400000, channels=settings.enabled_revisions())
    now = NOW

    def slow(provider, text, *, subject, send_gate, rich=None):
        nonlocal now
        now += 5 * MINUTE
        assert not send_gate()
        return SimpleNamespace(line="failed")

    monkeypatch.setattr("backend.channels.send_notification", slow)
    (result,) = deliver_due(store, NOW, settings, clock=lambda: now)
    assert result["failure_reason"] == "expired"
    assert result["attempts"] == 0


def test_departure_uses_snapshot_timezone(store):
    key = task(store, notify_first=True, target_price_minor=500000)
    at = (DAY - NOW.date()).days * 24
    collect(store, key, at, 400000)
    spec = store.get_task(key)["spec"]
    store.update_task(key, TaskSpec(**{**spec, "timezone": "UTC"}), 1, NOW + at * HOUR)
    (row,) = deliver_due(
        store, NOW + (at + 2) * HOUR, lambda *a: pytest.fail("past departure")
    )
    assert row["failure_reason"] == "expired"


@pytest.mark.parametrize("success", [False, True])
def test_exhausted_recovery_once_per_delivery(store, tmp_path, success):
    from backend.channels import Channels
    from backend.store import Conflict

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    settings.update(
        "telegram", True, dict(TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="test")
    )
    revisions = settings.enabled_revisions(warnings=True)
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels=revisions)
    for minute in [0, 1, 6]:
        results = deliver_due(
            store, NOW + minute * MINUTE, lambda channel, text: channel == "telegram"
        )
    (failed,) = results
    assert failed["failure_reason"] == "exhausted"
    did = failed["id"]
    now = NOW + 7 * MINUTE
    for when, recipients in [
        (NOW + 24 * HOUR, revisions),
        (now, {}),
        (now, {"line": "changed"}),
    ]:
        with pytest.raises(Conflict):
            store.recover_delivery(did, when, recipients)
    recovery = store.recover_delivery(did, now, revisions)
    assert "channel_revision" not in recovery
    assert recovery["recovered_at"] == now.isoformat()
    restarted = Store(store.path)
    with pytest.raises(Conflict):
        restarted.recover_delivery(did, now, revisions)
    (result,) = deliver_due(restarted, now, lambda ch, text: success)
    assert result["attempts"] == 4 and result["channel"] == "line"
    assert result["status"] == ("sent" if success else "failed")
    with pytest.raises(Conflict):
        restarted.recover_delivery(did, now, revisions)
    assert not deliver_due(restarted, now + HOUR, lambda *a: pytest.fail("duplicate"))


@pytest.mark.parametrize("skew", [0, 1])
def test_latest_rearm_uses_insertion_order(store, skew):
    from backend.schema import notification_events

    key = task(store, notify_first=True, target_price_minor=10000, rearm_pct=10)
    (first,) = collect(store, key, 0, 10000)
    collect(store, key, 1, 12000)
    (second,) = collect(store, key, 2, 10000)
    assert second["payload"]["generation"] == 1
    with store.write() as conn:
        conn.execute(
            notification_events.update()
            .where(notification_events.c.id == first["id"])
            .values(created_at=(NOW + (2 + skew) * HOUR).isoformat())
        )
    collect(store, key, 3, 12000)
    (third,) = collect(store, key, 4, 10000)
    assert third["payload"]["generation"] == 2


@pytest.mark.parametrize("field", ["snapshot", "payload_json", "payload_keys"])
def test_corrupt_snapshot_or_payload_fails_without_attempt_or_exhausted(
    store, field
):
    from backend.store import Conflict

    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000)
    with store.write() as conn:
        if field == "snapshot":
            conn.exec_driver_sql(
                "UPDATE runs SET snapshot = '{' WHERE id = ?", (event["run_id"],)
            )
        elif field == "payload_json":
            conn.exec_driver_sql(
                "UPDATE notification_events SET payload = '{' WHERE id = ?",
                (event["id"],),
            )
        else:
            conn.exec_driver_sql(
                "UPDATE notification_events SET payload = '{}' WHERE id = ?",
                (event["id"],),
            )
    (result,) = deliver_due(store, NOW, lambda *a: pytest.fail("corrupt data sent"))
    assert (result["status"], result["failure_reason"], result["attempts"]) == (
        "failed",
        None,
        0,
    )
    with pytest.raises(Conflict):
        store.recover_delivery(result["id"], NOW, {})


@pytest.mark.parametrize(
    "field",
    ["snapshot", "payload", "payload_type", "task_spec", "task_spec_deleted"],
)
def test_raw_malformed_json_in_recover_delivery(store, tmp_path, field):
    from backend.channels import Channels
    from backend.store import Conflict, NotFound

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    revisions = settings.enabled_revisions()
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000, channels=revisions)
    for minute in (0, 1, 6):
        (failed,) = deliver_due(store, NOW + minute * MINUTE, lambda *a: False)
    with store.write() as conn:
        if field == "snapshot":
            conn.exec_driver_sql(
                "UPDATE runs SET snapshot = '{' WHERE id = ?", (event["run_id"],)
            )
        elif field == "payload":
            conn.exec_driver_sql(
                "UPDATE notification_events SET payload = '{' WHERE id = ?",
                (event["id"],),
            )
        elif field == "payload_type":
            conn.exec_driver_sql(
                "UPDATE notification_events SET payload = '[]' WHERE id = ?",
                (event["id"],),
            )
        elif field == "task_spec":
            conn.exec_driver_sql(
                "UPDATE monitor_tasks SET spec = '{' WHERE id = ?", (key,)
            )
        else:
            conn.exec_driver_sql(
                "UPDATE monitor_tasks SET spec = '{', deleted = 1 WHERE id = ?",
                (key,),
            )
    if field == "task_spec":
        recovered = store.recover_delivery(failed["id"], NOW + 7 * MINUTE, revisions)
        assert recovered["status"] == "retry"
    elif field == "task_spec_deleted":
        with pytest.raises(NotFound):
            store.recover_delivery(failed["id"], NOW + 7 * MINUTE, revisions)
    else:
        with pytest.raises(Conflict):
            store.recover_delivery(failed["id"], NOW + 7 * MINUTE, revisions)


def test_clock_failures_defer_without_charging_attempts_and_preserve_send(
    store, tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from backend.channels import Channels

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    revisions = settings.enabled_revisions()
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000, channels=revisions)

    def broken_clock():
        raise RuntimeError("clock broken")

    assert not deliver_due(
        store, NOW, lambda *a: pytest.fail("sent with broken clock"), clock=broken_clock
    )
    (row,) = store.list_deliveries(event["id"])
    assert (row["status"], row["attempts"], row["next_attempt_at"]) == (
        "pending",
        0,
        (NOW + MINUTE).isoformat(),
    )

    gate_calls = []
    http_calls = []
    ticks = iter([NOW + MINUTE, RuntimeError("gate clock broken"), NOW + MINUTE])

    def flaky_clock():
        val = next(ticks)
        if isinstance(val, Exception):
            raise val
        return val

    def gate_test_send(provider, text, *, subject, send_gate, rich=None):
        ok = send_gate()
        gate_calls.append(ok)
        if not ok:
            return SimpleNamespace(line="disabled")
        http_calls.append(text)
        return SimpleNamespace(line="sent")

    monkeypatch.setattr("backend.channels.send_notification", gate_test_send)
    assert not deliver_due(store, NOW + MINUTE, settings, clock=flaky_clock)
    assert gate_calls == [False]
    assert not http_calls
    (row,) = store.list_deliveries(event["id"])
    assert (row["status"], row["attempts"], row["next_attempt_at"]) == (
        "pending",
        0,
        (NOW + 2 * MINUTE).isoformat(),
    )

    post_ticks = iter([NOW + 2 * MINUTE, NOW + 2 * MINUTE, RuntimeError("post clock")])
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda provider, text, *, subject, send_gate, rich=None: (
            assert_gate(send_gate),
            http_calls.append(text),
            SimpleNamespace(line="sent"),
        )[-1],
    )
    (sent,) = deliver_due(
        store,
        NOW + 2 * MINUTE,
        settings,
        clock=lambda: _raise_or_return(next(post_ticks)),
    )
    assert (sent["status"], sent["attempts"]) == ("sent", 1)
    assert len(http_calls) == 1

    # Post-send clock failure when provider returns False also preserves retry outcome.
    key2 = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key2, 1, 400000, channels=revisions)
    fail_ticks = iter([NOW + HOUR, NOW + HOUR, RuntimeError("post clock")])
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda provider, text, *, subject, send_gate, rich=None: (
            assert_gate(send_gate),
            SimpleNamespace(line="failed"),
        )[-1],
    )
    (retried,) = deliver_due(
        store,
        NOW + HOUR,
        settings,
        clock=lambda: _raise_or_return(next(fail_ticks)),
    )
    assert (retried["status"], retried["attempts"], retried["next_attempt_at"]) == (
        "retry",
        1,
        (NOW + HOUR + MINUTE).isoformat(),
    )


def assert_gate(send_gate):
    assert send_gate()


def _raise_or_return(val):
    if isinstance(val, Exception):
        raise val
    return val


def test_legacy_revision_and_null_failure_reason_rejected_by_recover_delivery(
    store, tmp_path
):
    from backend.channels import Channels
    from backend.schema import deliveries
    from backend.store import Conflict

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    revisions = settings.enabled_revisions()
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels=revisions)
    for minute in (0, 1, 6):
        (failed,) = deliver_due(store, NOW + minute * MINUTE, lambda *a: False)
    did = failed["id"]

    with store.write() as conn:
        conn.execute(
            deliveries.update()
            .where(deliveries.c.id == did)
            .values(channel_revision="a" * 32)
        )
    with pytest.raises(Conflict):
        store.recover_delivery(did, NOW + 7 * MINUTE, {"line": "a" * 32})

    with store.write() as conn:
        conn.execute(
            deliveries.update()
            .where(deliveries.c.id == did)
            .values(channel_revision=revisions["line"], failure_reason=None)
        )
    with pytest.raises(Conflict):
        store.recover_delivery(did, NOW + 7 * MINUTE, revisions)


def test_concurrent_recovery_allows_only_one_winner(store, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from backend.channels import Channels
    from backend.store import Conflict

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    revisions = settings.enabled_revisions()
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels=revisions)
    for minute in (0, 1, 6):
        (failed,) = deliver_due(store, NOW + minute * MINUTE, lambda *a: False)
    did = failed["id"]
    barrier = Barrier(2)

    def attempt():
        barrier.wait()
        try:
            return ("ok", Store(store.path).recover_delivery(did, NOW + 7 * MINUTE, revisions))
        except Conflict:
            return ("conflict", None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [f.result() for f in (pool.submit(attempt), pool.submit(attempt))]
    assert sorted(kind for kind, _ in outcomes) == ["conflict", "ok"]


@pytest.mark.parametrize("mode", ["recipient_changed", "expired", "deferred_then_sent"])
def test_recovered_delivery_through_real_channels_adapter(
    store, tmp_path, monkeypatch, mode
):
    from types import SimpleNamespace
    from backend.channels import Channels

    settings = Channels(tmp_path)
    line = dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    settings.update("line", True, line)
    revisions = settings.enabled_revisions()
    key = task(store, notify_first=True, target_price_minor=500000, alert_ttl_minutes=60)
    collect(store, key, 0, 400000, channels=revisions)
    for minute in (0, 1, 6):
        (failed,) = deliver_due(store, NOW + minute * MINUTE, lambda *a: False)
    did = failed["id"]
    recover_at = NOW + 7 * MINUTE
    recovered = store.recover_delivery(did, recover_at, revisions)
    assert recovered["status"] == "retry"

    calls = []
    monkeypatch.setattr(
        "backend.channels.send_notification",
        lambda provider, text, *, subject, send_gate, rich=None: (
            assert_gate(send_gate),
            calls.append(text),
            SimpleNamespace(line="sent"),
        )[-1],
    )

    if mode == "recipient_changed":
        settings.update("line", True, {**line, "LINE_USER_ID": "other"})
        (final,) = deliver_due(store, recover_at, settings)
        assert (final["status"], final["failure_reason"], final["attempts"]) == (
            "failed",
            "recipient_changed",
            3,
        )
        assert not calls
    elif mode == "expired":
        (final,) = deliver_due(store, NOW + 60 * MINUTE, settings)
        assert (final["status"], final["failure_reason"], final["attempts"]) == (
            "failed",
            "expired",
            3,
        )
        assert not calls
    else:
        saved = settings.path.read_bytes()
        settings.path.unlink()
        assert not deliver_due(store, recover_at, settings)
        (deferred,) = store.list_deliveries(recovered["event_id"])
        assert (deferred["status"], deferred["attempts"], deferred["recovered_at"]) == (
            "retry",
            3,
            recover_at.isoformat(),
        )
        settings.path.write_bytes(saved)
        settings.path.chmod(0o600)
        (final,) = deliver_due(store, recover_at + MINUTE, settings)
        assert (final["status"], final["attempts"], final["recovered_at"]) == (
            "sent",
            4,
            recover_at.isoformat(),
        )
        assert len(calls) == 1


def test_editing_alert_ttl_cannot_revive_expired_or_queued_delivery(store, tmp_path):
    from backend.channels import Channels
    from backend.store import Conflict

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    revisions = settings.enabled_revisions()
    key = task(store, notify_first=True, target_price_minor=500000, alert_ttl_minutes=5)
    (event,) = collect(store, key, 0, 400000, channels=revisions)
    spec = store.get_task(key)["spec"]
    store.update_task(
        key, TaskSpec(**{**spec, "alert_ttl_minutes": 1440}), 1, NOW + 6 * MINUTE
    )
    (expired,) = deliver_due(
        store, NOW + 6 * MINUTE, lambda *a: pytest.fail("expired delivery sent")
    )
    assert (expired["status"], expired["failure_reason"], expired["attempts"]) == (
        "failed",
        "expired",
        0,
    )

    key2 = task(store, notify_first=True, target_price_minor=500000, alert_ttl_minutes=7)
    collect(store, key2, 0, 400000, channels=revisions)
    for minute in (0, 1, 6):
        (exhausted,) = deliver_due(store, NOW + minute * MINUTE, lambda *a: False)
    spec2 = store.get_task(key2)["spec"]
    store.update_task(
        key2, TaskSpec(**{**spec2, "alert_ttl_minutes": 1440}), 1, NOW + 8 * MINUTE
    )
    with pytest.raises(Conflict):
        store.recover_delivery(exhausted["id"], NOW + 8 * MINUTE, revisions)


def test_deliver_due_calls_heartbeat_on_config_unavailable(store, tmp_path):
    from backend.channels import Channels

    settings = Channels(tmp_path)
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="test")
    )
    key = task(store, notify_first=True, target_price_minor=500000)
    collect(store, key, 0, 400000, channels=settings.enabled_revisions())
    settings.path.unlink()

    beats = 0

    def heartbeat():
        nonlocal beats
        beats += 1

    assert not deliver_due(store, NOW, settings, heartbeat=heartbeat)
    assert beats == 1

    def broken_clock():
        raise RuntimeError("clock broken")

    assert not deliver_due(
        store, NOW + MINUTE, settings, clock=broken_clock, heartbeat=heartbeat
    )
    assert beats == 2


def test_corrupt_payload_non_string_origin_fails_without_raising(store):
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000)
    bad_payload = json.dumps({**event["payload"], "origin": 123})
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE notification_events SET payload = ? WHERE id = ?",
            (bad_payload, event["id"]),
        )
    (result,) = deliver_due(store, NOW, lambda *a: pytest.fail("corrupt data sent"))
    assert result["status"] == "failed"
    assert result["failure_reason"] is None
    assert result["attempts"] == 0


@pytest.mark.parametrize("field", ["departure_date", "observed_at", "created_at"])
def test_invalid_alert_time_is_diagnosed_without_leaking_data(store, field):
    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000)
    value = "private-invalid-date" if field == "departure_date" else "2027-01-01T00:00:00"
    with store.write() as conn:
        if field == "created_at":
            conn.exec_driver_sql(
                "UPDATE notification_events SET created_at=? WHERE id=?",
                (value, event["id"]),
            )
        else:
            conn.exec_driver_sql(
                "UPDATE notification_events SET payload=? WHERE id=?",
                (json.dumps({**event["payload"], field: value}), event["id"]),
            )
    invalid = []
    (row,) = deliver_due(
        store, NOW, lambda *a: pytest.fail("invalid alert sent"), on_invalid=invalid.append
    )
    assert (row["status"], row["failure_reason"], row["attempts"]) == ("failed", None, 0)
    assert invalid == [row["id"]]


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("notification_events", "payload"),
        ("notification_events", "created_at"),
        ("runs", "snapshot"),
    ],
)
def test_invalid_utf8_does_not_block_next_delivery(store, table, column):
    bad = task(store, notify_first=True, target_price_minor=500000)
    good = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, bad, 0, 400000)
    collect(store, good, 1, 400000)
    with store.write() as conn:
        key = event["id"] if table == "notification_events" else event["run_id"]
        conn.exec_driver_sql(
            f"UPDATE {table} SET {column}=CAST(X'FF' AS TEXT) WHERE id=?",
            (key,),
        )
    failed, sent = deliver_due(store, NOW + HOUR, lambda *args: True)
    assert (failed["status"], failed["attempts"]) == ("failed", 0)
    assert (sent["status"], sent["attempts"]) == ("sent", 1)


@pytest.mark.parametrize(
    "changes",
    [
        {"price_minor": -1},
        {"price_minor": 0},
        {"price_minor": True},
        {"price_minor": 2**63},
        {"baseline_minor": 0},
        {"verified": "false"},
        {"currency": "USD"},
        {"reasons": []},
        {"origin": "TPE/path"},
        {"destination": "NRT"},
        {"mode": "calendar"},
        {"task_version": 2},
        {"summary_count": 1, "summary_date": "2027-01-01"},
        {"task_id": "\ud800"},
    ],
)
def test_invalid_stored_alert_isolated_before_send(store, changes):
    bad = task(store, notify_first=True, target_price_minor=500000)
    good = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, bad, 0, 400000)
    collect(store, good, 1, 300000)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE notification_events SET payload=? WHERE id=?",
            (json.dumps({**event["payload"], **changes}), event["id"]),
        )
    messages = []

    def send(channel, text):
        messages.append(text)
        return True

    failed, sent = deliver_due(store, NOW + HOUR, send)
    assert (failed["status"], failed["failure_reason"], failed["attempts"]) == (
        "failed", None, 0
    )
    assert (sent["status"], sent["attempts"]) == ("sent", 1)
    assert len(messages) == 1 and "TWD 3,000.00" in messages[0]


def test_summary_delivery_keeps_exact_sqlite_integer_amount(store):
    key = task(store, notify_first=True, daily_summary=True)
    collect(store, key, 0, 2**63 - 1)
    messages = []

    def send(channel, text):
        messages.append(text)
        return True

    (result,) = deliver_due(store, NOW, send)
    assert result["status"] == "sent"
    assert "每日摘要" in messages[0]
    assert "TWD 92,233,720,368,547,758.07" in messages[0]


def test_worker_logs_invalid_delivery_only_after_commit(store, tmp_path, capsys, monkeypatch):
    from unittest.mock import Mock
    from backend.worker import Worker

    key = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, key, 0, 400000)
    (delivery,) = store.list_deliveries(event["id"])
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE notification_events SET payload='private-invalid'")
    worker = Worker(tmp_path, now=lambda: NOW, channels=Mock())
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: [])
    monkeypatch.setattr(worker.store, "unfinished_evaluations", lambda **kw: [])
    with monkeypatch.context() as patch:
        patch.setattr(worker.store, "fail_invalid_delivery", Mock(side_effect=OSError()))
        worker.tick()
    assert "alert_invalid_data" not in capsys.readouterr().err
    assert store.list_deliveries(event["id"])[0]["status"] == "pending"
    worker.tick()
    lines = capsys.readouterr().err
    assert "private-invalid" not in lines
    events = [json.loads(line) for line in lines.splitlines()]
    (invalid,) = [row for row in events if row["event"] == "alert_invalid_data"]
    assert invalid["delivery_id"] == delivery["id"]
    assert store.list_deliveries(event["id"])[0]["status"] == "failed"
    worker.channels.send.assert_not_called()


def test_equal_alert_timestamps_use_last_inserted_event(store):
    key = task(store, notify_first=True, target_price_minor=7000, cooldown_minutes=0)

    def make(at, amount):
        now = NOW + at * HOUR
        run = store.enqueue(key, now)
        store.claim(now)
        store.record_price(run["id"], DAY, "EzTravel", now, "price", amount)
        store.finish(run["id"], "partial", now, completed=1)
        return run["id"]

    first, second = make(0, 6000), make(1, 4800)
    assert evaluate_run(store, first, NOW + 2 * HOUR, ["line"])
    assert evaluate_run(store, second, NOW + 2 * HOUR, ["line"])
    third = make(2, 5000)
    assert not evaluate_run(store, third, NOW + 3 * HOUR, ["line"])


@pytest.mark.parametrize("rollback", [timedelta(seconds=1), HOUR])
def test_worker_retries_on_clock_recovery_without_blocking_other_tasks(
    store, tmp_path, monkeypatch, rollback
):
    from unittest.mock import Mock
    from backend.worker import Worker

    now = NOW + HOUR - rollback
    adapter = Mock()
    adapter.enabled.return_value = ["line"]
    adapter.send.return_value = True
    worker = Worker(tmp_path, channels=adapter, now=lambda: now)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: [])
    first = task(
        store, notify_first=True, target_price_minor=7000, alert_ttl_minutes=1
    )
    second = task(store, notify_first=True, target_price_minor=7000)
    collect(store, first, 1, 6000, channels=[])
    collect(store, second, 0, 6000, channels=[])
    future, ready = store.unfinished_evaluations()

    worker.tick()
    assert store.unfinished_evaluations() == [future]
    assert [event["run_id"] for event in store.list_events()] == [ready]
    adapter.send.assert_called_once()

    # The system clock catches up before the next poll. A five-minute data
    # error backoff would lose this fare because it expires after one minute.
    now = NOW + HOUR + timedelta(seconds=5)
    worker.tick()
    assert not store.unfinished_evaluations()
    assert {event["run_id"] for event in store.list_events()} == {ready, future}
    assert adapter.send.call_count == 2


def test_clock_rollback_completes_run_with_no_enabled_channels(store, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend.worker import Worker

    now = NOW + HOUR - timedelta(seconds=3)
    adapter = Mock()
    adapter.enabled.return_value = []
    worker = Worker(tmp_path, channels=adapter, now=lambda: now)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: [])
    key = task(store, notify_first=True, target_price_minor=7000, alert_ttl_minutes=1)
    collect(store, key, 1, 6000, channels=[])
    worker.tick()
    assert not store.unfinished_evaluations()
    adapter.enabled.return_value = ["line"]
    now = NOW + HOUR + timedelta(seconds=5)
    worker.tick()
    assert not store.list_events()
    adapter.send.assert_not_called()


def test_clock_rollback_no_rule_run_does_not_block_new_task_version(store, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend.worker import Worker

    now = NOW
    adapter = Mock()
    adapter.enabled.return_value = ["line"]
    adapter.send.return_value = True
    worker = Worker(tmp_path, channels=adapter, now=lambda: now)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: [])
    key = task(store)
    collect(store, key, 1, 6000, channels=[])
    worker.tick()
    assert not store.unfinished_evaluations()
    spec = store.get_task(key)["spec"]
    spec.update(destination="NRT", notify_first=True, target_price_minor=7000, alert_ttl_minutes=1)
    now = NOW + timedelta(seconds=10)
    store.update_task(key, TaskSpec(**spec), 1, now)
    run_id = store.enqueue(key, now)["id"]
    store.claim(now)
    store.record_price(run_id, DAY, "EzTravel", now, "price", 6000)
    store.finish(run_id, "partial", now, completed=1)
    worker.tick()
    assert not store.unfinished_evaluations()
    assert [event["run_id"] for event in store.list_events()] == [run_id]
    adapter.send.assert_called_once()


def test_clock_rollback_keeps_alerting_successor_in_order(store, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend.worker import Worker

    now = NOW
    adapter = Mock()
    adapter.enabled.return_value = ["line"]
    adapter.send.return_value = True
    worker = Worker(tmp_path, channels=adapter, now=lambda: now)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda now: [])
    key = task(store, notify_first=True, target_price_minor=7000, alert_ttl_minutes=120)
    collect(store, key, 1, 6000, channels=[])
    collect(store, key, 0, 5000, channels=[])
    first, second = store.unfinished_evaluations()
    worker.tick()
    assert store.unfinished_evaluations() == [first, second]
    assert not store.list_events()
    now = NOW + HOUR
    worker.tick()
    assert not store.unfinished_evaluations()
    assert [event["run_id"] for event in store.list_events()] == [first]


def test_direct_alert_uses_frozen_search_filter(store):
    key = task(store, direct_only=True, history_low=True)
    assert not collect(store, key, 0, 500000)
    collect(store, key, 1, 400000)
    messages = []
    deliver_due(store, NOW + HOUR, lambda _, text: messages.append(text) is None)
    assert len(messages) == 1
    assert "直飛明細價" in messages[0]
    assert "outbounddate=01%2F03%2F2027&direct=true&adults=1&cabintype=any" in messages[0]


def test_best_fare_rejects_single_source_legacy_baseline(store, tmp_path):
    key = task(store, best_fare=True, history_low=True, notify_first=True)
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"notified": {"TPE->KIX|2027-03-01": 4800}}))
    with pytest.raises(ValueError, match="task does not match"):
        import_legacy(
            store,
            legacy,
            confirm_single_source=True,
            task_id=key,
            origin="TPE",
            destination="KIX",
            source="EzTravel",
            now=NOW,
        )
