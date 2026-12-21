"""An expired corrupt observation must not poison subsequent source evaluations."""

from unittest.mock import Mock

import pytest

from backend.alerts import deliver_due, evaluate_run
from backend.worker import Worker
from v3_tests.test_alert_history_isolation import damage_payload
from v3_tests.test_alerts import MINUTE, NOW, task
from v3_tests import test_alerts
from v3_tests.test_source_rule_engine import enqueue_only

store = test_alerts.store


@pytest.mark.parametrize("bad_date", [b"2027-03-01x", b"2027-03-01\xff"])
def test_invalid_historical_departure_does_not_block_new_alert(store, tmp_path, bad_date):
    key = task(store, days=2, sources=["EzTravel"], rules={}, notify_first=True)
    enqueue_only(store, key, 0, 650000)
    first, = store.unfinished_evaluations()
    store.evaluation_complete(first)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET departure_date=CAST(? AS TEXT) WHERE run_id=?",
            (bad_date, first),
        )
    enqueue_only(store, key, 1, 600000)
    second, = store.unfinished_evaluations()
    worker = Worker(tmp_path, now=lambda: NOW + 60 * MINUTE, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    event, = store.list_events(key)
    assert event["payload"]["price_minor"] == 600000
    assert event["payload"]["reasons"] == ["first"]


@pytest.mark.parametrize("stamp", [
    "2027-01-01T23:00:00+08:00", "2027-01-01T07:00:00-08:00",
    "2027-01-01T15:00:00+00:00",
])
def test_current_offset_keeps_history_low_event_and_delivery(store, stamp):
    from backend.schema import notification_events, price_observations

    key = task(store, sources=["EzTravel"], rules={}, history_low=True, notify_first=True)
    enqueue_only(store, key, 0, 650000)
    first, = store.unfinished_evaluations()
    initial, = evaluate_run(store, first, NOW, ["line"])
    old_offset = "2027-01-01T22:00:00+08:00"
    payload = dict(initial["payload"], observed_at=old_offset)
    with store.write() as conn:
        conn.execute(price_observations.update().where(price_observations.c.run_id == first)
                     .values(observed_at=old_offset))
        conn.execute(notification_events.update().where(notification_events.c.id == initial["id"])
                     .values(payload=payload))
    store.evaluation_complete(first)
    enqueue_only(store, key, 1, 600000)
    second, = store.unfinished_evaluations()
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET observed_at=? WHERE run_id=?", (stamp, second))
    event, = evaluate_run(store, second, NOW + 60 * MINUTE, ["line"])
    assert event["payload"]["reasons"] == ["history_low"]
    assert event["payload"]["baseline_minor"] == 650000
    assert event["payload"]["price_minor"] == 600000
    assert not evaluate_run(store, second, NOW + 60 * MINUTE, ["line"])
    worker = Worker(store.path.parent, now=lambda: NOW + 60 * MINUTE, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    assert {e["id"] for e in store.list_events(key)} == {initial["id"], event["id"]}
    sender = Mock(return_value=True)
    deliver_due(store, NOW + 60 * MINUTE, sender)
    deliveries = store.list_deliveries(event["id"])
    assert len(deliveries) == 1 and deliveries[0]["status"] == "sent"
    assert sender.call_count >= 1


def test_future_negative_offset_cannot_become_current_notification(store):
    key = task(store, sources=["EzTravel"], rules={}, notify_first=True)
    enqueue_only(store, key, 0, 650000)
    rid, = store.unfinished_evaluations()
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET observed_at=? WHERE run_id=?",
                             ("2027-01-01T13:00:00-08:00", rid))
    worker = Worker(store.path.parent, now=lambda: NOW, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    assert not store.list_events(key)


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


def test_bad_date_already_expired_at_completion_cannot_own_an_event(store):
    from datetime import timedelta

    from v3_tests.test_alerts import DAY

    key = task(store, days=2, sources=["EzTravel"], rules={}, notify_first=True,
               alert_ttl_minutes=10)
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    store.record_price(rid, DAY, "EzTravel", NOW, "price", 650000)
    finished = NOW + 10 * MINUTE
    store.record_price(rid, DAY + timedelta(days=1), "EzTravel", finished, "price", 660000)
    store.finish(rid, "succeeded", finished, completed=2)
    event, = evaluate_run(store, rid, finished, ["line"])
    damage_payload(store, event, "utf8")
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET departure_date='broken' WHERE run_id=? AND price_minor=650000",
            (rid,),
        )
    worker = Worker(store.path.parent, now=lambda: finished + MINUTE, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    assert len(store.list_events(key)) == 1
