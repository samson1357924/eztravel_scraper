"""Exercise catalog migration and retention against synthetic SQLite histories."""

from datetime import timedelta
import json

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy.exc import IntegrityError

from backend.database import MIGRATIONS, migrate
from backend.maintenance import (
    _check_retention_schema,
    backup_database,
    main,
    restore_database,
    retention_status,
)
from backend.store import Store
from v3_tests.test_retention_integrity import CUTOFF, DAY, START, task


def history(path, *, count=1, catalog=True):
    migrate(path)
    store = Store(path)
    key = task(store)
    for hour in range(count):
        now = START + timedelta(hours=hour)
        rid = store.enqueue(key, now)["id"]
        store.claim(now)
        offers = [dict(source="Ct", price_minor=1000 + hour + i) for i in range(4)]
        store.record_price(
            rid,
            DAY,
            "Ct",
            now,
            "price",
            1000 + hour,
            offers=offers[:3],
            catalog=dict(offers=offers, truncated=False) if catalog else None,
        )
        store.finish(rid, "succeeded", now, completed=1)
        store.evaluation_complete(rid)
    return store


def downgrade(store):
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0013")


def snapshot(store):
    with store.engine.connect() as conn:
        assert not conn.exec_driver_sql("PRAGMA foreign_key_check").first()
        return {
            table: conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY rowid").all()
            for table in ("price_observations", "fare_catalogs", "fare_catalog_entries")
        }


def test_legacy_summaries_never_become_catalogs(tmp_path):
    store = history(tmp_path / "db", catalog=False)
    original = snapshot(store)
    assert original["price_observations"] and not original["fare_catalogs"]
    downgrade(store)
    assert not store.schema_ready()
    restore_database(store.path, tmp_path / "legacy")
    migrate(tmp_path / "legacy")
    restored = Store(tmp_path / "legacy")
    assert restored.schema_ready()
    assert snapshot(restored) == original


@pytest.mark.parametrize("pruned", [False, True])
def test_restore_preserves_catalog_and_blocks_lossy_downgrade(tmp_path, pruned):
    store = history(tmp_path / "db")
    if pruned:
        with store.write() as conn:
            conn.exec_driver_sql("DELETE FROM fare_catalog_entries")
            conn.exec_driver_sql("UPDATE fare_catalogs SET pruned=1")
    original = snapshot(store)
    assert len(original["fare_catalog_entries"]) == (0 if pruned else 4)
    backup_database(store.path, tmp_path / "backup")
    restore_database(tmp_path / "backup", tmp_path / "copy")
    restored = Store(tmp_path / "copy")
    assert snapshot(restored) == original
    with pytest.raises(RuntimeError, match="fare catalogs"):
        downgrade(restored)
    assert restored.schema_ready()
    assert snapshot(restored) == original


def test_orphaned_entries_also_block_downgrade(tmp_path):
    store = history(tmp_path / "db")
    with store.engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("DELETE FROM fare_catalogs")
    with pytest.raises(RuntimeError, match="fare catalogs"):
        downgrade(store)
    assert store.schema_ready()
    assert retention_status(store)["rows"]["fare_catalog_entries"] == 4


def test_sqlite_catalog_constraints_and_indexes(tmp_path):
    store = history(tmp_path / "db")
    with store.write() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        for table, invalid in (
            (
                "fare_catalogs",
                [
                    "offer_count=-1",
                    "offer_count=501",
                    "offer_count=1.5",
                    "truncated=2",
                    "pruned=-1",
                    "detail_bytes=-1",
                    "detail_bytes=4194305",
                    "detail_bytes=1.5",
                ],
            ),
            (
                "fare_catalog_entries",
                [
                    "ordinal=-1",
                    "ordinal=500",
                    "ordinal=1.5",
                    "price_minor=0",
                    "price_minor=1.5",
                    "kind='all'",
                    "payload='{}'",
                    "payload=x''",
                    "payload=zeroblob(8193)",
                ],
            ),
        ):
            for assignment in [*invalid, "observation_id='missing'"]:
                with pytest.raises(IntegrityError):
                    conn.exec_driver_sql(
                        f"UPDATE {table} SET {assignment} WHERE rowid=1"
                    )
            with pytest.raises(IntegrityError):
                conn.exec_driver_sql(f"INSERT INTO {table} SELECT * FROM {table}")
        for predicate, index in (
            ("", "catalog_price"),
            (" AND kind='direct'", "catalog_kind_price"),
        ):
            plan = conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT payload FROM fare_catalog_entries "
                f"WHERE observation_id=?{predicate} ORDER BY price_minor, ordinal LIMIT 10",
                ("id",),
            ).all()
            assert any(index in row.detail for row in plan)
            assert not any("TEMP B-TREE" in row.detail for row in plan)


