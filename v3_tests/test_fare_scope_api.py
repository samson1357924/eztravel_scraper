"""Authenticated scope selection over synthetic, local, single-list history."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import event

from backend.contracts import TaskSpec
from v3_tests import test_api
from v3_tests.test_api import API, browser, error
from v3_tests.test_offer_api import setup_run
from v3_tests.test_scope_record import DAY, NOW, projection, record, via

data = test_api.data
client = test_api.client
DATES = dict(start=DAY.isoformat(), end=DAY.isoformat())


def seed(client, *, missing=False):
    store = client.app.state.monitor
    spec = TaskSpec(
        name="Synthetic", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        direct_only=True, retain_connecting=True, sources=("Ct",),
    )
    key = store.create_task(spec, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == run
    if missing:
        store.record_price(
            run, DAY, "Ct", NOW, "error", complete=False,
            other_scopes={scope: projection(via(), 383400) for scope in ("all", "connecting")},
        )
    else:
        record((store, key, run))
    store.finish(run, "failed" if missing else "succeeded", NOW, completed=1, requests=1)
    return f"{API}/tasks/{key}", key, run


def read(client, url, **params):
    result = client.get(url, params=params)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    return result.json()


def edit(client, path, **changes):
    current = read(client, path)
    return client.put(path, json=dict(version=current["version"], spec=current["spec"] | changes))


def test_scope_filters_read_only_and_session_bound(client, data):
    path, _, run = seed(client)
    stats = path + "/fare-scopes"
    with browser(data) as anon:
        error(anon.get(stats), 401)
    error(client.get(stats, params=dict(version=2)), 409)
    error(client.get(path + "/prices?scope=other"), 422)
    store = client.app.state.monitor

    def guard(conn, cursor, sql, *args):
        assert sql.split()[0].upper() in {"BEGIN", "SELECT", "WITH", "PRAGMA"}

    event.listen(store.engine, "before_cursor_execute", guard)
    try:
        summary = read(client, stats, version=1)
        assert summary["retained_history"] and summary["pending"]
        assert summary["current"] == "direct"
        assert summary["start_date"] == summary["end_date"] == DAY.isoformat()
        assert {row["scope"] for row in summary["scopes"]} == {"all", "connecting", "direct"}
        for item in summary["scopes"]:
            assert datetime.fromisoformat(item["first_at"]) == NOW
            assert item["total"] == item["complete"] == item["comparable"] == 1
        for scope in ("direct", "all", "connecting"):
            expected = 408200 if scope == "direct" else 383400
            calendar, = read(client, path + "/calendar", scope=scope, **DATES)
            assert calendar["low_minor"] == calendar["price_minor"] == expected
            price, = read(client, path + "/prices", scope=scope)
            assert price["price_minor"] == expected and price["offer_comparison_available"]
            trend, = read(client, path + "/price-trend", scope=scope, departure_date=DAY)
            assert trend["price_minor"] == expected
            comparison = read(client, path + "/offers", run_id=run, departure_date=DAY, scope=scope)
            assert comparison["complete"] and comparison["direct_only"] == (scope == "direct")
            offers = comparison["offers"]
            assert len(offers) == (2 if scope == "all" else 1)
            assert offers[0]["price_minor"] == expected
            if scope != "direct":
                first, second = offers[0]["itinerary"]["legs"]
                assert first["arrival_airport"] == second["departure_airport"] == "KUL"
                assert second["transfer_minutes"] == 150
        assert read(client, stats) == summary
    finally:
        event.remove(store.engine, "before_cursor_execute", guard)


def test_switch_uses_stored_scope_and_opt_out_preserves_history(client):
    path, _, run = seed(client)
    blocked = edit(client, path, direct_only=False, connecting_only=True)
    error(blocked, 409)
    assert blocked.json()["error"]["code"] == "flight_filter_pending"
    client.app.state.monitor.evaluation_complete(run)
    assert not read(client, path + "/fare-scopes")["pending"]
    edit(client, path, direct_only=False, connecting_only=True).raise_for_status()
    row, = read(client, path + "/prices")
    assert row["price_minor"] == 383400
    args = dict(run_id=run, departure_date=DAY)
    assert read(client, path + "/offers", **args)["offers"][0]["itinerary"]["kind"] == "connecting"
    edit(client, path, direct_only=True, connecting_only=False).raise_for_status()
    edit(client, path, retain_connecting=False).raise_for_status()
    row, = read(client, path + "/prices")
    assert row["price_minor"] == 408200
    assert read(client, path + "/offers", scope="connecting", **args)["offers"][0]["price_minor"] == 383400
    assert read(client, path + "/fare-scopes")["retained_history"]


def test_missing_direct_scope_is_a_gap_not_a_sale(client):
    path, _, run = seed(client, missing=True)
    summary = {row["scope"]: row for row in read(client, path + "/fare-scopes")["scopes"]}
    assert summary["direct"]["complete"] == summary["direct"]["comparable"] == 0
    assert summary["connecting"]["comparable"] == 1
    price, = read(client, path + "/prices")
    assert price["status"] == "error" and not price["complete"] and price["price_minor"] is None
    offers = read(client, path + "/offers", scope="connecting", run_id=run, departure_date=DAY)
    assert offers["offers"][0]["price_minor"] == 383400


def test_no_fabricated_legacy_scopes_or_calendar_filter(client):
    store = client.app.state.monitor
    offers, key = setup_run(store, legacy=True)
    path = f"{API}/tasks/{key}"
    report = read(client, path + "/fare-scopes")
    assert not report["retained_history"] and report["current"] == "direct"
    for row in report["scopes"]:
        if row["scope"] != "direct":
            assert row["first_at"] is None and row["total"] == 0
            assert read(client, path + "/prices", scope=row["scope"]) == []
    error(client.get(offers + "&scope=connecting"), 404)
    error(edit(client, path, retain_connecting=True), 409)
    calendar = TaskSpec(name="Calendar", mode="calendar", origin="TPE", destination="BKI", rolling_days=2)
    identifier = store.create_task(calendar, NOW)["id"]
    base = f"{API}/tasks/{identifier}"
    error(client.get(base + "/fare-scopes"), 422)
    error(client.get(base + "/calendar", params=dict(scope="all", **DATES)), 422)
    error(client.get(base + "/price-trend", params=dict(scope="all", departure_date=DAY)), 422)
    error(client.get(base + "/prices?scope=direct"), 422)


def test_scope_counts_only_advancing_observations(client):
    from v3_tests.test_scope_record import nonstop, others

    path, key, _ = seed(client)
    store = client.app.state.monitor
    for minute, offset in enumerate((0, -1, 1), 1):
        now = NOW + timedelta(minutes=minute)
        run = store.enqueue(key, now)["id"]
        assert store.claim(now)["id"] == run
        store.record_price(
            run, DAY, "Ct", NOW + timedelta(minutes=offset),
            **projection([nonstop()], 408200), other_scopes=others(383400),
        )
        store.finish(run, "succeeded", now, completed=1, requests=1)
    for item in read(client, path + "/fare-scopes")["scopes"]:
        history = read(client, path + "/prices", scope=item["scope"])
        assert item["total"] == item["complete"] == 4
        assert item["comparable"] == sum(row["comparison_eligible"] for row in history) == 2


def test_rolling_scope_counts_follow_task_midnight_without_losing_switch_rights(client):
    store = client.app.state.monitor
    spec = TaskSpec(
        name="Rolling", origin="BKI", destination="TPE", rolling_days=1, timezone="Asia/Taipei",
        direct_only=True, retain_connecting=True, sources=("Ct",),
    )
    key = store.create_task(spec, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == run
    record((store, key, run))
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    path = f"{API}/tasks/{key}"
    midnight = datetime(2030, 1, 1, 16, tzinfo=UTC)
    with patch("backend.services.datetime", wraps=datetime) as clock:
        clock.now.return_value = midnight - timedelta(microseconds=1)
        before = read(client, path + "/fare-scopes")
        clock.now.return_value = midnight
        after = read(client, path + "/fare-scopes")
    assert before["start_date"] == before["end_date"] == DAY.isoformat()
    assert all(row["comparable"] == 1 for row in before["scopes"])
    assert after["start_date"] == after["end_date"] == (DAY + timedelta(days=1)).isoformat()
    assert after["retained_history"] and not after["pending"]
    for row in after["scopes"]:
        assert row["total"] == row["complete"] == row["comparable"] == 0
        assert row["first_at"] is None
    edit(client, path, direct_only=False, connecting_only=True).raise_for_status()
