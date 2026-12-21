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


def test_pre_upgrade_stale_future_next_run_at_is_retired_and_hidden(store):
    from backend.schema import monitor_tasks

    stale_future = utc(MIDNIGHT + timedelta(minutes=30))
    stale_id = store.create_task(FIXED, NOW)["id"]
    valid_future_spec = FIXED.model_copy(
        update={"end_date": NOW.date() + timedelta(days=2)}
    )
    valid_id = store.create_task(valid_future_spec, NOW)["id"]
    valid_future_due = utc(NOW + timedelta(hours=2))
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == stale_id)
            .values(next_run_at=stale_future)
        )
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == valid_id)
            .values(next_run_at=valid_future_due)
        )

    # health() ignores stale future timestamps on fixed tasks.
    assert store.health(NOW)["next_run_at"] == valid_future_due

    # Rename keeps no remaining valid slot (clears stale slot to None).
    renamed = FIXED.model_copy(update={"name": "renamed"})
    assert store.update_task(stale_id, renamed, 1, NOW)["next_run_at"] is None

    # Extending dates or changing window reactivates stale slot to utc(now).
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == stale_id)
            .values(next_run_at=stale_future)
        )
    extended = renamed.model_copy(
        update={"end_date": NOW.date() + timedelta(days=1)}
    )
    assert store.update_task(stale_id, extended, 2, NOW)["next_run_at"] == utc(NOW)

    # enqueue_due retires stale future slots without touching valid future ones.
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == stale_id)
            .values(spec=FIXED.model_dump(mode="json"), next_run_at=stale_future)
        )
    assert store.enqueue_due(NOW) == []
    assert store.get_task(stale_id)["next_run_at"] is None
    assert store.get_task(valid_id)["next_run_at"] == valid_future_due
    assert store.list_runs(stale_id) == []


@pytest.mark.parametrize(
    "bad_due",
    ["not-a-timestamp", "2028-02-29T15:30:00", "2028-02-29", b"\xff"],
)
def test_corrupt_or_naive_next_run_at_repaired_and_hidden(store, bad_due):
    key = store.create_task(FIXED, NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET next_run_at = ? WHERE id = ?", (bad_due, key)
        )
    assert store.health(NOW)["next_run_at"] is None
    updated = store.update_task(key, FIXED.model_copy(update={"name": "repaired"}), 1, NOW)
    assert updated["next_run_at"] == utc(NOW)

    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET next_run_at = ? WHERE id = ?", (bad_due, key)
        )
    assert store.enqueue_due(NOW) == []
    assert store.get_task(key)["next_run_at"] is None


def test_non_utc_aware_next_run_at_normalized_on_update(store):
    from backend.schema import monitor_tasks

    key = store.create_task(FIXED, NOW)["id"]
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == key)
            .values(next_run_at="2028-02-29T23:45:00+08:00")
        )
    updated = store.update_task(key, FIXED.model_copy(update={"name": "utc"}), 1, NOW)
    assert updated["next_run_at"] == "2028-02-29T15:45:00+00:00"


def test_enabled_rolling_task_with_null_next_run_at_reactivates_on_edit(store):
    from backend.schema import monitor_tasks

    key = store.create_task(ROLLING, NOW)["id"]
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == key)
            .values(next_run_at=None)
        )
    edited = ROLLING.model_copy(update={"name": "reactivated"})
    assert store.update_task(key, edited, 1, NOW)["next_run_at"] == utc(NOW)


def test_interval_is_elapsed_during_spring_forward(store):
    now = datetime(2028, 3, 12, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    key = store.create_task(ROLLING, now)["id"]
    store.enqueue_due(now)
    expected = datetime(2028, 3, 12, 3, 30, tzinfo=ZoneInfo("America/New_York"))
    assert store.get_task(key)["next_run_at"] == utc(expected)


def test_next_interval_rejects_naive_and_overflow():
    from backend.store import _next_interval

    with pytest.raises(ValueError, match="timezone-aware"):
        _next_interval(ROLLING, datetime(2028, 1, 1, 0, 0))
    with pytest.raises(ValueError, match="supported range"):
        _next_interval(ROLLING, datetime(9999, 12, 31, 23, 59, tzinfo=UTC))


def test_enqueue_due_pauses_task_when_enqueue_raises_value_error(store, monkeypatch):
    key = store.create_task(ROLLING, NOW)["id"]

    def broken_enqueue(*args, **kwargs):
        raise ValueError("enqueue failed")

    monkeypatch.setattr("backend.store._enqueue", broken_enqueue)
    assert store.enqueue_due(NOW) == []
    assert store.get_task(key)["next_run_at"] is None


@pytest.mark.parametrize(
    "extreme_due",
    ["9999-12-31T23:59:59-12:00", "0001-01-01T00:00:00+08:00"],
)
def test_rolling_task_extreme_non_utc_next_run_at_skipped_and_repaired(
    store, extreme_due
):
    from backend.schema import monitor_tasks

    corrupt_id = store.create_task(ROLLING, NOW)["id"]
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == corrupt_id)
            .values(next_run_at=extreme_due)
        )

    assert store.health(NOW)["next_run_at"] is None

    valid_due = utc(NOW + timedelta(hours=2))
    valid_id = store.create_task(ROLLING, NOW)["id"]
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == valid_id)
            .values(next_run_at=valid_due)
        )
    assert store.health(NOW)["next_run_at"] == valid_due

    repaired = store.update_task(
        corrupt_id, ROLLING.model_copy(update={"name": "repaired"}), 1, NOW
    )
    assert repaired["next_run_at"] == utc(NOW)

    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == corrupt_id)
            .values(next_run_at=extreme_due)
        )
    assert store.enqueue_due(NOW) == []
    assert store.get_task(corrupt_id)["next_run_at"] is None
    assert store.list_runs(corrupt_id) == []


