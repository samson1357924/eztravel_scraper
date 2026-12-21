"""Historical detail-list metrics over a migrated, synthetic monitor."""

from datetime import timedelta

from sqlalchemy import event

from backend.contracts import TaskSpec
from backend.database import utc
from backend.schema import price_observations, runs
from v3_tests import test_api
from v3_tests.test_api import API, NOW, browser, error

data = test_api.data
client = test_api.client
DAY = "2031-04-10"
NEXT = "2031-04-11"
SPEC = TaskSpec(name="private-fixture", origin="TPE", destination="KIX", start_date=DAY, end_date=NEXT)
WINDOW = dict(start="2031-04-01T08:00:00+08:00", end="2031-04-02T08:00:00+08:00")


def path(key):
    return f"{API}/tasks/{key}/reliability"


def get(client, key, **params):
    response = client.get(path(key), params=WINDOW | params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert "private-fixture" not in response.text
    return response.json()


def run(key, rid, now=NOW, *, spec=SPEC, status="partial", reason=None):
    return dict(
        id=rid, task_id=key, task_version=1, snapshot=spec.model_dump(mode="json"),
        created_at=utc(now), started_at=utc(now), finished_at=utc(now),
        trigger="scheduled", status=status, error=reason, requests=8,
    )


def row(key, rid, status, diagnostic, *, source="Ct", day=DAY, complete=True, mode="detail"):
    return dict(
        id=rid + source + day, task_id=key, run_id=rid, origin="TPE", destination="KIX",
        mode=mode, source=source, departure_date=day, status=status,
        price_minor=1234567 if status == "price" else None, complete=complete,
        verified=False, observed_at=utc(NOW), currency="TWD", diagnostic=diagnostic,
    )


def ratio(n, d):
    return dict(numerator=n, denominator=d, rate=n / d if d else None)


def test_adjacent_windows_snapshot_retry_and_filters(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    other = store.create_task(SPEC, NOW)["id"]
    enabled = SPEC.model_copy(update={"retry_timeouts": True})
    second = NOW + timedelta(days=1)
    retry = dict(cached=False, retry_count=1)
    with store.write() as conn:
        conn.execute(runs.insert(), [
            run(key, "first", second - timedelta(microseconds=1)),
            run(key, "second", second, spec=enabled),
            run(key, "third", second + timedelta(hours=1), spec=enabled),
            run(other, "unrelated", second),
        ])
        conn.execute(price_observations.insert(), [
            row(key, "first", "error", dict(cached=False, reason="connect_timeout", duration_ms=20), complete=False),
            row(key, "first", "sold_out", dict(cached=False, duration_ms=40), source="EzTravel"),
            row(key, "second", "price", dict(retry, duration_ms=100)),
            row(key, "second", "price", dict(retry, cached=True, duration_ms=999), source="EzTravel"),
            row(key, "second", "price", dict(cached=False, duration_ms=50), day=NEXT, complete=False),
            row(key, "third", "error", dict(retry, reason="read_timeout", duration_ms=300), complete=False),
            row(key, "third", "sold_out", dict(cached=False, duration_ms=0), day=NEXT),
            row(other, "unrelated", "price", dict(cached=False, duration_ms=900)),
        ])
    # Changes to the current task must not reclassify the earlier snapshots.
    store.update_task(key, enabled, 1, second)
    first = get(client, key, retry_timeouts=False)
    assert first["runs"]["total"] == 1
    ct, ez = first["sources"]
    assert ct["connect_timeout"] == ct["first_timeout"] == ratio(1, 1)
    assert ct["first_success"] == ct["final_success"] == ratio(0, 1)
    assert ez["sold_out"] == 1 and ez["first_success"] == ratio(1, 1)
    assert get(client, key, retry_timeouts=True)["runs"]["total"] == 0
    window = dict(start=WINDOW["end"], end="2031-04-03T00:00:00Z", retry_timeouts=True)
    report = get(client, key, **window)
    assert report["runs"]["total"] == 2
    ct, ez = report["sources"]
    assert ez["cached"] == ez["observations"] == 1
    assert ez["attempts"] == ez["fresh"] == ez["duration_samples"] == 0
    assert ez["retry_recovery"] == ez["first_success"] == ratio(0, 0)
    assert ez["average_duration_ms"] is None
    assert ct["fresh"] == ct["observations"] == 4
    assert ct["attempts"] == 6
    assert ct["price"] == ct["sold_out"] == ct["incomplete"] == ct["errors"] == 1
    assert ct["duration_samples"] == 4
    assert ct["average_duration_ms"] == 112.5
    assert ct["first_success"] == ratio(1, 4)
    assert ct["final_success"] == ratio(2, 4)
    assert ct["first_timeout_unknown_type"] == 2
    assert ct["first_timeout"] == ratio(2, 4)
    assert ct["retry_recovery"] == ratio(1, 2)
    assert ct["read_timeout"] == ratio(1, 4)
    (filtered,) = get(client, key, **window, departure_date=DAY, source="Ct")["sources"]
    assert filtered["source"] == "Ct"
    assert filtered["fresh"] == 2 and filtered["attempts"] == 4
    assert filtered["average_duration_ms"] == 200
    assert filtered["first_success"] == ratio(0, 2)


def test_stops_legacy_corrupt_and_calendar_exclusion(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    calendar = SPEC.model_copy(update={"mode": "calendar", "sources": ("EzTravel",)})
    with store.write() as conn:
        conn.execute(runs.insert(), [
            run(key, "legacy"), run(key, "calendar", spec=calendar),
            run(key, "cancel", status="cancelled"),
            *(run(key, cause, status="failed", reason=cause) for cause in ("budget", "rate_limited", "timeout")),
        ])
        conn.execute(price_observations.insert(), [
            row(key, "legacy", "price", None),
            row(key, "legacy", "error", None, day=NEXT, complete=False),
            row(key, "calendar", "price", None, source="EzTravel", mode="calendar"),
        ])
        conn.exec_driver_sql(
            "UPDATE price_observations SET diagnostic=? WHERE departure_date=?",
            (b'{"cached":false,"headers":"private-fixture"}', NEXT),
        )
    result = get(client, key)
    assert result["runs"]["total"] == 5
    for cause in ("cancelled", "budget", "rate_limited", "timeout"):
        assert result["runs"][cause] == 1
    ct, ez = result["sources"]
    assert ct["observations"] == ct["unknown"] == 2
    assert ez["observations"] == ct["attempts"] == 0
    for source in (ct, ez):
        assert source["final_success"] == source["first_timeout"] == ratio(0, 0)
        assert source["average_duration_ms"] is None


def test_api_authorization_and_limits(client, data, monkeypatch):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    with browser(data) as anon:
        error(anon.get(path(key), params=WINDOW), 401)
    error(client.get(path("missing"), params=WINDOW), 404)
    error(client.get(path(key)), 422)
    for invalid in [
        dict(start="2031-04-01T00:00:00"), dict(start=WINDOW["end"]),
        dict(end="2031-05-02T00:00:01Z"), dict(source="private-fixture"),
        dict(departure_date="2031-02-30"), dict(retry_timeouts="sometimes"), dict(scope="mixed"),
    ]:
        response = client.get(path(key), params=WINDOW | invalid)
        error(response, 422)
        assert "private-fixture" not in response.text
    with store.write() as conn:
        conn.execute(runs.insert(), [run(key, "a"), run(key, "b")])
        conn.execute(price_observations.insert(), [row(key, rid, "price", None) for rid in ("a", "b")])
    with monkeypatch.context() as patch:
        patch.setattr("backend.reliability.MAX_RUNS", 2)
        patch.setattr("backend.reliability.MAX_ROWS", 2)
        assert get(client, key)["sources"][0]["observations"] == 2
    for bound in ("MAX_RUNS", "MAX_ROWS"):
        with monkeypatch.context() as patch:
            patch.setattr(f"backend.reliability.{bound}", 1)
            error(client.get(path(key), params=WINDOW | dict(source="EzTravel")), 422)


def test_indexed_reads_with_old_history(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    with store.write() as conn:
        old = run(key, "old", NOW - timedelta(days=40))
        conn.execute(runs.insert(), [dict(old, id=str(i)) for i in range(5100)] + [run(key, "recent")])
        conn.execute(price_observations.insert(), [
            row(key, str(i), "error", None, complete=False) for i in range(5100)
        ] + [row(key, "recent", "price", dict(cached=False))])
    plans = []

    @event.listens_for(store.engine, "before_cursor_execute")
    def capture(conn, cursor, sql, params, context, executemany):
        assert sql.split()[0].upper() in {"BEGIN", "SELECT", "WITH", "PRAGMA"}
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            plans.extend(r[-1] for r in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, params))

    try:
        report = get(client, key)
        assert report["runs"]["total"] == 1
        assert report["sources"][0]["observations"] == 1
    finally:
        event.remove(store.engine, "before_cursor_execute", capture)
    assert any("task_runs" in p and "created_at" in p for p in plans)
    assert any("SEARCH price_observations" in p and "run_id" in p for p in plans)


def test_unknown_stops_and_unclassified_failure(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    with store.write() as conn:
        conn.execute(runs.insert(), [
            dict(run(key, "bad"), snapshot={"token": "private-fixture"}),
            run(key, "unclassified"), run(key, "provider", reason="provider", status="failed"),
        ])
        conn.execute(price_observations.insert(), [
            row(key, "bad", "price", dict(cached=False, duration_ms=1)),
            row(key, "unclassified", "error", dict(cached=False, reason="unknown"), complete=False),
        ])
    result = get(client, key)
    assert result["runs"]["unknown"] == result["runs"]["other_stops"] == 1
    assert result["runs"]["total"] == 2
    ct, _ = result["sources"]
    assert ct["fresh"] == ct["errors"] == 1
    assert ct["duration_samples"] == 0 and ct["average_duration_ms"] is None
    assert ct["first_success"] == ratio(0, 1)
    assert ct["connect_timeout"] == ct["read_timeout"] == ct["first_timeout"] == ratio(0, 0)


def test_history_includes_earlier_routes_but_checks_current_version(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    changed = SPEC.model_copy(update={"destination": "NRT"})
    store.update_task(key, changed, 1, NOW)
    with store.write() as conn:
        conn.execute(runs.insert(), [
            run(key, "old"), dict(run(key, "new", spec=changed), task_version=2),
        ])
        conn.execute(price_observations.insert(), [
            row(key, "old", "price", dict(cached=False)),
            dict(row(key, "new", "error", dict(cached=False, reason="read_timeout"),
                     complete=False), destination="NRT"),
        ])
    error(client.get(path(key), params=WINDOW | dict(version=1)), 409)
    result = get(client, key, source="Ct", departure_date=DAY, version=2)
    assert result["sources"][0]["final_success"] == ratio(1, 2)


def test_active_run_and_deeply_nested_snapshot(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    with store.write() as conn:
        conn.execute(runs.insert(), [
            run(key, "damaged"), dict(run(key, "active", status="queued"), started_at=None, finished_at=None),
        ])
        conn.exec_driver_sql(
            "UPDATE runs SET snapshot=? WHERE id='damaged'", ("[" * 2000 + "]" * 2000,)
        )
    report = get(client, key)
    assert report["runs"]["total"] == report["runs"]["active"] == report["runs"]["unknown"] == 1
    assert report["sources"][0]["fresh"] == 0
    with store.write() as conn:
        conn.execute(runs.update().where(runs.c.id == "active").values(status="running", started_at=utc(NOW)))
        conn.execute(price_observations.insert(), row(key, "active", "price", dict(cached=False)))
    report = get(client, key)
    assert report["runs"]["active"] == 1
    assert report["sources"][0]["fresh"] == 1


def test_invalid_utf8_in_run_metadata_preserves_other_samples(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    with store.write() as conn:
        conn.execute(runs.insert(), [run(key, name) for name in ("good", "id", "status", "error")])
        conn.execute(price_observations.insert(), row(key, "good", "price", dict(cached=False)))
        for column in ("id", "status", "error"):
            conn.exec_driver_sql(f"UPDATE runs SET {column}=CAST(x'FF' AS TEXT) WHERE id=?", (column,))
    report = get(client, key)
    assert report["runs"]["unknown"] == 3 and report["runs"]["total"] == 1
    assert report["sources"][0]["final_success"] == ratio(1, 1)


def test_invalid_observation_text_keeps_valid_samples_and_scan_limit(client, monkeypatch):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    damaged = ("source", "mode", "status", "complete", "diagnostic", "departure_date")
    with store.write() as conn:
        for rid in (*damaged, "good"):
            conn.execute(runs.insert(), run(key, rid))
            conn.execute(price_observations.insert(), row(key, rid, "sold_out", dict(cached=False)))
        for column in damaged:
            conn.exec_driver_sql(
                f"UPDATE price_observations SET {column}=CAST(x'FF' AS TEXT) WHERE run_id=?", (column,)
            )
    ct, = get(client, key, source="Ct", departure_date=DAY)["sources"]
    assert ct["unknown"] == 3 and ct["observations"] == 4
    assert ct["final_success"] == ratio(1, 1)
    monkeypatch.setattr("backend.reliability.MAX_ROWS", len(damaged))
    error(client.get(path(key), params=WINDOW | dict(source="Ct", departure_date=DAY)), 422)


def test_offset_storage_cannot_move_samples_to_an_adjacent_window(client):
    store = client.app.state.monitor
    key = store.create_task(SPEC, NOW)["id"]
    boundary = NOW + timedelta(days=1)
    with store.write() as conn:
        conn.execute(runs.insert(), [
            run(key, "canonical", boundary),
            dict(run(key, "offset", boundary), created_at="2031-04-01T20:00:00-04:00"),
        ])
        conn.execute(price_observations.insert(), [
            row(key, rid, "price", dict(cached=False)) for rid in ("canonical", "offset")
        ])
    first = get(client, key)
    assert first["runs"]["unknown"] == 1 and first["sources"][0]["observations"] == 0
    second = get(client, key, start=WINDOW["end"], end="2031-04-03T00:00:00Z")
    assert second["runs"]["total"] == second["sources"][0]["observations"] == 1


def test_scope_gaps_keep_real_attempts_and_first_timeouts(client):
    store = client.app.state.monitor
    scoped = SPEC.model_copy(update={"retain_connecting": True, "retry_timeouts": True})
    key = store.create_task(scoped, NOW)["id"]
    with store.write() as conn:
        conn.execute(runs.insert(), [
            run(key, rid, spec=scoped, status="scope_gap") for rid in ("gap", "retry", "cache")
        ])
        conn.execute(price_observations.insert(), [
            row(key, "gap", "scope_gap", dict(cached=False, duration_ms=10), complete=False),
            row(key, "gap", "price", dict(cached=False, duration_ms=20), day=NEXT),
            row(key, "retry", "scope_gap", dict(cached=False, retry_count=1, duration_ms=30), complete=False),
            row(key, "cache", "scope_gap", dict(cached=True), complete=False),
        ])
    ct = get(client, key)["sources"][0]
    assert ct["fresh"] == 3 and ct["attempts"] == 4 and ct["cached"] == 1
    assert ct["scope_gaps"] == 2 and ct["errors"] == ct["incomplete"] == 0
    assert ct["first_success"] == ratio(1, 2)
    assert ct["final_success"] == ratio(1, 1)
    assert ct["first_timeout"] == ratio(1, 3)
    assert ct["retry_recovery"] == ratio(0, 1)
    assert ct["average_duration_ms"] == 20


def test_scope_filter_uses_run_snapshots_not_current_spec_or_departure_filters(client):
    store = client.app.state.monitor
    direct = SPEC.model_copy(update={"direct_only": True})
    connecting = SPEC.model_copy(update={
        "connecting_only": True, "retain_connecting": True, "retry_timeouts": True,
    })
    key = store.create_task(direct, NOW)["id"]
    with store.write() as conn:
        conn.execute(runs.insert(), [
            run(key, "any"), run(key, "direct", spec=direct), run(key, "transfer", spec=connecting),
        ])
        conn.execute(price_observations.insert(), [
            dict(row(key, "any", "price", dict(cached=False)), scope="all"),
            dict(row(key, "direct", "error", dict(cached=False), complete=False), scope="direct"),
            dict(row(key, "transfer", "price", dict(cached=False), day=NEXT), scope="connecting"),
        ])
    mixed = get(client, key, departure_date=DAY, source="Ct")
    assert mixed["scopes"] == ["all", "connecting", "direct"]
    assert mixed["runs"]["total"] == 3
    assert mixed["sources"][0]["final_success"] == ratio(1, 2)
    unrestricted = get(client, key, scope="all")
    assert unrestricted["scopes"] == ["all"] and unrestricted["runs"]["total"] == 1
    assert unrestricted["sources"][0]["final_success"] == ratio(1, 1)
    assert get(client, key, scope="direct")["sources"][0]["final_success"] == ratio(0, 1)
    assert get(client, key, retry_timeouts=True)["scopes"] == ["connecting"]
    assert get(client, key, scope="connecting", retry_timeouts=False)["scopes"] == []
