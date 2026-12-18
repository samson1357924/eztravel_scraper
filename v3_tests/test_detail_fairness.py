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


def test_rotated_partial_timeout_slices_preserve_calendar_coverage(tmp_path, monkeypatch):
    from backend.history import calendar_rows

    migrate(tmp_path / "monitor.sqlite3")
    state = SimpleNamespace(seconds=0, now=NOW, stop=None)
    monkeypatch.setattr(
        "backend.worker.time", SimpleNamespace(monotonic=lambda: state.seconds)
    )

    class Rotating(DetailProvider):
        def fetch(self, spec, day, source, now):
            if state.stop:
                raise StopQuery(state.stop, 0)
            state.seconds += 150
            return dict(
                status="price",
                price_minor=10000 + (day - NOW.date()).days * 100,
                complete=True,
                verified=False,
                observed_at=now,
                requests=1,
            )

    spec = TaskSpec(
        name="rotated",
        origin="TPE",
        destination="KIX",
        start_date=NOW.date(),
        end_date=NOW.date() + 3 * DAY,
        sources=["Ct"],
    )
    worker = Worker(tmp_path, now=lambda: state.now, provider_factory=Rotating)
    task_id = worker.store.create_task(spec, NOW)["id"]

    for hour in range(2):
        state.seconds = 0
        state.now = NOW + timedelta(hours=hour)
        worker = Worker(tmp_path, now=lambda: state.now, provider_factory=Rotating)
        result = worker.tick()
        assert (result["status"], result["error"]) == ("partial", "timeout")
        assert result["completed"] == 2
        assert result["planned"] == 4

    rows = calendar_rows(worker.store, task_id, NOW.date(), NOW.date() + 3 * DAY)
    assert [(r["departure_date"], r["status"], r["price_minor"]) for r in rows] == [
        ((NOW.date() + i * DAY).isoformat(), "price", 10000 + i * 100)
        for i in range(4)
    ]

    # A later non-timeout incomplete run still masks uncollected dates as missing.
    state.seconds = 0
    state.stop = "budget"
    state.now = NOW + timedelta(hours=2)
    worker = Worker(tmp_path, now=lambda: state.now, provider_factory=Rotating)
    failed = worker.tick()
    assert (failed["status"], failed["error"]) == ("failed", "budget")
    masked = calendar_rows(worker.store, task_id, NOW.date(), NOW.date() + 3 * DAY)
    assert [r["status"] for r in masked] == ["missing"] * 4


@pytest.mark.parametrize(
    "outcome,expected_status",
    [
        (dict(status="sold_out", complete=True), "empty"),
        (dict(status="price", price_minor=5500, complete=True), "succeeded"),
        (dict(status="error", complete=False), "failed"),
    ],
)
def test_completed_run_crossing_deadline_at_exit_is_not_timeout(
    tmp_path, monkeypatch, outcome, expected_status
):
    migrate(tmp_path / "monitor.sqlite3")
    state = SimpleNamespace(seconds=0)
    monkeypatch.setattr(
        "backend.worker.time", SimpleNamespace(monotonic=lambda: state.seconds)
    )

    class OnTimeThenExpire(DetailProvider):
        def fetch(self, spec, day, source, now):
            state.seconds += 300  # Reaches deadline right as the only pair completes.
            return dict(verified=False, observed_at=now, requests=1, **outcome)

    spec = TaskSpec(
        name="one-pair",
        origin="TPE",
        destination="KIX",
        rolling_days=1,
        sources=["Ct"],
    )
    worker = Worker(tmp_path, now=lambda: NOW, provider_factory=OnTimeThenExpire)
    worker.store.create_task(spec, NOW)
    result = worker.tick()
    assert result["completed"] == result["planned"] == 1
    assert result["status"] == expected_status
    assert result["error"] is None


