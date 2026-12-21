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
    state = "price" if amount is not None else "sold_out"
    store.record_price(rid, DAY, "Ct", observed or now, state, amount)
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
    (event,) = evaluate_run(store, pending, START + timedelta(hours=3), ["line"])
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
    assert not prior["complete"]
    assert record(store, key, 3, 8000) == ["history_low"]
    if clean:
        retain_observations(store, CUTOFF)
    (new,) = calendar_rows(store, key, DAY, DAY)
    assert new["low_minor"] == 8000


@pytest.mark.parametrize("clean", [False, True])
def test_collections_before_clock_rollback_still_count(store, clean):
    key = task(store, history_low=True)
    record(store, key, 0, 10000)
    # A disabled channel must not hide this collection from later evaluations.
    rid = record(store, key, 2, 5000, pending=True)
    store.evaluation_complete(rid)
    if clean:
        retain_observations(store, CUTOFF)
    assert record(store, key, 1, 8000) == []
    (row,) = calendar_rows(store, key, DAY, DAY)
    assert row["low_minor"] == 5000
    assert record(store, key, 3, 4000) == ["history_low"]


@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize("export_hour", [1, 2])
def test_sold_out_blocks_older_prices_without_replacing_last_price(
    store, clean, export_hour
):
    key = task(store, history_low=True, relative_drop_pct=10)
    record(store, key, 0, 10000)
    record(store, key, 2, None, "empty")
    observed = START + timedelta(hours=export_hour)
    assert record(store, key, 3, 5000, observed=observed) == []
    if clean:
        retain_observations(store, CUTOFF)
    (row,) = calendar_rows(store, key, DAY, DAY)
    assert (row["price_minor"], row["low_minor"]) == (5000, 10000)
    assert not row["complete"]
    assert record(store, key, 4, 8000) == ["history_low,relative_drop"]
    if clean:
        retain_observations(store, CUTOFF)
    (row,) = calendar_rows(store, key, DAY, DAY)
    assert row["low_minor"] == 8000
    assert row["complete"]


@pytest.mark.parametrize("clean", [False, True])
def test_keep_both_latest_price_and_sold_out_time(store, clean):
    key = task(store, relative_drop_pct=10)
    record(store, key, 0, 10000)
    record(store, key, 1, 15000)
    record(store, key, 2, 20000)
    record(store, key, 4, None, "empty")
    record(store, key, 5, 9000, "failed")
    if clean:
        assert retain_observations(store, CUTOFF) == 1
    assert record(store, key, 6, 16000, observed=START + timedelta(hours=3)) == []
    assert record(store, key, 7, 17000) == ["relative_drop"]


@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize("amount", [12000, None])
def test_calendar_accepts_only_identical_repeats_at_latest_time(store, clean, amount):
    key = task(store, history_low=True)
    record(store, key, 0, 10000)
    stamp = START + timedelta(hours=1)
    status = "empty" if amount is None else "succeeded"
    record(store, key, 1, amount, status)
    record(store, key, 2, 5000, observed=stamp)
    record(store, key, 3, amount, status, observed=stamp)
    if clean:
        retain_observations(store, CUTOFF)
    (row,) = calendar_rows(store, key, DAY, DAY)
    assert row["complete"]
    assert (row["price_minor"], row["low_minor"]) == (amount, 10000)
    record(store, key, 4, 10000, observed=START)
    (old,) = calendar_rows(store, key, DAY, DAY)
    assert not old["complete"]


@pytest.mark.parametrize("damage", ["owner", "json"])
def test_damaged_history_protects_post_alert_peak(store, damage):
    key = task(store, notify_first=True, target_price_minor=10000, rearm_pct=10)
    other = task(store)
    record(store, key, 0, 20000)
    assert record(store, key, 1, 10000) == ["target"]
    record(store, key, 2, 12000)
    record(store, key, 3, 10500)
    with store.write() as conn:
        if damage == "owner":
            conn.exec_driver_sql("UPDATE notification_events SET task_id=?", (other,))
        else:
            conn.exec_driver_sql("UPDATE notification_events SET payload='{'")
    assert retain_observations(store, CUTOFF) == 0
    if damage == "owner":
        assert record(store, key, 9, 10000) == ["rearm,target"]


