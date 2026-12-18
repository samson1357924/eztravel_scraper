"""Event history preserves neighboring records even in a damaged database."""

from contextlib import closing
import sqlite3

import pytest

from backend.dto import Event
from backend.store import Conflict, NotFound, Store, migrate
from v3_tests.test_alerts import HOUR, NOW, collect, task


REVISIONS = {"line": "v1:" + "1" * 64}


@pytest.fixture
def history(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    first = task(store, notify_first=True, target_price_minor=500000)
    second = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, first, 0, 400000, channels=REVISIONS)
    (delivery,) = store.list_deliveries(event["id"])
    store.record_delivery(delivery["id"], "failed", NOW, failure_reason="exhausted")
    collect(store, second, 1, 300000, channels=REVISIONS)
    good, bad = store.list_events(include_deliveries=True)
    return store, good, bad


def _assert_page(store, good, bad):
    page = store.list_events(include_deliveries=True)
    assert len(page) == 2
    assert page[0] == good
    for offset, row in enumerate(page):
        Event.model_validate(row).model_dump_json()
        assert store.list_events(limit=1, offset=offset, include_deliveries=True) == [
            row
        ]
    (summary,) = page[1]["deliveries"]
    assert summary["id"] == bad["deliveries"][0]["id"]
    assert (summary["status"], summary["attempts"]) == ("failed", 1)
    assert "channel_revision" not in summary
    return page[1]


@pytest.mark.parametrize(
    "damage",
    [
        "rule",
        "dedupe_key",
        "id",
        "task_id",
        "run_id",
        "runs.id",
        "runs.task_id",
        "runs.task_version",
    ],
)
def test_corrupt_event_metadata_keeps_summary_and_blocks_recovery(history, damage):
    store, good, bad = history
    # Corrupt a joined ID on both sides so the unreadable key still has a match.
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        if damage == "id":
            db.execute(
                "UPDATE deliveries SET event_id=CAST(X'FF' AS TEXT) WHERE event_id=?",
                (bad["id"],),
            )
        if damage == "runs.id":
            db.execute(
                "UPDATE notification_events SET run_id=CAST(X'FF' AS TEXT) WHERE id=?",
                (bad["id"],),
            )
        if damage.startswith("runs."):
            table, column = damage.split(".")
            key = bad["run_id"]
        else:
            table, column, key = "notification_events", damage, bad["id"]
        db.execute(
            f"UPDATE {table} SET {column}=CAST(X'FF' AS TEXT) WHERE id=?", (key,)
        )
        db.commit()
    invalid = _assert_page(store, good, bad)
    assert invalid["payload"] is None
    with pytest.raises(Conflict):
        store.recover_delivery(bad["deliveries"][0]["id"], NOW + HOUR, REVISIONS)


def test_null_event_time_keeps_summary_and_blocks_recovery(history):
    store, good, bad = history
    # The current schema enforces NOT NULL. Simulate an older unconstrained
    # table only in this test database, preserving all rows and their keys.
    with closing(sqlite3.connect(store.path)) as db:
        db.executescript("""
            PRAGMA foreign_keys=OFF;
            CREATE TABLE old_events AS SELECT * FROM notification_events;
            DROP TABLE notification_events;
            ALTER TABLE old_events RENAME TO notification_events;
        """)
        db.execute(
            "UPDATE notification_events SET created_at=NULL WHERE id=?", (bad["id"],)
        )
        db.commit()
    invalid = _assert_page(store, good, bad)
    assert invalid["created_at"] is None
    with pytest.raises(Conflict):
        store.recover_delivery(bad["deliveries"][0]["id"], NOW + HOUR, REVISIONS)


@pytest.mark.parametrize("missing", ["run", "task"])
def test_missing_resource_retains_not_found_and_delivery_history(history, missing):
    store, good, bad = history
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        if missing == "run":
            db.execute("DELETE FROM runs WHERE id=?", (bad["run_id"],))
        else:
            db.execute("DELETE FROM monitor_tasks WHERE id=?", (bad["task_id"],))
        db.commit()
    row = _assert_page(store, good, bad)
    if missing == "run":
        assert row["payload"] is None
    with pytest.raises(NotFound):
        store.recover_delivery(bad["deliveries"][0]["id"], NOW + HOUR, REVISIONS)
