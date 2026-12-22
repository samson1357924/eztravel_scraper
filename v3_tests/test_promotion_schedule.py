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


def fixed_trip(spec):
    return spec.model_copy(update={"rolling_days": None, "start_date": at(0).date(), "end_date": at(0).date()})


@pytest.mark.parametrize("window", ["ended", "active", "removed", "added"])
@pytest.mark.parametrize("manual", [False, True])
def test_extend_fixed_final_departure_preserves_schedule_origin(store, window, manual):
    # 23:30 in Taipei. A 60-minute normal interval has no remaining slot.
    now = at(-20)
    promotion = WINDOW.model_copy(update={
        "start_at": at(-30), "end_at": at(-17) if window == "active" else at(-25),
    })
    spec = fixed_trip(BASE).model_copy(update={"promotion": None if window == "added" else promotion})
    key = store.create_task(spec, now)["id"]
    if manual:
        with store.write() as conn:
            conn.execute(tasks.update().where(tasks.c.id == key).values(next_run_at=None))
    else:
        (run,) = store.enqueue_due(now)
        store.cancel(run["id"], now)
    assert store.get_task(key)["next_run_at"] is None
    store = Store(store.path)
    rename = spec.model_copy(update={"name": "rename"})
    assert store.update_task(key, rename, 1, now)["next_run_at"] is None
    extended = rename.model_copy(update={
        "end_date": spec.end_date + timedelta(days=1),
        "promotion": None if window == "removed" else promotion,
    })
    edited = store.update_task(key, extended, 2, at(-19), expected_next_run_at=None)
    assert edited["next_run_at"] == (None if manual else utc(at(-19)))
    assert len(store.enqueue_due(at(-19))) == (0 if manual else 1)


