"""Persisted cadence under a controlled clock, without provider calls."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from backend.contracts import PromotionWindow, TaskSpec
from backend.store import ScheduleConflict, Store, _next_interval, migrate, tasks, utc


def at(minutes):
    return datetime(2028, 2, 29, 15, 50, tzinfo=UTC) + timedelta(minutes=minutes)


BASE = TaskSpec(name="trip", origin="TPE", destination="KIX", rolling_days=2)
WINDOW = PromotionWindow(
    start_at=at(8), end_at=at(18), timezone="Asia/Taipei", interval_minutes=5
)
FAST = BASE.model_copy(update={"promotion": WINDOW})


@pytest.fixture
def store(tmp_path):
    migrate(tmp_path / "db")
    return Store(tmp_path / "db")


@pytest.mark.parametrize(
    "changes",
    [
        {"start_at": at(19)},
        {"end_at": at(8)},
        {"start_at": at(8).replace(tzinfo=None)},
        {"end_at": 1234567890},
        {"timezone": "Invalid/Zone"},
        {"interval_minutes": 4},
        {"interval_minutes": "5"},
        {"interval_minutes": 61},
    ],
)
def test_invalid_window(changes):
    with pytest.raises(ValidationError):
        TaskSpec(**BASE.model_dump(), promotion={**WINDOW.model_dump(), **changes})


def test_one_window_and_calendar_floor():
    with pytest.raises(ValidationError):
        TaskSpec(**BASE.model_dump(), promotion=[WINDOW, WINDOW])
    calendar = dict(BASE.model_dump(), mode="calendar", sources=["EzTravel"])
    with pytest.raises(ValidationError, match="calendar promotion"):
        TaskSpec(**calendar, promotion=WINDOW)
    equal = WINDOW.model_copy(update={"interval_minutes": 60})
    assert _next_interval(TaskSpec(**calendar, promotion=equal), at(0)) == utc(at(60))


def test_fall_back_two_occurrences_of_same_wall_time():
    zone = ZoneInfo("America/New_York")
    first = datetime(2028, 11, 5, 1, 30, tzinfo=zone)
    second = first.replace(fold=1)
    window = PromotionWindow(
        start_at=first, end_at=second, timezone=zone.key, interval_minutes=10
    )
    spec = TaskSpec(**BASE.model_dump(), promotion=window)
    assert spec.effective_interval(first) == 10
    assert spec.effective_interval(second) == 60
    assert _next_interval(spec, first) == utc(
        first.astimezone(UTC) + timedelta(minutes=10)
    )
    with pytest.raises(ValueError):
        spec.effective_interval(first.replace(tzinfo=None))


def test_cross_midnight_spacing_and_exclusive_end(store):
    key = store.create_task(FAST, at(0))["id"]
    assert FAST.effective_interval(at(7)) == 60
    assert FAST.effective_interval(at(8)) == 5
    assert FAST.effective_interval(at(18)) == 60
    assert _next_interval(FAST, at(7)) == utc(at(12))
    for minute, due in [(0, 8), (8, 13), (13, 73)]:
        store = Store(store.path)
        assert store.enqueue_due(at(minute - 1)) == []
        (run,) = store.enqueue_due(at(minute))
        assert run["snapshot"]["promotion"] == WINDOW.model_dump(mode="json")
        assert store.get_task(key)["next_run_at"] == utc(at(due))
        store.cancel(run["id"], at(minute))
    assert store.enqueue_due(at(18)) == []


def test_missed_window_deduplicates_and_reanchors(store):
    key = store.create_task(FAST, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    restarted = Store(store.path)
    assert restarted.enqueue_due(at(100))[0]["id"] == first["id"]
    assert restarted.enqueue_due(at(100)) == []
    assert restarted.get_task(key)["next_run_at"] == utc(at(160))


def test_legacy_put_preserves_window_and_explicit_null_clears(store):
    assert "promotion" not in BASE.model_dump()
    key = store.create_task(BASE, at(0))["id"]
    store.enqueue_due(at(0))
    row = store.update_task(key, FAST, 1, at(2), expected_next_run_at=at(60))
    assert row["next_run_at"] == utc(at(8))
    store.enqueue_due(at(8))
    slower = BASE.model_copy(update={"interval_minutes": 120})
    with pytest.raises(ScheduleConflict):
        store.update_task(key, slower, 2, at(9), expected_next_run_at=at(8))
    row = store.update_task(key, slower, 2, at(9))
    assert row["next_run_at"] == utc(at(14))
    assert row["spec"]["promotion"] == WINDOW.model_dump(mode="json")
    store.enqueue_due(at(14))
    assert store.get_task(key)["next_run_at"] == utc(at(134))
    clear = TaskSpec(**slower.model_dump(), promotion=None)
    row = store.update_task(key, clear, 3, at(15))
    assert "promotion" not in row["spec"]
    assert row["next_run_at"] == utc(at(134))


def test_retired_manual_and_disabled_slots(store):
    key = store.create_task(BASE, at(0))["id"]
    with store.write() as conn:
        conn.execute(tasks.update().where(tasks.c.id == key).values(next_run_at=None))
    assert store.update_task(key, FAST, 1, at(8))["next_run_at"] is None
    fixed = FAST.model_copy(
        update={
            "rolling_days": None,
            "start_date": at(0).date(),
            "end_date": at(0).date(),
        }
    )
    assert store.create_task(fixed, at(10))["next_run_at"] is None
    active = store.create_task(FAST, at(8))["id"]
    off = FAST.model_copy(update={"enabled": False})
    assert store.update_task(active, off, 1, at(9))["next_run_at"] is None
    assert store.enqueue_due(at(13)) == []


def test_removal_cancels_pending_fast_slot_and_delete_retires_schedule(store):
    key = store.create_task(FAST, at(8))["id"]
    (run,) = store.enqueue_due(at(8))
    store.cancel(run["id"], at(8))
    clear = TaskSpec(**BASE.model_dump(), promotion=None)
    assert store.update_task(key, clear, 1, at(9))["next_run_at"] == utc(at(68))
    assert store.enqueue_due(at(13)) == []
    assert store.update_task(key, FAST, 2, at(13))["next_run_at"] == utc(at(13))
    store.delete_task(key, 3)
    assert Store(store.path).enqueue_due(at(14)) == []


def test_adding_missed_window_does_not_backfill(store):
    key = store.create_task(BASE, at(0))["id"]
    store.enqueue_due(at(0))
    assert store.update_task(key, FAST, 1, at(18))["next_run_at"] == utc(at(60))
    assert store.enqueue_due(at(18)) == []


@pytest.mark.parametrize("last_run, normal", [(0, 60), (8, 68), (13, 73)])
def test_restart_at_exclusive_end_waits_for_normal_slot(store, last_run, normal):
    key = store.create_task(FAST, at(0))["id"]
    for minute in (0, 8, 13):
        if minute > last_run:
            break
        (run,) = store.enqueue_due(at(minute))
        store.cancel(run["id"], at(minute))
    for minute in (18, 19, normal - 1):
        restarted = Store(store.path)
        assert restarted.enqueue_due(at(minute)) == []
        row = restarted.get_task(key)
        assert row["version"] == 1
        assert row["next_run_at"] == utc(at(normal))
        assert "normal_due_at" not in row
    restarted = Store(store.path)
    (run,) = restarted.enqueue_due(at(normal))
    assert run["task_id"] == key
    assert restarted.get_task(key)["next_run_at"] == utc(at(normal + 60))


def test_edit_before_restart_uses_persisted_normal_slot(store):
    key = store.create_task(FAST, at(0))["id"]
    (run,) = store.enqueue_due(at(0))
    store.cancel(run["id"], at(0))
    renamed = FAST.model_copy(update={"name": "renamed"})
    row = Store(store.path).update_task(
        key, renamed, 1, at(18), expected_next_run_at=at(8)
    )
    assert row["next_run_at"] == utc(at(60))
    assert store.enqueue_due(at(18)) == []
