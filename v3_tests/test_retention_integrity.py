"""Retention preserves the same alert decisions on historical runs."""

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.alerts import evaluate_run
from backend.contracts import TaskSpec
from backend.history import calendar_rows
from backend.maintenance import retain_observations
from backend.store import Store, migrate

START = datetime(2020, 1, 1, tzinfo=UTC)
DAY = date(2020, 3, 1)
CUTOFF = START + timedelta(days=30)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    return Store(path)


def task(store, **rules):
    spec = TaskSpec(
        name="retention",
        sources=["Ct"],
        origin="TPE",
        destination="KIX",
        start_date=DAY,
        end_date=DAY,
        **rules,
    )
    return store.create_task(spec, START)["id"]


def record(
    store, key, hour, amount, status="succeeded", *, observed=None, pending=False
):
    now = START + timedelta(hours=hour)
    rid = store.enqueue(key, now)["id"]
    store.claim(now)
    store.record_price(rid, DAY, "Ct", observed or now, "price", amount)
    store.finish(rid, status, now, completed=1)
    if pending:
        return rid
    events = evaluate_run(store, rid, now, ["line"])
    store.evaluation_complete(rid)
    return [e["rule"] for e in events]


@pytest.mark.parametrize("clean", [False, True])
def test_stable_low_and_relative_baseline(store, clean):
    key = task(store, history_low=True, relative_drop_pct=10, cooldown_minutes=0)
    record(store, key, 0, 10000)
    record(store, key, 1, 19000)
    record(store, key, 2, 20000)
    record(store, key, 3, 5000, "failed")
    record(store, key, 4, 4000, "cancelled")
    if clean:
        assert retain_observations(store, CUTOFF) == 2
    (row,) = calendar_rows(store, key, DAY, DAY)
    assert (row["price_minor"], row["low_minor"]) == (4000, 10000)
    assert not row["complete"]
    assert record(store, key, 5, 15000) == ["relative_drop"]
    assert record(store, key, 6, 9000) == ["history_low,relative_drop"]


@pytest.mark.parametrize("clean", [False, True])
def test_post_alert_peak_and_cached_exports(store, clean):
    key = task(store, notify_first=True, target_price_minor=10000, rearm_pct=10)
    record(store, key, 0, 20000)
    assert record(store, key, 1, 10000) == ["target"]
    record(store, key, 2, 12000)
    record(store, key, 3, 10500)
    for hour in range(4, 9):
        record(store, key, hour, 10500, observed=START + timedelta(hours=3))
    if clean:
        assert retain_observations(store, CUTOFF) >= 4
    assert record(store, key, 9, 10000) == ["rearm,target"]


def test_pending_protects_earlier_baseline(store):
    key = task(store, history_low=True)
    record(store, key, 0, 10000)
    pending = record(store, key, 1, 9000, pending=True)
    record(store, key, 2, 8000, pending=True)
    assert retain_observations(store, CUTOFF) == 0
    (event,) = evaluate_run(store, pending, CUTOFF, ["line"])
    assert event["rule"] == "history_low"


@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize("rollback", [0, 1])
def test_nonadvancing_export_cannot_lower_calendar_or_alert_baseline(
    store, clean, rollback
):
    key = task(store, history_low=True)
    record(store, key, 1, 10000)
    record(store, key, 2, 5000, observed=START + timedelta(hours=1 - rollback))
    if clean:
        retain_observations(store, CUTOFF)
    (prior,) = calendar_rows(store, key, DAY, DAY)
    assert prior["low_minor"] == 10000
    assert record(store, key, 3, 8000) == ["history_low"]
    if clean:
        retain_observations(store, CUTOFF)
    (new,) = calendar_rows(store, key, DAY, DAY)
    assert new["low_minor"] == 8000
