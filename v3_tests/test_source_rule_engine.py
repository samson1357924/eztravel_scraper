"""Opt-in rules over persisted source histories, using only temporary stores."""

from backend.alerts import evaluate_run, fare_view
from backend.store import Store
from v3_tests import test_alerts
from v3_tests.test_alerts import DAY, HOUR, NOW, collect, task

store = test_alerts.store


def test_first_only_independent_sources_and_replay(store):
    key = task(store, rules={}, notify_first=True)
    first, = collect(store, key, 0, 650000, channels=("line", "telegram"))
    assert first["rule"] == "first"
    assert not evaluate_run(store, first["run_id"], NOW, ["line", "telegram"])
    assert not collect(store, key, 1, 640000)
    other, = collect(Store(store.path), key, 2, 660000, source="Ct")
    assert other["rule"] == "first"
    assert len(store.list_events(key)) == 2


def test_notified_drop_and_history_have_different_baselines(store):
    key = task(store, rules={"baseline": "notified", "low_drop_minor": 10000},
               history_low=True, notify_first=True, min_drop_minor=10000)
    first, = collect(store, key, 0, 650000)
    assert first["rule"] == "first"
    assert not collect(store, key, 1, 649900)
    drop, = collect(Store(store.path), key, 2, 640000)
    assert drop["rule"] == "relative_drop"
    assert drop["payload"]["baseline_minor"] == 650000
    assert not collect(store, key, 3, 639900)
    both, = collect(store, key, 4, 629900)
    assert both["rule"] == "history_low,relative_drop"
    assert both["payload"]["baseline_minor"] == 640000
    text = fare_view(both["payload"], configurable=True).plain_text()
    assert "比較基準 TWD 6,400.00" in text and "前次" not in text


def test_and_rearm_cooldown_and_restart(store):
    key = task(store, rules={"mode": "and"}, target_price_minor=500000,
               relative_drop_pct=10, cooldown_minutes=180, rearm_pct=10)
    assert not collect(store, key, 0, 490000)
    assert not collect(store, key, 1, 600000)
    first, = collect(store, key, 2, 500000)
    assert first["rule"] == "relative_drop,target"
    assert not collect(store, key, 3, 600000)
    assert not collect(store, key, 4, 500000)
    assert not collect(store, key, 5, 600000)
    second, = collect(Store(store.path), key, 6, 500000)
    assert second["rule"] == "rearm,relative_drop,target"
    assert second["payload"]["generation"] == 1


def test_dedupe_off_still_requires_advancing_time(store):
    key = task(store, rules={"dedupe": False}, target_price_minor=650000)
    first, = collect(store, key, 0, 650000)
    assert not collect(store, key, 1, 650000, observed=NOW)
    second, = collect(store, key, 2, 650000)
    assert second["payload"]["generation"] == 1
    assert not evaluate_run(store, second["run_id"], NOW + 2 * HOUR, ["line"])
    assert not evaluate_run(store, first["run_id"], NOW + 2 * HOUR, ["line"])
    assert len(store.list_events(key)) == 2


def test_summary_time_coverage_and_independent_cooldown(store):
    key = task(store, rules={"summary_time": "23:00"}, days=2,
               daily_summary=True, cooldown_minutes=240, target_price_minor=500000)
    first, = collect(store, key, 0, 500000, 600000)
    assert first["rule"] == "target"
    assert not collect(store, key, 1, 490000)
    event, = collect(store, key, 1.5, 480000, 600000)
    assert event["rule"] == "summary" and event["payload"]["baseline_minor"] is None
    assert not collect(store, key, 1.75, 470000, 600000)
    other, = collect(store, key, 1.75, 500000, 600000, source="Ct")
    assert other["rule"] == "summary,target"
    assert not collect(store, key, 2, 480000, 600000)


def test_range_requires_complete_source_and_summary_accepts_first(store):
    key = task(store, days=2, rules={}, range_lowest=True, daily_summary=True)
    assert not collect(store, key, 0, 400000)
    event, = collect(store, key, 1, 400000, 400000)
    assert event["rule"] == "range_lowest,summary"
    assert event["payload"]["departure_date"] == DAY.isoformat()
    assert event["payload"]["summary_count"] == 2


def test_superseded_run_cannot_use_later_event_on_recovery(store):
    key = task(store, rules={"baseline": "notified"}, target_price_minor=600000, min_drop_minor=10000)
    assert not collect(store, key, 0, 500000, channels=())
    old = store.list_runs(task_id=key)[0]["id"]
    assert collect(store, key, 1, 600000)
    assert not evaluate_run(store, old, NOW + HOUR, ["line"])
    assert len(store.list_events(key)) == 1


def test_backlog_first_prices_recover_in_task_order_across_partial_sources(store, tmp_path):
    from unittest.mock import Mock

    from backend.worker import Worker

    key = task(store, rules={}, notify_first=True, alert_ttl_minutes=180)
    for i, source in enumerate(("Ct", "EzTravel")):
        assert not collect(store, key, i, 650000 + i * 100, source=source, channels=())
    worker = Worker(tmp_path, now=lambda: NOW + HOUR, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    pending = store.unfinished_evaluations()
    assert len(pending) == 2
    worker.evaluate(pending[1])
    assert not store.list_events(key)
    for rid in pending:
        worker.evaluate(rid)
    assert not store.unfinished_evaluations()
    assert {e["payload"]["source"]: e["rule"] for e in store.list_events(key)} == {
        "Ct": "first", "EzTravel": "first",
    }
    assert not evaluate_run(store, pending[0], NOW + HOUR, ["line"])


def test_first_price_survives_same_source_backlog_and_finished_replay(store):
    key = task(store, rules={}, notify_first=True)
    for hour in range(2):
        assert not collect(store, key, hour, 650000 + hour * 100, channels=())
    first, second = store.unfinished_evaluations()
    event, = evaluate_run(store, first, NOW + HOUR, ["line"])
    assert event["payload"]["price_minor"] == 650000
    assert not evaluate_run(store, first, NOW + HOUR, ["line"])
    store.evaluation_complete(first)
    assert not evaluate_run(store, second, NOW + HOUR, ["line"])
    store.evaluation_complete(second)
    assert len(store.list_events(key)) == 1


def test_damaged_event_cannot_supply_notified_baseline_for_any_day(store):
    from v3_tests.test_alert_history_isolation import damage_payload

    key = task(store, days=2, rules={"baseline": "notified"}, min_drop_minor=10000,
               target_price_minor=500000, cooldown_minutes=120)
    first, = collect(store, key, 0, 500000, 650000)
    damage_payload(store, first, "json")
    assert not collect(store, key, 1, 490000, 640000)  # conservative cooldown
    assert not collect(store, key, 2, 500000, 640000)  # same price and unknown baseline
    target, = collect(store, key, 3, 490000, 640000)
    assert target["rule"] == "target"
    drop, = collect(store, key, 5, 480000, 640000)
    assert drop["rule"] == "relative_drop,target"
    assert drop["payload"]["baseline_minor"] == 490000
