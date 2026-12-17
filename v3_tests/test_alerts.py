"""Alert rules and delivery use only local SQLite and fake senders."""

from datetime import UTC, date, datetime, timedelta
import json

import pytest

from backend.alerts import deliver_due, evaluate_run, format_alert
from backend.contracts import TaskSpec
from backend.maintenance import import_legacy
from backend.store import Store, migrate

NOW = datetime(2027, 1, 1, 14, tzinfo=UTC)
DAY = date(2027, 3, 1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "db"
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
