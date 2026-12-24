from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
import pytest
from sqlalchemy import event, inspect
from sqlalchemy.exc import OperationalError

from backend.contracts import TaskSpec
from backend.dto import Run, TaskListItem
from backend.schema import metadata
from backend.store import Conflict, FlightFilterConflict, NotFound, Store, migrate, utc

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
        assert other.get_task(key)["flight_filter_lock"] == "history"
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
    for rules, channels, baseline in [
        (["target"], ["line", "email"], 600),
        (["target", "history_low"], ["line"], 600),
        (["target", "history_low"], ["line", "email"], 601),
    ]:
        with pytest.raises(Conflict):
            store.queue_event(obs["id"], rules, channels, NOW, baseline_minor=baseline)
    email, line = store.list_deliveries(events[0]["id"])
    for invalid in (False, 0, "", NOW.replace(tzinfo=None), NOW):
        with pytest.raises(ValueError):
            store.record_delivery(line["id"], "retry", NOW, retry_at=invalid)
    store.record_delivery(email["id"], "sent", NOW)
    store.record_delivery(line["id"], "retry", NOW, retry_at=LATER)
    for delivery in (email, line):
        with pytest.raises(Conflict):
            store.record_delivery(delivery["id"], "sent", NOW)
    assert Store(store.path).record_delivery(line["id"], "sent", LATER)["attempts"] == 2
    assert queue(None) == events[0]
    assert {d["status"] for d in store.list_deliveries(events[0]["id"])} == {"sent"}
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


def test_invalid_copies_never_reach_storage(store):
    task = store.create_task(SPEC, NOW)
    invalid = SPEC.model_copy(update={"interval_minutes": 0})
    with pytest.raises(ValueError):
        store.create_task(invalid, NOW)
    with pytest.raises(ValueError):
        store.update_task(task["id"], invalid, 1, LATER)
    assert store.list_tasks() == [task]


def test_list_tasks_variants_keep_their_fields(store):
    store.create_task(SPEC, NOW)
    base = {"id", "version", "spec", "next_run_at", "initial_due_at", "created_at", "updated_at", "deleted"}
    (editable,) = store.list_tasks()
    assert set(editable) == base | {"flight_filter_lock", "custom_source_lock"}
    (latest,) = store.list_tasks(include_latest=True)
    assert set(latest) == set(editable) | {"latest_status"}
    (reporting,) = store.list_tasks(include_report_scope=True)
    assert set(reporting) == base | {"raw_scope_changed_at", "raw_initial_scope"}
    assert reporting["raw_scope_changed_at"] is None
    assert reporting["raw_initial_scope"] is None


def test_invalid_legacy_rows_do_not_starve_queue(store, caplog):
    from backend.schema import monitor_tasks, runs

    bad = store.create_task(SPEC, NOW)["id"]
    queued = store.enqueue(bad, NOW)["id"]
    healthy = store.create_task(SPEC, LATER)["id"]
    with store.write() as conn:
        conn.execute(
            monitor_tasks.update()
            .where(monitor_tasks.c.id == bad)
            .values(spec={"interval_minutes": 0})
        )
        conn.execute(runs.update().where(runs.c.id == queued).values(snapshot={}))
    assert [r["task_id"] for r in store.enqueue_due(LATER)] == [healthy]
    assert bad in caplog.text
    assert store.get_task(bad)["next_run_at"] is None
    assert store.claim(LATER)["task_id"] == healthy
    assert store.get_run(queued)["status"] == "config_error"
    assert store.update_task(bad, SPEC, 1, LATER)["next_run_at"] == utc(LATER)


@pytest.mark.parametrize(
    ("state", "complete", "expected"),
    [
        ("price", True, "succeeded"),
        ("sold_out", True, "empty"),
        ("price", False, "partial"),
        ("sold_out", False, "failed"),
        ("missing", True, "failed"),
    ],
)
def test_terminal_coverage(store, state, complete, expected):
    key = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    started = NOW + timedelta(days=1)
    assert store.claim(started)["planned"] == 2
    with pytest.raises(ValueError):
        store.record_price(rid, DAY, "Ct", started, "sold_out")
    for status in ("succeeded", "empty", "partial"):
        with pytest.raises(ValueError):
            store.finish(rid, status, started)
    for source in SPEC.sources:
        store.record_price(
            rid,
            started.date(),
            source,
            started,
            state,
            450 if state == "price" else None,
            complete=complete,
        )
    for status in ("succeeded", "empty", "partial"):
        with pytest.raises(ValueError):
            store.finish(rid, status, started, completed=1)
        if status != expected:
            with pytest.raises(ValueError):
                store.finish(rid, status, started, completed=2)
    assert store.unfinished_evaluations() == []
    assert store.get_run(rid)["completed"] == 0
    assert store.finish(rid, expected, started, completed=2)["status"] == expected


