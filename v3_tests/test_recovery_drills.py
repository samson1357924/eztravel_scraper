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


def test_failed_upgrade_rolls_back_ddl_and_keeps_offline_snapshot(tmp_path, monkeypatch):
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
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "0007",
            )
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
