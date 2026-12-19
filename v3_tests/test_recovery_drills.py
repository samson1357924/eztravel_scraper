"""Offline drills on private disposable databases only."""

from contextlib import closing
import errno
import sqlite3

from alembic import command
import pytest

from backend import maintenance
from backend.database import Database, migrate


@pytest.mark.parametrize("operation", ["backup", "restore"])
def test_lock_timeout_leaves_no_destination_and_allows_retry(
    tmp_path, monkeypatch, operation
):
    source = tmp_path / "source.sqlite"
    target = tmp_path / "fresh.sqlite"
    migrate(source)
    monkeypatch.setattr(maintenance, "_BACKUP_STALL_SECONDS", 0.05)
    with closing(sqlite3.connect(source)) as holder:
        # WAL normally permits readers. Use rollback mode for an exclusive lock.
        assert holder.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        holder.execute("BEGIN EXCLUSIVE")
        with pytest.raises(TimeoutError, match="stalled"):
            maintenance.main([operation, str(source), str(target)])
        assert not target.exists()
        assert not list(tmp_path.glob(".backup-*"))
        holder.rollback()
    maintenance.main([operation, str(source), str(target)])
    with closing(sqlite3.connect(target)) as conn:
        maintenance._validate_snapshot(conn)


def test_disk_full_before_publish_preserves_original(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite"
    target = tmp_path / "fresh.sqlite"
    migrate(source)

    def no_space(fd):
        raise OSError(errno.ENOSPC, "simulated disk full")

    with monkeypatch.context() as patch:
        patch.setattr(maintenance.os, "fsync", no_space)
        with pytest.raises(OSError) as error:
            maintenance.backup_database(source, target)
        assert error.value.errno == errno.ENOSPC
    assert not target.exists()
    assert not list(tmp_path.glob(".backup-*"))
    maintenance.backup_database(source, target)
    with closing(sqlite3.connect(target)) as conn:
        maintenance._validate_snapshot(conn)


def test_failed_upgrade_rolls_back_ddl_and_keeps_offline_snapshot(
    tmp_path, monkeypatch
):
    live, saved, trial = [tmp_path / name for name in ("live", "saved", "trial")]
    migrate(live, "0007")
    with closing(sqlite3.connect(live)) as conn, conn:
        conn.execute("INSERT INTO worker_state VALUES (1, '2030-01-01T00:00:00+00:00')")
    maintenance.backup_database(live, saved)
    maintenance.restore_database(saved, trial)
    upgrade = command.upgrade

    def interrupt(config, revision):
        upgrade(config, revision)
        raise RuntimeError("simulated failure before commit")

    with monkeypatch.context() as patch:
        patch.setattr(command, "upgrade", interrupt)
        with pytest.raises(RuntimeError, match="simulated failure"):
            migrate(trial)
    for db in (trial, saved, live):
        with closing(sqlite3.connect(db)) as conn:
            maintenance._validate_snapshot(conn)
            assert conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone() == ("0007",)
            assert conn.execute("SELECT * FROM worker_state").fetchall() == [
                (1, "2030-01-01T00:00:00+00:00")
            ]
    fresh = tmp_path / "retry"
    maintenance.restore_database(saved, fresh)
    migrate(fresh)
    assert Database(fresh).schema_ready()
    with closing(sqlite3.connect(fresh)) as conn:
        maintenance._validate_snapshot(conn)
        assert conn.execute("SELECT heartbeat_at FROM worker_state").fetchone() == (
            "2030-01-01T00:00:00+00:00",
        )


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_backup_rejects_source_and_sidecars_through_parent_alias(tmp_path, suffix):
    source = tmp_path / "source.sqlite"
    migrate(source)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(FileExistsError):
        maintenance.backup_database(source, alias / (source.name + suffix))
    with closing(sqlite3.connect(source)) as conn:
        maintenance._validate_snapshot(conn)
    assert not list(tmp_path.glob(".backup-*"))


def test_backup_progress_after_restart_and_bounded_restarts(monkeypatch):
    class Source:
        def __init__(self, pages):
            self.pages = pages

        def backup(self, dst, *, pages, progress, sleep):
            for remaining in self.pages:
                progress(sqlite3.SQLITE_OK, remaining, 100)

    times = iter(range(100))
    monkeypatch.setattr(maintenance.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(maintenance, "_BACKUP_STALL_SECONDS", 5)
    maintenance._copy_pages(Source([100, 80, 60, 100, 90, 80, 70, 60, 50]), None)
    with pytest.raises(TimeoutError, match="restarts"):
        maintenance._copy_pages(Source([100, 50, 100, 50, 100, 50, 100, 50, 100]), None)


def test_retain_rejects_sidecar_backup_before_deleting(tmp_path):
    from datetime import UTC, date, datetime, timedelta
    from backend.contracts import TaskSpec
    from backend.store import Store

    source = tmp_path / "source.sqlite"
    migrate(source)
    store = Store(source)
    now = datetime(2020, 1, 1, tzinfo=UTC)
    day = date(2020, 1, 20)
    task = store.create_task(
        TaskSpec(
            name="trip",
            origin="TPE",
            destination="KIX",
            start_date=day,
            end_date=day,
            sources=["Ct"],
        ),
        now,
    )["id"]
    for hour in range(103):
        when = now + timedelta(hours=hour)
        run = store.enqueue(task, when)["id"]
        store.claim(when)
        store.record_price(run, day, "Ct", when, "price", 10000 + hour)
        store.finish(run, "succeeded", when, completed=1)
        store.evaluation_complete(run)
    args = [
        "retain",
        str(source),
        "--before",
        "2021-01-01T00:00:00Z",
        "--runs-before",
        "2021-01-01T00:00:00Z",
    ]
    with pytest.raises(FileExistsError):
        maintenance.main(args + ["--backup", str(source) + "-journal"])
    with closing(sqlite3.connect(source)) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (103,)
        assert db.execute("SELECT count(*) FROM price_observations").fetchone() == (
            103,
        )
    saved, restored = tmp_path / "backup", tmp_path / "restored"
    maintenance.main(args + ["--backup", str(saved)])
    with closing(sqlite3.connect(source)) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] < 103
    maintenance.restore_database(saved, restored)
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (103,)
