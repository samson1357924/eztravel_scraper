"""Corrupt SQLite delivery rows must never block unrelated notifications."""

import pytest

from backend.alerts import deliver_due
from backend.dto import Delivery, Event
from backend.store import Conflict, Store, migrate
from v3_tests.test_alerts import HOUR, NOW, collect, task


@pytest.fixture
def batch(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    bad = task(store, notify_first=True, target_price_minor=500000)
    good = task(store, notify_first=True, target_price_minor=500000)
    (event,) = collect(store, bad, 0, 400000)
    collect(store, good, 1, 300000)
    (delivery,) = store.list_deliveries(event["id"])
    return store, delivery


@pytest.mark.parametrize(
    "column",
    [
        "channel",
        "channel_revision",
        "id",
        "recovered_at",
        "failure_reason",
        "updated_at",
        "next_attempt_at",
        "attempts",
    ],
)
def test_invalid_delivery_text_isolated(batch, column):
    store, delivery = batch
    with store.write() as conn:
        conn.exec_driver_sql(
            f"UPDATE deliveries SET {column}=CAST(X'FF' AS TEXT) WHERE id=?",
            (delivery["id"],),
        )
    page = [Event.model_validate(e) for e in store.list_events(include_deliveries=True)]
    assert len(page) == 2
    (bad,) = store.list_deliveries(delivery["event_id"])
    assert bad["channel"] is None
    assert "channel_revision" not in bad
    if column == "id":
        assert bad["id"].startswith("invalid-")
    else:
        assert bad["id"] == delivery["id"]
        with pytest.raises(Conflict):
            store.recover_delivery(bad["id"], NOW, {})
    sent = []
    diagnosed = []

    def send(channel, text):
        sent.append(text)
        return True

    results = deliver_due(store, NOW + HOUR, send, on_invalid=diagnosed.append)
    assert diagnosed == [bad["id"]]
    assert len(sent) == 1 and "TWD 3,000.00" in sent[0]
    assert sorted(d["status"] for d in results) == ["failed", "sent"]
    (failed,) = store.list_deliveries(delivery["event_id"])
    assert (failed["status"], failed["attempts"], failed["failure_reason"]) == (
        "failed",
        0,
        None,
    )
    assert deliver_due(store, NOW + 2 * HOUR, send) == []


def test_stale_invalid_row_does_not_overwrite_or_log(batch, monkeypatch):
    store, delivery = batch
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE deliveries SET channel_revision=CAST(X'FF' AS TEXT) WHERE id=?",
            (delivery["id"],),
        )
    retire = store.fail_invalid_delivery

    def record_first(raw, now):
        result = store.record_delivery(delivery["id"], "sent", now)
        assert Delivery.model_validate(result).status == "sent"
        assert "channel_revision" not in result
        return retire(raw, now)

    monkeypatch.setattr(store, "fail_invalid_delivery", record_first)
    assert deliver_due(store, NOW, pytest.fail, on_invalid=pytest.fail) == []
    (result,) = store.list_deliveries(delivery["event_id"])
    assert (result["status"], result["attempts"]) == ("sent", 1)


@pytest.mark.parametrize(
    "table,field", [("notification_events", "payload"), ("runs", "snapshot")]
)
def test_repaired_event_data_is_not_retired_or_logged(batch, monkeypatch, table, field):
    store, delivery = batch
    with store.engine.connect() as conn:
        row_id = (
            delivery["event_id"]
            if table == "notification_events"
            else conn.exec_driver_sql(
                "SELECT run_id FROM notification_events WHERE id=?",
                (delivery["event_id"],),
            ).scalar_one()
        )
        original = conn.exec_driver_sql(
            f"SELECT {field} FROM {table} WHERE id=?", (row_id,)
        ).scalar_one()
    with store.write() as conn:
        conn.exec_driver_sql(
            f"UPDATE {table} SET {field}=CAST(X'FF' AS TEXT) WHERE id=?", (row_id,)
        )

    retire = store.fail_invalid_delivery
    diagnosed = []

    def repair_then_retire(raw, now):
        with store.write() as conn:
            conn.exec_driver_sql(
                f"UPDATE {table} SET {field}=? WHERE id=?",
                (original, row_id),
            )
        result = retire(raw, now)
        assert result is None
        return result

    monkeypatch.setattr(store, "fail_invalid_delivery", repair_then_retire)
    assert deliver_due(store, NOW, pytest.fail, on_invalid=diagnosed.append) == []
    assert diagnosed == []
    (pending,) = store.list_deliveries(delivery["event_id"])
    assert pending["status"] == "pending"
    monkeypatch.setattr(store, "fail_invalid_delivery", retire)
    sent = deliver_due(store, NOW, lambda *args: True)
    assert len(sent) == 1 and sent[0]["status"] == "sent"


@pytest.mark.parametrize("offset", [-8, 8])
def test_retry_time_uses_actual_instant_before_batch_limit(batch, offset):
    from datetime import timedelta, timezone

    store, delivery = batch
    due = NOW + timedelta(microseconds=1)
    local = due.astimezone(timezone(timedelta(hours=offset)))
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE deliveries SET next_attempt_at=? WHERE id=?",
            (local.isoformat(), delivery["id"]),
        )
    assert not deliver_due(store, NOW, pytest.fail, limit=1)
    (sent,) = deliver_due(store, due, lambda *args: True, limit=1)
    assert sent["id"] == delivery["id"] and sent["status"] == "sent"
