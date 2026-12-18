"""Damaged alert history must not stall subsequent evaluation or duplicate intent."""

from unittest.mock import Mock

import pytest

from backend.store import Store, migrate
from backend.worker import Worker
from v3_tests.test_alerts import DAY, HOUR, NOW, collect, task


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    return Store(path)


def damage_payload(store, event, damage):
    with store.write() as conn:
        expression = "CAST(X'FF' AS TEXT)" if damage == "utf8" else "'broken-json'"
        conn.exec_driver_sql(
            f"UPDATE notification_events SET payload={expression} WHERE id=?",
            (event["id"],),
        )


@pytest.mark.parametrize("damage", ["json", "utf8"])
def test_damaged_history_preserves_dedup_and_allows_later_lower_price(store, damage):
    key = task(store, notify_first=True, target_price_minor=500000, history_low=True)
    (first,) = collect(store, key, 0, 480000)
    damage_payload(store, first, damage)
    assert not collect(store, key, 1, 480000)
    (lower,) = collect(store, key, 2, 450000)
    assert lower["payload"]["price_minor"] == 450000
    assert len(store.list_events(key)) == 2


@pytest.mark.parametrize("damage", ["json", "utf8"])
def test_damaged_summary_does_not_duplicate_same_day_or_block_next_day(store, damage):
    key = task(store, notify_first=True, daily_summary=True)
    (first,) = collect(store, key, 0, 480000)
    assert "summary" in first["payload"]["reasons"]
    damage_payload(store, first, damage)
    assert not collect(store, key, 1, 480000)
    (next_day,) = collect(store, key, 26, 480000)
    assert next_day["payload"]["summary_date"] != first["payload"]["summary_date"]
    assert "summary" in next_day["payload"]["reasons"]


def test_worker_removes_evaluated_run_after_damaged_history(store, tmp_path):
    key = task(store, notify_first=True, target_price_minor=500000, history_low=True)
    (first,) = collect(store, key, 0, 480000)
    # Remove the first completed evaluation so the later run is at the head.
    store.evaluation_complete(first["run_id"])
    damage_payload(store, first, "utf8")
    now = NOW + HOUR
    run = store.enqueue(key, now)["id"]
    store.claim(now)
    store.record_price(run, DAY, "EzTravel", now, "price", 450000, complete=True)
    store.finish(run, "partial", now, completed=1)
    worker = Worker(tmp_path, now=lambda: now, channels=Mock())
    worker.store = store
    worker.channels.enabled.return_value = ["line"]
    worker.evaluate(run)
    assert run not in store.unfinished_evaluations(task_id=key)
    assert any(e["run_id"] == run for e in store.list_events(key))


def test_damaged_merged_summary_keeps_original_day_and_source(store):
    from backend.contracts import TaskSpec

    key = task(store, notify_first=True, daily_summary=True, target_price_minor=500000)
    (first,) = collect(store, key, 2, 480000)  # Midnight in Taipei.
    assert first["payload"]["summary_date"] == "2027-01-02"
    damage_payload(store, first, "json")
    spec = store.get_task(key)["spec"]
    spec["timezone"] = "UTC"
    store.update_task(key, TaskSpec(**spec), 1, NOW + 10 * HOUR)
    (lower,) = collect(store, key, 11, 450000)
    assert "summary" not in lower["payload"]["reasons"]
    (other,) = collect(store, key, 12, 460000, source="Ct")
    assert "summary" in other["payload"]["reasons"]


def test_replay_does_not_replace_unreadable_intent(store):
    from backend.alerts import evaluate_run

    key = task(store, notify_first=True, target_price_minor=500000)
    (first,) = collect(store, key, 0, 480000)
    damage_payload(store, first, "utf8")
    assert evaluate_run(store, first["run_id"], NOW, ["line"]) == []
    assert [event["id"] for event in store.list_events(key)] == [first["id"]]


def test_forged_history_source_does_not_suppress_other_source_summary(store):
    import json
    from backend.contracts import TaskSpec

    key = task(store, notify_first=True, daily_summary=True, sources=("EzTravel",))
    (first,) = collect(store, key, 2, 480000, source="EzTravel")
    assert "summary" in first["payload"]["reasons"]
    forged = {**first["payload"], "source": "Ct"}
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE notification_events SET payload=? WHERE id=?",
            (json.dumps(forged), first["id"]),
        )
    spec = store.get_task(key)["spec"]
    spec["sources"] = ["EzTravel", "Ct"]
    store.update_task(key, TaskSpec(**spec), 1, NOW + 2 * HOUR)
    (event,) = collect(store, key, 3, 450000, source="Ct")
    assert event["payload"]["source"] == "Ct"
    assert "summary" in event["payload"]["reasons"]
    assert event["payload"]["summary_date"] == first["payload"]["summary_date"]


