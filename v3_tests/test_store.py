from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
import pytest
from sqlalchemy import event, inspect
from sqlalchemy.exc import OperationalError

from backend.contracts import TaskSpec
from backend.schema import metadata
from backend.store import Conflict, NotFound, Store, migrate, utc

NOW = datetime(2026, 10, 8, 12, tzinfo=UTC)
DAY = NOW.date()
LATER = NOW + timedelta(hours=1)
SPEC = TaskSpec(
    name="trip", origin="TPE", destination="NRT", rolling_days=2, target_price_minor=500
)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    return Store(path)


def test_upgrade_rolls_back_ddl_and_preserves_data(tmp_path):
    path = tmp_path / "private" / "db"
    migrate(path, "0001")
    assert path.stat().st_mode & 0o777 == 0o600
    db = Store(path)
    task = db.create_task(SPEC, NOW)
    with db.write() as conn:
        conn.exec_driver_sql("CREATE TABLE deliveries (id INTEGER)")
    with pytest.raises(OperationalError):
        migrate(path)
    with db.write() as conn:
        assert "notification_events" not in inspect(conn).get_table_names()
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == "0001"
        )
        conn.exec_driver_sql("DROP TABLE deliveries")
    migrate(path)
    migrate(path)
    with db.engine.connect() as conn:
        assert not compare_metadata(MigrationContext.configure(conn), metadata)
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 3000
    assert db.get_task(task["id"]) == task


def test_permissions_and_missing_file(tmp_path):
    path = tmp_path / "shared" / "db"
    with pytest.raises(ValueError):
        Store(path)
    path.parent.mkdir()
    path.parent.chmod(0o755)
    with pytest.raises(PermissionError):
        migrate(path)
    assert not path.exists()


def test_optimistic_updates_snapshot_and_cancellation(store):
    task_id = store.create_task(SPEC, NOW)["id"]
    run = store.enqueue(task_id, NOW)
    updated = store.update_task(
        task_id,
        SPEC.model_copy(update={"destination": "KIX", "enabled": False}),
        1,
        LATER,
    )
    assert updated["version"] == 2 and updated["next_run_at"] is None
    with pytest.raises(Conflict):
        store.update_task(task_id, SPEC, 1, LATER)
    with pytest.raises(Conflict):
        store.delete_task(task_id, 2)
    assert store.enqueue_due(LATER) == []
    claim = store.claim(LATER)
    assert claim["snapshot"]["destination"] == "NRT" and claim["task_version"] == 1
    assert store.cancel(run["id"], LATER)["cancel_requested"]
    assert store.finish(run["id"], "succeeded", LATER)["status"] == "cancelled"
    with pytest.raises(Conflict):
        store.finish(run["id"], "succeeded", LATER)
    queued = store.enqueue(task_id, LATER)
    assert queued["snapshot"]["destination"] == "KIX"
    assert store.cancel(queued["id"], LATER)["status"] == "cancelled"
    store.delete_task(task_id, 2)
    assert store.list_tasks() == [] and store.claim(LATER) is None
    with pytest.raises(NotFound):
        store.get_task(task_id)
    assert len(store.list_runs(task_id)) == 2


def test_concurrent_api_and_worker(store):
    key = store.create_task(SPEC, NOW)["id"]

    def schedule(i):
        db = Store(store.path)
        assert db.get_task(key)["version"] == 1
        return db.enqueue_due(LATER) if i % 2 else [db.enqueue(key, LATER)]

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(schedule, range(12)))
        assert len({r["id"] for result in results for r in result}) == 1
        assert store.health()["queue_depth"] == 1
        assert store.get_task(key)["next_run_at"] == utc(LATER + timedelta(hours=1))
        claimed = list(pool.map(lambda _: Store(store.path).claim(LATER), range(6)))
        assert sum(c is not None for c in claimed) == 1
    assert len(store.list_runs()) == 1


