import sqlite3

import pytest

from backend.maintenance import backup_database, restore_database


def test_backup_includes_wal_and_restore_requires_new_path(tmp_path):
    source = tmp_path / "source.db"
    backup = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE data (value INTEGER)")
        db.execute("INSERT INTO data VALUES (42)")
        db.commit()
        backup_database(source, backup)
        restore_database(backup, restored)
        with sqlite3.connect(restored) as copy:
            assert copy.execute("SELECT value FROM data").fetchone() == (42,)
        with pytest.raises(FileExistsError):
            restore_database(backup, restored)
    assert backup.stat().st_mode & 0o777 == 0o600


def test_legacy_mapping_is_atomic_and_idempotent(tmp_path):
    import json
    from datetime import UTC, datetime
    from sqlalchemy import select
    from backend.database import Database, migrate
    from backend.schema import legacy_baselines, monitor_tasks
    from backend.maintenance import import_legacy

    path = tmp_path / "db"
    migrate(path)
    store = Database(path)
    now = datetime.now(UTC)
    with store.write() as conn:
        conn.execute(
            monitor_tasks.insert().values(
                id="t",
                version=1,
                spec={
                    "origin": "TPE",
                    "destination": "NRT",
                    "mode": "detail",
                    "sources": ["Ct"],
                },
                created_at=now.isoformat(),
                updated_at=now.isoformat(),
            )
        )
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"notified": {"TPE->NRT|2027-01-01": 1234}}))
    kwargs = dict(task_id="t", origin="TPE", destination="NRT", source="Ct", now=now)
    import_legacy(store, old, **kwargs)
    import_legacy(store, old, **kwargs)
    with store.engine.connect() as conn:
        rows = conn.execute(select(legacy_baselines)).mappings().all()
        assert len(rows) == 1 and rows[0]["price_minor"] == 123400
    old.write_text(json.dumps({"notified": {"OTHER->NRT|2027-01-01": 12}}))
    with pytest.raises(ValueError):
        import_legacy(store, old, **kwargs)
    store.engine.dispose()


def test_retain_preserves_minimum_latest_and_active(tmp_path):
    from datetime import UTC, datetime
    from sqlalchemy import select
    from backend.database import Database, migrate
    from backend.schema import monitor_tasks, price_observations, runs
    from backend.maintenance import retain_observations

    path = tmp_path / "db"
    migrate(path)
    store = Database(path)
    with store.write() as conn:
        conn.execute(
            monitor_tasks.insert().values(
                id="t",
                version=1,
                spec={},
                created_at="2020-01-01",
                updated_at="2020-01-01",
            )
        )
        for i, (price, status) in enumerate(
            [
                (100, "succeeded"),
                (200, "succeeded"),
                (300, "succeeded"),
                (400, "running"),
            ]
        ):
            rid = str(i)
            conn.execute(
                runs.insert().values(
                    id=rid,
                    task_id="t",
                    task_version=1,
                    snapshot={},
                    status=status,
                    trigger="manual",
                    created_at="2020-01-01",
                )
            )
            conn.execute(
                price_observations.insert().values(
                    id=rid,
                    run_id=rid,
                    task_id="t",
                    origin="TPE",
                    destination="NRT",
                    source="Ct",
                    mode="detail",
                    departure_date="2027-01-01",
                    observed_at=f"2020-01-0{i + 1}T00:00:00+00:00",
                    status="price",
                    complete=True,
                    verified=False,
                    price_minor=price,
                    currency="TWD",
                )
            )
    assert retain_observations(store, datetime(2021, 1, 1, tzinfo=UTC)) == 1
    with store.engine.connect() as conn:
        assert set(conn.execute(select(price_observations.c.id)).scalars()) == {
            "0",
            "2",
            "3",
        }
    store.engine.dispose()