def test_detail_progress_check_constraint_and_defensive_cursor(tmp_path, monkeypatch):
    import sqlite3
    from backend.store import Store

    db_path = tmp_path / "monitor.sqlite3"
    migrate(db_path)
    store = Store(db_path)
    task_id = store.create_task(
        TaskSpec(name="check", origin="TPE", destination="KIX", rolling_days=2), NOW
    )["id"]

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        for bad_version, bad_pair in [
            (0, 0),
            (-1, 0),
            ("bad", 0),
            (1.5, 0),
            (1, -1),
            (1, "bad"),
            (1, 1.5),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO detail_progress(task_id, task_version, next_pair) VALUES (?, ?, ?)",
                    (task_id, bad_version, bad_pair),
                )
        conn.execute(
            "INSERT INTO detail_progress(task_id, task_version, next_pair) VALUES (?, ?, ?)",
            (task_id, 1, 2),
        )
    assert store.detail_cursor(task_id, 1) == 2

    # Unconstrained legacy/corrupt table rows and non-int scalars fall back to 0.
    raw_db = tmp_path / "corrupt.sqlite3"
    migrate(raw_db)
    with sqlite3.connect(raw_db) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE detail_progress")
        conn.execute(
            "CREATE TABLE detail_progress (task_id TEXT PRIMARY KEY, task_version INTEGER NOT NULL, next_pair INTEGER NOT NULL)"
        )
        for bad_pair in (-5, 0, "bad", 1.5):
            conn.execute("DELETE FROM detail_progress")
            conn.execute(
                "INSERT INTO detail_progress VALUES (?, ?, ?)", (task_id, 1, bad_pair)
            )
            conn.commit()
            assert Store(raw_db).detail_cursor(task_id, 1) == 0

    monkeypatch.setattr(
        "sqlalchemy.engine.base.Connection.scalar", lambda self, *a, **kw: True
    )
    assert store.detail_cursor(task_id, 1) == 0


def test_rotated_partial_runs_evaluate_slice_alerts_without_range_lowest(tmp_path):
    from backend.alerts import evaluate_run
    from backend.store import Store

    migrate(tmp_path / "monitor.sqlite3")
    store = Store(tmp_path / "monitor.sqlite3")
    spec = TaskSpec(
        name="alerts",
        origin="TPE",
        destination="KIX",
        start_date=NOW.date(),
        end_date=NOW.date() + DAY,
        sources=["Ct"],
        target_price_minor=10000,
        history_low=True,
        range_lowest=True,
        daily_summary=True,
        notify_first=True,
    )
    task_id = store.create_task(spec, NOW)["id"]

    # Round 1 (partial/timeout): Day 0 = 9000 -> target + summary + first, NO range_lowest.
    r1 = store.enqueue(task_id, NOW)["id"]
    store.claim(NOW)
    store.record_price(r1, NOW.date(), "Ct", NOW, "price", 9000)
    store.finish(r1, "partial", NOW, completed=1, requests=1, error="timeout")
    events1 = evaluate_run(store, r1, NOW, {"line"})
    assert len(events1) == 1
    reasons1 = set(events1[0]["payload"]["reasons"])
    assert {"target", "summary", "first"} <= reasons1
    assert "range_lowest" not in reasons1

    # Round 2 (partial/timeout, same task-local day): Day 1 = 8000 -> target, NO range_lowest, NO duplicate summary.
    t2 = NOW + timedelta(minutes=30)
    r2 = store.enqueue(task_id, t2)["id"]
    store.claim(t2)
    store.record_price(r2, NOW.date() + DAY, "Ct", t2, "price", 8000)
    store.finish(r2, "partial", t2, completed=1, requests=1, error="timeout")
    events2 = evaluate_run(store, r2, t2, {"line"})
    assert len(events2) == 1
    reasons2 = set(events2[0]["payload"]["reasons"])
    assert "target" in reasons2
    assert "range_lowest" not in reasons2
    assert "summary" not in reasons2

    # Round 3 (partial/timeout): Day 0 drops to 7000 -> history_low + target, NO range_lowest.
    t3 = NOW + timedelta(hours=1)
    r3 = store.enqueue(task_id, t3)["id"]
    store.claim(t3)
    store.record_price(r3, NOW.date(), "Ct", t3, "price", 7000)
    store.finish(r3, "partial", t3, completed=1, requests=1, error="timeout")
    events3 = evaluate_run(store, r3, t3, {"line"})
    assert len(events3) == 1
    reasons3 = set(events3[0]["payload"]["reasons"])
    assert {"history_low", "target"} <= reasons3
    assert "range_lowest" not in reasons3
