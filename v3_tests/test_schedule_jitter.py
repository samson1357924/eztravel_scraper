"""Offline worker scheduling with a deterministic clock and offset stream."""

from datetime import UTC, datetime, timedelta

import pytest

from backend.contracts import PromotionWindow, TaskSpec
from backend.store import Store, migrate, utc
from timing_policy import SlotSampler


def at(seconds):
    return datetime(2028, 2, 29, 15, 30, tzinfo=UTC) + timedelta(seconds=seconds)


SPEC = TaskSpec(
    name="jitter", origin="TPE", destination="KIX", rolling_days=2,
    interval_minutes=30, schedule_jitter_enabled=True,
)


@pytest.fixture
def store(tmp_path):
    migrate(tmp_path / "db")
    return Store(tmp_path / "db")


def schedule(store, spec=SPEC):
    key = store.create_task(spec, at(0))["id"]
    (initial,) = store.enqueue_due(at(0))
    store.cancel(initial["id"], at(0))
    assert store.get_task(key)["next_run_at"] == utc(at(1800))
    return key


def test_midnight_extremes_no_drift_one_draw_and_wake(store):
    key = schedule(store)
    offsets = iter([45, -45, 45])
    calls = []

    def draw(a, b):
        calls.append((a, b))
        return next(offsets)

    jitter = store.schedule_jitter
    jitter.sampler = SlotSampler(draw)
    for n, offset in enumerate([45, -45, 45], start=1):
        due = n * 1800
        target = due + offset
        for before in [due - 60, target - 1]:
            assert store.enqueue_due(at(before)) == []
            assert store.get_task(key)["next_run_at"] == utc(at(due))
        assert jitter.wait_seconds(at(target - 1), 5) == 1
        assert jitter.wait_seconds(at(target), 5) == 0
        (run,) = store.enqueue_due(at(target))
        store.cancel(run["id"], at(target))
        assert not jitter.slots
        assert store.get_task(key)["next_run_at"] == utc(at(due + 1800))
    assert calls == [(-45, 45)] * 3


def test_early_enqueue_restart_is_idempotent(store):
    key = schedule(store)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    (early,) = store.enqueue_due(at(1755))
    store.cancel(early["id"], at(1755))
    restarted = Store(store.path)
    assert restarted.enqueue_due(at(1800)) == []
    assert restarted.get_task(key)["next_run_at"] == utc(at(3600))


def test_restart_in_delayed_window_can_redraw(store):
    schedule(store)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1810)) == []
    restarted = Store(store.path)
    restarted.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    assert len(restarted.enqueue_due(at(1811))) == 1


@pytest.mark.parametrize("missed", [1, 12345])
def test_restart_skips_expired_but_finds_next_early_window(store, missed):
    key = schedule(store)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    assert store.enqueue_due(at(missed * 1800 + 46)) == []
    next_slot = (missed + 1) * 1800
    assert store.get_task(key)["next_run_at"] == utc(at(next_slot))
    assert len(store.enqueue_due(at(next_slot - 45))) == 1


def test_disable_drops_pending_draw_and_manual_does_not_advance(store):
    key = schedule(store)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1755)) == []
    manual = store.enqueue(key, at(1770))
    store.cancel(manual["id"], at(1770))
    off = SPEC.model_copy(update={"schedule_jitter_enabled": False})
    store.update_task(key, off, 1, at(1780))
    assert store.enqueue_due(at(1799)) == []
    assert not store.schedule_jitter.slots
    assert len(store.enqueue_due(at(1800))) == 1


def test_paused_and_custom_cap(store):
    key = schedule(store, SPEC.model_copy(update={"schedule_jitter_max_seconds": 3}))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    assert store.enqueue_due(at(1796)) == []
    assert store.enqueue_due(at(1797), pause_detail=True) == []
    assert store.get_task(key)["next_run_at"] == utc(at(3600))