def test_retention_preview_counts_only_expired_catalogs(tmp_path, capsys):
    store = history(tmp_path / "db", count=4)
    with store.write() as conn:
        # Keep an expired header whose detail was already removed.
        conn.exec_driver_sql(
            "DELETE FROM fare_catalog_entries WHERE observation_id IN "
            "(SELECT observation_id FROM fare_catalogs WHERE rowid=2)"
        )
        conn.exec_driver_sql("UPDATE fare_catalogs SET pruned=1 WHERE rowid=2")
    original = snapshot(store)
    args = ["retain", str(store.path), "--before", CUTOFF.isoformat()]
    main(args + ["--dry-run"])
    preview = json.loads(capsys.readouterr().out)
    assert preview["observations"] == preview["fare_catalogs"] == 2
    assert preview["fare_catalog_entries"] == 4
    assert snapshot(store) == original
    main(args + ["--backup", str(tmp_path / "backup")])
    assert json.loads(capsys.readouterr().out) == {**preview, "dry_run": False}
    assert snapshot(Store(tmp_path / "backup")) == original
    remaining = snapshot(store)
    counts = retention_status(store)["rows"]
    for table, rows in original.items():
        n = 4 if table == "fare_catalog_entries" else 1
        assert remaining[table] == rows[:n] + rows[-n:]
        assert counts[table] == len(remaining[table])


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TRIGGER custom AFTER DELETE ON fare_catalogs BEGIN SELECT 1; END",
        "CREATE TEMP TRIGGER custom AFTER DELETE ON fare_catalog_entries BEGIN SELECT 1; END",
        "CREATE TABLE custom(id TEXT REFERENCES FARE_CATALOGS(observation_id) ON DELETE CASCADE)",
        "CREATE TABLE custom(id TEXT REFERENCES fare_catalog_entries(ordinal) ON DELETE SET NULL)",
        "ALTER TABLE fare_catalog_entries RENAME TO custom",
        "DROP TABLE fare_catalog_entries",
        "PRAGMA foreign_keys=OFF",
    ],
)
def test_retention_guard_rejects_other_side_effects(tmp_path, ddl):
    path = tmp_path / "db"
    migrate(path)
    with Store(path).engine.connect() as conn:
        conn.exec_driver_sql(ddl)
        with pytest.raises(
            ValueError, match="trigger|dependent table|missing|foreign keys"
        ):
            _check_retention_schema(conn)


def test_restore_0014_then_prune_and_recover_from_pre_prune_backup(tmp_path):
    from backend.catalog_policy import update_policy
    from backend.catalog_retention import preview, prune

    store = history(tmp_path / "seed", count=3)
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with store.engine.begin() as conn:
        # Model catalogs already present before evidence capture was introduced.
        conn.exec_driver_sql("UPDATE fare_catalogs SET summary_proof=NULL")
        config.attributes["connection"] = conn
        command.downgrade(config, "0014")
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0014"

    backup_database(store.path, tmp_path / "legacy")
    copy = tmp_path / "upgraded"
    restore_database(tmp_path / "legacy", copy)
    migrate(copy)
    upgraded = Store(copy)
    before = snapshot(upgraded)
    assert len(before["fare_catalog_entries"]) == 12
    assert preview(upgraded, CUTOFF)["eligible_catalogs"] == 0
    update_policy(upgraded, version=1, days=1)
    backup_database(copy, tmp_path / "before")
    plan = preview(upgraded, CUTOFF)
    result = prune(upgraded, CUTOFF, **{
        key: plan[key] for key in ("version", "cutoff", "batch_token")
    })
    assert result["pruned_offers"] == 12
    after = snapshot(upgraded)
    assert not after["fare_catalog_entries"]
    assert after["price_observations"] == before["price_observations"]
    restore_database(tmp_path / "before", tmp_path / "recovered")
    assert snapshot(Store(tmp_path / "recovered")) == before
