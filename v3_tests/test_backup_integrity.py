import sqlite3
from contextlib import closing

import pytest

from backend import maintenance
from backend.database import Database, migrate


@pytest.mark.parametrize(
    "revision", ["0001", "0002", "0003", "0004", "0005", "0006", "0007"]
)
def test_restore_then_upgrade(tmp_path, revision):
    source, copy = tmp_path / "source", tmp_path / "copy"
    migrate(source, revision)
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("INSERT INTO worker_state VALUES (1, '2026-01-01T00:00:00+00:00')")
    maintenance.restore_database(source, copy)
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            revision,
        )
    migrate(copy)
    assert Database(copy).schema_ready()
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("SELECT * FROM worker_state").fetchall() == [
            (1, "2026-01-01T00:00:00+00:00")
        ]


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "CREATE TABLE unrelated(id)",
        "UPDATE alembic_version SET version_num='future'",
        "DROP TABLE pending_evaluations",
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
