"""An expired corrupt observation must not poison subsequent source evaluations."""

from unittest.mock import Mock

import pytest

from backend.alerts import evaluate_run
from backend.worker import Worker
from v3_tests.test_alert_history_isolation import damage_payload
from v3_tests.test_alerts import MINUTE, NOW, task
from v3_tests import test_alerts
from v3_tests.test_source_rule_engine import enqueue_only

store = test_alerts.store


@pytest.mark.parametrize("stamp", [b"!", b"2027-01-01T14:00:00", b"0\xff", b"broken"])
@pytest.mark.parametrize("queued", [False, True])
def test_expired_bad_time_never_blocks_next_target_or_replays_damaged_alert(store, tmp_path, stamp, queued):
    key = task(store, rules={}, target_price_minor=650000, alert_ttl_minutes=10)
    enqueue_only(store, key, 0, 650000)
    first, = store.unfinished_evaluations()
    if queued:
        event, = evaluate_run(store, first, NOW, ["line"])
        damage_payload(store, event, "utf8")
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=CAST(? AS TEXT) WHERE run_id=?",
            (stamp, first),
        )
    worker = Worker(tmp_path, now=lambda: NOW + 10 * MINUTE, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(first)
    assert not store.unfinished_evaluations(task_id=key)
    enqueue_only(store, key, 10 / 60, 650000)
    second, = store.unfinished_evaluations()
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    assert len(store.list_events(key)) == 1
    enqueue_only(store, key, 11 / 60, 600000)
    third, = store.unfinished_evaluations()
    worker.now = lambda: NOW + 12 * MINUTE
    worker.evaluate(third)
    assert not store.unfinished_evaluations(task_id=key)
    assert len(store.list_events(key)) == 2


@pytest.mark.parametrize("stamp, expected", [
    ("2027-01-01T22:00:00+08:00", True),
    ("2027-01-01T21:59:00+08:00", True),
    ("2027-01-01T13:00:00-08:00", False),
    ("2027-01-01T21:00:00+00:00", False),
    ("2027-01-01T23:00:00+08:00", False),
])
def test_history_baseline_compares_absolute_observation_time(store, stamp, expected):
    key = task(store, sources=["EzTravel"], rules={}, history_low=True)
    enqueue_only(store, key, 0, 650000)
    first, = store.unfinished_evaluations()
    store.evaluation_complete(first)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET observed_at=? WHERE run_id=?", (stamp, first))
    enqueue_only(store, key, 1, 600000)
    second, = store.unfinished_evaluations()
    events = evaluate_run(store, second, NOW + 60 * MINUTE, ["line"])
    assert len(events) == int(expected)
    if expected:
        assert events[0]["rule"] == "history_low"
        assert events[0]["payload"]["baseline_minor"] == 650000


def test_unreadable_historical_time_cannot_establish_a_low(store):
    key = task(store, rules={}, history_low=True)
    enqueue_only(store, key, 0, 650000)
    first, = store.unfinished_evaluations()
    store.evaluation_complete(first)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=? WHERE run_id=?",
            (NOW.replace(tzinfo=None).isoformat(), first),
        )
    enqueue_only(store, key, 1, 600000)
    second, = store.unfinished_evaluations()
    assert not evaluate_run(store, second, NOW + 60 * MINUTE, ["line"])
    store.evaluation_complete(second)
    enqueue_only(store, key, 2, 550000)
    third, = store.unfinished_evaluations()
    event, = evaluate_run(store, third, NOW + 120 * MINUTE, ["line"])
    assert event["payload"]["baseline_minor"] == 600000