def test_promotion_never_early_before_start_and_missed_window_restores_normal(store):
    window = PromotionWindow(
        start_at=at(600), end_at=at(1200), timezone="Asia/Taipei", interval_minutes=5
    )
    spec = SPEC.model_copy(update={"promotion": window})
    key = store.create_task(spec, at(0))["id"]
    (initial,) = store.enqueue_due(at(0))
    store.cancel(initial["id"], at(0))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    assert store.enqueue_due(at(595)) == []
    store = Store(store.path)  # A restart loses the observed in-memory draw.
    assert store.enqueue_due(at(800)) == []
    assert store.get_task(key)["next_run_at"] == utc(at(900))
    assert store.enqueue_due(at(1300)) == []
    assert store.get_task(key)["next_run_at"] == utc(at(1800))


def test_zero_width_keeps_nominal_even_with_poll_lag(store):
    key = schedule(store, SPEC.model_copy(update={"schedule_jitter_ratio": 0}))
    assert store.enqueue_due(at(1799)) == []
    assert len(store.enqueue_due(at(1802))) == 1
    assert store.get_task(key)["next_run_at"] == utc(at(3600))


def test_poll_lag_only_for_already_sampled_slot_before_restart(store):
    key = schedule(store)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1800)) == []
    (run,) = store.enqueue_due(at(1845.1))
    store.cancel(run["id"], at(1845.1))
    assert store.enqueue_due(at(3600)) == []
    store = Store(store.path)
    assert store.enqueue_due(at(3651)) == []
    assert store.get_task(key)["next_run_at"] == utc(at(5400))


def test_delayed_tasks_do_not_block_ordinary_due_batch(store):
    for _ in range(100):
        store.create_task(SPEC, at(0))
    assert len(store.enqueue_due(at(0))) == 100
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    ordinary = SPEC.model_copy(update={"schedule_jitter_enabled": False})
    key = store.create_task(ordinary, at(1801))["id"]
    (run,) = store.enqueue_due(at(1801))
    assert run["task_id"] == key
    assert len(store.schedule_jitter.slots) == 100


def seed_batch(store, count):
    from backend.schema import monitor_tasks

    with store.write() as conn:
        conn.execute(monitor_tasks.insert(), [
            dict(id=str(i), version=1, created_at=utc(at(0)), updated_at=utc(at(0)),
                 next_run_at=utc(at(1800)), spec=SPEC.model_dump(mode="json"))
            for i in range(count)
        ])


@pytest.mark.parametrize("count", [100, 101, 200, 301])
def test_busy_batch_preserves_each_observed_nominal_once(store, count):
    seed_batch(store, count)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: 0)
    seen = set()
    for batch in range((count + 99) // 100):
        runs = store.enqueue_due(at(1800 + batch * 51))
        assert len(runs) == min(100, count - len(seen))
        assert seen.isdisjoint(run["task_id"] for run in runs)
        seen.update(run["task_id"] for run in runs)
    assert len(seen) == count
    restarted = Store(store.path)
    assert restarted.enqueue_due(at(2100)) == []
    assert {row["next_run_at"] for row in restarted.list_tasks(limit=500)} == {utc(at(3600))}


@pytest.mark.parametrize("busy", [51, 300])
def test_worker_busy_during_sampled_window(tmp_path, busy):
    from backend.worker import Worker
    from v3_tests.test_worker_run import Channels

    now = at(1800)

    class Provider:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def fetch(self, spec, day, source, clock):
            nonlocal now
            if spec.name == "blocker":
                now = at(1800 + busy)
            return dict(status="sold_out", price_minor=None, complete=True, verified=False,
                        observed_at=now, requests=0)

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path, channels=Channels(), provider_factory=Provider, now=lambda: now)
    key = schedule(worker.store)
    worker.store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    blocker = worker.store.create_task(SPEC.model_copy(update={"name": "blocker"}), now)
    assert worker.tick()["task_id"] == blocker["id"]
    assert now == at(1800 + busy)
    assert worker.tick()["task_id"] == key
    assert worker.store.get_task(key)["next_run_at"] == utc(at(3600))
    assert worker.tick() is None


