"""Offline recovery and snapshot checks for catalog retention."""

from datetime import timedelta
import sqlite3

import pytest
from sqlalchemy import event

from backend.catalog_policy import read_policy, update_policy
from backend.catalog_retention import RetentionBusy, RetentionStorageError, preview, prune
from backend.maintenance import backup_database, restore_database
from v3_tests.test_catalog_store import catalog, stored
from v3_tests.test_scope_record import NOW, others, record
from v3_tests.test_scope_record import active as active


def seed(active, count):
    store, key, run = active
    for i in range(count):
        if i:
            store.enqueue(key, NOW)
            run = store.claim(NOW)["id"]
        offers = others(383400)["all"]["offers"]
        if count > 1:
            direct = offers[1]
            offers = [
                *offers,
                *(
                    dict(
                        direct,
                        price_minor=direct["price_minor"] + offset,
                        ticketing_minutes=offset,
                    )
                    for offset in range(1, 499)
                ),
            ]
        record((store, key, run), catalog=catalog(*offers))
        store.finish(run, "succeeded", NOW, completed=1)
        store.evaluation_complete(run)
    with store.engine.connect() as conn:
        version = read_policy(conn)["version"]
    return update_policy(store, version=version, days=1)


def run_batch(store, now, plan, **kwargs):
    return prune(
        store,
        now,
        version=plan["version"],
        cutoff=plan["cutoff"],
        batch_token=plan["batch_token"],
        **kwargs,
    )


@pytest.mark.parametrize("code,expected", [
    (sqlite3.SQLITE_FULL, RetentionStorageError),
    (sqlite3.SQLITE_BUSY, RetentionBusy),
])
def test_failure_rolls_back_and_retry_preserves_backup(active, tmp_path, code, expected):
    store, _, _ = active
    seed(active, 2)
    now = NOW + timedelta(days=30)
    plan = preview(store, now)
    assert plan["eligible_catalogs"] == 2
    before = stored(store)

    updates = 0

    def fail_second(conn, cursor, statement, parameters, context, executemany):
        nonlocal updates
        if statement.lstrip().upper().startswith("UPDATE FARE_CATALOGS SET PRUNED"):
            updates += 1
            if updates == 2:
                error = sqlite3.OperationalError("interrupted second write")
                error.sqlite_errorcode = code
                raise error

    event.listen(store.engine, "before_cursor_execute", fail_second)
    try:
        with pytest.raises(expected):
            run_batch(store, now, plan)
    finally:
        event.remove(store.engine, "before_cursor_execute", fail_second)
    headers, entries = stored(store)
    assert sum(row["pruned"] for row in headers) == 1
    assert len(entries) == 500
    assert len(before[1]) == 1000
    plan = preview(store, now)
    result = run_batch(store, now, plan)
    assert result["pruned_catalogs"] == 1
    headers, entries = stored(store)
    assert all(row["pruned"] for row in headers) and not entries
    backup_path = tmp_path / "backup.sqlite3"
    restored_path = tmp_path / "restored.sqlite3"
    backup_database(store.path, backup_path)
    restore_database(backup_path, restored_path)
    with sqlite3.connect(restored_path) as restored:
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert restored.execute(
            "SELECT pruned, offer_count FROM fare_catalogs ORDER BY observation_id"
        ).fetchall() == [(1, 500), (1, 500)]
        assert (
            restored.execute("SELECT count(*) FROM fare_catalog_entries").fetchone()[0]
            == 0
        )


def test_bounded_batches_resume_with_wal_reader(active):
    store, _, _ = active
    seed(active, 30)
    now = NOW + timedelta(days=30)
    plan = preview(store, now)
    assert plan["eligible_catalogs"] == 30
    reader = sqlite3.connect(store.path)
    try:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        reader.execute("BEGIN")
        assert (
            reader.execute("SELECT count(*) FROM fare_catalog_entries").fetchone()[0]
            == 15000
        )
        first = run_batch(store, now, plan, limit=10)
        assert first["pruned_catalogs"] == 10
        # A reader already holding a snapshot sees the original rows while the writer commits.
        assert (
            reader.execute("SELECT count(*) FROM fare_catalog_entries").fetchone()[0]
            == 15000
        )
        reader.commit()
        assert (
            reader.execute("SELECT count(*) FROM fare_catalog_entries").fetchone()[0]
            == 10000
        )
        total = first["pruned_catalogs"]
        while True:
            plan = preview(store, now)
            if not plan["eligible_catalogs"]:
                break
            batch = run_batch(store, now, plan, limit=10)
            assert 0 < batch["pruned_catalogs"] <= 10
            total += batch["pruned_catalogs"]
        assert total == 30
        headers, entries = stored(store)
        assert len(headers) == 30 and all(row["pruned"] for row in headers)
        assert not entries
        assert reader.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        reader.close()


@pytest.mark.parametrize("days, expected", [(None, 1), (1, 2)])
def test_policy_write_between_catalogs_stops_only_on_change(active, days, expected):
    store, _, _ = active
    policy = seed(active, 2)
    now = NOW + timedelta(days=30)
    plan = preview(store, now)
    starts = 0

    def concurrent_save(conn, cursor, statement, *args):
        nonlocal starts
        if statement == "BEGIN IMMEDIATE":
            starts += 1
            if starts == 2:
                update_policy(store, version=policy["version"], days=days)

    event.listen(store.engine, "before_cursor_execute", concurrent_save)
    try:
        result = run_batch(store, now, plan)
    finally:
        event.remove(store.engine, "before_cursor_execute", concurrent_save)
    assert result["pruned_catalogs"] == expected
    headers, entries = stored(store)
    assert sum(row["pruned"] for row in headers) == expected
    assert len(entries) == (2 - expected) * 500
    assert preview(store, now)["days"] == days
