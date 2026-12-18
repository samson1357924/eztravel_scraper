"""Exercise persisted schedules without sleeping or fetching external data."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backend.contracts import TaskSpec
from backend.store import Conflict, Store, migrate, utc


NOW = datetime(2028, 2, 29, 15, 30, tzinfo=UTC)
MIDNIGHT = NOW + timedelta(minutes=30)
FIXED = TaskSpec(
    name="leap day",
    origin="TPE",
    destination="KIX",
    start_date=NOW.date(),
    end_date=NOW.date(),
    sources=["Ct"],
)
ROLLING = TaskSpec(name="trip", origin="TPE", destination="KIX", rolling_days=2)


@pytest.fixture
def store(tmp_path):
    migrate(tmp_path / "db")
    return Store(tmp_path / "db")


def test_final_slot_keeps_history_after_midnight_and_restart(store):
    key = store.create_task(FIXED, NOW)["id"]
    (run,) = store.enqueue_due(NOW)
    assert store.get_task(key)["next_run_at"] is None
    store.claim(NOW)
    store.record_price(run["id"], NOW.date(), "Ct", NOW, "price", 1234)
    store.finish(run["id"], "succeeded", NOW, completed=1)
    renamed = FIXED.model_copy(update={"name": "new"})
    assert store.update_task(key, renamed, 1, NOW)["next_run_at"] is None
    restarted = Store(store.path)
    for when in [MIDNIGHT, MIDNIGHT + timedelta(days=30)]:
        assert restarted.enqueue_due(when) == []
        for trigger in ("manual", "cli", "scheduled"):
            with pytest.raises(Conflict, match="expired"):
                restarted.enqueue(key, when, trigger)
    assert len(restarted.list_runs(key)) == 1
    assert restarted.list_prices(key)[0]["price_minor"] == 1234
    extended = renamed.model_copy(
        update={"end_date": MIDNIGHT.date() + timedelta(days=1)}
    )
    assert restarted.update_task(key, extended, 2, MIDNIGHT)["next_run_at"] == utc(
        MIDNIGHT
    )
    (new,) = restarted.enqueue_due(MIDNIGHT)
    assert new["task_version"] == 3
    assert restarted.claim(MIDNIGHT)["planned"] == 1


def test_missed_expiry_uses_task_timezone_not_server_date(store):
    expired = store.create_task(FIXED, NOW)["id"]
    already_past = store.create_task(FIXED, MIDNIGHT)
    assert already_past["next_run_at"] is None
    other = store.create_task(
        FIXED.model_copy(update={"timezone": "America/New_York"}), NOW
    )
    (run,) = Store(store.path).enqueue_due(MIDNIGHT)
    assert run["task_id"] == other["id"]
    assert store.get_task(expired)["next_run_at"] is None
    assert store.list_runs(expired) == []
    assert store.update_task(expired, FIXED, 1, MIDNIGHT)["next_run_at"] is None


def test_extend_before_expiry_or_shorten_to_last_slot(store):
    tomorrow = FIXED.model_copy(update={"end_date": NOW.date() + timedelta(days=1)})
    key = store.create_task(tomorrow, NOW)["id"]
    store.enqueue_due(NOW)
    assert store.update_task(key, FIXED, 1, NOW)["next_run_at"] is None
    assert store.update_task(key, tomorrow, 2, NOW)["next_run_at"] == utc(NOW)
    assert len(store.list_runs(key)) == 1
    assert store.enqueue_due(NOW)[0]["task_version"] == 1


def test_queued_snapshot_survives_expiry(store):
    key = store.create_task(FIXED, NOW)["id"]
    (queued,) = store.enqueue_due(NOW)
    assert store.enqueue(key, MIDNIGHT) == queued
    store.update_task(key, ROLLING, 1, MIDNIGHT)
    claimed = store.claim(MIDNIGHT)
    assert claimed["snapshot"] == queued["snapshot"]
    assert claimed["planned"] == 0
    store.finish(claimed["id"], "config_error", MIDNIGHT, error="config")
    (new,) = store.enqueue_due(MIDNIGHT)
    assert new["task_version"] == 2


def test_interval_edits_keep_active_snapshots_and_reenable_immediately(store):
    key = store.create_task(ROLLING, NOW)["id"]
    (queued,) = store.enqueue_due(NOW)
    edited = NOW + timedelta(minutes=5)
    slow = ROLLING.model_copy(update={"interval_minutes": 180})
    later = utc(edited + timedelta(hours=3))
    assert store.update_task(key, slow, 1, edited)["next_run_at"] == later
    restarted = Store(store.path)
    assert restarted.get_run(queued["id"]) == queued
    assert restarted.update_task(key, slow, 2, MIDNIGHT)["next_run_at"] == later
    running = restarted.claim(MIDNIGHT)
    fast = restarted.update_task(key, ROLLING, 3, MIDNIGHT)
    assert fast["next_run_at"] == utc(MIDNIGHT + timedelta(hours=1))
    assert restarted.get_run(queued["id"]) == running
    off = ROLLING.model_copy(update={"enabled": False})
    assert restarted.update_task(key, off, 4, MIDNIGHT)["next_run_at"] is None
    assert restarted.get_run(queued["id"]) == running
    restarted.finish(queued["id"], "failed", MIDNIGHT)
    manual = restarted.enqueue(key, MIDNIGHT)
    assert manual["trigger"] == "manual"
    restarted.cancel(manual["id"], MIDNIGHT)
    assert restarted.update_task(key, slow, 5, MIDNIGHT)["next_run_at"] == utc(MIDNIGHT)


def test_interval_is_elapsed_during_fall_back(store):
    now = datetime(2028, 11, 5, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    key = store.create_task(ROLLING, now)["id"]
    store.enqueue_due(now)
    assert store.get_task(key)["next_run_at"] == utc(now.replace(fold=1))


def test_can_replace_malformed_blob_before_scheduler_pauses_it(store):
    key = store.create_task(ROLLING, NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE monitor_tasks SET spec=?", (b"\xff",))
    assert store.update_task(key, ROLLING, 1, MIDNIGHT)["next_run_at"] == utc(MIDNIGHT)


@pytest.mark.parametrize(
    "replacement", [FIXED.model_copy(update={"timezone": "UTC"}), ROLLING]
)
def test_no_remaining_slot_can_reactivate_when_window_changes(store, replacement):
    key = store.create_task(FIXED, NOW)["id"]
    (run,) = store.enqueue_due(NOW)
    store.cancel(run["id"], NOW)
    assert store.get_task(key)["next_run_at"] is None
    assert store.update_task(key, replacement, 1, NOW)["next_run_at"] == utc(NOW)


def test_new_interval_may_end_schedule_before_last_departure(store):
    earlier = NOW - timedelta(hours=1)
    key = store.create_task(FIXED, earlier)["id"]
    store.enqueue_due(earlier)
    slow = FIXED.model_copy(update={"interval_minutes": 120})
    assert store.update_task(key, slow, 1, earlier)["next_run_at"] is None
    assert store.update_task(key, FIXED, 2, earlier)["next_run_at"] == utc(NOW)
