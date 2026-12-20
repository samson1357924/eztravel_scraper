"""Exercise dry-run and verified, atomic maintenance against local snapshots."""

from datetime import UTC, date, datetime, timedelta
import json

import pytest

from backend.contracts import TaskSpec
from backend.history import calendar_rows
from backend.maintenance import main
from backend.store import FlightFilterConflict, Store, migrate

NOW = datetime(2020, 1, 1, tzinfo=UTC)
DAY = date(2020, 1, 20)
CUTOFF = "2021-01-01T00:00:00Z"


def test_preview_and_verified_prune(tmp_path, capsys):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="private",
        origin="TPE",
        destination="KIX",
        start_date=DAY,
        end_date=DAY,
        sources=["Ct"],
    )
    key = store.create_task(spec, NOW)["id"]
    ids = []
    for hour in range(105):
        now = NOW + timedelta(hours=hour)
        # A rollback makes the third inserted run the newest usable one by
        # created_at. It is neither latest by id nor latest by finished_at.
        created = NOW + timedelta(hours=150) if hour == 2 else now
        rid = store.enqueue(key, created)["id"]
        ids.append(rid)
        store.claim(now)
        price = store.record_price(rid, DAY, "Ct", now, "price", 10000 + hour)
        store.finish(rid, "succeeded", now, completed=1)
        if hour == 1:
            store.queue_event(price["id"], ["target"], ["line"], now)
        store.evaluation_complete(rid)

    later = NOW + timedelta(hours=200)
    failed = store.enqueue(key, later)["id"]
    ids.append(failed)
    store.claim(later)
    store.finish(failed, "failed", later, completed=0, error="provider")
    prior_health = store.health()

    def command(*args):
        main([str(arg) for arg in args])
        output = capsys.readouterr().out
        assert "private" not in output
        return json.loads(output)

    initial = command("status", path)
    assert initial["database_bytes"] > 0 and initial["wal_bytes"] >= 0
    assert initial["rows"]["runs"] == 106 and initial["rows"]["deliveries"] == 1
    assert initial["minimum_days"] == 7 and initial["preserve_audit"]
    original = calendar_rows(store, key, DAY, DAY)
    args = ["retain", str(path), "--before", CUTOFF, "--runs-before", CUTOFF]
    preview = command(*args, "--dry-run")
    assert preview["observations"] == 102
    assert preview["runs"] == 3
    assert preview["dry_run"]
    assert command("status", path)["rows"] == initial["rows"]

    with pytest.raises(SystemExit):
        main(args)
    with pytest.raises(FileExistsError):
        main(args + ["--backup", str(path)])
    assert command("status", path)["rows"] == initial["rows"]

    with store.write() as conn:
        for rid, bad in ((ids[3], "bad"), (ids[4], 1.5)):
            conn.exec_driver_sql(
                "UPDATE runs SET completed=?, planned=? WHERE id=?", (bad, bad, rid)
            )
    assert command(*args, "--dry-run")["runs"] == 1
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE runs SET completed=1, planned=1 WHERE id IN (?,?)", (ids[3], ids[4])
        )

    # The fourth and fifth runs would otherwise be pruned. Local times
    # can refer to instants after the UTC cutoff. Keep the newest run unchanged.
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE runs SET created_at=? WHERE id=?",
            ("2020-01-01T03:00:00-08:00", ids[3]),
        )
        conn.exec_driver_sql("UPDATE runs SET finished_at='!bad' WHERE id=?", (ids[4],))
    assert command(*args[:-1], "2020-01-01T08:00:00Z", "--dry-run")["runs"] == 1
    with store.write() as conn:
        for hour in (3, 4):
            stamp = (NOW + timedelta(hours=hour)).isoformat()
            conn.exec_driver_sql(
                "UPDATE runs SET created_at=?, finished_at=? WHERE id=?",
                (stamp, stamp, ids[hour]),
            )
        conn.exec_driver_sql(
            "CREATE TABLE notes(run TEXT REFERENCES RUNS(id) ON DELETE CASCADE)"
        )
        conn.exec_driver_sql("INSERT INTO notes VALUES (?)", (ids[3],))
    for flags in (["--dry-run"], ["--backup", str(tmp_path / "blocked")]):
        with pytest.raises(ValueError, match="dependent table.*notes"):
            main(args + flags)
    assert command("status", path)["rows"] == initial["rows"]
    with store.write() as conn:
        assert conn.exec_driver_sql("SELECT run FROM notes").scalar_one() == ids[3]
        conn.exec_driver_sql("DROP TABLE notes")
        conn.exec_driver_sql("CREATE TABLE local_notes(note TEXT)")
    snapshot = tmp_path / "snapshot"
    result = command(*args, "--backup", snapshot)
    assert result == {**preview, "dry_run": False}
    assert command("status", snapshot)["rows"] == initial["rows"]
    rows = command("status", path)["rows"]
    assert rows["price_observations"] == 3 and rows["runs"] == 103
    assert rows["deliveries"] == rows["notification_events"] == 1
    assert calendar_rows(Store(path), key, DAY, DAY) == original
    assert {row["id"] for row in store.list_runs(limit=500)} == set(ids[:3] + ids[6:])
    assert command(*args, "--dry-run")["runs"] == 0
    assert store.health() == prior_health
    assert store.get_task(key)["flight_filter_lock"] == "history"
    with pytest.raises(FlightFilterConflict):
        store.update_task(key, spec.model_copy(update={"direct_only": True}), 1, later)


def test_guard_invalid_cutoff_before_backup(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    backup = tmp_path / "backup"
    with pytest.raises(SystemExit):
        main(
            [
                "retain",
                str(path),
                "--before",
                CUTOFF,
                "--runs-before",
                "2021-01-01",
                "--backup",
                str(backup),
            ]
        )
    assert not backup.exists()


def test_status_requires_migration(tmp_path, capsys):
    path = tmp_path / "old"
    migrate(path, "0007")
    with pytest.raises(SystemExit):
        main(["status", str(path)])
    assert "migrate first" in capsys.readouterr().err
