import sqlite3

import pytest

from backend.maintenance import backup_database, restore_database


def test_backup_includes_wal_and_restore_requires_new_path(tmp_path):
    from backend.database import migrate

    source = tmp_path / "source.db"
    migrate(source)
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
    with pytest.raises(ValueError, match="single legacy source"):
        import_legacy(store, old, **kwargs)
    kwargs["confirm_single_source"] = True
    import_legacy(store, old, **kwargs)
    import_legacy(store, old, **kwargs)
    with store.engine.connect() as conn:
        rows = conn.execute(select(legacy_baselines)).mappings().all()
        assert len(rows) == 1 and rows[0]["price_minor"] == 123400
    with old.open("wb") as stream:
        stream.truncate(8_000_001)
    with pytest.raises(ValueError, match="大小"):
        import_legacy(store, old, **kwargs)
    old.write_text(json.dumps({"notified": {str(i): 1 for i in range(10_001)}}))
    with pytest.raises(ValueError, match="too many"):
        import_legacy(store, old, **kwargs)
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
                    started_at=f"2020-01-0{i + 1}T00:00:00+00:00",
                    finished_at=(
                        f"2020-01-0{i + 1}T00:00:01+00:00"
                        if status == "succeeded"
                        else None
                    ),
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
    # Preserve the task's whole baseline until collection and evaluation finish.
    assert retain_observations(store, datetime(2021, 1, 1, tzinfo=UTC)) == 0
    with store.write() as conn:
        conn.execute(runs.update().where(runs.c.id == "3").values(status="interrupted"))
    assert retain_observations(store, datetime(2021, 1, 1, tzinfo=UTC)) == 1
    with store.engine.connect() as conn:
        assert set(conn.execute(select(price_observations.c.id)).scalars()) == {
            "0",
            "2",
            "3",
        }
    store.engine.dispose()


def test_legacy_cents_are_exact(tmp_path):
    from decimal import Decimal, localcontext
    from backend.maintenance import legacy_price_minor
    from state_util import _read_dict_strict

    old = tmp_path / "old.json"
    old.write_text(
        '{"amounts":[1234.56,92233720368547758.07,92233720368547758.08,1234.56000000000001]}'
    )
    maximum = 2**63 - 1
    with localcontext() as ctx:
        ctx.prec = 3
        normal, limit, overflow, fractional = _read_dict_strict(
            old, exact_decimal=True
        )["amounts"]
        assert legacy_price_minor(normal, maximum) == 123456
        assert legacy_price_minor(limit, maximum) == maximum
        for invalid in (overflow, fractional, Decimal("1e-999999999")):
            with pytest.raises(ValueError):
                legacy_price_minor(invalid, maximum)


def test_import_cli_requires_source_confirmation(capsys):
    from backend.maintenance import main

    with pytest.raises(SystemExit) as exc:
        main(
            [
                "import-legacy",
                "db",
                "old",
                "--task-id",
                "t",
                "--origin",
                "TPE",
                "--destination",
                "NRT",
                "--source",
                "Ct",
            ]
        )
    assert exc.value.code == 2
    assert "--confirm-single-source" in capsys.readouterr().err


def test_upgrade_closes_only_unscheduled_retries(tmp_path):
    from datetime import UTC, datetime
    from backend.contracts import TaskSpec
    from backend.schema import deliveries, notification_events
    from backend.store import Store, migrate

    path = tmp_path / "old.db"
    migrate(path, "0003")
    old = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    spec = TaskSpec(
        name="trip",
        origin="TPE",
        destination="KIX",
        start_date=now.date(),
        end_date=now.date(),
    )
    key = old.create_task(spec, now)["id"]
    run = old.enqueue(key, now)["id"]
    with old.write() as conn:
        conn.execute(
            notification_events.insert().values(
                id="event",
                task_id=key,
                run_id=run,
                rule="target",
                dedupe_key="unique",
                payload={},
                created_at=now.isoformat(),
            )
        )
        for channel, status, due in (
            ("line", "retry", None),
            ("telegram", "retry", now.isoformat()),
            ("email", "sent", None),
        ):
            conn.execute(
                deliveries.insert().values(
                    id=channel,
                    event_id="event",
                    channel=channel,
                    status=status,
                    attempts=1,
                    next_attempt_at=due,
                    updated_at=now.isoformat(),
                )
            )
    old.engine.dispose()
    migrate(path)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT channel, status, attempts, next_attempt_at FROM deliveries ORDER BY channel"
        ).fetchall() == [
            ("email", "sent", 1, None),
            ("line", "failed", 1, None),
            ("telegram", "retry", 1, now.isoformat()),
        ]