def test_fixed_task_extreme_utc_next_run_at_overflowing_task_tz_repaired(store):
    from backend.schema import monitor_tasks

    key = store.create_task(FIXED, NOW)["id"]
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == key)
            .values(next_run_at="9999-12-31T23:00:00+00:00")
        )
    assert store.health(NOW)["next_run_at"] is None
    repaired = store.update_task(
        key, FIXED.model_copy(update={"name": "repaired"}), 1, NOW
    )
    assert repaired["next_run_at"] == utc(NOW)


def test_invalid_text_does_not_roll_back_healthy_run(store):
    bad = store.create_task(ROLLING, NOW)["id"]
    good = store.create_task(ROLLING, NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET next_run_at = CAST(X'FF' AS TEXT) WHERE id = ?", (bad,)
        )
    assert [run["task_id"] for run in store.enqueue_due(NOW)] == [good]
    assert store.enqueue_due(NOW) == []
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT next_run_at IS NULL FROM monitor_tasks WHERE id = ?", (bad,)
        ).scalar()


@pytest.mark.parametrize("offset", ["+08:00", "-08:00"])
def test_legacy_offset_uses_actual_instant(store, offset):
    key = store.create_task(ROLLING, NOW)["id"]
    local = "23:30" if offset == "+08:00" else "07:30"
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET next_run_at = ? WHERE id = ?",
            (f"2028-02-29T{local}:00{offset}", key),
        )
    if offset == "-08:00":
        assert store.enqueue_due(NOW - timedelta(minutes=1)) == []
    assert [run["task_id"] for run in store.enqueue_due(NOW)] == [key]


def test_future_sweep_is_bounded_and_advances(store):
    from backend.schema import monitor_tasks
    from sqlalchemy import event

    with store.write() as conn:
        conn.execute(monitor_tasks.insert(), [
            dict(id=str(i), version=1, created_at=utc(NOW), updated_at=utc(NOW),
                 next_run_at=utc(MIDNIGHT), spec=FIXED.model_dump(mode="json"))
            for i in range(101)
        ])

    queries = []

    @event.listens_for(store.engine, "before_cursor_execute")
    def count_selects(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT"):
            queries.append(statement)

    assert store.enqueue_due(NOW) == []
    assert len(queries) <= 3
    assert sum(t["next_run_at"] is not None for t in store.list_tasks(limit=200)) == 1
    queries.clear()
    assert store.enqueue_due(NOW) == []
    assert len(queries) == 2
    assert all(t["next_run_at"] is None for t in store.list_tasks(limit=200))


def test_short_interval_late_restart_does_not_overlap_or_catch_up(store):
    fast = ROLLING.model_copy(update={"interval_minutes": 5})
    key = store.create_task(fast, NOW)["id"]
    first = store.enqueue_due(NOW)[0]
    late = NOW + timedelta(minutes=23)
    restarted = Store(store.path)
    assert restarted.enqueue_due(late)[0]["id"] == first["id"]
    assert restarted.get_task(key)["next_run_at"] == utc(late + timedelta(minutes=5))
    assert len(restarted.list_runs(key)) == 1
    assert restarted.enqueue_due(late) == []
    restarted.cancel(first["id"], late)
    assert restarted.enqueue_due(late + timedelta(minutes=5))[0]["id"] != first["id"]


def test_due_batch_gives_older_slow_task_a_turn(store):
    fast = ROLLING.model_copy(update={"interval_minutes": 5})
    for _ in range(100):
        store.create_task(fast, NOW)
    sweep = NOW + timedelta(seconds=1)
    slow = store.create_task(ROLLING, sweep)["id"]
    first = store.enqueue_due(sweep)
    assert len(first) == 100
    assert slow not in {run["task_id"] for run in first}
    second = store.enqueue_due(sweep + timedelta(minutes=5))
    assert slow in {run["task_id"] for run in second}
