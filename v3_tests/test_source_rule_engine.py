"""Opt-in rules over persisted source histories, using only temporary stores."""

import pytest

from backend.alerts import evaluate_run, fare_view
from backend.maintenance import import_legacy
from backend.store import Store
from v3_tests import test_alerts
from v3_tests.test_alerts import DAY, HOUR, NOW, task

store = test_alerts.store


def collect(store, key, *args, **kwargs):
    """Finish the pending evaluation as the worker does, even without a match."""
    events = test_alerts.collect(store, key, *args, **kwargs)
    run_id, = store.unfinished_evaluations(task_id=key)
    store.evaluation_complete(run_id)
    return events


def enqueue_only(store, key, *args, **kwargs):
    assert not test_alerts.collect(store, key, *args, channels=(), **kwargs)


@pytest.mark.parametrize("mode, expected", [("or", "history_low,summary"), ("and", "summary")])
def test_legacy_target_suppression_respects_combination_and_summary(store, tmp_path, mode, expected):
    key = task(store, rules={"mode": mode, "summary_time": "23:00"},
               history_low=True, target_price_minor=500000, daily_summary=True)
    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"notified": {"TPE->KIX|2027-03-01": 4800}}')
    import_legacy(store, legacy, confirm_single_source=True, task_id=key,
                  origin="TPE", destination="KIX", source="EzTravel", now=NOW)
    assert not collect(store, key, 0, 510000)
    # Equal to the imported price, so only the new low can match at summary time.
    event, = collect(store, key, 1, 480000)
    assert event["rule"] == expected
    lower, = collect(store, key, 1.5, 470000)
    assert lower["rule"] == "history_low,target"
    assert lower["payload"]["baseline_minor"] == 480000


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
    enqueue_only(store, key, 0, 500000)
    enqueue_only(store, key, 1, 600000)
    old, later = store.unfinished_evaluations()
    # Simulate a later intent persisted before recovery of the earlier run.
    row, = store.list_prices(key, run_id=later)
    store.queue_event(row["id"], {"target"}, ["line"], NOW + HOUR, baseline_minor=600000)
    assert not evaluate_run(store, old, NOW + HOUR, ["line"])
    assert len(store.list_events(key)) == 1


