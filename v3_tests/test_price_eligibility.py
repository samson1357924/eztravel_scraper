"""Audit rows remain visible when they cannot establish calendar or alert lows."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import update

from backend import alerts
from backend.auth import set_password
from backend.database import migrate
from backend.history import calendar_rows
from backend.schema import price_observations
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

        yield client, path, record, key, store


def test_audit_eligibility_and_rollback_watermark(history):
    client, path, record, _, _ = history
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
    client, path, record, _, _ = history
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


def test_equal_timestamp_runs_ordered_by_rowid_desc_regardless_of_uuids(history):
    client, path, record, _, store = history
    r1 = record(NOW, 120)
    r2 = record(NOW, 110)
    r3 = record(NOW, 100)
    with store.write() as conn:
        for run_id, forced_id in ((r1, "f" * 32), (r2, "8" * 32), (r3, "0" * 32)):
            conn.execute(
                update(price_observations)
                .where(price_observations.c.run_id == run_id)
                .values(id=forced_id)
            )
    rows = client.get(path + "/prices").json()
    assert [r["run_id"] for r in rows] == [r3, r2, r1]
    assert [r["comparison_eligible"] for r in rows] == [False, False, True]


@pytest.mark.parametrize("stamp", [
    "2030-01-01T08:00:00+08", "20300101T080000+0800", "2030-01-01T08:00:00+08:00",
])
@pytest.mark.parametrize("view", ["prices", "calendar", "price-trend"])
def test_offset_timestamps_serialize_to_utc_across_views(history, stamp, view):
    client, path, record, _, store = history
    rid = record(NOW, 120)
    with store.write() as conn:
        conn.execute(update(price_observations).where(price_observations.c.run_id == rid)
                     .values(observed_at=stamp))
    params = {"start": DAY, "end": DAY} if view == "calendar" else (
        {"departure_date": DAY} if view == "price-trend" else {}
    )
    response = client.get(path + "/" + view, params=params)
    assert response.status_code == 200
    row, = response.json()
    assert row["run_id"] == rid
    assert row["price_minor"] == 120
    assert row["observed_at"].replace("Z", "+00:00") == NOW.isoformat()


@pytest.mark.parametrize("view", ["ordering", "since", "trend"])
def test_history_and_monthly_trend_use_utc_for_offset_observations(history, view):
    client, path, record, _, store = history
    first = record(datetime(2030, 1, 31, 15, tzinfo=UTC), 100)
    middle = record(datetime(2030, 1, 31, 16, 30, tzinfo=UTC), 150)
    high = record(datetime(2030, 1, 31, 17, 30, tzinfo=UTC), 200)
    february = record(datetime(2030, 2, 1, 1, tzinfo=UTC), 125)
    with store.write() as conn:
        for rid, stamp in (
            (middle, "2030-02-01T00:30:00+08:00"),
            (high, "2030-01-31T09:30:00-08:00"),
        ):
            conn.execute(update(price_observations).where(price_observations.c.run_id == rid)
                         .values(observed_at=stamp))
    if view == "ordering":
        result = client.get(path + "/prices").json()
        expected = [february, high, middle, first]
    elif view == "since":
        result = client.get(path + "/prices", params={"observed_since": "2030-01-31T17:00:00Z"}).json()
        expected = [february, high]
    else:
        result = client.get(path + "/price-trend", params={"departure_date": DAY}).json()
        expected = [february, high, first]
    assert [r["run_id"] for r in result] == expected


def test_eligibility_edge_cases_sold_out_empty_cancel_future_and_overflow(history):
    client, path, record, key, store = history
    hour = timedelta(hours=1)
    first = record(NOW, 120)
    # Empty status requires all planned pairs (Ct + EzTravel) to be sold_out.
    sold_rid = store.enqueue(key, NOW + hour)["id"]
    store.claim(NOW + hour)
    store.record_price(sold_rid, DAY, "Ct", NOW + hour, "sold_out", None)
    store.record_price(sold_rid, DAY, "EzTravel", NOW + hour, "sold_out", None)
    store.finish(sold_rid, "empty", NOW + hour, completed=2)
    same_as_sold = record(NOW + hour, 110)

    cancel_rid = store.enqueue(key, NOW + 2 * hour)["id"]
    store.claim(NOW + 2 * hour)
    store.record_price(cancel_rid, DAY, "Ct", NOW + 2 * hour, "price", 95)
    store.cancel(cancel_rid, NOW + 2 * hour)
    store.finish(cancel_rid, "partial", NOW + 2 * hour, completed=1)

    future_rid = store.enqueue(key, NOW + 2 * hour)["id"]
    store.claim(NOW + 2 * hour)
    store.record_price(future_rid, DAY, "Ct", NOW + 3 * hour, "price", 90)
    store.finish(future_rid, "partial", NOW + 2 * hour, completed=1)
    # Also force complete=True on a succeeded run with observed_at > finished_at to
    # directly exercise stable_observation()'s p.observed_at <= r.finished_at guard.
    future_direct_rid = record(NOW + 2 * hour, 91)
    with store.write() as conn:
        conn.execute(
            update(price_observations)
            .where(price_observations.c.run_id == future_direct_rid)
            .values(observed_at=(NOW + 3 * hour).isoformat())
        )

    after = record(NOW + 2 * hour, 105)

    rows = client.get(path + "/prices").json()
    by_run = {r["run_id"]: r for r in rows}
    assert by_run[first]["comparison_eligible"] is True
    assert by_run[sold_rid]["comparison_eligible"] is False
    assert by_run[same_as_sold]["comparison_eligible"] is False
    assert by_run[cancel_rid]["comparison_eligible"] is False
    assert by_run[future_rid]["comparison_eligible"] is False
    assert by_run[future_direct_rid]["comparison_eligible"] is False
    assert by_run[after]["comparison_eligible"] is True

    assert (
        client.get(
            path + "/prices",
            params={"observed_since": "9999-12-31T23:59:59-12:00"},
        ).status_code
        == 422
    )


def test_trend_multi_source_120_months_dedup_empty_and_repurposed_task(history):
    client, path, record, key, store = history
    url = path + "/price-trend"
    # Empty eligible set returns [] cleanly.
    failed = record(NOW, 120, status="failed")
    assert client.get(url, params={"departure_date": DAY}).json() == []
    assert failed

    # 123 distinct UTC months across 2 sources (>120 months) plus a single-point month.
    base = datetime(2020, 1, 1, tzinfo=UTC)
    ct_runs = []
    ez_runs = []
    for i in range(123):
        year = base.year + (base.month - 1 + i) // 12
        month = (base.month - 1 + i) % 12 + 1
        stamp = datetime(year, month, 1, tzinfo=UTC)
        ct_runs.append(record(stamp, 1000 + i, source="Ct"))
        if i in (0, 2, 122):
            ez_runs.append(record(stamp, 2000 - i, source="EzTravel"))
    # Add a higher price in the latest month for Ct so lowest != highest there.
    latest_month_high = record(
        datetime(2030, 3, 2, tzinfo=UTC), 5000, source="Ct"
    )
    trend = client.get(url, params={"departure_date": DAY}).json()
    # Months 0..2 collapse into bucket max-120 (month 2 = 2020-03), leaving 121 Ct buckets.
    # Months 3..121 have 1 observation each (lowest == highest -> deduplicated once).
    # Month 122 (2030-03) has 2 extrema for Ct (1122 and 5000).
    # Old bucket 2020-03 for Ct has low=1000 (month 0) and high=1002 (month 2).
    # EzTravel has old bucket low=1998 (month 2) and high=2000 (month 0), plus month 122 (1878).
    ct_ids = [r["run_id"] for r in trend if r["source"] == "Ct"]
    ez_ids = [r["run_id"] for r in trend if r["source"] == "EzTravel"]
    assert len(ct_ids) == 123  # 119 single-point + 2 (old bucket) + 2 (latest month)
    assert ct_ids.count(ct_runs[50]) == 1  # lowest == highest deduplicated
    assert ct_runs[1] not in ct_ids
    assert latest_month_high in ct_ids
    assert ez_ids == [ez_runs[2], ez_runs[1], ez_runs[0]]

    # Repurpose the task to another route and source set -> old observations isolated.
    task = client.get(path).json()
    updated = client.put(
        path,
        json={
            "version": task["version"],
            "spec": {**task["spec"], "destination": "KIX", "sources": ["Ct"]},
        },
    ).json()
    assert updated["version"] == task["version"] + 1
    assert client.get(path + "/prices").json() == []
    assert client.get(url, params={"departure_date": DAY}).json() == []
    kix_run = record(
        datetime(2030, 4, 1, tzinfo=UTC), 777, source="Ct", status="succeeded"
    )
    assert [r["run_id"] for r in client.get(path + "/prices").json()] == [kix_run]
    assert [r["run_id"] for r in client.get(url, params={"departure_date": DAY}).json()] == [
        kix_run
    ]
    cal = client.get(path + "/calendar", params={"start": DAY, "end": DAY}).json()
    assert [r["run_id"] for r in cal] == [kix_run]


def test_list_prices_guardrails(history):
    _, _, _, key, store = history
    with pytest.raises(ValueError):
        store.list_prices(key, run_id="r", audit=True)
    with pytest.raises(ValueError):
        store.list_prices(
            key,
            DAY,
            DAY,
            run_id="r",
            origin="TPE",
            destination="NRT",
            mode="detail",
            trend=True,
        )
    with pytest.raises(ValueError):
        store.list_prices(key, run_id="r", observed_since=NOW)
    with pytest.raises(ValueError):
        store.list_prices(
            key, None, DAY, origin="TPE", destination="NRT", mode="detail", trend=True
        )
    with pytest.raises(ValueError):
        store.list_prices(
            key,
            DAY,
            DAY + timedelta(days=1),
            origin="TPE",
            destination="NRT",
            mode="detail",
            trend=True,
        )
    with pytest.raises(ValueError):
        store.list_prices(
            key, DAY, DAY, origin=None, destination="NRT", mode="detail", trend=True
        )
    with pytest.raises(ValueError):
        store.list_prices(
            key, DAY, DAY, origin="TPE", destination=None, mode="detail", trend=True
        )
    with pytest.raises(ValueError):
        store.list_prices(
            key, DAY, DAY, origin="TPE", destination="NRT", mode=None, trend=True
        )


def test_alerts_calendar_and_prices_parity(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    set_password(tmp_path, PASSWORD)
    with browser(tmp_path) as client:
        login(client)
        task = client.post(
            API + "/tasks",
            json={
                "name": "parity",
                "origin": "TPE",
                "destination": "NRT",
                "start_date": DAY.isoformat(),
                "end_date": DAY.isoformat(),
                "sources": ["Ct"],
                "target_price_minor": 210,
                "history_low": True,
                "notify_first": True,
                "alert_ttl_minutes": 10080,
            },
        ).json()
        key = task["id"]
        path = f"{API}/tasks/{key}"
        store = client.app.state.monitor
        hour = timedelta(hours=1)

        def run_step(stamp, amount, *, status="succeeded", state="price"):
            rid = store.enqueue(key, stamp)["id"]
            store.claim(stamp)
            store.record_price(rid, DAY, "Ct", stamp, state, amount, complete=True)
            store.finish(rid, status, stamp, completed=1)
            events = alerts.evaluate_run(store, rid, stamp, {"email"})
            cal = calendar_rows(store, key, DAY, DAY)
            prices = client.get(path + "/prices").json()
            return rid, events, cal[0], prices[0]

        _, ev1, cal1, p1 = run_step(NOW, 200)
        assert len(ev1) == 1 and sorted(ev1[0]["payload"]["reasons"]) == ["first", "target"]
        assert cal1["price_minor"] == 200 and cal1["complete"] is True and cal1["low_minor"] == 200
        assert p1["comparison_eligible"] is True

        # Repeated timestamp with lower price cannot trigger alerts, establish low, or become eligible.
        _, ev2, cal2, p2 = run_step(NOW, 150)
        assert ev2 == []
        assert cal2["complete"] is False and cal2["low_minor"] == 200
        assert p2["comparison_eligible"] is False

        # Cancelled run cannot trigger alerts, establish low, or become eligible.
        _, ev3, cal3, p3 = run_step(NOW + hour, 180, status="cancelled")
        assert ev3 == []
        assert cal3["complete"] is False and cal3["low_minor"] == 200
        assert p3["comparison_eligible"] is False

        # Empty sold_out advances watermark; subsequent same-timestamp price is ignored everywhere.
        _, ev4, cal4, p4 = run_step(NOW + 2 * hour, None, status="empty", state="sold_out")
        assert ev4 == []
        assert cal4["status"] == "sold_out" and cal4["complete"] is True and cal4["low_minor"] == 200
        assert p4["comparison_eligible"] is False

        _, ev5, cal5, p5 = run_step(NOW + 2 * hour, 120)
        assert ev5 == []
        assert cal5["complete"] is False and cal5["low_minor"] == 200
        assert p5["comparison_eligible"] is False

        # Advancing timestamp below 200 triggers history_low against 200 (not 150/180/120).
        _, ev6, cal6, p6 = run_step(NOW + 3 * hour, 170)
        assert len(ev6) == 1
        assert sorted(ev6[0]["payload"]["reasons"]) == ["history_low", "target"]
        assert ev6[0]["payload"]["baseline_minor"] == 200
        assert ev6[0]["payload"]["price_minor"] == 170
        assert cal6["price_minor"] == 170 and cal6["complete"] is True and cal6["low_minor"] == 170
        assert p6["comparison_eligible"] is True


@pytest.mark.parametrize("bad_date", [b"2035-01-01x", b"2035-01-01\xff", b"2035-02-30"])
def test_malformed_date_is_not_a_calendar_day_or_scope_result(history, bad_date):
    client, path, record, _, store = history
    broken = record(NOW, 100)
    valid = record(NOW + timedelta(hours=1), 120)
    end = date(2035, 3, 1)
    task = client.get(path).json()
    updated = client.put(path, json=dict(
        version=task["version"], spec=task["spec"] | {"end_date": end.isoformat()},
    ))
    assert updated.status_code == 200
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET departure_date=CAST(? AS TEXT) WHERE run_id=?",
            (bad_date, broken),
        )
    counts = client.get(path + "/fare-scopes").json()["scopes"]
    assert sum(row["total"] for row in counts) == 1
    for endpoint, params in (("calendar", {"start": DAY, "end": end}), ("prices", {})):
        response = client.get(path + "/" + endpoint, params=params)
        assert response.status_code == 200
        row, = response.json()
        assert row["run_id"] == valid


@pytest.mark.parametrize("bad_time", [b"broken", b"2030-01-01T01:00:00", b"\xff"])
def test_unreadable_observation_time_does_not_hide_other_sources(history, bad_time):
    client, path, record, _, store = history
    old = record(NOW, 100)
    latest = record(NOW + timedelta(hours=1), 90)
    other = record(NOW + timedelta(hours=2), 120, source="EzTravel")
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=CAST(? AS TEXT) WHERE run_id=?",
            (bad_time, latest),
        )
    rows = client.get(path + "/prices").json()
    assert [row["run_id"] for row in rows] == [other, old]
    # A bad latest observation must not turn an older fare into a current one.
    rows = client.get(path + "/calendar", params={"start": DAY, "end": DAY}).json()
    assert [row["run_id"] for row in rows] == [other]


def test_readable_legacy_time_stays_in_audit_without_becoming_a_low(history):
    client, path, record, _, store = history
    rid = record(NOW, 100)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET observed_at='2030-01-01T00:00:00z'")
    row, = client.get(path + "/prices").json()
    assert row["run_id"] == rid and row["comparison_eligible"] is False
    assert client.get(path + "/prices", params={"observed_since": NOW.isoformat()}).json() == [row]
    row, = client.get(path + "/calendar", params={"start": DAY, "end": DAY}).json()
    assert row["low_minor"] is None and not row["complete"]


@pytest.mark.parametrize("finished", [b"2030-01-01T11:00:00+08", b"\xff"])
def test_missing_calendar_source_uses_readable_completion_time(history, finished):
    client, path, record, _, store = history
    record(NOW, 100)
    latest = record(NOW + timedelta(hours=3), 120, source="EzTravel")
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET finished_at=CAST(? AS TEXT) WHERE id=?", (finished, latest))
    rows = client.get(path + "/calendar", params={"start": DAY, "end": DAY}).json()
    assert all(row["price_minor"] != 100 for row in rows)
    assert any(row["price_minor"] == 120 for row in rows)
    if finished != b"\xff":
        missing, = [row for row in rows if row["status"] == "missing"]
        assert missing["observed_at"].replace("Z", "+00:00") == (NOW + timedelta(hours=3)).isoformat()


@pytest.mark.parametrize("clock", ["created_at", "started_at"])
@pytest.mark.parametrize("rolling", [False, True])
def test_incomplete_calendar_run_with_unreadable_clock_masks_old_fare(history, clock, rolling):
    client, path, record, _, store = history
    if rolling:
        task = client.get(path).json()
        spec = task["spec"] | {"start_date": None, "end_date": None, "rolling_days": 1}
        assert client.put(path, json=dict(version=task["version"], spec=spec)).status_code == 200
    stamp = NOW.replace(year=DAY.year)
    record(stamp, 100)
    latest = record(stamp + timedelta(hours=1), 120, source="EzTravel")
    with store.write() as conn:
        conn.exec_driver_sql(f"UPDATE runs SET {clock}=CAST(x'ff' AS TEXT) WHERE id=?", (latest,))
    response = client.get(path + "/calendar", params={"start": DAY, "end": DAY})
    assert response.status_code == 200
    rows = {row["source"]: row for row in response.json()}
    assert rows["Ct"]["status"] == "missing" and rows["Ct"]["price_minor"] is None
    assert rows["EzTravel"]["run_id"] == latest and rows["EzTravel"]["price_minor"] == 120
