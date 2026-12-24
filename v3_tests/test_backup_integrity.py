import sqlite3
from contextlib import closing

import pytest

from backend import maintenance
from backend.database import Database, migrate


@pytest.mark.parametrize(
    "revision", ["0001", "0002", "0003", "0004", "0005", "0006", "0007", "0008", "0009", "0010", "0011", "0012", "0013", "0014", "0015", "0016", "0017", "0018"]
)
def test_restore_then_upgrade(tmp_path, revision):
    source, copy = tmp_path / "source", tmp_path / "copy"
    migrate(source, revision)
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "INSERT INTO worker_state (id, heartbeat_at) VALUES (1, '2026-01-01T00:00:00+00:00')"
        )
    maintenance.restore_database(source, copy)
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            revision,
        )
    migrate(copy)
    assert Database(copy).schema_ready()
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("SELECT id, heartbeat_at FROM worker_state").fetchall() == [
            (1, "2026-01-01T00:00:00+00:00")
        ]


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "CREATE TABLE unrelated(id)",
        "UPDATE alembic_version SET version_num='future'",
        "DROP TABLE pending_evaluations",
        "DROP INDEX catalog_kind_price",
        "DROP TABLE fare_catalog_entries",
        "DROP TABLE catalog_policy",
        "DELETE FROM catalog_policy",
        "INSERT INTO fare_catalogs VALUES ('missing',0,0,0,0,NULL)",
        "INSERT INTO fare_catalog_entries VALUES ('missing',0,1,'unknown',x'7b7d')",
        "ALTER TABLE deliveries RENAME TO old;"
        "CREATE TABLE deliveries AS SELECT * FROM old; DROP TABLE old",
        "CREATE UNIQUE INDEX accidental ON notification_events(task_id)",
        "CREATE TRIGGER unexpected AFTER INSERT ON runs BEGIN DELETE FROM runs; END",
        "CREATE VIEW unexpected AS SELECT * FROM monitor_tasks",
        "DROP INDEX single_worker",
        "DROP INDEX single_worker;"
        "CREATE UNIQUE INDEX single_worker ON runs(status) WHERE status = 'queued'",
        "DROP TABLE worker_state; CREATE TABLE worker_state(id)",
        "INSERT INTO pending_evaluations VALUES ('missing')",
    ],
)
def test_reject_invalid_snapshot(tmp_path, sql):
    source, copy = tmp_path / "source", tmp_path / "copy"
    if sql and not sql.startswith("CREATE TABLE unrelated"):
        migrate(source)
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.executescript(sql)
    with pytest.raises(ValueError):
        maintenance.restore_database(source, copy)
    assert {p.name for p in tmp_path.iterdir()} <= {
        "source",
        "source-wal",
        "source-shm",
    }


def test_interrupted_validation_never_publishes(tmp_path, monkeypatch):
    source, copy = tmp_path / "source", tmp_path / "copy"
    migrate(source)

    def interrupt(db):
        assert not copy.exists()
        raise KeyboardInterrupt

    monkeypatch.setattr(maintenance, "_validate_snapshot", interrupt)
    with pytest.raises(KeyboardInterrupt):
        maintenance.backup_database(source, copy)
    assert {p.name for p in tmp_path.iterdir()} <= {
        "source",
        "source-wal",
        "source-shm",
    }


def test_concurrent_publication(tmp_path, monkeypatch):
    source, copy = tmp_path / "source", tmp_path / "copy"
    migrate(source)
    link = maintenance.os.link

    def race(snapshot, path):
        path.write_bytes(b"winner")
        link(snapshot, path)

    monkeypatch.setattr(maintenance.os, "link", race)
    with pytest.raises(FileExistsError):
        maintenance.backup_database(source, copy)
    assert copy.read_bytes() == b"winner"
    assert {p.name for p in tmp_path.iterdir()} <= {
        "source",
        "source-wal",
        "source-shm",
        "copy",
    }