def test_full_progress_cannot_replace_missing_observations(store):
    key = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    store.record_price(rid, DAY, "Ct", NOW, "price", 450)
    for status in ("succeeded", "empty"):
        for completed in (1, 4):
            with pytest.raises(ValueError):
                store.finish(rid, status, NOW, completed=completed)
    for day in (DAY, DAY + timedelta(days=1)):
        store.record_price(rid, day, "EzTravel", NOW, "sold_out")
    store.record_price(rid, DAY + timedelta(days=1), "Ct", NOW, "sold_out")
    store.progress(rid, completed=4, requests=4)
    with pytest.raises(ValueError):
        store.finish(rid, "succeeded", NOW, error="timeout")
    assert store.finish(rid, "partial", NOW, error="timeout")["status"] == "partial"


def test_deleted_task_pending_evaluation_is_discarded(store, tmp_path):
    from backend.worker import Worker

    task = store.create_task(SPEC, NOW)
    rid = store.enqueue(task["id"], NOW)["id"]
    store.claim(NOW)
    obs = store.record_price(rid, DAY, "Ct", NOW, "price", 450)
    store.finish(rid, "partial", NOW, completed=1, requests=1)
    assert rid in store.unfinished_evaluations()
    store.delete_task(task["id"], task["version"])
    with pytest.raises(NotFound):
        store.queue_event(obs["id"], ["target"], ["line"], NOW)

    class Channels:
        def enabled(self):
            return ["line"]

    worker = object.__new__(Worker)
    worker.store, worker.channels, worker.now = store, Channels(), lambda: NOW
    worker.evaluate(rid)
    assert rid not in store.unfinished_evaluations()
    assert store.list_events(task["id"]) == []


@pytest.mark.parametrize("outcome", ["partial", "failed", "interrupted", "cancelled"])
def test_calendar_marks_uncollected_days_without_fabricating_observations(
    store, outcome
):
    from backend.history import calendar_rows

    key = store.create_task(SPEC, NOW)["id"]
    first = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    tomorrow = DAY + timedelta(days=1)
    for day in (DAY, tomorrow):
        for source in SPEC.sources:
            store.record_price(first, day, source, NOW, "price", 500)
    store.finish(first, "succeeded", NOW, completed=4)

    # One day expired before claim. The first date must keep its original price.
    later = NOW + timedelta(days=1)
    second = store.enqueue(key, LATER)["id"]
    assert store.claim(later)["planned"] == 2
    if outcome == "partial":
        store.record_price(second, tomorrow, "Ct", later, "sold_out")
        store.finish(second, outcome, later, completed=1)
    elif outcome == "failed":
        store.finish(second, outcome, later)
    else:
        if outcome == "cancelled":
            store.cancel(second, later)
        with store.worker_lock(later):
            assert store.get_run(second)["status"] == outcome

    rows = calendar_rows(store, key, DAY, tomorrow)
    assert [row["price_minor"] for row in rows] == [500, 500, None, None]
    assert [row["low_minor"] for row in rows] == [500] * 4
    assert [row["run_id"] for row in rows] == [first, first, second, second]
    assert rows[2]["status"] == ("sold_out" if outcome == "partial" else "missing")
    assert rows[3]["status"] == "missing" and not rows[3]["complete"]
    assert len(store.list_prices(key, run_id=second)) == int(outcome == "partial")


def test_invalid_json_does_not_block_other_tasks_or_repair(store):
    bad = store.create_task(SPEC, NOW)["id"]
    queued = store.enqueue(bad, NOW)["id"]
    good = store.create_task(SPEC, LATER)["id"]
    invalid = "{"
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET spec=? WHERE id=?", (invalid, bad)
        )
        conn.exec_driver_sql("UPDATE runs SET snapshot=? WHERE id=?", (invalid, queued))
    assert [r["task_id"] for r in store.enqueue_due(LATER)] == [good]
    assert store.claim(LATER)["task_id"] == good
    assert store.update_task(bad, SPEC, 1, LATER)["next_run_at"] == utc(LATER)


@pytest.mark.parametrize("finished,queued", [(NOW, LATER), (LATER, NOW)])
def test_event_cannot_use_a_future_price(store, finished, queued):
    key = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    obs = store.record_price(rid, DAY, "Ct", LATER, "price", 450)
    store.finish(rid, "partial", finished, completed=1)
    with pytest.raises(Conflict):
        store.queue_event(obs["id"], ["target"], ["line"], queued)
    assert store.list_events(key) == []


