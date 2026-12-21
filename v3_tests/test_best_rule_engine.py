"""Synthetic configurable best-price decisions over stored task snapshots."""

from datetime import timedelta

from backend.alerts import deliver_due, evaluate_run
from backend.contracts import TaskSpec
from backend.schema import notification_events
from backend.store import Store
from v3_tests import test_best_fare, test_scoped_best
from v3_tests.test_best_fare import NOW, SPEC

series = test_best_fare.series
store = test_scoped_best.store


def configure(series, **fields):
    store, key, run = series
    body = SPEC.model_dump() | dict(notify_first=False, history_low=False, rules={}) | fields
    store.update_task(key, TaskSpec.model_validate(body), 1, NOW)
    return store, key, run


def test_strict_low_threshold_partial_cache_and_restart(series):
    store, key, run = configure(series, history_low=True, rules=dict(low_drop_minor=10000))
    assert not run(0, 650000, 660000)
    assert not run(1, 600000, status="partial")
    assert not run(2, 649900, 660000)
    assert not run(2, 649900, 660000)
    low, = run(3, 650000, 639900, channels=["telegram", "line"])
    assert low["rule"] == "history_low"
    assert low["payload"]["baseline_minor"] == 649900
    assert not evaluate_run(Store(store.path), low["run_id"], NOW + timedelta(hours=3), ["line"])
    assert len(store.list_deliveries(low["id"])) == 2


def test_shared_rearm_cooldown_and_dedupe(series):
    store, key, run = configure(series, target_price_minor=650000, rearm_pct=10, cooldown_minutes=180)
    assert run(0, 650000, 660000)
    assert not run(1, 720000, 715000)
    assert not run(2, 660000, 650000)
    event, = run(3, 660000, 650000)
    assert event["rule"] == "rearm,target"
    assert event["payload"]["generation"] == 1
    assert not run(6, 650000, 660000)
    assert len(store.list_events(key)) == 2


def test_summary_independent_of_threshold_and_shared_across_winners(series):
    _, _, run = configure(
        series, daily_summary=True, target_price_minor=600000, min_drop_minor=50000,
        rules=dict(summary_time="09:00", baseline="notified", mode="and"),
    )
    assert not run(0, 650000, 660000)
    summary, = run(1, 650000, 660000)
    assert summary["rule"] == "summary"
    assert not run(2, 650000, 590000)  # summary-only did not seed notified baseline


def test_merged_summary_notified_drop_and_damaged_event(series):
    store, key, run = configure(
        series, daily_summary=True, min_drop_minor=50000, notify_first=True,
        rules=dict(baseline="notified"),
    )
    event, = run(0, 650000, 660000)
    assert event["rule"] == "first,summary"
    assert not run(1, 620000, 625000)
    event, = run(2, 630000, 600000)
    assert event["rule"] == "relative_drop"
    assert event["payload"]["baseline_minor"] == 650000
    with store.write() as conn:
        conn.execute(notification_events.update().values(rule="broken"))
    assert not run(3, 520000, 530000)
    assert len(store.list_events(key)) == 2


def test_observation_average_only_uses_earlier_in_window_samples(series):
    _, _, run = configure(
        series, observe=True, observe_until=NOW + timedelta(hours=2),
        min_drop_minor=50000, rules=dict(baseline="observation_mean"),
    )
    assert not run(0, 650000, 660000)
    assert not run(1, 800000, 750000)
    assert not run(2, 655000, 660000)
    event, = run(3, 650000, 660000)
    assert event["payload"]["baseline_minor"] == 700000


def test_observation_exception_rechecked_on_send(series):
    store, key, run = configure(
        series, observe=True, observe_until=NOW + timedelta(hours=5),
        target_price_minor=600000,
        rules=dict(observation_min_samples=2, observation_drop_pct=10, observation_target_minor=550000),
    )
    assert not run(0, 650000, 660000)
    assert not run(1, 660000, 650000)
    assert not run(2, 560000, 620000)
    assert run(3, 550000, 620000)
    current = store.get_task(key)
    config = current["spec"]
    config["rules"]["observation_target_minor"] = 540000
    now = NOW + timedelta(hours=3)
    store.update_task(key, TaskSpec.model_validate(config), current["version"], now)
    sent = []
    deliver_due(store, now, lambda *_: sent.append(True))
    assert not sent


def test_retained_history_before_switch_is_a_baseline(store):
    scoped = test_scoped_best
    key = store.create_task(scoped.spec(rules=dict(low_drop_minor=10000)), scoped.NOW)["id"]
    scoped.record(store, key, 0, 200000)
    scoped.switch(store, key, "connecting")
    assert not evaluate_run(store, *scoped.record(store, key, 2, 199999), ["telegram"])
    low, = evaluate_run(store, *scoped.record(store, key, 3, 189999), ["telegram"])
    assert low["payload"]["baseline_minor"] == 199999


def backlog(series):
    store, key, _ = configure(series, notify_first=True, alert_ttl_minutes=180)
    ids = []
    for hour, amount in enumerate((650000, 650100)):
        at = NOW + timedelta(hours=hour)
        rid = store.enqueue(key, at)["id"]
        assert store.claim(at)["id"] == rid
        for source, price in zip(SPEC.sources, (amount, 660000)):
            store.record_price(rid, SPEC.start_date, source, at, "price", price)
        store.finish(rid, "succeeded", at, completed=2)
        ids.append(rid)
    return Store(store.path), key, ids


def test_first_winner_survives_pending_backlog(series):
    store, key, (first, second) = backlog(series)
    now = NOW + timedelta(hours=1)
    assert store.unfinished_evaluations(task_id=key) == [first]
    event, = evaluate_run(store, first, now, ["telegram"])
    assert event["rule"] == "first" and event["payload"]["price_minor"] == 650000
    # Recovery can restart after insertion but before clearing the pending slot.
    assert not evaluate_run(Store(store.path), first, now, ["telegram"])
    store.evaluation_complete(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    assert not evaluate_run(store, second, now, ["telegram"])
    store.evaluation_complete(second)
    assert len(store.list_events(key)) == 1


def test_superseded_winner_without_pending_slot_is_not_replayed(series):
    store, key, (first, second) = backlog(series)
    store.evaluation_complete(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    assert not evaluate_run(store, first, NOW + timedelta(hours=1), ["telegram"])
    assert not store.list_events(key)