@pytest.mark.parametrize("minutes,late", [(5, 8), (30, 46)])
@pytest.mark.parametrize("reenable", [True, False])
def test_late_first_poll_is_immediate_and_anchored(store, minutes, late, reenable):
    spec = SPEC.model_copy(update={"interval_minutes": minutes})
    if reenable:
        key = store.create_task(spec.model_copy(update={"enabled": False}), at(-1))["id"]
        store.update_task(key, spec, 1, at(0))
    else:
        key = store.create_task(spec, at(0))["id"]
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: pytest.fail("unexpected draw"))
    (run,) = store.enqueue_due(at(late))
    assert run["task_id"] == key
    assert store.get_task(key)["next_run_at"] == utc(at(minutes * 60))


@pytest.mark.parametrize("now", [1800, 1800.5, 1801])
def test_promotion_coalescing_advances_from_reserved_normal(store, now):
    window = PromotionWindow(
        start_at=at(1799), end_at=at(1801), timezone="Asia/Taipei", interval_minutes=5
    )
    key = store.create_task(SPEC.model_copy(update={"promotion": window}), at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1799)) == []
    (run,) = store.enqueue_due(at(now))
    assert run["task_id"] == key
    assert store.get_task(key)["next_run_at"] == utc(at(3600))


@pytest.mark.parametrize("calendar", [True, False])
@pytest.mark.parametrize("disable", [False, True])
def test_extreme_draws_respect_spacing_after_restart(store, calendar, disable):
    minutes = 60 if calendar else 5
    seconds = minutes * 60
    spec = SPEC.model_copy(update={
        "interval_minutes": minutes,
        "mode": "calendar" if calendar else "detail",
        "sources": ["EzTravel"],
        "schedule_jitter_ratio": 0.25, "schedule_jitter_max_seconds": 3600,
    })
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(0))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    delayed = seconds * 1.25
    (late,) = store.enqueue_due(at(delayed))
    store.cancel(late["id"], at(delayed))
    if disable:
        store.update_task(key, spec.model_copy(update={"schedule_jitter_enabled": False}), 1, at(delayed))
    restarted = Store(store.path)
    restarted.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    assert restarted.enqueue_due(at(seconds * 1.75)) == []
    assert restarted.enqueue_due(at(seconds * 2)) == []
    (safe,) = restarted.enqueue_due(at(delayed + seconds))
    assert safe["task_id"] == key
    if not disable:
        assert restarted.get_task(key)["next_run_at"] == utc(at(seconds * 3))


def test_future_jitter_scan_is_bounded_and_fair(store, monkeypatch):
    seed_batch(store, 301)
    validate = TaskSpec.model_validate_json
    validations = []

    def count(spec):
        validations.append(True)
        return validate(spec)

    monkeypatch.setattr(TaskSpec, "model_validate_json", staticmethod(count))
    jitter = store.schedule_jitter
    jitter.sampler = SlotSampler(lambda a, b: a)
    for batch in range(1, 5):
        assert store.enqueue_due(at(batch * 5)) == []
        assert len(jitter.slots) == len(validations) == min(batch * 100, 301)
    assert store.enqueue_due(at(30)) == []
    assert len(validations) == 301
    for batch in range(4):
        runs = store.enqueue_due(at(1755 + batch))
        assert len(runs) == min(100, 301 - batch * 100)
    assert all(slot.due == at(3600) for slot in jitter.slots.values())


def test_early_batch_overflow_survives_a_busy_tick(store):
    seed_batch(store, 200)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    first = store.enqueue_due(at(1755))
    second = store.enqueue_due(at(1851))
    assert len(first) == len(second) == 100
    assert len({run["task_id"] for run in first + second}) == 200


def test_late_initial_keeps_stop_and_departure_checks(store):
    fixed = SPEC.model_copy(update={
        "rolling_days": None, "start_date": at(0).date(), "end_date": at(0).date(),
    })
    expired = store.create_task(fixed, at(1798))["id"]
    paused = store.create_task(SPEC, at(1798))["id"]
    assert store.enqueue_due(at(1844), pause_detail=True) == []
    assert store.get_task(expired)["next_run_at"] is None
    assert store.get_task(paused)["next_run_at"] == utc(at(3598))
    assert store.enqueue_due(at(1845)) == []