@pytest.mark.parametrize("clean", [False, True])
def test_equal_event_times_preserve_latest_alert_after_retention(store, clean):
    key = task(store, notify_first=True, target_price_minor=7000, rearm_pct=10, cooldown_minutes=0)
    first = record(store, key, 0, 6000, pending=True)
    record(store, key, 1, 8000, pending=True)
    second = record(store, key, 2, 4800, pending=True)
    assert evaluate_run(store, first, START + timedelta(hours=2), ["line"])
    store.evaluation_complete(first)
    assert evaluate_run(store, second, START + timedelta(hours=2), ["line"])
    store.evaluation_complete(second)
    # Complete the non-alert run after both same-time events were recorded.
    pending = store.unfinished_evaluations()
    for run_id in pending:
        store.evaluation_complete(run_id)
    assert record(store, key, 3, 5600) == []
    assert record(store, key, 4, 5100) == []
    if clean:
        assert retain_observations(store, CUTOFF) == 1
    assert record(store, key, 5, 4800) == ["rearm,target"]


@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize("observed, finished", [
    ("2020-01-01T17:00:00+08:00", "2020-01-01T09:00:00+00:00"),
    ("2020-01-01T09:00:00+00:00", "2020-01-01T01:00:00-08:00"),
])
def test_repaired_offset_low_survives_retention(store, clean, observed, finished):
    key = task(store, rules={}, history_low=True)
    assert not record(store, key, 9, 40000)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET observed_at=?", (observed,))
        conn.exec_driver_sql("UPDATE runs SET finished_at=?", (finished,))
    assert not record(store, key, 10, 50000)
    assert not record(store, key, 11, 60000)
    assert calendar_rows(store, key, DAY, DAY)[0]["low_minor"] == 40000
    if clean:
        retain_observations(store, CUTOFF)
    assert calendar_rows(store, key, DAY, DAY)[0]["low_minor"] == 40000
    assert not record(store, key, 12, 45000)
    assert record(store, key, 13, 39000) == ["history_low"]
    event, = store.list_events(key)
    assert event["payload"]["baseline_minor"] == 40000


@pytest.mark.parametrize("export_hour", [8.5, 9])
def test_offset_sold_out_blocks_reused_price_after_retention(store, export_hour):
    key = task(store, rules={}, history_low=True)
    record(store, key, 8, 40000)
    record(store, key, 9, None, "empty")
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at='2020-01-01T01:00:00-08:00' "
            "WHERE status='sold_out'"
        )
    # A stale export at or before the sold-out observation cannot lower the baseline.
    assert not record(store, key, 10, 30000, observed=START + timedelta(hours=export_hour))
    assert not record(store, key, 11, 50000)
    retain_observations(store, CUTOFF)
    assert record(store, key, 12, 35000) == ["history_low"]


@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize("event_time", [
    "2020-01-01T17:00:00+08:00",
    "2020-01-01T09:00:00Z",
    "2020-01-01T09:00:00z",
    "2020-01-01t09:00:00.000z",
])
def test_retention_uses_absolute_event_time_for_rearm_peak(store, clean, event_time):
    key = task(store, rules={}, target_price_minor=10000, rearm_pct=10)
    assert record(store, key, 9, 10000) == ["target"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE notification_events SET payload=json_set(payload, '$.observed_at', ?)",
            (event_time,),
        )
    assert not record(store, key, 10, 12000)
    assert not record(store, key, 11, 10500)
    assert not record(store, key, 12, 10400)
    if clean:
        assert retain_observations(store, CUTOFF) == 1
    assert 12000 in {row["price_minor"] for row in store.list_prices(key)}
    assert record(store, key, 13, 10000) == ["rearm,target"]


def test_invalid_completion_is_not_comparable(store):
    key = task(store, rules={}, history_low=True)
    record(store, key, 9, 40000)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET finished_at='!'")
    row, = store.list_prices(key, audit=True)
    assert row["comparison_eligible"] is False
