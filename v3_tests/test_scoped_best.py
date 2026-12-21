"""Stored secondary fares are comparison evidence, not deliverable observations."""

from datetime import timedelta

import pytest

from backend.alerts import evaluate_run
from backend.best_fare import samples
from backend.contracts import TaskSpec
from backend.observation_window import deadline
from backend.reports import _leg, send_reports
from backend.store import FlightFilterConflict, Store, migrate
from v3_tests.test_itinerary import nonstop, via
from v3_tests.test_reports import Telegram
from v3_tests.test_scope_record import DAY, NOW, projection


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    return Store(path)


def spec(**settings):
    return TaskSpec(
        name="sample", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        direct_only=True, retain_connecting=True, best_fare=True, history_low=True,
        notify_first=True, sources=("Ct",), **settings,
    )


def switch(store, key, target, minute=1):
    previous = store.get_task(key)
    changed = TaskSpec.model_validate(dict(
        previous["spec"], direct_only=target == "direct", connecting_only=target == "connecting",
    ))
    store.update_task(key, changed, previous["version"], NOW + timedelta(minutes=minute))
    return changed


def record(store, key, minute, connecting, direct=408200, *, start=NOW, pending=False):
    now = start + timedelta(minutes=minute)
    rid = store.enqueue(key, now)["id"]
    snapshot = TaskSpec.model_validate(store.claim(now)["snapshot"])
    rows = {}
    if connecting:
        rows["connecting"] = projection(via(), connecting)
    if direct:
        rows["direct"] = projection([nonstop()], direct)
    offers = sorted((item["offers"][0] for item in rows.values()), key=lambda item: item["price_minor"])
    rows["all"] = dict(status="price", complete=True, price_minor=offers[0]["price_minor"], offers=offers)
    for scope in ("direct", "connecting"):
        rows.setdefault(scope, dict(status="error", complete=False))
    selected = rows.pop(snapshot.fare_scope)
    store.record_price(rid, DAY, "Ct", now, **selected, other_scopes=rows)
    store.finish(rid, "succeeded" if selected["complete"] else "failed", now, completed=1)
    if not pending:
        store.evaluation_complete(rid)
    return rid, now


@pytest.mark.parametrize("direct", [408200, None])
def test_inactive_low_not_replayed_on_switch(store, direct):
    key = store.create_task(spec(), NOW)["id"]
    record(store, key, 0, 200000, direct)
    current = switch(store, key, "connecting")
    rows = list(samples(store, key, current))
    assert [row["price_minor"] for row in rows] == [200000]
    assert _leg(store, store.get_task(key), current, rows, NOW)[1] is None
    assert not evaluate_run(store, *record(store, key, 2, 250000), ["telegram"])
    event, = evaluate_run(store, *record(store, key, 3, 190000), ["telegram"])
    assert event["rule"] == "history_low"
    assert event["payload"]["baseline_minor"] == 200000


def test_prior_direct_event_does_not_suppress_first_connection(store):
    from backend.alerts import deliver_due

    key = store.create_task(spec(), NOW)["id"]
    first, = evaluate_run(store, *record(store, key, 0, None), ["telegram"])
    assert first["rule"] == "first"
    deliver_due(store, NOW, lambda *_: True)
    switch(store, key, "connecting")
    second, = evaluate_run(store, *record(store, key, 2, 408200), ["telegram"])
    assert second["rule"] == "first"


@pytest.mark.parametrize("amount", [100000, None])
def test_summary_scope_and_idempotency(store, amount):
    end = NOW + timedelta(minutes=4)
    key = store.create_task(spec(observe=True, observe_until=end), NOW)["id"]
    record(store, key, 0, amount)
    telegram = Telegram()
    assert send_reports(store, telegram, end) == 1
    assert "直飛" in telegram.messages[0] and "4,082" in telegram.messages[0]
    assert "1,000" not in telegram.messages[0]
    switch(store, key, "connecting", minute=5)
    assert not send_reports(store, telegram, end + timedelta(minutes=1))
    switch(store, key, "direct", minute=6)
    assert not send_reports(store, telegram, end + timedelta(minutes=2))


@pytest.mark.parametrize("scope", ["connecting", "all"])
def test_first_leg_departure_sets_automatic_window(store, scope):
    # Noon in Taipei. Midnight on departure day rounds to zero days,
    # but a first leg departing at 21:00 rounds to a full day of observation.
    start = NOW - timedelta(days=5) + timedelta(hours=4)
    current = spec(observe=True).model_copy(update={
        "direct_only": False, "connecting_only": scope == "connecting",
    })
    key = store.create_task(current, start)["id"]
    run, now = record(store, key, 0, 100000, start=start)
    rows = list(samples(store, key, current))
    assert "offers" not in rows[0] and rows[0]["flight"] is None
    assert deadline(store.get_task(key), current, rows) == start + timedelta(days=1)
    assert not evaluate_run(store, run, now, ["telegram"])
    assert not store.list_events(key)


def test_late_first_itinerary_cannot_reopen_automatic_window(store):
    start = NOW - timedelta(days=5) + timedelta(hours=4)
    current = spec(observe=True).model_copy(update={"direct_only": False, "connecting_only": True})
    key = store.create_task(current, start)["id"]
    run, now = record(store, key, 24 * 60, 100000, start=start)
    rows = list(samples(store, key, current))
    assert deadline(store.get_task(key), current, rows) is None
    event, = evaluate_run(store, run, now, ["telegram"])
    assert event["rule"] == "first"


@pytest.mark.parametrize("minute", [1, 4, 5])
def test_end_report_uses_scope_change_time_between_runs(store, minute):
    end = NOW + timedelta(minutes=4)
    key = store.create_task(spec(observe=True, observe_until=end), NOW)["id"]
    record(store, key, 0, 100000)
    if minute >= 4:
        with pytest.raises(FlightFilterConflict, match="pending"):
            switch(store, key, "connecting", minute=minute)
        telegram = Telegram()
        assert send_reports(Store(store.path), telegram, NOW + timedelta(minutes=minute)) == 1
        assert "直飛" in telegram.messages[0]
    current = switch(store, key, "connecting", minute=minute)
    # Another edit after the deadline must not obscure the switch time.
    store.update_task(key, current.model_copy(update={"name": "renamed"}), 2, end + timedelta(minutes=1))
    record(store, key, 5, 80000)
    telegram = Telegram()
    when = NOW + timedelta(minutes=6)
    assert send_reports(Store(store.path), telegram, when) == int(minute < 4)
    if minute < 4:
        message, = telegram.messages
        assert "轉機" in message and "1,000" in message
        assert "4,082" not in message and "800.00" not in message
    assert not send_reports(Store(store.path), telegram, when + timedelta(minutes=1))