def test_latest_run_breaks_timestamp_ties_in_insertion_order(store, monkeypatch):
    from types import SimpleNamespace

    from backend.history import calendar_rows

    key = store.create_task(SPEC, NOW)["id"]
    runs = iter(["a", "b"])
    prices = iter(["z", "a"])
    monkeypatch.setattr("backend.store.uuid4", lambda: SimpleNamespace(hex=next(runs)))
    monkeypatch.setattr(
        "backend.observations.uuid4", lambda: SimpleNamespace(hex=next(prices))
    )
    for amount in (400, 500):
        rid = store.enqueue(key, NOW)["id"]
        store.claim(NOW)
        store.record_price(rid, DAY, "Ct", NOW, "price", amount)
        store.finish(rid, "partial", NOW, completed=1)
    assert store.list_runs(key)[0]["id"] == "b"
    (row,) = calendar_rows(store, key, DAY, DAY)
    assert (row["run_id"], row["price_minor"], row["low_minor"]) == ("b", 500, 400)


@pytest.mark.parametrize("value", ["{", "{}", 5])
def test_invalid_snapshot_never_hides_valid_tasks_and_runs(store, value):
    key = store.create_task(SPEC, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    healthy = store.create_task(SPEC, LATER)["id"]
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE monitor_tasks SET spec=? WHERE id=?", (value, key))
        conn.exec_driver_sql("UPDATE runs SET snapshot=? WHERE id=?", (value, run))
    assert [r["task_id"] for r in store.enqueue_due(LATER)] == [healthy]
    assert store.claim(LATER)["task_id"] == healthy
    assert [r["id"] for r in store.list_tasks(limit=1, include_latest=True)] == [
        healthy
    ]
    assert [r["task_id"] for r in store.list_runs(limit=1)] == [healthy]
    assert store.update_task(key, SPEC, 1, LATER)["version"] == 2
    assert store.list_tasks(limit=1, offset=1)[0]["id"] == healthy


@pytest.mark.parametrize("column", ["snapshot", "created_at", "trigger", "error", "id"])
def test_invalid_utf8_queue_head_cannot_starve_next_task(store, column):
    damaged = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(damaged, NOW)["id"]
    healthy = store.create_task(SPEC, LATER)["id"]
    with store.write() as conn:
        # SQLite accepts non-UTF-8 TEXT. A leading '/' sorts before ISO dates.
        conn.exec_driver_sql(
            f"UPDATE runs SET {column}=CAST(x'2FFF' AS TEXT) WHERE id=?", (rid,)
        )

    # Worker scheduling examines active runs before calling claim.
    store.enqueue_due(LATER)
    assert store.claim(LATER)["task_id"] == healthy
    with store.engine.connect() as conn:
        # Read only the status columns to avoid decoding the damaged value.
        row = conn.exec_driver_sql(
            "SELECT status, error, finished_at FROM runs WHERE task_id=?", (damaged,)
        ).one()
    assert tuple(row) == ("config_error", "config", utc(LATER))
    assert store.get_task(damaged)["next_run_at"] == utc(LATER + timedelta(hours=1))


@pytest.mark.parametrize(
    "task_field, run_field",
    [
        ("spec", "snapshot"),
        ("created_at", "created_at"),
        ("updated_at", "trigger"),
        ("updated_at", "started_at"),
    ],
)
def test_invalid_utf8_filtered_before_page_boundaries(store, task_field, run_field):
    damaged = store.create_task(SPEC, NOW)["id"]
    first = store.create_task(SPEC, NOW + timedelta(minutes=1))["id"]
    second = store.create_task(SPEC, NOW + timedelta(minutes=2))["id"]
    store.enqueue(first, NOW)
    store.enqueue(second, NOW + timedelta(minutes=1))
    store.enqueue(damaged, LATER)
    with store.write() as conn:
        # Tasks sort ascending, runs descending. Put the damaged row first in both.
        conn.exec_driver_sql(
            f"UPDATE monitor_tasks SET {task_field}=CAST(x'2FFF' AS TEXT) WHERE id=?",
            (damaged,),
        )
        conn.exec_driver_sql(
            f"UPDATE runs SET {run_field}=CAST(x'FF' AS TEXT) WHERE task_id=?",
            (damaged,),
        )
    for offset, (task_id, run_task_id) in enumerate([(first, second), (second, first)]):
        (task,) = store.list_tasks(limit=1, offset=offset, include_latest=True)
        assert task["id"] == task_id
        (run,) = store.list_runs(limit=1, offset=offset)
        assert run["task_id"] == run_task_id
    assert store.list_runs(damaged) == []


@pytest.mark.parametrize("due", [utc(NOW), utc(LATER), "2026-10-08T20:00:00+08:00"])
def test_invalid_utf8_task_id_cannot_break_scheduler_sweeps(store, due):
    damaged = store.create_task(SPEC, NOW)["id"]
    healthy = store.create_task(SPEC, NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET id=CAST(x'2FFF' AS TEXT), next_run_at=? WHERE id=?",
            (due, damaged),
        )
    assert [r["task_id"] for r in store.enqueue_due(NOW)] == [healthy]
    assert store.claim(NOW)["task_id"] == healthy
    assert [t["id"] for t in store.list_tasks()] == [healthy]


@pytest.mark.parametrize(
    "field, value",
    [
        ("started_at", "invalid"),
        ("finished_at", "invalid"),
        ("trigger", "invalid"),
        ("trigger", b"manual"),
        ("status", "invalid"),
        ("error", "invalid"),
        ("error", b"config"),
    ],
)
def test_invalid_wire_fields_do_not_hide_healthy_pages(store, field, value):
    damaged = store.create_task(SPEC, NOW)["id"]
    healthy = store.create_task(SPEC, LATER)["id"]
    store.enqueue(damaged, LATER)
    store.enqueue(healthy, NOW)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET updated_at='invalid' WHERE id=?", (damaged,)
        )
        conn.exec_driver_sql(
            f"UPDATE runs SET {field}=? WHERE task_id=?", (value, damaged)
        )
    (task,) = store.list_tasks(limit=1, include_latest=True)
    (run,) = store.list_runs(limit=1)
    assert TaskListItem.model_validate(task).id == healthy
    assert Run.model_validate(run).task_id == healthy