def test_busy_worker_and_rollback_do_not_replay_missed_slots(store):
    key = schedule(store)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1800)) == []
    assert store.enqueue_due(at(1000)) == []
    assert store.enqueue_due(at(3600)) == []
    (run,) = store.enqueue_due(at(3645))
    assert run["task_id"] == key
    assert store.get_task(key)["next_run_at"] == utc(at(5400))
    store.cancel(run["id"], at(3645))
    assert Store(store.path).enqueue_due(at(1800)) == []


@pytest.mark.parametrize("started", [290, 3890])
def test_minimum_spacing_survives_a_delayed_claim_and_restart(store, started):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(started))["id"] == first["id"]
    store.finish(first["id"], "failed", at(started + 1))
    store = Store(store.path)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: a)
    assert store.enqueue_due(at(started + 10)) == []
    assert store.enqueue_due(at(started + 299)) == []
    (safe,) = store.enqueue_due(at(started + 300))
    assert store.claim(at(started + 300))["id"] == safe["id"]
    assert store.get_task(key)["next_run_at"] == utc(at(started + 310))


@pytest.mark.parametrize("restart", [False, True])
def test_spacing_crossing_next_nominal_does_not_wait_for_another_draw(store, restart):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(301))["id"] == first["id"]
    store.finish(first["id"], "failed", at(302))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(303)) == []
    if restart:
        store = Store(store.path)
        store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(600)) == []
    (safe,) = store.enqueue_due(at(601))
    assert safe["task_id"] == key
    assert store.get_task(key)["next_run_at"] == utc(at(900))


def test_rollback_after_automatic_enqueue_never_starts_early(store):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    store.create_task(spec, at(0))
    (initial,) = store.enqueue_due(at(0))
    assert store.claim(at(0))["id"] == initial["id"]
    store.finish(initial["id"], "failed", at(1))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: 0)
    (second,) = store.enqueue_due(at(300))
    assert store.claim(at(30)) is None
    assert store.claim(at(300))["id"] == second["id"]


@pytest.mark.parametrize("late,next_slot", [(800, 900), (1300, 1800), (1800, 3600), (3650, 5400)])
def test_initial_after_a_long_outage_consumes_due_rounds_once(store, late, next_slot):
    window = PromotionWindow(
        start_at=at(600), end_at=at(1200), timezone="Asia/Taipei", interval_minutes=5
    )
    key = store.create_task(SPEC.model_copy(update={"promotion": window}), at(0))["id"]
    (initial,) = store.enqueue_due(at(late))
    store.cancel(initial["id"], at(late))
    assert store.get_task(key)["next_run_at"] == utc(at(next_slot))
    assert store.enqueue_due(at(late)) == []


@pytest.mark.parametrize("started,lag", [(350, 0), (350, 1), (350, 5), (3950, 5)])
def test_late_spacing_wake_consumes_crossed_nominals_once(store, started, lag):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(started))["id"] == first["id"]
    store.finish(first["id"], "failed", at(started + 1))
    store = Store(store.path)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: 0)
    assert store.enqueue_due(at(started + 50)) == []
    assert store.schedule_jitter.slots[key].target == at(started + 300)
    assert store.enqueue_due(at(started + 299)) == []
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: pytest.fail("second draw"))
    wake = at(started + 300 + lag)
    (safe,) = store.enqueue_due(wake)
    assert safe["task_id"] == key
    assert store.get_task(key)["next_run_at"] == utc(at(started + 550))
    store.cancel(safe["id"], wake)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: 0)
    assert store.enqueue_due(wake) == []


