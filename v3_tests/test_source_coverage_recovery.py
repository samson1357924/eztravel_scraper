"""Local recovery of source-specific coverage for alerts and summaries."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from backend.schema import price_observations as prices
from backend.worker import Worker
from v3_tests import test_alerts
from v3_tests.test_alerts import DAY, HOUR, MINUTE, NOW, task

store = test_alerts.store


def worker_at(store, now):
    worker = Worker(store.path.parent, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    return worker


def set_time(store, observation, stamp):
    with store.write() as conn:
        conn.execute(prices.update().where(prices.c.id == observation["id"]).values(observed_at=stamp))


@pytest.mark.parametrize("bad_date", [b"2027-03-01x", b"2027-03-01\xff"])
@pytest.mark.parametrize("repair", ["event", "both", "never"])
def test_damaged_event_and_date_preserve_missing_day(store, bad_date, repair):
    from backend.schema import notification_events
    from v3_tests.test_alert_history_isolation import damage_payload
    from v3_tests.test_source_rule_engine import enqueue_only

    key = task(store, days=2, sources=["EzTravel"], rules={}, notify_first=True,
               alert_ttl_minutes=60)
    enqueue_only(store, key, 0, 650000, 660000)
    rid, = store.unfinished_evaluations()
    first = next(row for row in store.list_prices(key, run_id=rid) if row["price_minor"] == 650000)
    event = store.queue_event(first["id"], {"first"}, ["line"], NOW)
    damage_payload(store, event, "utf8")
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET departure_date=CAST(? AS TEXT) WHERE id=?",
                             (bad_date, first["id"]))
    worker = worker_at(store, NOW + MINUTE)
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    if repair != "never":
        with store.write() as conn:
            conn.execute(notification_events.update().where(notification_events.c.id == event["id"])
                         .values(payload=event["payload"]))
            if repair == "both":
                conn.execute(prices.update().where(prices.c.id == first["id"])
                             .values(departure_date=first["departure_date"]))
        worker.now = lambda: NOW + 30 * MINUTE
    else:
        worker.now = lambda: NOW + HOUR
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    events = store.list_events(key)
    assert len(events) == (1 if repair == "never" else 2)
    if repair != "never":
        assert [e["payload"]["price_minor"] for e in events if e["id"] != event["id"]] == [660000]
    worker.evaluate(rid)
    assert {e["id"] for e in store.list_events(key)} == {e["id"] for e in events}


@pytest.mark.parametrize("bad_date", [b"2027-03-01x", b"2027-03-01\xff"])
def test_complete_run_with_damaged_event_and_date_does_not_block_fifo(store, bad_date):
    from backend.alerts import evaluate_run
    from v3_tests.test_alert_history_isolation import damage_payload
    from v3_tests.test_source_rule_engine import enqueue_only

    key = task(store, days=2, sources=["EzTravel"], rules={}, notify_first=True,
               alert_ttl_minutes=60)
    enqueue_only(store, key, 0, 650000, 660000)
    first, = store.unfinished_evaluations()
    original = evaluate_run(store, first, NOW, ["line"])
    assert len(original) == 2
    damaged = next(e for e in original if e["payload"]["price_minor"] == 650000)
    damage_payload(store, damaged, "utf8")
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET departure_date=CAST(? AS TEXT) "
                             "WHERE run_id=? AND price_minor=?", (bad_date, first, 650000))
    enqueue_only(store, key, 1 / 60, 640000, 650000)
    _, second = store.unfinished_evaluations()
    worker = worker_at(store, NOW + 2 * MINUTE)
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    events = store.list_events(key)
    assert {e["id"] for e in events if e["run_id"] == first} == {e["id"] for e in original}
    worker.evaluate(first)
    worker.evaluate(second)
    assert {e["id"] for e in store.list_events(key)} == {e["id"] for e in events}


@pytest.mark.parametrize("damaged, healthy", [("Ct", "EzTravel"), ("EzTravel", "Ct")])
def test_repair_waits_only_for_the_source_missing_coverage(store, damaged, healthy):
    key = task(store, days=2, rules={}, notify_first=True, range_lowest=True, daily_summary=True)
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    for source in (damaged, healthy):
        store.record_price(rid, DAY, source, NOW, "price", 650000)
        sold = store.record_price(rid, DAY + timedelta(days=1), source, NOW, "sold_out")
        if source == damaged:
            missing = sold
    store.finish(rid, "succeeded", NOW, completed=4)
    set_time(store, missing, "broken")

    worker = worker_at(store, NOW + MINUTE)
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    original, = store.list_events(key)
    assert original["payload"]["source"] == healthy
    assert original["rule"] == "first,range_lowest,summary"

    set_time(store, missing, missing["observed_at"])
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    events = store.list_events(key)
    assert len(events) == 2 and original in events
    assert {event["payload"]["source"] for event in events} == {damaged, healthy}
    for event in events:
        payload = event["payload"]
        assert payload["reasons"] == ["first", "range_lowest", "summary"]
        assert payload["summary_date"] == NOW.date().isoformat()
        assert payload["summary_count"] == 1


@pytest.mark.parametrize("gap", ["expired", "missing"])
@pytest.mark.parametrize("damaged_price", [False, True])
def test_unrecoverable_coverage_does_not_block_daily_rules(store, gap, damaged_price):
    # A third day cannot contribute regardless of whether day two is repaired.
    # A damaged price could only trigger a coverage rule in this configuration.
    key = task(
        store, days=3, sources=["EzTravel"], rules={}, notify_first=not damaged_price,
        range_lowest=True, daily_summary=True, alert_ttl_minutes=60,
    )
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    store.record_price(rid, DAY, "EzTravel", NOW, "price", 650000)
    damaged = store.record_price(
        rid, DAY + timedelta(days=1), "EzTravel", NOW,
        "price" if damaged_price else "sold_out", 640000 if damaged_price else None,
    )
    if gap == "expired":
        store.record_price(rid, DAY + timedelta(days=2), "EzTravel", NOW - HOUR, "sold_out")
        store.finish(rid, "succeeded", NOW, completed=3)
    else:
        store.finish(rid, "partial", NOW, completed=2)
    set_time(store, damaged, "broken")

    worker_at(store, NOW + MINUTE).evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    assert [event["rule"] for event in store.list_events(key)] == ([] if damaged_price else ["first"])


def test_summary_not_due_cannot_delay_first_price(store):
    key = task(
        store, days=2, sources=["EzTravel"], rules={"summary_time": "23:00"},
        notify_first=True, daily_summary=True,
    )
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    store.record_price(rid, DAY, "EzTravel", NOW, "price", 650000)
    sold = store.record_price(rid, DAY + timedelta(days=1), "EzTravel", NOW, "sold_out")
    store.finish(rid, "succeeded", NOW, completed=2)  # 22:00 in Taipei
    set_time(store, sold, "broken")

    worker_at(store, NOW + MINUTE).evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    event, = store.list_events(key)
    assert event["rule"] == "first"


@pytest.mark.parametrize("repair", [True, False])
def test_only_possible_lowest_day_waits_while_coverage_can_recover(store, repair):
    key = task(
        store, days=3, sources=["EzTravel"], rules={}, notify_first=True,
        range_lowest=True, daily_summary=True, alert_ttl_minutes=60,
    )
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    store.record_price(rid, DAY, "EzTravel", NOW, "price", 650000)
    store.record_price(rid, DAY + timedelta(days=1), "EzTravel", NOW - 59 * MINUTE, "price", 660000)
    sold = store.record_price(rid, DAY + timedelta(days=2), "EzTravel", NOW, "sold_out")
    store.finish(rid, "succeeded", NOW, completed=3)
    set_time(store, sold, "broken")

    worker_at(store, NOW).evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    higher, = store.list_events(key)
    assert higher["payload"]["price_minor"] == 660000
    assert higher["rule"] == "first"

    if repair:
        set_time(store, sold, sold["observed_at"])
    # Once day two expires, coverage is impossible even if day three is repaired.
    worker_at(store, NOW + (MINUTE / 2 if repair else MINUTE)).evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    events = store.list_events(key)
    assert len(events) == 2 and higher in events
    lower, = [event["payload"] for event in events if event["id"] != higher["id"]]
    assert lower["price_minor"] == 650000
    assert lower["reasons"] == (["first", "range_lowest", "summary"] if repair else ["first"])
    assert lower.get("summary_count") == (2 if repair else None)


def test_unreachable_combined_target_does_not_expire_next_run(store):
    from v3_tests.test_source_rule_engine import enqueue_only

    key = task(
        store, days=2, sources=["EzTravel"], rules={"mode": "and"},
        range_lowest=True, target_price_minor=650000, alert_ttl_minutes=10,
    )
    enqueue_only(store, key, 0, 660000, "sold_out")
    first, = store.unfinished_evaluations()
    sold = next(row for row in store.list_prices(key, run_id=first) if row["status"] == "sold_out")
    set_time(store, sold, "broken")
    enqueue_only(store, key, 1 / 60, 610000, "sold_out")
    _, second = store.unfinished_evaluations()

    # Repair cannot bring the first run's minimum below the target.
    worker = worker_at(store, NOW + 2 * MINUTE)
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    event, = store.list_events(key)
    assert event["run_id"] == second
    assert event["rule"] == "range_lowest,target"


def test_above_target_damaged_price_cannot_block_next_and_match(store):
    from v3_tests.test_source_rule_engine import enqueue_only

    key = task(
        store, days=2, sources=["EzTravel"], rules={"mode": "and"},
        notify_first=True, target_price_minor=650000, alert_ttl_minutes=10,
    )
    enqueue_only(store, key, 0, 660000, "sold_out")
    first, = store.unfinished_evaluations()
    damaged = next(row for row in store.list_prices(key, run_id=first) if row["status"] == "price")
    set_time(store, damaged, "broken")
    enqueue_only(store, key, 1 / 60, 670000, 610000)
    _, second = store.unfinished_evaluations()

    # The second day first has a qualifying price in the next run.
    worker = worker_at(store, NOW + 2 * MINUTE)
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    event, = store.list_events(key)
    assert event["run_id"] == second
    assert event["payload"]["departure_date"] == (DAY + timedelta(days=1)).isoformat()
    assert event["payload"]["price_minor"] == 610000
    assert event["payload"]["reasons"] == ["first", "target"]


@pytest.mark.parametrize("mode, amount, summary, reasons", [
    ("or", 660000, False, ["first"]),
    ("and", 650000, False, ["first", "target"]),
    ("and", 660000, True, ["summary"]),
    ("or", 660000, True, ["first", "summary"]),
])
def test_damaged_time_waits_for_possible_daily_match_or_summary(store, mode, amount, summary, reasons):
    from v3_tests.test_source_rule_engine import enqueue_only

    key = task(
        store, days=2, sources=["EzTravel"], rules={"mode": mode}, daily_summary=summary,
        notify_first=True, target_price_minor=650000, alert_ttl_minutes=10,
    )
    enqueue_only(store, key, 0, amount, "sold_out")
    rid, = store.unfinished_evaluations()
    damaged = next(row for row in store.list_prices(key, run_id=rid) if row["status"] == "price")
    set_time(store, damaged, "broken")
    worker = worker_at(store, NOW + 2 * MINUTE)
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    assert not store.list_events(key)

    set_time(store, damaged, damaged["observed_at"])
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    event, = store.list_events(key)
    assert event["payload"]["reasons"] == reasons
    assert event["payload"].get("summary_count") == (1 if summary else None)
    assert event["payload"].get("summary_date") == (NOW.date().isoformat() if summary else None)


@pytest.mark.parametrize("mode, settings, expected", [
    ("or", {"notify_first": True, "range_lowest": True}, ["first"]),
    ("or", {"target_price_minor": 650000, "range_lowest": True}, ["target"]),
    ("and", {"notify_first": True, "range_lowest": True}, []),
    ("and", {"notify_first": True, "target_price_minor": 650000, "daily_summary": True},
     ["first", "target"]),
    ("or", {"daily_summary": True}, []),
])
def test_unrepaired_coverage_preserves_only_independent_reasons_before_expiry(
    store, mode, settings, expected,
):
    from v3_tests.test_source_rule_engine import enqueue_only

    key = task(
        store, days=2, sources=["EzTravel"], rules={"mode": mode},
        alert_ttl_minutes=60, **settings,
    )
    enqueue_only(store, key, 0, 650000, "sold_out")
    rid, = store.unfinished_evaluations()
    sold = next(row for row in store.list_prices(key, run_id=rid) if row["status"] == "sold_out")
    set_time(store, sold, "broken")

    now = NOW + MINUTE
    worker = Worker(store.path.parent, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    assert not store.list_events(key)

    # The last five-minute retry before the winner expires is at minute 56.
    for minute in range(6, 60, 5):
        now = NOW + minute * MINUTE
        worker.evaluate(rid)
    events = store.list_events(key)
    if expected:
        event, = events
        assert event["payload"]["reasons"] == expected
        assert "summary_date" not in event["payload"]
        assert "summary_count" not in event["payload"]
    else:
        assert not events

    now = NOW + HOUR
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    assert store.list_events(key) == events


@pytest.mark.parametrize("bad_date", [b"2027-03-01x", b"2027-03-01\xff"])
def test_invalid_current_day_does_not_hide_other_prices_or_complete_coverage(store, bad_date):
    from v3_tests.test_source_rule_engine import enqueue_only

    key = task(store, days=2, sources=["EzTravel"], rules={}, target_price_minor=650000,
               daily_summary=True, range_lowest=True)
    enqueue_only(store, key, 0, 640000, 650000)
    rid, = store.unfinished_evaluations()
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET departure_date=CAST(? AS TEXT) "
            "WHERE run_id=? AND departure_date=?", (bad_date, rid, DAY.isoformat()),
        )
    worker = worker_at(store, NOW + MINUTE)
    worker.evaluate(rid)
    event, = store.list_events(key)
    assert event["payload"]["departure_date"] == (DAY + timedelta(days=1)).isoformat()
    assert event["payload"]["reasons"] == ["target"]
    assert "summary_count" not in event["payload"]
    worker.evaluate(rid)
    assert store.list_events(key) == [event]