def test_lock_contention_reads_and_restart(store):
    key = store.create_task(SPEC, NOW)["id"]
    run = store.enqueue(key, NOW)
    other = Store(store.path)

    @event.listens_for(other.engine, "connect")
    def fast_timeout(connection, record):
        connection.execute("PRAGMA busy_timeout=10")

    with store.write():
        assert other.get_task(key)["version"] == 1
        with pytest.raises(OperationalError, match="locked"):
            other.claim(NOW)
    with store.worker_lock(NOW):
        store.claim(NOW)
        with pytest.raises(Conflict), other.worker_lock(NOW):
            pytest.fail("second worker acquired lock")
        store.progress(run["id"], completed=1, requests=1)
        with pytest.raises(ValueError):
            store.progress(run["id"], completed=0, requests=2)
        with pytest.raises(ValueError):
            store.finish(run["id"], "failed", NOW, error="arbitrary provider text")
        assert store.get_run(run["id"])["status"] == "running"
    with other.worker_lock(LATER):
        assert other.claim(LATER) is None
        assert other.health()["heartbeat_at"] == utc(LATER)
        assert other.get_run(run["id"])["status"] == "interrupted"
        assert other.get_run(run["id"])["completed"] == 1


def test_price_history_and_dimensions(store):
    key = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    row = store.record_price(rid, DAY, "Ct", NOW, "price", 600)
    assert store.record_price(rid, DAY, "Ct", NOW, "price", 600) == row
    with pytest.raises(Conflict):
        store.record_price(rid, DAY, "Ct", NOW, "price", 500)
    with pytest.raises(ValueError):
        store.record_price(rid, DAY, "EzTravel", NOW, "price", 600, currency="USD")
    with pytest.raises(ValueError):
        store.record_price(rid, DAY + timedelta(days=2), "EzTravel", NOW, "price", 600)
    for bad in (True, 0, -1, 1.1, None, 2**63):
        with pytest.raises(ValueError):
            store.record_price(rid, DAY, "EzTravel", NOW, "price", bad)
    for i, state in enumerate(("sold_out", "unknown", "error")):
        day = DAY + timedelta(days=i // 2)
        source = "EzTravel" if i != 1 else "Ct"
        if i == 1:
            day = DAY + timedelta(days=1)
        with pytest.raises(ValueError):
            store.record_price(rid, day, source, LATER, state, 100)
        assert store.record_price(rid, day, source, LATER, state)["price_minor"] is None
    store.finish(rid, "partial", LATER, completed=4, requests=4)
    assert store.list_prices(key, DAY, DAY, source="Ct") == [row]
    assert store.list_prices(key, destination="KIX") == []
    assert store.list_prices(key, mode="calendar") == []
    assert store.list_prices(key, currency="USD") == []
    assert store.list_prices(key, limit=1, offset=3) == [row]
    with pytest.raises(ValueError):
        store.list_prices(key, limit=0)


def test_event_and_per_channel_delivery_retry(store):
    key = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    obs = store.record_price(rid, DAY, "Ct", NOW, "price", 450)

    def queue(_):
        return store.queue_event(
            obs["id"],
            ["target", "history_low"],
            ["line", "email"],
            NOW,
            baseline_minor=600,
        )

    with pytest.raises(Conflict):
        queue(None)
    assert store.list_events(key) == []
    store.finish(rid, "partial", NOW, completed=1, requests=1)
    with ThreadPoolExecutor(3) as pool:
        events = list(pool.map(queue, range(3)))
    assert events[0] == events[1] == events[2]
    assert store.list_events(key) == events[:1]
    assert events[0]["payload"]["baseline_minor"] == 600
    email, line = store.list_deliveries(events[0]["id"])
    store.record_delivery(email["id"], "sent", NOW)
    store.record_delivery(line["id"], "retry", NOW, retry_at=LATER)
    for delivery in (email, line):
        with pytest.raises(Conflict):
            store.record_delivery(delivery["id"], "sent", NOW)
    assert Store(store.path).record_delivery(line["id"], "sent", LATER)["attempts"] == 2
    again = store.queue_event(obs["id"], ["rearm"], ["email"], LATER, generation=1)
    assert again["id"] != events[0]["id"]


@pytest.mark.parametrize("version", [None, True, 1.0, "1"])
def test_write_requires_exact_version(store, version):
    task = store.create_task(SPEC, NOW)
    with pytest.raises(Conflict):
        store.update_task(task["id"], SPEC, version, NOW)
    with pytest.raises(Conflict):
        store.delete_task(task["id"], version)
    assert store.get_task(task["id"]) == task


def test_cancel_cannot_consume_a_notification_key(store):
    task_id = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(task_id, NOW)["id"]
    store.claim(NOW)
    obs = store.record_price(rid, DAY, "Ct", NOW, "price", 450)
    store.cancel(rid, NOW)
    store.finish(rid, "succeeded", NOW)
    with pytest.raises(Conflict):
        store.queue_event(obs["id"], ["target"], ["line"], NOW)
    assert store.list_events(task_id) == []