def test_backlog_first_prices_recover_in_task_order_across_partial_sources(store, tmp_path):
    from unittest.mock import Mock

    from backend.worker import Worker

    key = task(store, rules={}, notify_first=True, alert_ttl_minutes=180)
    for i, source in enumerate(("Ct", "EzTravel")):
        enqueue_only(store, key, i, 650000 + i * 100, source=source)
    worker = Worker(tmp_path, now=lambda: NOW + HOUR, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    pending = store.unfinished_evaluations()
    assert len(pending) == 2
    assert not evaluate_run(store, pending[1], NOW + HOUR, ["line"])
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
        enqueue_only(store, key, hour, 650000 + hour * 100)
    first, second = store.unfinished_evaluations()
    event, = evaluate_run(store, first, NOW + HOUR, ["line"])
    assert event["payload"]["price_minor"] == 650000
    assert not evaluate_run(store, first, NOW + HOUR, ["line"])
    store.evaluation_complete(first)
    assert not evaluate_run(store, second, NOW + HOUR, ["line"])
    store.evaluation_complete(second)
    assert len(store.list_events(key)) == 1


def test_partial_replay_finishes_only_the_missing_day(store):
    key = task(store, days=2, rules={}, notify_first=True)
    enqueue_only(store, key, 0, 650000, 660000)
    rid, = store.unfinished_evaluations()
    first = next(row for row in store.list_prices(key, run_id=rid) if row["price_minor"] == 650000)
    store.queue_event(first["id"], {"first"}, ["line"], NOW)
    recovered, = evaluate_run(Store(store.path), rid, NOW, ["line"])
    assert recovered["payload"]["price_minor"] == 660000
    assert not evaluate_run(store, rid, NOW, ["line"])
    assert len(store.list_events(key)) == 2


@pytest.mark.parametrize("damage_task_key", [False, True])
def test_damaged_complete_replay_does_not_block_fifo_lower_price(store, tmp_path, damage_task_key):
    from unittest.mock import Mock

    from backend.worker import Worker
    from v3_tests.test_alert_history_isolation import damage_payload

    key = task(store, rules={}, notify_first=True, history_low=True, alert_ttl_minutes=10)
    enqueue_only(store, key, 0, 650000)
    first, = store.unfinished_evaluations()
    event, = evaluate_run(store, first, NOW, ["line"])
    damage_payload(store, event, "utf8")
    if damage_task_key:
        other = task(store, rules={}, notify_first=True)
        with store.write() as conn:
            conn.exec_driver_sql(
                "UPDATE notification_events SET task_id=? WHERE id=?",
                (other, event["id"]),
            )
    enqueue_only(store, key, 1 / 60, 600000)
    _, second = store.unfinished_evaluations()
    now = NOW + 2 * HOUR / 60
    worker = Worker(tmp_path, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM notification_events").scalar_one() == 2
    lower, = [e for e in store.list_events(key) if e["id"] != event["id"]]
    assert lower["rule"] == "history_low"


@pytest.mark.parametrize("all_written", [True, False])
def test_damaged_multiday_replay_counts_expired_original_slots(store, tmp_path, all_written):
    from unittest.mock import Mock

    from backend.schema import price_observations
    from backend.worker import Worker
    from v3_tests.test_alert_history_isolation import damage_payload

    key = task(store, days=2, rules={}, notify_first=True, alert_ttl_minutes=60)
    enqueue_only(store, key, 1, 650000, 660000, observed=NOW + HOUR / 6)
    rid, = store.unfinished_evaluations()
    rows = sorted(store.list_prices(key, run_id=rid), key=lambda r: r["price_minor"])
    with store.write() as conn:
        conn.execute(price_observations.update().where(
            price_observations.c.id == rows[1]["id"]
        ).values(observed_at=(NOW + HOUR).isoformat()))
    event = store.queue_event(rows[0]["id"], {"first"}, ["line"], NOW + HOUR)
    damage_payload(store, event, "utf8")
    if all_written:
        store.queue_event(rows[1]["id"], {"first"}, ["line"], NOW + HOUR)
    worker = Worker(tmp_path, now=lambda: NOW + HOUR + 11 * HOUR / 60, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == ([] if all_written else [rid])
    assert len(store.list_events(key)) == (2 if all_written else 1)


def test_expired_at_completion_does_not_block_later_target(store, tmp_path):
    from datetime import timedelta
    from unittest.mock import Mock

    from backend.worker import Worker
    from v3_tests.test_alert_history_isolation import damage_payload

    minute = timedelta(minutes=1)
    key = task(store, days=2, sources=["EzTravel"], rules={}, target_price_minor=650000,
               alert_ttl_minutes=10)
    first = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    store.record_price(first, DAY, "EzTravel", NOW, "price", 640000)
    store.record_price(first, DAY + timedelta(days=1), "EzTravel", NOW + 10 * minute, "price", 650000)
    store.finish(first, "succeeded", NOW + 10 * minute, completed=2)
    event, = evaluate_run(store, first, NOW + 10 * minute, ["line"])
    damage_payload(store, event, "utf8")
    assert store.unfinished_evaluations(task_id=key) == [first]
    enqueue_only(store, key, 11 / 60, 660000, 600000)
    _, second = store.unfinished_evaluations()
    worker = Worker(tmp_path, now=lambda: NOW + 12 * minute, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    events = store.list_events(key)
    assert len(events) == 2
    assert next(e for e in events if e["id"] != event["id"])["payload"]["price_minor"] == 600000


@pytest.mark.parametrize(("settings", "reason"), [
    ({"daily_summary": True}, "summary"),
    ({"target_price_minor": 650000}, "target"),
])
def test_damaged_only_possible_event_completes_multiday_run(store, tmp_path, settings, reason):
    from unittest.mock import Mock

    from backend.worker import Worker
    from v3_tests.test_alert_history_isolation import damage_payload

    key = task(store, days=2, rules={}, alert_ttl_minutes=60, **settings)
    enqueue_only(store, key, 0, 650000, 660000)
    rid, = store.unfinished_evaluations()
    event, = evaluate_run(store, rid, NOW, ["line"])
    assert event["rule"] == reason
    damage_payload(store, event, "utf8")
    worker = Worker(tmp_path, now=lambda: NOW, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    assert len(store.list_events(key)) == 1


@pytest.mark.parametrize("repair, bad_time", [
    (True, None), (False, None), (True, "broken"), (True, NOW.replace(tzinfo=None).isoformat()),
    (True, (NOW + HOUR).isoformat()),
])
def test_damaged_partial_replay_waits_for_repair_or_expiry(store, tmp_path, repair, bad_time):
    from unittest.mock import Mock

    from backend.observations import UnreadableIntent
    from backend.schema import notification_events, price_observations as prices
    from backend.worker import Worker
    from v3_tests.test_alert_history_isolation import damage_payload

    key = task(store, days=2, rules={}, notify_first=True, alert_ttl_minutes=60)
    enqueue_only(store, key, 0, 650000, 660000)
    rid, = store.unfinished_evaluations()
    first = next(row for row in store.list_prices(key, run_id=rid) if row["price_minor"] == 650000)
    event = store.queue_event(first["id"], {"first"}, ["line"], NOW)
    damage_payload(store, event, "utf8")
    written = prices.c.id == first["id"]
    if bad_time:
        with store.write() as conn:
            conn.execute(prices.update().where(written).values(observed_at=bad_time))
    with pytest.raises(UnreadableIntent):
        evaluate_run(store, rid, NOW, ["line"])
    now = NOW
    worker = Worker(tmp_path, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    assert len(store.list_events(key)) == 1
    if repair:
        with store.write() as conn:
            conn.execute(prices.update().where(written).values(observed_at=first["observed_at"]))
            conn.execute(notification_events.update().where(
                notification_events.c.id == event["id"]
            ).values(payload=event["payload"]))
    now += HOUR / 2 if repair else HOUR
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    events = store.list_events(key)
    assert [row["id"] for row in events if row["id"] == event["id"]] == [event["id"]]
    assert [row["payload"]["price_minor"] for row in events if row["id"] != event["id"]] == (
        [660000] if repair else []
    )


def test_completed_source_without_channels_cannot_be_replayed(store):
    key = task(store, rules={}, notify_first=True)
    assert not collect(store, key, 0, 650000, channels=())
    rid = store.list_runs(task_id=key)[0]["id"]
    assert not evaluate_run(Store(store.path), rid, NOW, ["line"])
    assert not store.list_events(key)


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


def test_cached_quote_cannot_open_summary_before_run_finishes(store):
    key = task(store, rules={"summary_time": "23:00"}, daily_summary=True)
    enqueue_only(store, key, 1, 600000, observed=NOW)
    rid, = store.unfinished_evaluations()
    # The quote is already fresh at 22:00, but this run finishes at 23:00.
    assert not evaluate_run(store, rid, NOW, ["line"])
    event, = evaluate_run(store, rid, NOW + HOUR, ["line"])
    assert event["rule"] == "summary"


@pytest.mark.parametrize("repair", [True, False])
@pytest.mark.parametrize("damage", [b"broken", b"\xff"])
def test_missing_price_with_damaged_time_waits_until_completion_ttl(store, tmp_path, repair, damage):
    from unittest.mock import Mock

    from backend.schema import notification_events, price_observations as prices
    from backend.worker import Worker
    from v3_tests.test_alert_history_isolation import damage_payload

    key = task(store, days=2, rules={}, notify_first=True, alert_ttl_minutes=60)
    enqueue_only(store, key, 1, 650000, 660000, observed=NOW + HOUR / 6)
    rid, = store.unfinished_evaluations()
    first, missing = sorted(store.list_prices(key, run_id=rid), key=lambda r: r["price_minor"])
    missing_row = prices.c.id == missing["id"]
    with store.write() as conn:
        conn.execute(prices.update().where(missing_row).values(observed_at=(NOW + HOUR).isoformat()))
    event = store.queue_event(first["id"], {"first"}, ["line"], NOW + HOUR)
    damage_payload(store, event, "utf8")
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=CAST(? AS TEXT) WHERE id=?",
            (damage, missing["id"]),
        )
    now = NOW + 2 * HOUR - HOUR / 60
    worker = Worker(tmp_path, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    if repair:
        with store.write() as conn:
            conn.execute(prices.update().where(missing_row).values(observed_at=(NOW + HOUR).isoformat()))
            conn.execute(notification_events.update().where(
                notification_events.c.id == event["id"]
            ).values(payload=event["payload"]))
    else:
        now += HOUR / 60
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    assert len(store.list_events(key)) == (2 if repair else 1)


@pytest.mark.parametrize("amount", [650000, 660000])
@pytest.mark.parametrize("damage", [b"broken", b"\xff"])
def test_damaged_time_cannot_block_next_target_if_nothing_missing(store, tmp_path, amount, damage):
    from unittest.mock import Mock

    from backend.worker import Worker

    key = task(store, rules={}, target_price_minor=650000, alert_ttl_minutes=10)
    enqueue_only(store, key, 0, amount)
    first, = store.unfinished_evaluations()
    assert len(evaluate_run(store, first, NOW, ["line"])) == int(amount == 650000)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=CAST(? AS TEXT) WHERE run_id=?",
            (damage, first),
        )
    enqueue_only(store, key, 1 / 60, 600000)
    _, second = store.unfinished_evaluations()
    worker = Worker(tmp_path, now=lambda: NOW + 2 * HOUR / 60, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(first)
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    assert any(e["payload"]["price_minor"] == 600000 for e in store.list_events(key))


@pytest.mark.parametrize("coverage_rule", ["daily_summary", "range_lowest"])
@pytest.mark.parametrize("sold_out", [True, False])
def test_damaged_coverage_time_recovers_complete_event_intent(store, tmp_path, coverage_rule, sold_out):
    from unittest.mock import Mock
    from zoneinfo import ZoneInfo

    from backend.schema import price_observations as prices
    from backend.worker import Worker

    key = task(store, days=2, sources=["EzTravel"], rules={}, alert_ttl_minutes=60,
               notify_first=not sold_out, **{coverage_rule: True})
    enqueue_only(store, key, 0, 650000, "sold_out" if sold_out else 660000)
    rid, = store.unfinished_evaluations()
    second = next(row for row in store.list_prices(key, run_id=rid) if row["departure_date"] != DAY.isoformat())
    with store.write() as conn:
        conn.execute(prices.update().where(prices.c.id == second["id"]).values(observed_at="broken"))
    worker = Worker(tmp_path, now=lambda: NOW + HOUR / 60, channels=Mock())
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    assert not store.list_events(key)
    with store.write() as conn:
        conn.execute(prices.update().where(prices.c.id == second["id"]).values(observed_at=second["observed_at"]))
    evaluate_run(store, rid, NOW + HOUR / 60, ["line"])
    assert store.unfinished_evaluations(task_id=key) == [rid]
    persisted_ids = {event["id"] for event in store.list_events(key)}
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    events = store.list_events(key)
    assert len(events) == (1 if sold_out else 2)
    assert {event["id"] for event in events} == persisted_ids
    lowest = next(event for event in events if event["payload"]["price_minor"] == 650000)
    expected = {"summary" if coverage_rule == "daily_summary" else "range_lowest"}
    if not sold_out:
        expected.add("first")
        other = next(event for event in events if event["id"] != lowest["id"])
        assert other["payload"]["reasons"] == ["first"]
    assert lowest["payload"]["reasons"] == sorted(expected)
    if coverage_rule == "daily_summary":
        assert lowest["payload"]["summary_date"] == NOW.astimezone(ZoneInfo("Asia/Taipei")).date().isoformat()
        assert lowest["payload"]["summary_count"] == (1 if sold_out else 2)
    else:
        assert "summary_date" not in lowest["payload"]
        assert "summary_count" not in lowest["payload"]
    worker.evaluate(rid)
    assert {event["id"] for event in store.list_events(key)} == {event["id"] for event in events}