def test_directory_sync_failure_reports_published_backup(tmp_path, monkeypatch):
    source, copy = tmp_path / "source", tmp_path / "copy"
    migrate(source)
    fsync = maintenance.os.fsync
    calls = 0

    def fail_directory(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("directory sync failed")
        fsync(fd)

    monkeypatch.setattr(maintenance.os, "fsync", fail_directory)
    with pytest.raises(maintenance.BackupPublishedDurabilityUnknown, match="published"):
        maintenance.backup_database(source, copy)
    assert copy.exists()
    with closing(sqlite3.connect(copy)) as db:
        maintenance._validate_snapshot(db)
    with pytest.raises(FileExistsError):
        maintenance.backup_database(source, copy)


def test_downgrade_0007_to_0006_and_reupgrade_preserves_observations(tmp_path):
    from datetime import UTC, datetime, timedelta
    from alembic import command
    from alembic.config import Config
    from backend.contracts import TaskSpec
    from backend.database import MIGRATIONS
    from backend.store import Store

    db_path = tmp_path / "monitor.sqlite3"
    migrate(db_path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    store = Store(db_path)
    spec = TaskSpec(name="trip", origin="TPE", destination="KIX", rolling_days=2)
    task_id = store.create_task(spec, now)["id"]
    run_id = store.enqueue(task_id, now)["id"]
    store.claim(now)
    obs = store.record_price(run_id, now.date(), "Ct", now, "price", 12300)
    store.finish(run_id, "partial", now + timedelta(seconds=10), completed=1, requests=1, error="timeout")
    assert store.detail_cursor(task_id, 1) == 1
    store.engine.dispose()

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with Database(db_path).engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0006")
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0006",)
        maintenance._validate_snapshot(db)
        assert (
            db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='detail_progress'"
            ).fetchone()
            is None
        )

    migrate(db_path)
    reopened = Store(db_path)
    assert reopened.detail_cursor(task_id, 1) == 0
    rows = reopened.list_prices(task_id, now.date(), now.date() + timedelta(days=1))
    assert len(rows) == 1
    assert rows[0]["id"] == obs["id"]
    assert rows[0]["price_minor"] == 12300
    with closing(sqlite3.connect(db_path)) as db:
        maintenance._validate_snapshot(db)


def test_direct_tasks_block_downgrade_to_unfiltered_client(tmp_path):
    from datetime import UTC, datetime

    from alembic import command
    from alembic.config import Config

    from backend.contracts import TaskSpec
    from backend.database import MIGRATIONS
    from backend.store import Store

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="direct", origin="TPE", destination="BKI", rolling_days=2, direct_only=True
    )
    task = store.create_task(spec, datetime(2027, 1, 1, tzinfo=UTC))
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with pytest.raises(RuntimeError, match="direct-only"), store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0008")
    assert store.schema_ready()
    assert store.get_task(task["id"])["spec"]["direct_only"]


@pytest.mark.parametrize("active_table, option", [
    (None, None), ("monitor_tasks", "best_fare"), ("runs", "best_fare"),
    ("monitor_tasks", "enrichment"), ("runs", "enrichment"),
    ("monitor_tasks", "enrich_conditions"), ("runs", "enrich_conditions"),
    ("monitor_tasks", "retry_timeouts"), ("runs", "retry_timeouts"),
])
def test_downgrade_strips_defaults_and_protects_options(tmp_path, active_table, option):
    from datetime import UTC, datetime
    import json

    from alembic import command
    from alembic.config import Config

    from backend.contracts import TaskSpec
    from backend.database import MIGRATIONS
    from backend.store import Store

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    spec = TaskSpec(
        name="trip", origin="TPE", destination="KIX",
        start_date=now.date(), end_date=now.date(),
        notify_first=True, history_low=True,
    )
    key = store.create_task(spec, now)["id"]
    store.enqueue(key, now)
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    fields = {"monitor_tasks": "spec", "runs": "snapshot"}
    if active_table:
        column = fields[active_table]
        with store.write() as conn:
            conn.exec_driver_sql(
                f"UPDATE {active_table} SET {column}=?",
                (spec.model_copy(update={option: "notify" if option == "enrichment" else True}).model_dump_json(),),
            )
        with pytest.raises(RuntimeError, match=option), store.engine.begin() as conn:
            config.attributes["connection"] = conn
            command.downgrade(config, "0008")
        assert store.schema_ready()
        return

    original = spec.model_dump(
        mode="json",
        exclude={"direct_only", "best_fare", "observe", "observe_until", "pair_with"},
    )
    with store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0008")
        for table, column in fields.items():
            raw = conn.exec_driver_sql(f"SELECT {column} FROM {table}").scalar_one()
            assert json.loads(raw) == original


def test_unfiltered_flight_blocks_downgrade_before_any_change(tmp_path):
    from datetime import UTC, datetime

    from alembic import command
    from alembic.config import Config
    from backend.contracts import TaskSpec
    from backend.database import MIGRATIONS
    from backend.store import Store

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    spec = TaskSpec(name="trip", origin="TPE", destination="BKI", rolling_days=2)
    task = store.create_task(spec, now)
    run = store.enqueue(task["id"], now)
    store.claim(now)
    flight = {"flight_number": "XX100"}
    store.record_price(run["id"], now.date(), "Ct", now, "price", 50000, flight=flight)
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with pytest.raises(RuntimeError, match="flight information"), store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0008")
    assert store.schema_ready()
    assert store.get_task(task["id"])["spec"] == task["spec"]
    assert store.get_run(run["id"])["snapshot"] == run["snapshot"]
    row, = store.list_prices(task["id"], now.date(), now.date())
    assert row["flight"] == flight and row["offers"] is None and row["diagnostic"] is None


