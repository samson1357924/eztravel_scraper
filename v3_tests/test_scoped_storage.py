"""Offline migration, backup and retention for itinerary scopes."""

from contextlib import closing
import sqlite3

from alembic import command
from alembic.config import Config
import pytest

from backend.database import MIGRATIONS, migrate
from backend.maintenance import backup_database, restore_database, retain_observations
from backend.store import Store
from v3_tests.test_retention_integrity import START, CUTOFF, task, record


def downgrade(store):
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0011")


def setup_store(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    key = task(store)
    for i in range(4):
        record(store, key, i, 1000 + i)
    return store, key


def test_migrate_infers_collection_scope_legacy_and_corrupt(tmp_path):
    store, key = setup_store(tmp_path)
    downgrade(store)
    backup_database(store.path, tmp_path / "legacy")
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE runs SET snapshot=json_set(snapshot,'$.direct_only',1=1) WHERE rowid=1")
        db.execute("UPDATE runs SET snapshot=json_set(snapshot,'$.direct_only',json('true')) WHERE rowid=2")
        db.execute("UPDATE runs SET snapshot=json_remove(snapshot,'$.direct_only') WHERE rowid=3")
        db.execute("UPDATE runs SET snapshot='broken' WHERE rowid=4")
        old = db.execute("SELECT rowid,* FROM price_observations ORDER BY rowid").fetchall()
    migrate(store.path)
    with closing(sqlite3.connect(store.path)) as db:
        rows = db.execute("SELECT rowid,* FROM price_observations ORDER BY rowid").fetchall()
        assert [row[:15] + row[17:] for row in rows] == old
        assert [row[15:17] for row in rows] == [
            ("unknown", 1), ("direct", 1), ("all", 1), ("unknown", 1),
        ]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_migration_quarantines_ambiguous_scope_keys(tmp_path):
    store, _ = setup_store(tmp_path)
    downgrade(store)
    with closing(sqlite3.connect(store.path)) as db, db:
        # SQLite reads the first occurrence while TaskSpec reads the last.
        db.executemany("UPDATE runs SET snapshot=? WHERE rowid=?", [
            ('{"mode":"detail","direct_only":false,"direct_only":true}', 1),
            ('{"mode":"detail","direct_only":true,"direct_only":false}', 2),
            ('{"mode":"detail","mode":"calendar"}', 3),
            (b'{"mode":"detail","direct_only":true}', 4),
        ])
    migrate(store.path)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT DISTINCT scope FROM price_observations").fetchall() == [("unknown",)]


@pytest.mark.parametrize("ddl", [
    "ALTER TABLE price_observations ADD COLUMN custom TEXT",
    "CREATE INDEX custom ON price_observations(task_id)",
    "CREATE TRIGGER custom AFTER INSERT ON price_observations BEGIN SELECT 1; END",
    "CREATE VIEW custom AS SELECT * FROM price_observations",
    "CREATE TABLE custom(id TEXT REFERENCES price_observations(id))",
])
def test_migration_refuses_custom_dependency(tmp_path, ddl):
    path = tmp_path / "db"
    migrate(path, "0011")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(ddl)
    with pytest.raises(RuntimeError, match="unexpected"):
        migrate(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM alembic_version").fetchall() == [("0011",)]


def test_scoped_siblings_preserve_lows_and_selected_across_restore(tmp_path):
    store, _ = setup_store(tmp_path)
    with closing(sqlite3.connect(store.path)) as db, db:
        insert = """
            INSERT INTO price_observations
            SELECT id || :scope, run_id, task_id, origin, destination, source, mode,
                   departure_date, observed_at, status, complete, verified,
                   CASE WHEN rowid=2 THEN 1 ELSE price_minor END, currency,
                   :scope, :selected, flight, offers, diagnostic
            FROM price_observations WHERE selected=1"""
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, dict(scope="direct", selected=1))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, dict(scope="all", selected=0))
        for scope in ("direct", "connecting"):
            db.execute(insert, dict(scope=scope, selected=0))
    backup_database(store.path, tmp_path / "backup")
    restore_database(tmp_path / "backup", tmp_path / "copy")
    restored = Store(tmp_path / "copy")
    with pytest.raises(RuntimeError, match="scoped fares"):
        downgrade(restored)
    assert retain_observations(restored, CUTOFF) == 3
    with closing(sqlite3.connect(restored.path)) as db:
        assert db.execute(
            "SELECT scope,min(price_minor),count(*) FROM price_observations GROUP BY scope ORDER BY scope"
        ).fetchall() == [("all", 1000, 3), ("connecting", 1, 3), ("direct", 1, 3)]


def test_guard_before_observations(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    key = task(store, retain_connecting=True)
    store.enqueue(key, START)
    with pytest.raises(RuntimeError, match="scoped fares"):
        downgrade(store)
    assert store.schema_ready()
