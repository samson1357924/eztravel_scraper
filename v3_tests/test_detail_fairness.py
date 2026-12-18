"""Exercise the real queue, durable cursor and deadline with no provider I/O."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.contracts import TaskSpec
from backend.detail import DetailProvider, StopQuery
from backend.store import migrate
from backend.worker import Worker

NOW = datetime(2027, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def simulation(tmp_path, monkeypatch):
    migrate(tmp_path / "monitor.sqlite3")
    state = SimpleNamespace(seconds=0, now=NOW, calls=[], stop=None, delay=10)
    monkeypatch.setattr(
        "backend.worker.time", SimpleNamespace(monotonic=lambda: state.seconds)
    )

    class Slow(DetailProvider):
        def fetch(self, spec, day, source, now):
            assert self.deadline > state.seconds
            state.calls.append((spec.name, day, source))
            state.seconds += state.delay
            if state.stop:
                raise StopQuery(state.stop, int(state.stop == "rate_limited"))
            return dict(
                status="sold_out",
                complete=True,
                verified=False,
                observed_at=now,
                requests=1,
            )

    state.restart = lambda: Worker(
        tmp_path, now=lambda: state.now, provider_factory=Slow
    )
    return state


def test_slow_competing_tasks_cover_62_days_after_restarts(simulation):
    sim = simulation
    worker = sim.restart()
    names = ("first", "second")
    for name in names:
        spec = TaskSpec(name=name, origin="TPE", destination="KIX", rolling_days=62)
        worker.store.create_task(spec, NOW)
    for hour in range(5):
        sim.now = NOW + timedelta(hours=hour)
        for _ in names:
            worker = sim.restart()
            result = worker.tick()
            assert (result["status"], result["error"]) == ("partial", "timeout")
            assert result["completed"] == result["requests"] == 30
            assert result["planned"] == 124
        assert worker.tick() is None  # Never schedule catch-up rounds.
    pairs = [
        (NOW.date() + i * DAY, source) for i in range(62) for source in spec.sources
    ]
    for name in names:
        actual = [(d, s) for n, d, s in sim.calls if n == name]
        assert actual == pairs + pairs[:26]


@pytest.mark.parametrize("reason", ["budget", "rate_limited", "config", "provider"])
def test_zero_progress_stop_preserves_reason_and_cursor(simulation, reason):
    sim = simulation
    sim.delay = 300
    store = sim.restart().store
    spec = TaskSpec(name="trip", origin="TPE", destination="KIX", rolling_days=2)
    key = store.create_task(spec, NOW)["id"]
    assert sim.restart().tick()["completed"] == 1
    sim.stop = reason
    sim.now += DAY
    result = sim.restart().tick()
    assert result["error"] == reason
    assert result["requests"] == int(reason == "rate_limited")
    assert result["completed"] == 0
    sim.stop = None
    for _ in range(3):
        sim.now += DAY
        assert sim.restart().tick()["completed"] == 1
    assert [(d, s) for _, d, s in sim.calls] == [
        (NOW.date(), "Ct"),
        (NOW.date() + DAY, "EzTravel"),
        (NOW.date() + 2 * DAY, "EzTravel"),
        (NOW.date() + 4 * DAY, "Ct"),
        (NOW.date() + 5 * DAY, "EzTravel"),
    ]
    sim.now += DAY
    assert sim.restart().tick()["completed"] == 1
    assert store.detail_cursor(key, 1) == 1
    store.update_task(key, spec, 1, sim.now)
    sim.now += DAY
    assert sim.restart().tick()["completed"] == 1
    assert sim.calls[-1] == ("trip", sim.now.date(), "Ct")


def test_crash_before_progress_then_cancel_and_clip_fixed_window(simulation):
    sim = simulation
    store = sim.restart().store
    spec = TaskSpec(
        name="trip",
        origin="TPE",
        destination="KIX",
        start_date=NOW.date(),
        end_date=NOW.date() + 2 * DAY,
    )
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    for day, source in [
        (NOW.date(), "Ct"),
        (NOW.date(), "EzTravel"),
        (NOW.date() + DAY, "Ct"),
    ]:
        store.record_price(rid, day, source, NOW, "sold_out")
    sim.now += DAY
    worker = sim.restart()
    with worker.store.worker_lock(sim.now):
        assert worker.store.get_run(rid)["status"] == "interrupted"
        queued = store.enqueue(key, sim.now)
        store.cancel(queued["id"], sim.now)
        result = worker.tick()
    assert result["status"] == "empty"
    assert result["completed"] == result["planned"] == 4
    assert sim.calls[0] == ("trip", sim.now.date(), "EzTravel")
    assert sim.calls[-1] == ("trip", sim.now.date(), "Ct")
