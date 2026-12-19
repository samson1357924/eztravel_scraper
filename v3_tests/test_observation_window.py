"""One-time observation, strict exception and queued delivery behavior."""

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.alerts import deliver_due, evaluate_run
from backend.contracts import TaskSpec
from backend.observation_window import deadline
from backend.store import Store, migrate


NOW = datetime(2027, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = date(2027, 2, 15)
SPEC = TaskSpec(
    name="fare",
    origin="SPK",
    destination="TPE",
    best_fare=True,
    history_low=True,
    notify_first=True,
    start_date=DAY,
    end_date=DAY,
    observe=True,
    sources=("Ct",),
)


def test_deadline_uses_exact_departure_and_first_known_schedule():
    task = {"created_at": NOW.isoformat()}
    assert deadline(task, SPEC, []) == NOW + timedelta(days=4)
    rows = [
        {"flight": None},
        {"flight": {"departure": "invalid"}},
        {"flight": {"departure": "2027-02-15T08:00:00"}},
        {"flight": {"departure": "2027-02-15T07:59:00+08:00"}},
    ]
    for row in rows:
        row["finished_at"] = NOW.isoformat()
    assert deadline(task, SPEC, rows) == NOW + timedelta(days=5)
    assert deadline(task, SPEC, rows[-1:]) == NOW + timedelta(days=4)
    late = {"created_at": "2027-02-13T00:00:00+00:00"}
    assert deadline(late, SPEC, rows) is None
    early = {"created_at": "2026-01-01T00:00:00+00:00"}
    assert deadline(early, SPEC, []) == datetime(2026, 1, 8, tzinfo=UTC)
    override = NOW + 240 * HOUR
    spec = SPEC.model_copy(update={"observe_until": override})
    assert deadline(task, spec, rows) == override


@pytest.mark.parametrize("changes", [
    {"observe_until": "2027-01-01T10:00:00"},
    {"observe": False, "observe_until": NOW},
    {"best_fare": False},
    {"pair_with": "unknown"},
    {"observe": False, "best_fare": False, "pair_with": "a" * 32},
])
def test_invalid_settings(changes):
    with pytest.raises(ValueError):
        TaskSpec.model_validate(SPEC.model_dump() | changes)


@pytest.fixture
def series(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    key = store.create_task(SPEC, NOW)["id"]

    def quote(hour, price, delay=0):
        now = NOW + hour * HOUR
        rid = store.enqueue(key, now)["id"]
        assert store.claim(now)["id"] == rid
        store.record_price(rid, DAY, "Ct", now, "price", price)
        store.finish(rid, "succeeded", now, completed=1)
        events = evaluate_run(store, rid, now + delay * HOUR, ["telegram"])
        store.evaluation_complete(rid)
        return events

    return store, key, quote


def test_strict_low_exception_and_normal_alerts_resume(series):
    store, _, quote = series
    for hour in range(7):
        assert not quote(hour, 100)
    assert not quote(7, 90)
    assert not quote(8, 81)
    (event,) = quote(9, 80)
    assert event["rule"] == "history_low"
    assert not quote(10, 80)
    (result,) = deliver_due(Store(store.path), NOW + 10 * HOUR, lambda *_: True)
    assert result["status"] == "sent"
    assert not quote(96, 81)
    assert quote(97, 79)


def test_delayed_first_cannot_escape_window(series):
    _, _, quote = series
    assert not quote(95, 100, delay=2)
    assert quote(98, 99)


def test_retry_respects_extended_window(series):
    store, key, quote = series
    assert quote(96, 100)
    (result,) = deliver_due(store, NOW + 96 * HOUR, lambda *_: False)
    assert result["status"] == "retry"
    extended = SPEC.model_copy(update={"observe_until": NOW + 120 * HOUR})
    store.update_task(key, extended, 1, NOW + 96 * HOUR)
    (result,) = deliver_due(
        Store(store.path), NOW + 97 * HOUR, lambda *_: pytest.fail("leaked alert")
    )
    assert result["status"] == "failed"


@pytest.mark.parametrize("hours", [96, 97])
def test_late_schedule_does_not_reopen_closed_window(series, hours):
    store, key, _ = series
    now = NOW + hours * HOUR
    rid = store.enqueue(key, now)["id"]
    assert store.claim(now)["id"] == rid
    store.record_price(
        rid, DAY, "Ct", now, "price", 100,
        flight={"departure": "2027-02-15T08:00:00"},
    )
    store.finish(rid, "succeeded", now, completed=1)
    (first,) = evaluate_run(store, rid, now, ["telegram"])
    assert first["rule"] == "first"


def test_zero_day_estimate_uses_only_first_timely_quote():
    task = {"created_at": "2027-02-10T00:00:00+00:00"}
    row = {
        "finished_at": "2027-02-10T00:01:00+00:00",
        "flight": {"departure": "2027-02-15T08:00:00"},
    }
    assert deadline(task, SPEC, []) is None
    assert deadline(task, SPEC, [row]) == datetime(2027, 2, 11, tzinfo=UTC)
    assert deadline(task, SPEC, [dict(row, flight=None), row]) is None
    late = dict(row, finished_at="2027-02-11T00:00:00+00:00")
    assert deadline(task, SPEC, [late]) is None
    early = dict(row, flight={"departure": "2027-02-15T07:59:00"})
    assert deadline(task, SPEC, [early]) is None


def test_timezone_edit_cannot_reopen_completed_observation(series):
    from backend.database import Conflict
    from backend.reports import send_reports
    from v3_tests.test_reports import Telegram

    store, key, _ = series
    channel = Telegram()
    end = NOW + timedelta(days=4)
    assert send_reports(store, channel, end) == 1
    changed = SPEC.model_copy(update={"timezone": "UTC"})
    assert deadline(store.get_task(key), changed, []) == end + timedelta(days=1)
    with pytest.raises(Conflict):
        store.update_task(key, changed, 1, end + HOUR)
    assert not send_reports(Store(store.path), channel, end + timedelta(days=1))


def test_silent_window_establishes_low_even_without_an_alert(series):
    store, key, quote = series
    assert not quote(1, 100)
    assert not quote(96, 120)
    assert not quote(97, 100)
    (event,) = quote(98, 99)
    assert event["rule"] == "history_low"
    assert event["payload"]["baseline_minor"] == 100
