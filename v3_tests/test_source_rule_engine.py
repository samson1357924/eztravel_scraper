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
