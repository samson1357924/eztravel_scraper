"""Only a proven retained series can change the scope of future notifications."""

import pytest

from backend.contracts import TaskSpec
from backend.database import Conflict
from backend.schema import deliveries
from backend.store import FlightFilterConflict, pending_scope_change, retained_history
from v3_tests import test_scope_record
from v3_tests.test_scope_record import NOW, record

active = test_scope_record.active


def spec(store, key):
    return TaskSpec.model_validate(store.get_task(key)["spec"])


def change(store, key, expected, **fields):
    task = store.get_task(key)
    updated = spec(store, key).model_copy(update=fields)
    if expected is None:
        return store.update_task(key, updated, task["version"], NOW)
    with pytest.raises(FlightFilterConflict) as caught:
        store.update_task(key, updated, task["version"], NOW)
    assert caught.value.reason == expected
    assert store.get_task(key) == task


def finish(active):
    store, _, run = active
    row = record(active)
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    return row


def test_pending_and_multi_channel_delivery_gates(active):
    store, key, run = active
    change(store, key, "active", direct_only=False)
    change(store, key, None, enabled=False)
    row = finish(active)
    change(store, key, "pending", direct_only=False)
    store.queue_event(row["id"], {"first"}, ["telegram", "line"], NOW)
    store.evaluation_complete(run)
    change(store, key, "pending", direct_only=False)
    with store.write() as conn:
        conn.execute(deliveries.update().where(deliveries.c.channel == "telegram").values(status="sent"))
        conn.execute(deliveries.update().where(deliveries.c.channel == "line").values(status="retry"))
        assert pending_scope_change(conn, key)
    change(store, key, "pending", retain_connecting=False)
    with store.write() as conn:
        conn.execute(deliveries.update().values(status="sent"))
        assert not pending_scope_change(conn, key)
    change(store, key, None, direct_only=False)
    change(store, key, None, direct_only=True)


def test_proven_scope_changes_keep_legacy_and_best_fare_guard(active):
    store, key, run = active
    finish(active)
    store.evaluation_complete(run)
    with store.engine.connect() as conn:
        assert retained_history(conn, key)
    change(store, key, "history", best_fare=True, notify_first=True, history_low=True)
    change(store, key, "history", direct_only=False, destination="KIX")
    change(store, key, "history", direct_only=False, retain_connecting=False)
    change(store, key, None, retain_connecting=False)
    change(store, key, "history", direct_only=False)
    change(store, key, None, direct_only=False, retain_connecting=True, connecting_only=True)
    assert spec(store, key).fare_scope == "connecting"
    omitted = spec(store, key).model_dump(exclude={"connecting_only"})
    with pytest.raises(FlightFilterConflict, match="omitted"):
        store.update_task(key, TaskSpec.model_validate(omitted), 3, NOW)
    change(store, key, None, direct_only=True, connecting_only=False)
    assert spec(store, key).fare_scope == "direct"


def test_failed_first_round_and_legacy_require_copy(active):
    store, key, run = active
    store.finish(run, "failed", NOW, error="provider")
    change(store, key, "history", direct_only=False)
    change(store, key, None, retain_connecting=False)
    # Without retained rows even a prior opt-in needs a copy to resume.
    change(store, key, "history", retain_connecting=True)
    legacy = store.create_task(spec(store, key), NOW)["id"]
    rid = store.enqueue(legacy, NOW)["id"]
    store.cancel(rid, NOW)
    change(store, legacy, "history", retain_connecting=True)
    copy = store.create_task(spec(store, legacy), NOW)["id"]
    change(store, copy, None, retain_connecting=True)


def test_pair_guard_both_directions_with_history(active):
    store, base, run = active
    store.finish(run, "failed", NOW, error="provider")
    outbound = spec(store, base).model_copy(update=dict(best_fare=True, notify_first=True, history_low=True))
    key = store.create_task(outbound, NOW)["id"]
    store.enqueue(key, NOW)
    rid = store.claim(NOW)["id"]
    finish((store, key, rid))
    store.evaluation_complete(rid)
    inbound = outbound.model_copy(update=dict(origin="TPE", destination="BKI", pair_with=key))
    back = store.create_task(inbound, NOW)["id"]
    change(store, key, "paired", direct_only=False, connecting_only=True)
    with pytest.raises(Conflict, match="incompatible"):
        change(store, back, None, direct_only=False)
    change(store, back, None, pair_with=None)
    change(store, key, None, direct_only=False, connecting_only=True)
    with pytest.raises(Conflict, match="incompatible"):
        change(store, back, None, pair_with=key, direct_only=False)


def test_repurposed_task_cannot_unlock_different_route(active):
    store, key, run = active
    finish(active)
    store.evaluation_complete(run)
    change(store, key, None, retain_connecting=False)
    change(store, key, None, destination="KIX")
    change(store, key, "history", retain_connecting=True)
    change(store, key, None, destination="TPE")
    change(store, key, None, retain_connecting=True)
