"""Synthetic configurable best-price decisions over stored task snapshots."""

from contextlib import closing
from datetime import timedelta
import sqlite3
from unittest.mock import Mock

import pytest

from backend.alerts import deliver_due, evaluate_run, fare_view
from backend.contracts import TaskSpec
from backend.observations import UnreadableIntent
from backend.schema import notification_events, runs
from backend.worker import Worker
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
    text = fare_view(summary["payload"], configurable=True, best_fare=True).plain_text()
    assert "跨來源最低價" in text and "本輪有價" not in text
    assert not run(2, 650000, 590000)  # summary-only did not seed notified baseline


@pytest.mark.parametrize("repair", [True, False])
def test_merged_summary_notified_drop_and_damaged_event(series, repair):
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
        update = notification_events.update().where(notification_events.c.id == event["id"])
        conn.execute(update.values(rule="broken"))
    with pytest.raises(UnreadableIntent):
        run(3, 520000, 530000)
    rid, = store.unfinished_evaluations(task_id=key)
    now = NOW + timedelta(hours=3)
    worker = Worker(store.path.parent, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["telegram"]
    worker.evaluate(rid)
    assert store.unfinished_evaluations(task_id=key) == [rid]
    assert len(store.list_events(key)) == 2
    if repair:
        with store.write() as conn:
            conn.execute(update.values(rule="relative_drop"))
    now += timedelta(minutes=5 if repair else 31)
    worker.evaluate(rid)
    assert not store.unfinished_evaluations(task_id=key)
    assert len(store.list_events(key)) == (3 if repair else 2)
    if repair:
        latest, = [row for row in store.list_events(key) if row["run_id"] == rid]
        assert latest["payload"]["baseline_minor"] == 600000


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
    rid, now = scoped.record(store, key, 2, 199999, pending=True)
    assert not evaluate_run(store, rid, now, ["telegram"])
    store.evaluation_complete(rid)
    rid, now = scoped.record(store, key, 3, 189999, pending=True)
    low, = evaluate_run(store, rid, now, ["telegram"])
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


def test_winner_clock_must_advance_across_sources(series):
    _, _, run = configure(series, min_drop_minor=10000)
    # EzTravel wins at 00:15. Ct advances from 00:05 to 00:10 and
    # then 00:15, but neither quote can use the 00:15 winner as history.
    assert not run(0.25, 660000, 650000, offset=10)
    assert not run(0.5, 610000, 650000, offset=20)
    assert not run(0.6, 600000, 650000, offset=21)
    event, = run(1, 640000, 650000)
    assert event["rule"] == "relative_drop"
    assert event["payload"]["baseline_minor"] == 650000


def test_completed_winner_without_channels_cannot_be_replayed(series):
    store, key, run = configure(series, notify_first=True)
    assert not run(0, 650000, 660000, channels=())
    rid = store.list_runs(task_id=key)[0]["id"]
    assert not store.unfinished_evaluations(task_id=key)
    assert not evaluate_run(Store(store.path), rid, NOW, ["telegram"])
    assert not store.list_events(key)


@pytest.mark.parametrize("retained", [None, 200000])
def test_damaged_direct_event_requires_verified_scope_after_switch(store, retained):
    scoped = test_scoped_best
    key = store.create_task(scoped.spec(rules={}, alert_ttl_minutes=30), scoped.NOW)["id"]
    first, at = scoped.record(store, key, 0, retained, pending=True)
    event, = evaluate_run(store, first, at, ["telegram"])
    deliver_due(store, at, lambda *_: True)
    store.evaluation_complete(first)
    scoped.switch(store, key, "connecting")
    rid, now = scoped.record(store, key, 2, 190000, pending=True)
    original = store.get_run(first)["snapshot"]
    update = runs.update().where(runs.c.id == first)
    with store.write() as conn:
        conn.execute(notification_events.update().where(
            notification_events.c.id == event["id"]
        ).values(payload={}))
        conn.execute(update.values(snapshot={"direct_only": True}))

    # A retained price also needs its original snapshot for sample validation.
    with pytest.raises(ValueError if retained else UnreadableIntent):
        evaluate_run(store, rid, now, ["telegram"])
    assert store.unfinished_evaluations(task_id=key) == [rid]
    with store.write() as conn:
        conn.execute(update.values(snapshot=original))
    current, = evaluate_run(store, rid, now, ["telegram"])
    assert current["rule"] == ("history_low" if retained else "first")
    assert current["payload"]["baseline_minor"] == retained


@pytest.mark.parametrize("damage", ["wrong_owner", "same_scope"])
def test_damaged_event_needs_proof_of_unrelated_scope(store, damage):
    scoped = test_scoped_best
    key = store.create_task(scoped.spec(rules={}), scoped.NOW)["id"]
    first, at = scoped.record(store, key, 0, None, pending=True)
    event, = evaluate_run(store, first, at, ["telegram"])
    deliver_due(store, at, lambda *_: True)
    store.evaluation_complete(first)
    scoped.switch(store, key, "connecting")
    if damage == "same_scope":
        scoped.switch(store, key, "direct", minute=2)
    rid, now = scoped.record(store, key, 3, 190000, direct=395000, pending=True)
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("UPDATE notification_events SET payload='{}' WHERE id=?", (event["id"],))
        if damage == "wrong_owner":
            # The event key is the only link left to this task. A foreign
            # snapshot cannot prove its scope even when it is well formed.
            db.execute("UPDATE runs SET task_id='missing-task' WHERE id=?", (first,))
        db.commit()
    with pytest.raises(UnreadableIntent):
        evaluate_run(store, rid, now, ["telegram"])
    assert store.unfinished_evaluations(task_id=key) == [rid]


def test_foreign_run_owns_damaged_event_despite_misdirected_task_key(series):
    store, key, run = configure(series, notify_first=True)
    first, = run(0, 680000, 690000)
    other = store.create_task(TaskSpec.model_validate(store.get_task(key)["spec"]), NOW)["id"]
    with store.write() as conn:
        conn.execute(notification_events.update().where(
            notification_events.c.id == first["id"]
        ).values(task_id=other, payload={}))
    at = NOW + timedelta(minutes=5)
    rid = store.enqueue(other, at)["id"]
    assert store.claim(at)["id"] == rid
    for source in SPEC.sources:
        store.record_price(rid, SPEC.start_date, source, at, "price", 640000)
    store.finish(rid, "succeeded", at, completed=2)
    current, = evaluate_run(store, rid, at, ["telegram"])
    assert current["rule"] == "first"


@pytest.mark.parametrize("finished", ["broken", "2020-01-01T00:00:00"])
def test_invalid_completion_time_is_not_expiry(series, finished):
    store, key, (first, _) = backlog(series)
    with store.write() as conn:
        conn.execute(runs.update().where(runs.c.id == first).values(finished_at=finished))
    with pytest.raises(ValueError):
        evaluate_run(store, first, NOW, ["telegram"])
    assert store.unfinished_evaluations(task_id=key) == [first]


@pytest.mark.parametrize("damage_companion", [None, "broken", "utf8", "utf8_last"])
@pytest.mark.parametrize("offset, price", [(0, 640000), (25, 640000), (25, 670000), (25, None)])
def test_damaged_historical_sample_cannot_block_expired_winner(series, offset, price, damage_companion):
    store, key, run = configure(series, history_low=True, alert_ttl_minutes=30)
    assert not run(0, 680000, 690000)
    with store.write() as conn:
        conn.execute(runs.update().where(runs.c.task_id == key).values(snapshot={}))
    # At 01:00 the oldest source (winner, companion or sold out) is still fresh.
    with pytest.raises(ValueError):
        run(1, price, 650000, offset=offset)
    second, = store.unfinished_evaluations(task_id=key)
    if damage_companion:
        with store.write() as conn:
            if damage_companion == "utf8":
                # Put invalid text on the first source, leaving the other as proof of expiry.
                stamp = NOW + timedelta(minutes=60 - offset)
                conn.exec_driver_sql(
                    "UPDATE price_observations SET observed_at=CASE WHEN price_minor=650000 "
                    "THEN ? ELSE CAST(X'FF' AS TEXT) END WHERE run_id=?", (stamp.isoformat(), second),
                )
            else:
                conn.exec_driver_sql(
                    "UPDATE price_observations SET observed_at=CAST(? AS TEXT) "
                    "WHERE run_id=? AND price_minor=650000",
                    (b"broken" if damage_companion == "broken" else b"\xff", second),
                )
    now = NOW + timedelta(minutes=90 - offset) - timedelta(seconds=1)
    worker = Worker(store.path.parent, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["telegram"]
    worker.evaluate(second)
    assert store.unfinished_evaluations(task_id=key) == [second]
    now += timedelta(seconds=1)
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    assert not store.list_events(key)


@pytest.mark.parametrize("bad_time", ["broken", "2099-01-01T00:00:00", "2099-01-01T00:00:00+00:00"])
def test_damaged_companion_timestamp_waits_for_repair(series, bad_time):
    from backend.schema import price_observations as prices

    store, key, (first, second) = backlog(series)
    companion = prices.c.run_id == first
    companion &= prices.c.price_minor == 660000
    with store.write() as conn:
        original = conn.execute(prices.select().where(companion)).mappings().one()
        conn.execute(prices.update().where(companion).values(observed_at=bad_time))
    worker = Worker(store.path.parent, now=lambda: NOW + timedelta(hours=1), channels=Mock())
    worker.channels.enabled.return_value = ["telegram"]
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [first]
    assert not store.list_events(key)
    with store.write() as conn:
        conn.execute(prices.update().where(companion).values(observed_at=original["observed_at"]))
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    event, = store.list_events(key)
    assert event["payload"]["price_minor"] == 650000


def test_expired_run_with_invalid_utf8_cannot_block_next_best_fare(series):
    store, key, (first, second) = backlog(series)
    with store.write() as conn:
        # A leading zero sorts before the completion time in a SQLite TEXT filter.
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=CAST(X'30FF' AS TEXT) "
            "WHERE run_id=? AND source='Ct'", (first,),
        )
    now = NOW + timedelta(hours=3) - timedelta(seconds=1)
    worker = Worker(store.path.parent, now=lambda: now, channels=Mock())
    worker.channels.enabled.return_value = ["telegram"]
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [first]
    now += timedelta(seconds=1)
    worker.evaluate(first)
    assert store.unfinished_evaluations(task_id=key) == [second]
    worker.evaluate(second)
    assert not store.unfinished_evaluations(task_id=key)
    event, = store.list_events(key)
    assert event["run_id"] == second
    assert event["rule"] == "first"
    assert event["payload"]["price_minor"] == 650100


@pytest.mark.parametrize("observed, finished, qualified", [
    ("2020-01-01T08:00:00+08:00", "2020-01-01T00:00:00+00:00", True),
    ("2020-01-01T00:00:00+00:00", "2019-12-31T16:00:00-08:00", True),
    ("2019-12-31T20:00:00-08:00", "2020-01-01T00:00:00+00:00", False),
    ("2020-01-01T00:00:00+00:00", "2020-01-01T00:00:00", False),
])
def test_best_history_uses_absolute_time_before_advancing_source_clocks(
    series, observed, finished, qualified,
):
    from backend.best_fare import samples

    store, key, (first, second) = backlog(series)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=? WHERE run_id=? AND source='Ct'",
            (observed, first),
        )
        conn.execute(runs.update().where(runs.c.id == first).values(finished_at=finished))
    history = list(samples(store, key, SPEC))
    assert [row["run_id"] for row in history] == ([first, second] if qualified else [second])
    if qualified:
        assert history[0]["observed_at"] == history[0]["oldest_at"] == NOW.isoformat()
        assert history[0]["finished_at"] == NOW.isoformat()


def test_repaired_winner_and_cached_companion_share_absolute_clock(series):
    from backend.best_fare import samples

    store, key, (first, second) = backlog(series)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at='2020-01-01T08:00:00+08:00' "
            "WHERE run_id=? AND source='Ct'", (first,),
        )
        # The second run reuses EzTravel's first quote, expressed in another zone.
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at='2020-01-01T01:00:00+01:00' "
            "WHERE run_id=? AND source='EzTravel'", (second,),
        )
    event, = evaluate_run(store, first, NOW, ["telegram"])
    assert event["payload"]["observed_at"] == NOW.isoformat()
    assert [row["run_id"] for row in samples(store, key, SPEC)] == [first]
