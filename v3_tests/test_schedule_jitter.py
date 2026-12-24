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
    assert store.enqueue_due(at(800)) == []
    assert store.get_task(key)["next_run_at"] == utc(at(900))
    assert store.enqueue_due(at(1300)) == []
    assert store.get_task(key)["next_run_at"] == utc(at(1800))


def test_zero_width_keeps_nominal_even_with_poll_lag(store):
    key = schedule(store, SPEC.model_copy(update={"schedule_jitter_ratio": 0}))
    assert store.enqueue_due(at(1799)) == []
    assert len(store.enqueue_due(at(1802))) == 1
    assert store.get_task(key)["next_run_at"] == utc(at(3600))


def test_poll_grace_only_for_already_sampled_slot(store):
    key = schedule(store)
    store.schedule_jitter.sampler = SlotSampler(lambda a, b: b)
    assert store.enqueue_due(at(1800)) == []
    (run,) = store.enqueue_due(at(1845.1))
    store.cancel(run["id"], at(1845.1))
    assert store.enqueue_due(at(3600)) == []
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