def test_invalid_utf8_status_cannot_break_task_page(store):
    key = store.create_task(SPEC, NOW)["id"]
    store.enqueue(key, NOW)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET status=CAST(x'FF' AS TEXT)")
    (task,) = store.list_tasks(include_latest=True)
    assert TaskListItem.model_validate(task).latest_status is None
    assert store.list_runs() == []


def test_page_timestamps_must_be_accepted_by_response_models(store):
    damaged = store.create_task(SPEC, NOW)["id"]
    healthy = store.create_task(SPEC, LATER)["id"]
    store.enqueue(damaged, LATER)
    store.enqueue(healthy, NOW)
    with store.write() as conn:
        # datetime.fromisoformat accepts compact dates, but AwareDatetime does not.
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET created_at='20251008T120000+00:00' WHERE id=?",
            (damaged,),
        )
        conn.exec_driver_sql(
            "UPDATE runs SET created_at='20271008T120000+00:00' WHERE task_id=?",
            (damaged,),
        )
    (task,) = store.list_tasks(limit=1, include_latest=True)
    (run,) = store.list_runs(limit=1)
    assert TaskListItem.model_validate(task).id == healthy
    assert Run.model_validate(run).task_id == healthy
    assert store.list_tasks(offset=1) == []
    assert store.list_runs(offset=1) == []


def test_storage_failure_does_not_quarantine_valid_run(store):
    rid = store.enqueue(store.create_task(SPEC, NOW)["id"], NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql("ALTER TABLE runs RENAME COLUMN snapshot TO missing")
    with pytest.raises(OperationalError):
        store.claim(LATER)
    with pytest.raises(OperationalError):
        store.list_runs()
    with store.engine.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT status FROM runs WHERE id=?", (rid,)
            ).scalar_one()
            == "queued"
        )


def test_invalid_queued_time_isolated(store):
    key = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET created_at=?", (b"invalid",))
    assert store.claim(NOW) is None
    assert store.get_run(rid)["status"] == "config_error"
    assert store.list_runs() == []
    assert store.enqueue(key, LATER)["status"] == "queued"
    assert store.claim(LATER)["task_id"] == key


@pytest.mark.parametrize(
    "column, value",
    [
        ("snapshot", "{"),
        ("created_at", "2026-10-08T12:00:00"),
        ("created_at", "20251008"),
    ],
)
def test_broken_run_preserves_current_and_other_task_schedules(store, column, value):
    key = store.create_task(SPEC, NOW)["id"]
    store.enqueue(key, NOW)
    healthy = store.create_task(SPEC, LATER)["id"]
    with store.write() as conn:
        conn.exec_driver_sql(f"UPDATE runs SET {column}=?", (value,))
    assert [r["task_id"] for r in store.enqueue_due(LATER)] == [healthy]
    running = store.claim(LATER)
    assert running["task_id"] == healthy

    due = LATER + timedelta(hours=1)
    assert store.get_task(key)["next_run_at"] == utc(due)
    assert {r["task_id"] for r in store.enqueue_due(due)} == {key, healthy}
    (replacement,) = store.list_runs(key)
    assert replacement["trigger"] == "scheduled"
    assert replacement["created_at"] == utc(due)
    store.finish(running["id"], "failed", due)
    assert store.claim(due)["id"] == replacement["id"]


def test_manual_enqueue_conflicts_with_unreadable_active_run(store):
    key = store.create_task(SPEC, NOW)["id"]
    store.enqueue(key, NOW)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET snapshot=CAST(x'FF' AS TEXT)")
    with pytest.raises(Conflict):
        store.enqueue(key, LATER)
    assert store.claim(LATER) is None
    assert store.enqueue(key, LATER)["status"] == "queued"