def queue_accelerated(store):
    key = store.create_task(FAST, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    (fast,) = store.enqueue_due(at(8))
    return key, fast["id"]


@pytest.mark.parametrize("minute", [18, 19, 61])
def test_restart_skips_stale_queued_promotion_and_preserves_normal_slot(store, minute):
    key, fast = queue_accelerated(store)
    store = Store(store.path)
    assert store.enqueue_due(at(minute)) == []
    assert store.claim(at(minute)) is None
    skipped = store.get_run(fast)
    assert skipped["status"] == "cancelled"
    assert skipped["started_at"] is None and skipped["requests"] == 0
    assert store.get_task(key)["next_run_at"] == utc(at(60))
    when = at(max(60, minute))
    (normal,) = store.enqueue_due(when)
    assert normal["id"] != fast
    assert store.claim(when)["id"] == normal["id"]


def test_backlog_drops_only_promotional_work_and_keeps_claimed_runs(store):
    _, a = queue_accelerated(store)
    scheduled = store.create_task(FAST, at(8))["id"]
    (normal,) = store.enqueue_due(at(8))
    assert normal["task_id"] == scheduled
    manual = store.create_task(FAST.model_copy(update={"enabled": False}), at(8))
    queued = store.enqueue(manual["id"], at(9))
    store = Store(store.path)
    for expected in (normal, queued):
        run = store.claim(at(18))
        assert run["id"] == expected["id"]
        store.finish(run["id"], "failed", at(18))
    assert store.claim(at(18)) is None
    assert store.get_run(a)["status"] == "cancelled"


def test_health_discards_missed_window_without_waiting_for_sweep(store):
    key = store.create_task(FAST, at(0))["id"]
    store.enqueue_due(at(0))
    assert store.health(at(17))["next_run_at"] == utc(at(8))
    assert store.health(at(18))["next_run_at"] == utc(at(60))
    assert store.get_task(key)["next_run_at"] == utc(at(8))


def test_running_fast_check_survives_end_and_coalesces_with_due_slot(store):
    key, fast = queue_accelerated(store)
    running = store.claim(at(17))
    assert running["id"] == fast
    assert store.enqueue(key, at(18)) == running
    assert Store(store.path).enqueue_due(at(70)) == [running]
    assert store.get_run(fast)["status"] == "running"
    store.finish(fast, "failed", at(71))


@pytest.mark.parametrize("trigger", ["manual", "cli"])
def test_coalesced_explicit_request_survives_window(store, trigger):
    key, fast = queue_accelerated(store)
    assert store.enqueue(key, at(9), trigger)["id"] == fast
    assert Store(store.path).claim(at(18))["id"] == fast


def test_late_manual_request_replaces_expired_schedule(store):
    key, fast = queue_accelerated(store)
    manual = store.enqueue(key, at(18))
    assert manual["trigger"] == "manual"
    assert store.get_run(fast)["status"] == "cancelled"
    assert store.claim(at(18))["id"] == manual["id"]


def test_delayed_normal_slot_inside_promotion_is_not_accelerated(store):
    window = WINDOW.model_copy(update={"end_at": at(70)})
    spec = FAST.model_copy(update={"promotion": window})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    (normal,) = store.enqueue_due(at(60))
    assert normal["task_id"] == key
    assert store.claim(at(70))["id"] == normal["id"]


def test_pending_acceleration_coalesces_with_original_normal_due(store):
    window = WINDOW.model_copy(update={"end_at": at(70)})
    store.create_task(FAST.model_copy(update={"promotion": window}), at(0))
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    (fast,) = store.enqueue_due(at(8))
    assert store.enqueue_due(at(13)) == [fast]
    assert store.enqueue_due(at(60)) == [fast]
    assert store.claim(at(70))["id"] == fast["id"]


def test_restart_after_both_due_slots_queues_one_new_normal_check(store):
    key, fast = queue_accelerated(store)
    (normal,) = Store(store.path).enqueue_due(at(90))
    assert normal["id"] != fast
    assert store.get_run(fast)["status"] == "cancelled"
    assert store.claim(at(90))["id"] == normal["id"]
    assert store.get_task(key)["next_run_at"] == utc(at(150))


def test_disabled_schedule_not_restored_on_late_claim(store):
    key, fast = queue_accelerated(store)
    store.update_task(key, FAST.model_copy(update={"enabled": False}), 1, at(9))
    assert store.claim(at(18)) is None
    assert store.get_run(fast)["status"] == "cancelled"
    assert store.get_task(key)["next_run_at"] is None
    store.delete_task(key, 2)
    assert store.enqueue_due(at(60)) == []


def test_paused_sweep_keeps_normal_fallback(store):
    key = store.create_task(FAST, at(0))["id"]
    assert store.enqueue_due(at(0), pause_detail=True) == []
    assert store.enqueue_due(at(18)) == []
    assert store.get_task(key)["next_run_at"] == utc(at(60))


def test_worker_skips_overlapping_expired_promotions_before_provider(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from backend.worker import Worker
    from v3_tests.test_worker_run import Channels

    monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE", raising=False)
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    for _ in range(3):
        store.create_task(FAST, at(0))
    for run in store.enqueue_due(at(0)):
        store.cancel(run["id"], at(0))
    backlog = store.enqueue_due(at(8))
    assert len(backlog) == 3
    provider = Mock(side_effect=AssertionError("expired promotion reached provider"))
    worker = Worker(tmp_path, provider_factory=provider, channels=Channels(), now=lambda: at(18))
    assert worker.tick() is None
    provider.assert_not_called()
    assert all(store.get_run(run["id"])["status"] == "cancelled" for run in backlog)
    assert len(store.enqueue_due(at(60))) == 3


@pytest.mark.parametrize("revision", ["0015", "0016"])
def test_offline_legacy_store_without_promotion_columns(tmp_path, revision):
    path = tmp_path / "legacy.sqlite3"
    migrate(path, revision)
    store = Store(path)
    key = store.create_task(BASE, at(0))["id"]
    assert store.health(at(0))["next_run_at"] == utc(at(0))
    assert store.update_task(key, BASE, 1, at(0))["next_run_at"] == utc(at(0))
    (normal,) = store.enqueue_due(at(0))
    assert store.claim(at(0))["id"] == normal["id"]
    assert store.health(at(1))["next_run_at"] == utc(at(60))


def test_pause_does_not_restore_an_already_skipped_normal_slot(store):
    key, fast = queue_accelerated(store)
    assert store.enqueue_due(at(80), pause_detail=True) == []
    assert store.claim(at(80), pause_detail=True) is None
    assert store.get_run(fast)["status"] == "cancelled"
    assert store.claim(at(81)) is None
    assert store.get_task(key)["next_run_at"] == utc(at(140))


def test_pause_inside_window_does_not_cancel_queued_promotion(store):
    _, fast = queue_accelerated(store)
    assert store.claim(at(9), pause_detail=True) is None
    assert store.get_run(fast)["status"] == "queued"
    assert store.claim(at(10))["id"] == fast


def test_paused_sweep_keeps_a_coalesced_manual_request(store):
    key, fast = queue_accelerated(store)
    assert store.enqueue(key, at(9))["id"] == fast
    assert store.enqueue_due(at(80), pause_detail=True) == []
    assert store.get_run(fast)["status"] == "queued"
    assert store.claim(at(81))["id"] == fast
    assert store.get_task(key)["next_run_at"] == utc(at(140))


@pytest.mark.parametrize("minute", [60, 61, 67])
def test_pause_at_original_due_before_next_task_slot(store, minute):
    key, fast = queue_accelerated(store)
    assert store.enqueue_due(at(minute), pause_detail=True) == []
    assert store.claim(at(minute), pause_detail=True) is None
    assert store.get_run(fast)["status"] == "cancelled"
    assert store.get_task(key)["next_run_at"] == utc(at(68))
    assert store.claim(at(minute)) is None
    assert store.enqueue_due(at(minute)) == []
    (normal,) = store.enqueue_due(at(68))
    assert normal["id"] != fast
    assert store.claim(at(68))["id"] == normal["id"]


def test_detail_pause_does_not_cancel_calendar_acceleration(store):
    window = WINDOW.model_copy(update={"interval_minutes": 60, "end_at": at(180)})
    calendar = dict(BASE.model_dump(), mode="calendar", sources=["EzTravel"], interval_minutes=120)
    store.create_task(TaskSpec(**calendar, promotion=window), at(0))
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    (early,) = store.enqueue_due(at(60))
    assert store.enqueue_due(at(120), pause_detail=True) == [early]
    assert store.claim(at(120), pause_detail=True)["id"] == early["id"]


@pytest.mark.parametrize("fixed", [False, True])
@pytest.mark.parametrize("changes", [({"name": "rename"},), ({"notify_first": True}, {"name": "again"})])
def test_non_schedule_edits_keep_queued_promotion_anchor(store, fixed, changes):
    # 22:50 Taipei. The 23:50 normal slot is the last valid check for a fixed trip.
    def minute(n):
        return at(n - 60)

    window = WINDOW.model_copy(update={"start_at": minute(5), "end_at": minute(59)})
    spec = (fixed_trip(BASE) if fixed else BASE).model_copy(update={"promotion": window})
    key = store.create_task(spec, minute(0))["id"]
    (first,) = store.enqueue_due(minute(0))
    store.cancel(first["id"], minute(0))
    (early,) = store.enqueue_due(minute(5))
    for version, change in enumerate(changes, 1):
        spec = spec.model_copy(update=change)
        store.update_task(key, spec, version, minute(5 + version))
    for n in range(10, 59, 5):
        (same,) = store.enqueue_due(minute(n))
        assert same["id"] == early["id"]
    store = Store(store.path)
    assert store.claim(minute(59)) is None
    skipped = store.get_run(early["id"])
    assert skipped["status"] == "cancelled"
    assert skipped["task_version"] == 1 and skipped["snapshot"] == early["snapshot"]
    assert store.get_task(key)["next_run_at"] == utc(minute(60))
    (normal,) = store.enqueue_due(minute(60))
    assert normal["task_version"] == 1 + len(changes)


@pytest.mark.parametrize("restore_interval", [False, True])
def test_real_schedule_edit_breaks_promotion_anchor_even_after_rename(store, restore_interval):
    key, early = queue_accelerated(store)
    spec = FAST.model_copy(update={"interval_minutes": 90})
    store.update_task(key, spec, 1, at(9))
    if restore_interval:
        spec = FAST
    store.update_task(key, spec.model_copy(update={"name": "edited"}), 2, at(10))
    store.update_task(key, spec.model_copy(update={"name": "edited again"}), 3, at(11))
    assert store.claim(at(18)) is None
    assert store.get_run(early)["status"] == "cancelled"
    assert store.enqueue_due(at(18)) == []
    assert store.get_task(key)["next_run_at"] == utc(at(70 if restore_interval else 99))


def test_legacy_queued_anchor_uses_snapshot_version_until_first_rename(store):
    key, early = queue_accelerated(store)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET promotion_schedule_version=NULL WHERE id=?", (early,))
    store.update_task(key, FAST.model_copy(update={"name": "new"}), 1, at(9))
    assert store.claim(at(18)) is None
    assert store.get_task(key)["next_run_at"] == utc(at(60))


def test_changed_cadence_does_not_turn_old_anchor_into_normal_run(store):
    window = WINDOW.model_copy(update={"end_at": at(70)})
    spec = FAST.model_copy(update={"promotion": window})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    (early,) = store.enqueue_due(at(8))
    store.update_task(key, spec.model_copy(update={"interval_minutes": 90}), 1, at(9))
    (same,) = store.enqueue_due(at(60))
    assert same["id"] == early["id"]
    assert store.claim(at(70)) is None
    assert store.get_run(early["id"])["status"] == "cancelled"
    assert store.health(at(70))["next_run_at"] == utc(at(99))


@pytest.mark.parametrize("fixed", [True, False])
@pytest.mark.parametrize("new_end", [65, 70, 90])
@pytest.mark.parametrize("pause_last", [False, True])
def test_unclaimed_old_promotion_does_not_consume_edited_normal_slot(store, fixed, new_end, pause_last):
    # 22:20 Taipei. The edited cadence leaves exactly one normal slot at 23:59.
    def minute(n):
        return at(n - 90)

    window = WINDOW.model_copy(update={"start_at": minute(8), "end_at": minute(70)})
    spec = (fixed_trip(BASE) if fixed else BASE).model_copy(update={"promotion": window})
    key = store.create_task(spec, minute(0))["id"]
    (first,) = store.enqueue_due(minute(0))
    store.cancel(first["id"], minute(0))
    (early,) = store.enqueue_due(minute(8))
    changed = spec.model_copy(update={
        "interval_minutes": 90, "promotion": window.model_copy(update={"end_at": minute(new_end)}),
    })
    store.update_task(key, changed, 1, minute(9))
    for n in range(60, new_end, 5):
        if n >= 70:
            break
        if pause_last and n == min(new_end, 70) - 5:
            assert store.enqueue_due(minute(n), pause_detail=True) == []
        else:
            (same,) = store.enqueue_due(minute(n))
            assert same["id"] == early["id"]
    assert store.claim(minute(70)) is None
    assert store.get_run(early["id"])["status"] == "cancelled"
    store = Store(store.path)
    assert store.health(minute(new_end))["next_run_at"] == utc(minute(99))
    assert store.enqueue_due(minute(new_end)) == []
    (normal,) = store.enqueue_due(minute(99))
    assert normal["task_version"] == 2 and normal["id"] != early["id"]
    assert store.claim(minute(99))["id"] == normal["id"]


@pytest.mark.parametrize("manual", [True, False])
def test_edited_reservation_respects_manual_coalescing_and_pause(store, manual):
    spec = FAST.model_copy(update={"promotion": WINDOW.model_copy(update={"end_at": at(70)})})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    (early,) = store.enqueue_due(at(8))
    store.update_task(key, spec.model_copy(update={"interval_minutes": 90}), 1, at(9))
    assert store.enqueue_due(at(60)) == [early]
    if manual:
        assert store.enqueue(key, at(61)) == early
    assert store.enqueue_due(at(65)) == [early]
    claimed = store.claim(at(70))
    if manual:
        assert claimed["id"] == early["id"]
        store.finish(early["id"], "failed", at(71))
    else:
        assert claimed is None
        assert store.get_task(key)["next_run_at"] == utc(at(99))
    assert store.enqueue_due(at(99), pause_detail=True) == []
    assert store.claim(at(100)) is None
    assert store.enqueue_due(at(100)) == []