def test_offers_survive_backup_and_block_lossy_downgrade(tmp_path):
    from datetime import UTC, datetime

    from alembic import command
    from alembic.config import Config
    from backend.contracts import TaskSpec
    from backend.database import MIGRATIONS
    from backend.store import Store

    path, copy = tmp_path / "db", tmp_path / "copy"
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    spec = TaskSpec(name="trip", origin="TPE", destination="SPK", rolling_days=1)
    key = store.create_task(spec, now)["id"]
    run = store.enqueue(key, now)
    store.claim(now)
    offers = [dict(source="Ct", price_minor=50000, ticketing_minutes=120)]
    store.record_price(run["id"], now.date(), "Ct", now, "price", 50000, offers=offers)
    maintenance.backup_database(path, copy)
    assert Store(copy).list_prices(key)[0]["offers"] == offers
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with pytest.raises(RuntimeError, match="fare offers"), store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0009")
    assert store.schema_ready()
    row, = store.list_prices(key)
    assert row["offers"] == offers and row["diagnostic"] is None


def test_enriched_comparisons_survive_backup_and_restore(tmp_path):
    from datetime import UTC, datetime

    from backend.contracts import TaskSpec
    from backend.store import Store

    path, backup, restored = (tmp_path / name for name in ("db", "backup", "restored"))
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    spec = TaskSpec(name="trip", origin="TPE", destination="SPK", rolling_days=1,
                    enrich_conditions=True)
    key = store.create_task(spec, now)["id"]
    rid = store.enqueue(key, now)["id"]
    store.claim(now)
    base = [dict(source="Ct", price_minor=n) for n in (50000, 51000, 52000)]
    store.record_price(rid, now.date(), "Ct", now, "price", 50000, offers=base)
    # A full comparison exceeds the previous 8 KiB limit for a single source.
    bags = [
        dict(segment=1, sequence=i, passenger="adult", check_in="20KG",
             carry_on="7KG", personal="1件", combined_kg=7)
        for i in range(8)
    ]
    rules = [
        dict(kind="change", passenger="adult", usage="完全未使用", allowed=True,
             period=f"起飛前{i}小時內", fee=f"TWD{i * 100}/人")
        for i in range(1, 13)
    ]
    offers = [dict(item, baggage=bags, penalties=rules) for item in base]
    store.enrich_offers(rid, now.date(), "Ct", offers)
    store.finish(rid, "partial", now, completed=1)
    maintenance.backup_database(path, backup)
    maintenance.restore_database(backup, restored)
    copy = Store(restored)
    assert copy.get_run(rid)["snapshot"]["enrich_conditions"] is True
    assert copy.list_prices(key)[0]["offers"] == offers


@pytest.mark.parametrize("field,value", [
    ("condition_status", "matched"),
    ("baggage_evidence", "detail"),
    ("penalties_status", "provided"),
])
def test_legacy_task_new_evidence_blocks_downgrade_after_restore(tmp_path, field, value):
    from datetime import UTC, datetime

    from alembic import command
    from alembic.config import Config

    from backend.contracts import TaskSpec
    from backend.database import MIGRATIONS
    from backend.store import Store

    path, backup, restored = (tmp_path / name for name in ("db", "backup", "restored"))
    migrate(path, "0012")
    assert not Database(path).schema_ready()
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    spec = TaskSpec(name="trip", origin="TPE", destination="BKI", rolling_days=2,
                    enrich_conditions=True)
    task = store.create_task(spec, now)
    run = store.enqueue(task["id"], now)
    store.claim(now)
    offers = [{"source": "Ct", "price_minor": 50000, field: value}]
    store.record_price(run["id"], now.date(), "Ct", now, "price", 50000, offers=offers)
    maintenance.backup_database(path, backup)
    maintenance.restore_database(backup, restored)
    copy = Store(restored)
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with pytest.raises(RuntimeError, match="offers contain enrichment"), copy.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0012")
    assert copy.schema_ready()


def test_stop_details_survive_rejected_downgrade(tmp_path):
    from datetime import UTC, datetime

    from alembic import command
    from alembic.config import Config
    from backend.contracts import TaskSpec
    from backend.database import MIGRATIONS
    from backend.store import Store

    db = tmp_path / "db"
    migrate(db)
    store = Store(db)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    task = store.create_task(TaskSpec(name="trip", origin="TPE", destination="BKI", rolling_days=1), now)
    run = store.enqueue(task["id"], now)
    store.claim(now)
    store.finish(run["id"], "failed", now, error="rate_limited", requests=1,
                 stop_detail="http_403", stop_source="Ct")
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with pytest.raises(RuntimeError, match="stop diagnostics"), store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0015")
    assert store.schema_ready()
    assert store.get_run(run["id"])["stop_detail"] == "http_403"