@pytest.mark.parametrize("status", ["price", "sold_out"])
def test_finish_marks_future_observations_unusable(store, status):
    from backend.history import calendar_rows

    key = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    for source in SPEC.sources:
        for day in (DAY, DAY + timedelta(days=1)):
            store.record_price(
                rid, day, source, LATER, status, 500 if status == "price" else None
            )
    result = store.finish(
        rid, "succeeded" if status == "price" else "empty", NOW, completed=4
    )
    assert (result["status"], result["error"]) == ("failed", "provider")
    assert not store.unfinished_evaluations()
    assert not any(row["complete"] for row in store.list_prices(key))
    assert all(row["low_minor"] is None for row in calendar_rows(store, key, DAY, DAY))
    store.enqueue(key, LATER)
    assert store.claim(LATER)["task_id"] == key


def test_worker_lock_is_private_and_does_not_follow_links(store):
    path = store.path.with_name(store.path.name + ".worker.lock")
    path.symlink_to(store.path)
    with pytest.raises(OSError), store.worker_lock(NOW):
        pytest.fail("followed symlink")
    path.unlink()
    with store.worker_lock(NOW):
        assert path.stat().st_mode & 0o777 == 0o600
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2


def test_empty_existing_database_is_not_a_new_install(tmp_path):
    path = tmp_path / "empty"
    path.touch(mode=0o600)
    with pytest.raises(ValueError):
        Store(path)
    with pytest.raises(ValueError):
        migrate(path)


def test_direct_only_locked_after_enqueue_and_no_legacy_baseline(store, tmp_path):
    from backend.maintenance import import_legacy

    direct = SPEC.model_copy(update={"direct_only": True})
    key = store.create_task(direct, NOW)["id"]
    unrestricted = store.create_task(SPEC, NOW)["id"]
    store.enqueue(key, NOW)
    store.enqueue(unrestricted, NOW)
    with pytest.raises(Conflict):
        store.update_task(key, SPEC.model_copy(update={"enabled": False}), 1, NOW)
    with pytest.raises(Conflict):
        store.update_task(unrestricted, direct, 1, NOW)
    calendar = store.create_task(
        direct.model_copy(update={"mode": "calendar", "sources": ("EzTravel",)}), NOW
    )
    saved = TaskSpec.model_validate(store.get_task(calendar["id"])["spec"])
    assert saved.mode == "calendar" and saved.direct_only and saved.fare_scope == "direct"
    with pytest.raises(ValueError, match="calendar supports only EzTravel"):
        store.create_task(direct.model_copy(update={"mode": "calendar", "sources": ("Ct",)}), NOW)
    path = tmp_path / "state.json"
    path.write_text('{"notified":{"TPE->NRT|2026-10-08":1234}}')
    with pytest.raises(ValueError, match="task does not match"):
        import_legacy(
            store, path, task_id=key, origin="TPE", destination="NRT",
            source="Ct", now=NOW, confirm_single_source=True,
        )


def test_flight_labels_persist_and_are_masked_with_stale_price(store):
    from backend.history import calendar_rows

    spec = SPEC.model_copy(update={"direct_only": True})
    task = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(task, NOW)["id"]
    store.claim(NOW)
    info = {"airline": "AK", "flight_number": "AK123", "departure": "2026-10-08T12:00"}
    with pytest.raises(ValueError):
        store.record_price(rid, DAY, "Ct", NOW, "missing", flight=info)
    with pytest.raises(ValueError):
        store.record_price(rid, DAY, "Ct", NOW, "price", 500, flight={"airline": "AK\n"})
    store.record_price(rid, DAY, "Ct", NOW, "price", 500, flight=info)
    store.finish(rid, "partial", NOW, completed=1)
    assert store.list_prices(task, audit=True)[0]["flight"] == info
    assert calendar_rows(store, task, DAY, DAY)[0]["flight"] == info
    second = store.enqueue(task, LATER)["id"]
    store.claim(LATER)
    store.finish(second, "failed", LATER, error="provider")
    row = calendar_rows(store, task, DAY, DAY)[0]
    assert row["status"] == "missing" and row["flight"] is None
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET flight=X'FF'")
    assert store.list_prices(task)[0]["flight"] is None


BEST_FARE = TaskSpec(
    name="single day",
    origin="TPE",
    destination="NRT",
    start_date=DAY,
    end_date=DAY,
    history_low=True,
    notify_first=True,
    best_fare=True,
)


@pytest.mark.parametrize(
    "changes",
    [
        {"best_fare": 1},
        {"mode": "calendar", "sources": ("EzTravel",)},
        {"rolling_days": 1, "start_date": None, "end_date": None},
        {"end_date": DAY + timedelta(days=1)},
        {"history_low": False},
        {"notify_first": False},
        {"target_price_minor": 200},
        {"min_drop_minor": 10},
        {"relative_drop_pct": 5},
        {"rearm_pct": 3},
        {"range_lowest": True},
        {"daily_summary": True},
        {"cooldown_minutes": 1},
    ],
)
def test_best_fare_only_accepts_single_day_first_and_low_rules(changes):
    with pytest.raises(ValueError, match="best.fare"):
        TaskSpec.model_validate(BEST_FARE.model_dump() | changes)