@pytest.mark.parametrize("scenario", ["pause", "restart", "expired"])
def test_late_spacing_wake_does_not_replay_missed_slots(store, scenario):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(350))["id"] == first["id"]
    store.finish(first["id"], "failed", at(351))
    assert store.enqueue_due(at(400)) == []
    if scenario == "restart":
        store = Store(store.path)
    expired = scenario == "expired"
    wake = at(950 if expired else 651)
    assert store.enqueue_due(wake, pause_detail=scenario == "pause") == []
    assert store.get_task(key)["next_run_at"] == utc(at(1200 if expired else 900))
    assert store.enqueue_due(wake) == []


def test_spacing_wake_after_promotion_end_consumes_reserved_normal_once(store):
    window = PromotionWindow(
        start_at=at(1799), end_at=at(1801), timezone="Asia/Taipei", interval_minutes=5
    )
    key = store.create_task(SPEC.model_copy(update={"promotion": window}), at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(1502))["id"] == first["id"]
    store.finish(first["id"], "failed", at(1503))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1799)) == []
    assert store.schedule_jitter.slots[key].target == at(1802)
    (safe,) = store.enqueue_due(at(1803))
    assert safe["task_id"] == key
    assert store.get_task(key)["next_run_at"] == utc(at(3600))


@pytest.mark.parametrize("started,wake", [(299, 601), (299, 609), (292.5, 601)])
def test_known_spacing_target_inside_next_window_is_not_redrawn(store, started, wake):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(started))["id"] == first["id"]
    store.finish(first["id"], "failed", at(started + 1))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(349)) == []
    assert store.schedule_jitter.slots[key].target == at(started + 300)
    (safe,) = store.enqueue_due(at(wake))
    assert safe["task_id"] == key
    assert store.get_task(key)["next_run_at"] == utc(at(900))


def test_spacing_target_before_next_window_keeps_normal_draw(store):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(292))["id"] == first["id"]
    store.finish(first["id"], "failed", at(293))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(349)) == []
    assert store.schedule_jitter.slots[key].target == at(592)
    assert store.enqueue_due(at(601)) == []
    (safe,) = store.enqueue_due(at(607.5))
    assert safe["task_id"] == key


def test_rename_during_known_spacing_wait_preserves_late_wake(store):
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(350))["id"] == first["id"]
    store.finish(first["id"], "failed", at(351))
    store = Store(store.path)
    assert store.enqueue_due(at(400)) == []
    assert store.schedule_jitter.slots[key].target == at(650)
    Store(store.path).update_task(key, spec.model_copy(update={"name": "edited"}), 1, at(649))
    (safe,) = store.enqueue_due(at(651))
    assert safe["task_version"] == 2
    assert store.get_task(key)["next_run_at"] == utc(at(900))


@pytest.mark.parametrize("started", [1, 1502])
def test_promotion_coalescing_survives_rename(store, started):
    window = PromotionWindow(
        start_at=at(1799), end_at=at(1801), timezone="Asia/Taipei", interval_minutes=5
    )
    spec = SPEC.model_copy(update={"promotion": window})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    assert store.claim(at(started))["id"] == first["id"]
    store.finish(first["id"], "failed", at(started + 1))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1799)) == []
    Store(store.path).update_task(key, spec.model_copy(update={"name": "edited"}), 1, at(1799.5))
    (safe,) = store.enqueue_due(at(1803))
    assert safe["task_version"] == 2
    assert store.get_task(key)["next_run_at"] == utc(at(3600))


def test_removing_promotion_invalidates_coalesced_wake(store):
    window = PromotionWindow(
        start_at=at(1799), end_at=at(1801), timezone="Asia/Taipei", interval_minutes=5
    )
    spec = SPEC.model_copy(update={"promotion": window})
    key = store.create_task(spec, at(0))["id"]
    (first,) = store.enqueue_due(at(0))
    store.cancel(first["id"], at(1))
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1799)) == []
    Store(store.path).update_task(key, spec.model_copy(update={"promotion": None}), 1, at(1799.5))
    assert store.enqueue_due(at(1803)) == []
    (run,) = store.enqueue_due(at(1845))
    assert run["task_version"] == 2
