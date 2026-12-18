"""Audit rows remain visible when they cannot establish calendar or alert lows."""

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.auth import set_password
from backend.database import migrate
from v3_tests.test_api import API, PASSWORD, browser, login

DAY = date(2035, 1, 1)
NOW = datetime(2030, 1, 1, tzinfo=UTC)


@pytest.fixture
def history(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    set_password(tmp_path, PASSWORD)
    with browser(tmp_path) as client:
        login(client)
        task = client.post(
            API + "/tasks",
            json={
                "name": "trip",
                "origin": "TPE",
                "destination": "NRT",
                "start_date": DAY.isoformat(),
                "end_date": DAY.isoformat(),
            },
        ).json()
        key = task["id"]
        path = f"{API}/tasks/{key}"
        store = client.app.state.monitor

        def record(
            stamp,
            amount,
            *,
            status="partial",
            source="Ct",
            complete=True,
            state="price",
        ):
            now = max(stamp, NOW)
            rid = store.enqueue(key, now)["id"]
            store.claim(now)
            store.record_price(
                rid, DAY, source, stamp, state, amount, complete=complete
            )
            if status != "running":
                store.finish(rid, status, now, completed=1)
            return rid

        yield client, path, record


def test_audit_eligibility_and_rollback_watermark(history):
    client, path, record = history
    hour = timedelta(hours=1)
    first = record(NOW, 120)
    repeated = record(NOW, 120)
    conflicting = record(NOW, 10)
    partial = record(NOW + hour, 12, complete=False)
    failed = record(NOW + hour, 13, status="failed")
    stale = record(NOW + hour, None, state="stale", status="failed", complete=False)
    cancelled = record(NOW + 2 * hour, 14, status="cancelled")
    interrupted = record(NOW + 3 * hour, 15, status="interrupted")
    sold = record(NOW + 4 * hour, None, state="sold_out")
    rollback = record(NOW + hour, 16)
    other = record(NOW + hour, 90, source="EzTravel")
    new = record(NOW + 5 * hour, 100)
    active = record(NOW + 6 * hour, 17, status="running")
    url = path + "/prices"
    rows = client.get(url).json()
    by_run = {r["run_id"]: r for r in rows}
    assert set(by_run) == {
        first,
        repeated,
        conflicting,
        partial,
        failed,
        stale,
        cancelled,
        interrupted,
        sold,
        rollback,
        other,
        new,
        active,
    }
    assert {r["run_id"] for r in rows if r["comparison_eligible"]} == {
        first,
        other,
        new,
    }
    assert by_run[active]["run_status"] == "running"
    assert by_run[cancelled]["run_status"] == "cancelled"
    assert by_run[interrupted]["run_status"] == "interrupted"
    assert by_run[rollback]["complete"]
    since = "2030-01-01T09:00:00+08:00"
    expected = [r for r in rows if r["observed_at"] >= "2030-01-01T01:00:00Z"]
    for i, row in enumerate(expected):
        assert client.get(
            url, params=dict(observed_since=since, offset=i, limit=1)
        ).json() == [row]
    assert client.get(url, params=dict(observed_since=since)).json() == expected
    for invalid in ("1234", "2030-01-01T00:00", "0001-01-01T00:00:00+08:00"):
        assert client.get(url, params={"observed_since": invalid}).status_code == 422
    calendar = client.get(path + "/calendar", params={"start": DAY, "end": DAY}).json()
    assert [r["low_minor"] for r in calendar] == [100, 90]
    assert all(
        "comparison_eligible" not in r and "run_status" not in r for r in calendar
    )
    trend = client.get(path + "/price-trend", params={"departure_date": DAY}).json()
    assert trend == [by_run[new], by_run[other], by_run[first]]


def test_trend_uses_real_extrema_and_bounds_old_months(history):
    client, path, record = history
    record(NOW.replace(year=2010), 150)
    older_low = record(NOW.replace(year=2014), 30)
    older_high = record(NOW.replace(year=2020), 200)
    boundary = record(NOW.replace(year=2020, month=2), 150)
    high = record(NOW, 180)
    record(NOW + timedelta(hours=1), 180)
    record(NOW + timedelta(hours=2), 140)
    low = record(NOW + timedelta(hours=3), 50)
    record(NOW + timedelta(hours=3), 40, source="EzTravel")
    url = path + "/price-trend"
    params = dict(departure_date=DAY, source="Ct")
    result = client.get(url, params=params)
    assert result.status_code == 200, result.text
    assert [r["run_id"] for r in result.json()] == [
        low,
        high,
        boundary,
        older_high,
        older_low,
    ]
    assert client.get(url, params=params | {"version": 2}).status_code == 409
    assert client.get(url).status_code == 422
    assert client.get(url, params={"departure_date": "20350101"}).status_code == 422