def test_best_fare_freezes_comparison_series(store):
    assert not SPEC.best_fare
    key = store.create_task(BEST_FARE, NOW)["id"]
    other = store.create_task(SPEC, NOW)["id"]
    store.enqueue(key, NOW)
    store.enqueue(other, NOW)
    with pytest.raises(Conflict):
        store.update_task(other, BEST_FARE, 1, NOW)
    tomorrow = DAY + timedelta(days=1)
    for changes in (
        {"best_fare": False},
        {"origin": "KHH"},
        {"destination": "KIX"},
        {"start_date": tomorrow, "end_date": tomorrow},
        {"sources": ("Ct",)},
        {"direct_only": True},
    ):
        with pytest.raises(Conflict):
            store.update_task(key, BEST_FARE.model_copy(update=changes), 1, NOW)
    edited = BEST_FARE.model_copy(update={"enabled": False, "alert_ttl_minutes": 60})
    updated = store.update_task(key, edited, 1, NOW)
    assert updated["spec"] == edited.model_dump(mode="json")


def test_damaged_task_cannot_be_reassigned_to_best_fare(store):
    key = store.create_task(SPEC, NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE monitor_tasks SET spec='{}' WHERE id=?", (key,))
    with pytest.raises(Conflict):
        store.update_task(key, BEST_FARE, 1, NOW)


def test_pair_requires_matching_outbound_on_create_and_edit(store):
    outbound = TaskSpec(
        name="out", origin="TPE", destination="NRT", best_fare=True,
        start_date=DAY, end_date=DAY, history_low=True, notify_first=True,
    )
    key = store.create_task(outbound, NOW)["id"]
    back = outbound.model_copy(update=dict(
        name="back", origin="NRT", destination="TPE", pair_with=key,
    ))
    for change in (
        {"origin": "KIX"}, {"direct_only": True}, {"timezone": "UTC"},
        {"pair_with": "0" * 32},
        {"start_date": DAY - timedelta(days=1), "end_date": DAY - timedelta(days=1)},
    ):
        with pytest.raises(Conflict):
            store.create_task(back.model_copy(update=change), NOW)
    other = store.create_task(back, NOW)["id"]
    with pytest.raises(Conflict):
        store.update_task(key, outbound.model_copy(update={"pair_with": other}), 1, NOW)
    store.delete_task(key, 1)
    with pytest.raises(Conflict):
        store.update_task(other, back, 1, NOW)
    off = back.model_copy(update={"enabled": False})
    stopped = store.update_task(other, off, 1, NOW)
    assert stopped["spec"]["enabled"] is False and stopped["next_run_at"] is None
    with pytest.raises(Conflict):
        store.update_task(other, back, 2, NOW)
    store.update_task(other, back.model_copy(update={"pair_with": None}), 2, NOW)


def test_offer_storage_validation_and_masking(store):
    from backend.history import calendar_rows

    task = store.create_task(SPEC, NOW)["id"]
    rid = store.enqueue(task, NOW)["id"]
    store.claim(NOW)
    quote = dict(source="Ct", price_minor=500, overseas=True, refundable=False)
    offers = [quote, dict(quote, checked_baggage=True, baggage_kg=20),
              dict(quote, price_minor=550, change_fee_minor=101, change_currency="TWD")]
    for bad in (
        [], offers + [quote], [quote, quote], [dict(quote, source="EzTravel")],
        [dict(quote, price_minor=100)], [quote, dict(quote, price_minor=300)],
        [dict(quote, overseas=1)], [dict(quote, overseas=False)],
        [dict(quote, tax_included=False)], [quote, dict(quote, flight={})],
        [dict(quote, change_fee_minor=99)], [dict(quote, ticketing_minutes=10081)],
        [dict(quote, checked_baggage=False, baggage_kg=3)], [dict(quote, token="secret")],
    ):
        with pytest.raises(ValueError):
            store.record_price(rid, DAY, "Ct", NOW, "price", 500, offers=bad)
    store.record_price(rid, DAY, "Ct", NOW, "price", 500, offers=offers)
    store.finish(rid, "partial", NOW, completed=1)
    assert store.list_prices(task, audit=True)[0]["offers"] == offers
    assert calendar_rows(store, task, DAY, DAY)[0]["offers"] == offers
    second = store.enqueue(task, LATER)["id"]
    store.claim(LATER)
    store.finish(second, "failed", LATER, error="provider")
    assert calendar_rows(store, task, DAY, DAY)[0]["offers"] is None
    for blob in (b"[]", b"{}", b"null", b"x" * 8193, b"\xff"):
        with store.write() as conn:
            conn.exec_driver_sql("UPDATE price_observations SET offers=?", (blob,))
        assert store.list_prices(task)[0]["offers"] is None


def test_condition_collision_preserves_independent_updates(store):
    spec = SPEC.model_copy(update={"enrich_conditions": True})
    task = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(task, NOW)["id"]
    store.claim(NOW)
    first = dict(source="Ct", price_minor=500)
    second = dict(first, refundable=False)
    third = dict(first, price_minor=600)
    store.record_price(rid, DAY, "Ct", NOW, "price", 500, offers=[first, second, third])

    # Both proposed projections would now be identical. Neither may displace
    # the original, but a valid third quote should still gain its conditions.
    duplicate = dict(second, checked_baggage=True)
    enriched = dict(third, checked_baggage=False)
    store.enrich_offers(rid, DAY, "Ct", [duplicate, duplicate, enriched])
    assert store.list_prices(task)[0]["offers"] == [first, second, enriched]

    # Preserve both distinct additions and reject the attempted price rewrite.
    store.enrich_offers(rid, DAY, "Ct", [second, duplicate, dict(enriched, price_minor=500)])
    assert store.list_prices(task)[0]["offers"] == [second, duplicate, enriched]


@pytest.mark.parametrize("flags", [{"direct_only": True}, {"best_fare": True},
                                   {"best_fare": True, "direct_only": True}])
def test_unused_legacy_task_can_toggle_filters_in_place(store, flags):
    # Legacy storage omits both flags, but the edit explicitly restores false.
    original = BEST_FARE.model_copy(update={"best_fare": False, "direct_only": False, "enrich_conditions": True})
    task = store.create_task(original, NOW)
    key = task["id"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET spec=json_remove(spec, '$.direct_only', '$.best_fare')"
        )
    assert store.get_task(key)["flight_filter_lock"] is None
    for version, spec in enumerate((original.model_copy(update=flags), original), 1):
        saved = store.update_task(key, spec, version, LATER)
        assert saved["id"] == key and saved["version"] == version + 1
        assert saved["spec"] == spec.model_dump(mode="json")
        assert saved["next_run_at"] == task["next_run_at"]
        assert saved["flight_filter_lock"] is None
    assert store.list_runs(key) == []


@pytest.mark.parametrize("state", ["queued", "running", "failed", "cancelled", "config_error"])
def test_filter_lock_without_any_prices_even_after_disable(store, state):
    key = store.create_task(BEST_FARE, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    if state == "cancelled":
        store.cancel(rid, NOW)
    elif state != "queued":
        store.claim(NOW)
        if state != "running":
            store.finish(rid, state, NOW, error="config" if state == "config_error" else "provider")
    reason = "active" if state in ("queued", "running") else "history"
    paused = BEST_FARE.model_copy(update={"enabled": False})
    saved = store.update_task(key, paused, 1, NOW)
    assert saved["flight_filter_lock"] == reason
    assert store.list_tasks(include_latest=True)[0]["flight_filter_lock"] == reason
    for flags in ({"direct_only": True}, {"best_fare": False}):
        with pytest.raises(FlightFilterConflict) as error:
            store.update_task(key, paused.model_copy(update=flags), 2, NOW)
        assert error.value.reason == reason
    assert store.get_task(key) == saved


def test_legacy_import_locks_both_filters_without_runs(store, tmp_path):
    from backend.maintenance import import_legacy

    spec = BEST_FARE.model_copy(update={"best_fare": False})
    key = store.create_task(spec, NOW)["id"]
    path = tmp_path / "state.json"
    path.write_text('{"notified":{"TPE->NRT|2026-10-08":1234}}')
    import_legacy(store, path, task_id=key, origin="TPE", destination="NRT",
                  source="Ct", now=NOW, confirm_single_source=True)
    assert not store.list_runs(key)
    assert store.get_task(key)["flight_filter_lock"] == "history"
    for changed in (BEST_FARE, spec.model_copy(update={"direct_only": True})):
        with pytest.raises(FlightFilterConflict):
            store.update_task(key, changed, 1, NOW)
    copy = store.create_task(spec.model_copy(update={"enabled": False}), NOW)
    assert copy["flight_filter_lock"] is None
    with store.engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT task_id, price_minor FROM legacy_baselines").all()
    assert rows == [(key, 123400)]


def test_outbound_filter_locked_until_unpaired(store):
    key = store.create_task(BEST_FARE, NOW)["id"]
    back = BEST_FARE.model_copy(update=dict(origin="NRT", destination="TPE", pair_with=key))
    other = store.create_task(back, NOW)["id"]
    assert store.get_task(key)["flight_filter_lock"] == "paired"
    for flags in ({"best_fare": False}, {"direct_only": True}):
        with pytest.raises(FlightFilterConflict) as error:
            store.update_task(key, BEST_FARE.model_copy(update=flags), 1, NOW)
        assert error.value.reason == "paired"
    store.update_task(other, back.model_copy(update={"pair_with": None}), 1, NOW)
    assert store.get_task(key)["flight_filter_lock"] is None
    store.update_task(key, BEST_FARE.model_copy(update={"direct_only": True}), 1, NOW)


def test_filter_check_runs_inside_write_transaction(store):
    from threading import Event

    task = store.create_task(SPEC, NOW)
    key = task["id"]
    editor = Store(store.path)
    waiting = Event()
    writing = Event()

    @event.listens_for(editor.engine, "before_cursor_execute")
    def before_write(conn, cursor, sql, params, context, many):
        if sql == "BEGIN IMMEDIATE":
            waiting.set()

    # The editor still sees no runs until this competing enqueue commits.
    @event.listens_for(store.engine, "commit", once=True)
    def pause_commit(conn):
        writing.set()
        assert waiting.wait(timeout=5)

    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(store.enqueue, key, NOW)
        # Ensure the writer has acquired the lock before starting the edit.
        assert writing.wait(timeout=5)
        with pytest.raises(FlightFilterConflict) as error:
            editor.update_task(key, SPEC.model_copy(update={"direct_only": True}), 1, NOW)
        assert error.value.reason == "active"
        assert not pending.result()["snapshot"]["direct_only"]
    assert store.get_task(key)["version"] == 1


def test_progress_alone_blocks_filter_change_but_not_a_new_task(store):
    key = store.create_task(SPEC, NOW)["id"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "INSERT INTO detail_progress(task_id, task_version, next_pair) VALUES (?,1,2)", (key,)
        )
    changed = SPEC.model_copy(update={"direct_only": True, "enabled": False})
    assert store.get_task(key)["flight_filter_lock"] == "history"
    with pytest.raises(FlightFilterConflict):
        store.update_task(key, changed, 1, NOW)
    copy = store.create_task(changed, NOW)
    assert copy["id"] != key and copy["flight_filter_lock"] is None
    assert store.detail_cursor(copy["id"], 1) == 0
    assert store.detail_cursor(key, 1) == 2


@pytest.mark.parametrize("case", ["last_id", "last_null", "invalid_spec", "invalid_utf8", "non_string", "deleted"])
def test_reverse_pair_lock_matches_loaded_return_spec(store, case):
    key = store.create_task(BEST_FARE, NOW)["id"]
    back = BEST_FARE.model_copy(update=dict(origin="NRT", destination="TPE", pair_with=key))
    other = store.create_task(back, NOW)["id"]
    raw = back.model_dump_json()
    damaged = {
        "last_id": '{"pair_with":null,' + raw[1:],
        "last_null": raw[:-1] + ',"pair_with":null}',
        "invalid_spec": '{"pair_with":"' + key + '"}',
        "invalid_utf8": b"\xff",
        "non_string": raw.replace(f'"{key}"', '12345'),
        "deleted": raw,
    }
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET spec=CAST(? AS TEXT), deleted=? WHERE id=?",
            (damaged[case], case == "deleted", other),
        )
    expected = "paired" if case == "last_id" else None
    assert store.get_task(key)["flight_filter_lock"] == expected
    tasks = {task["id"]: task for task in store.list_tasks()}
    assert tasks[key]["flight_filter_lock"] == expected
    changed = BEST_FARE.model_copy(update={"direct_only": True})
    if expected:
        assert tasks[other]["spec"]["pair_with"] == key
        with pytest.raises(FlightFilterConflict):
            store.update_task(key, changed, 1, NOW)
    else:
        store.update_task(key, changed, 1, NOW)


@pytest.mark.parametrize("bad_day", [b"2026-10-08x", b"2026-10-08\xff", b"2026-02-30"])
def test_completed_run_with_bad_day_cannot_revive_an_old_calendar_fare(store, bad_day):
    from backend.history import calendar_rows

    key = store.create_task(SPEC, NOW)["id"]
    tomorrow = DAY + timedelta(days=1)
    for at, price in [(NOW, 500), (LATER, 600)]:
        rid = store.enqueue(key, at)["id"]
        store.claim(at)
        for day in (DAY, tomorrow):
            for source in SPEC.sources:
                store.record_price(rid, day, source, at, "price", price)
        store.finish(rid, "succeeded", at, completed=4)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET departure_date=CAST(? AS TEXT) "
            "WHERE run_id=? AND departure_date=? AND source='Ct'",
            (bad_day, rid, DAY.isoformat()),
        )
    rows = calendar_rows(store, key, DAY, tomorrow)
    assert len(rows) == 4
    assert all(row["run_id"] == rid for row in rows)
    missing, = [row for row in rows if row["status"] == "missing"]
    assert missing["price_minor"] is None and missing["low_minor"] == 500
    assert all(row["price_minor"] == 600 for row in rows if row != missing)