def test_damaged_snapshot_does_not_suppress_unrelated_future_summaries(store):
    key = task(store, notify_first=True, daily_summary=True)
    (first,) = collect(store, key, 0, 480000)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE runs SET snapshot=CAST(X'FF' AS TEXT) WHERE id=?",
            (first["run_id"],),
        )
    assert not collect(store, key, 1, 480000)
    (next_summary,) = collect(store, key, 48, 480000)
    assert next_summary["payload"]["summary_date"] == "2027-01-03"


@pytest.mark.parametrize("rule", ["utf8", "unknown", "mismatched"])
def test_damaged_merged_summary_rule_does_not_duplicate_same_day(store, rule):
    key = task(store, notify_first=True, daily_summary=True, target_price_minor=500000)
    (first,) = collect(store, key, 2, 480000)
    assert "summary" in first["payload"]["reasons"]
    assert "target" in first["payload"]["reasons"]
    with store.write() as conn:
        value = {
            "utf8": "CAST(X'FF' AS TEXT)",
            "unknown": "'unknown-rule'",
            "mismatched": "'target'",
        }[rule]
        conn.exec_driver_sql(
            f"UPDATE notification_events SET rule={value} WHERE id=?", (first["id"],)
        )
    (lower,) = collect(store, key, 3, 450000)
    assert "summary" not in lower["payload"]["reasons"]
    (next_day,) = collect(store, key, 26, 450000)
    assert "summary" in next_day["payload"]["reasons"]
    assert next_day["payload"]["summary_date"] != first["payload"]["summary_date"]


def test_corrupt_event_task_id_does_not_duplicate_merged_summary(store):
    import sqlite3
    from contextlib import closing

    key = task(store, notify_first=True, daily_summary=True, target_price_minor=500000)
    (first,) = collect(store, key, 2, 480000)
    assert {"summary", "target"} <= set(first["payload"]["reasons"])
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "UPDATE notification_events SET task_id=CAST(X'FF' AS TEXT) WHERE id=?",
            (first["id"],),
        )
        db.commit()
    later = collect(store, key, 3, 450000)
    assert len(later) == 1 and "summary" not in later[0]["payload"]["reasons"]
    (next_day,) = collect(store, key, 26, 450000)
    assert "summary" in next_day["payload"]["reasons"]
    assert next_day["payload"]["summary_date"] != first["payload"]["summary_date"]


def test_unknown_price_source_cannot_release_merged_summary_dedup(store):
    import sqlite3
    from contextlib import closing
    from backend.alerts import evaluate_run

    key = task(store, notify_first=True, daily_summary=True, target_price_minor=500000)
    now = NOW + 2 * HOUR
    run = store.enqueue(key, now)["id"]
    store.claim(now)
    store.record_price(run, DAY, "EzTravel", now, "price", 480000, complete=True)
    store.record_price(run, DAY, "Ct", now, "price", 490000, complete=True)
    store.finish(run, "succeeded", now, completed=2)
    events = evaluate_run(store, run, now, ["line"])
    first = next(event for event in events if event["payload"]["source"] == "EzTravel")
    assert {"summary", "target"} <= set(first["payload"]["reasons"])
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "UPDATE notification_events SET payload='broken-json' WHERE id=?",
            (first["id"],),
        )
        db.execute(
            "UPDATE price_observations SET source=CAST(X'FF' AS TEXT) WHERE run_id=? AND source='EzTravel'",
            (run,),
        )
        db.commit()
    later = collect(store, key, 3, 450000, source="EzTravel")
    assert len(later) == 1 and "summary" not in later[0]["payload"]["reasons"]
    (next_day,) = collect(store, key, 26, 450000, source="EzTravel")
    assert "summary" in next_day["payload"]["reasons"]
    assert next_day["payload"]["summary_date"] != first["payload"]["summary_date"]


@pytest.mark.parametrize("damage", [None, "json", "utf8"])
def test_misdirected_event_key_does_not_suppress_unrelated_task(store, damage):
    options = dict(notify_first=True, daily_summary=True, target_price_minor=500000)
    original, other = task(store, **options), task(store, **options)
    (first,) = collect(store, original, 2, 480000)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE notification_events SET task_id=? WHERE id=?", (other, first["id"])
        )
    if damage:
        damage_payload(store, first, damage)
    (later,) = collect(store, original, 3, 450000)
    assert "summary" not in later["payload"]["reasons"]
    (unrelated,) = collect(store, other, 3, 450000)
    assert "summary" in unrelated["payload"]["reasons"]
