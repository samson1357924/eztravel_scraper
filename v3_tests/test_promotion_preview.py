"""Offline HTTP checks for promotion preview."""

from datetime import UTC, datetime, timedelta

import pytest

from v3_tests.test_api import API, SPEC, browser, login
from v3_tests.test_api import client as api_client
from v3_tests.test_api import data as api_data

client = api_client
data = api_data

WINDOW = {
    "start_at": "2031-04-01T08:00:00+00:00",
    "end_at": "2031-04-01T10:00:00+00:00",
    "timezone": "UTC",
    "interval_minutes": 5,
}


def test_preview_requires_auth_and_csrf(data):
    with browser(data) as c:
        assert c.post(API + "/promotion-preview", json={"spec": SPEC}).status_code == 401
        login(c)
        del c.headers["X-CSRF-Token"]
        assert c.post(API + "/promotion-preview", json={"spec": SPEC}).status_code == 403


def test_preview_does_not_create_or_update_tasks(client):
    spec = {**SPEC, "promotion": WINDOW}
    before = client.get(API + "/tasks").json()
    response = client.post(API + "/promotion-preview", json={"spec": spec})
    assert response.status_code == 200, response.text
    assert response.json()["window"]["interval_minutes"] == 5
    assert client.get(API + "/tasks").json() == before
    created = client.post(API + "/tasks", json=spec).json()
    payload = {"spec": spec, "task_id": created["id"], "version": created["version"]}
    response = client.post(API + "/promotion-preview", json=payload)
    assert response.status_code == 200, response.text
    assert client.get(API + "/tasks/" + created["id"]).json() == created
    payload["version"] += 1
    assert client.post(API + "/promotion-preview", json=payload).status_code == 409


def test_preview_utc_window_and_incremental_demand(client, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2031, 4, 1, 8, tzinfo=UTC)

    monkeypatch.setattr("backend.services.datetime", Clock)
    response = client.post(API + "/promotion-preview", json={"spec": {**SPEC, "interval_minutes": 60, "promotion": WINDOW}})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == "active"
    assert preview["normal_interval_minutes"] == 60
    assert preview["effective_interval_minutes"] == 5
    assert preview["additional_demand"] >= 0


def test_disabled_preview_has_no_slot(client):
    response = client.post(API + "/promotion-preview", json={"spec": {**SPEC, "enabled": False, "promotion": WINDOW}})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "disabled"
    assert response.json()["next_run_at"] is None


def test_overlap_excludes_edited_task(client):
    spec = {**SPEC, "promotion": WINDOW}
    first = client.post(API + "/tasks", json=spec).json()
    second = client.post(API + "/tasks", json=spec).json()
    payload = {"spec": spec, "task_id": first["id"], "version": first["version"]}
    response = client.post(API + "/promotion-preview", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["overlap_count"] == 1
    assert second["id"] != first["id"]


def test_preview_budget_matches_health(client):
    health = client.get(API + "/health").json()
    response = client.post(API + "/promotion-preview", json={"spec": {**SPEC, "promotion": WINDOW}})
    assert response.status_code == 200, response.text
    assert response.json()["daily_remaining"] == health["daily_remaining"]


def test_manual_task_stays_manual(client, data, monkeypatch):
    import sqlite3

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2031, 4, 1, 8, tzinfo=UTC)

    monkeypatch.setattr("backend.services.datetime", Clock)

    spec = {**SPEC, "promotion": WINDOW}
    task = client.post(API + "/tasks", json=spec).json()
    url = API + "/health?task_id=" + task["id"]
    assert client.get(url).json()["task_daily_demand"] == (24 + 22) * 4
    with sqlite3.connect(data / "monitor.sqlite3") as conn:
        conn.execute("UPDATE monitor_tasks SET next_run_at = NULL WHERE id = ?", (task["id"],))
    response = client.post(API + "/promotion-preview", json={
        "spec": spec, "task_id": task["id"], "version": task["version"],
    })
    assert response.status_code == 200, response.text
    health = client.get(url).json()
    assert health["daily_demand"] == health["task_daily_demand"] == 0
    assert health["daily_notify_demand"] == 0
    assert response.json()["status"] == "manual"
    assert response.json()["effective_interval_minutes"] == task["spec"]["interval_minutes"]
    assert response.json()["next_run_at"] is None
    assert response.json()["additional_demand"] == 0


def test_exact_incremental_cost_and_calendar_no_requests(client, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2031, 4, 1, 8, tzinfo=UTC)

    monkeypatch.setattr("backend.services.datetime", Clock)
    spec = {**SPEC, "interval_minutes": 60, "promotion": WINDOW, "enrichment": "never"}
    response = client.post(API + "/promotion-preview", json={"spec": spec})
    assert response.status_code == 200, response.text
    # 22 additional runs, two days and two sources.
    assert response.json()["additional_demand"] == 88
    calendar = {**spec, "mode": "calendar", "interval_minutes": 120,
                "promotion": {**WINDOW, "interval_minutes": 60}}
    response = client.post(API + "/promotion-preview", json={"spec": calendar})
    assert response.status_code == 200, response.text
    assert response.json()["additional_demand"] == 0
    assert response.json()["additional_notify_demand"] == 0
    assert response.json()["additional_manual_demand"] == 0


def test_window_after_last_departure(client, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2031, 3, 31, 8, tzinfo=UTC)

    monkeypatch.setattr("backend.services.datetime", Clock)
    spec = {**SPEC, "promotion": WINDOW, "start_date": "2031-03-31", "end_date": "2031-03-31"}
    del spec["rolling_days"]
    response = client.post(API + "/promotion-preview", json={"spec": spec})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "outside"
    assert response.json()["additional_demand"] == 0
    assert response.json()["overlap_count"] == 0


def test_preview_matches_editor_when_stored_slot_is_invalid(client, data):
    import sqlite3

    task = client.post(API + "/tasks", json=SPEC).json()
    url = API + "/tasks/" + task["id"]
    with sqlite3.connect(data / "monitor.sqlite3") as conn:
        conn.execute("UPDATE monitor_tasks SET next_run_at = 'broken' WHERE id = ?", (task["id"],))
    displayed = client.get(url).json()
    assert displayed["next_run_at"] is None
    edit = {"spec": {**SPEC, "promotion": WINDOW}, "version": displayed["version"]}
    preview = client.post(API + "/promotion-preview", json={**edit, "task_id": task["id"]})
    assert preview.status_code == 200, preview.text
    assert preview.json()["status"] == "manual"
    saved = client.put(url, json={**edit, "expected_next_run_at": None})
    assert saved.status_code == 200, saved.text
    assert saved.json()["next_run_at"] == preview.json()["next_run_at"] is None


@pytest.fixture
def midnight(monkeypatch):
    # Use the ledger host's local midnight, independent of the test runner TZ.
    base = datetime(2031, 4, 1).astimezone(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return base.astimezone(tz)

    monkeypatch.setattr("backend.services.datetime", Clock)
    from backend.services import _request_status

    monkeypatch.setattr("backend.services._request_status", lambda *args: dict(
        _request_status(*args), daily_remaining=30, general_remaining=30,
    ))
    return base


def promotion_at(start, hours=2):
    return dict(SPEC, rolling_days=1, sources=["Ct"], enrichment="never",
                interval_minutes=60, promotion=dict(
                    WINDOW, start_at=start.isoformat(), end_at=(start + timedelta(hours=hours)).isoformat(),
                ))


def test_preview_combines_baseline_and_promotion_once(client, midnight):
    spec = promotion_at(midnight)
    preview = client.post(API + "/promotion-preview", json={"spec": spec}).json()
    assert preview["additional_demand"] == 22
    assert preview["budget_applicable"]
    assert preview["today_demand"] == 46 > preview["general_remaining"]
    created = client.post(API + "/tasks", json=spec).json()
    other = dict(spec, promotion=None, enrichment="notify")
    assert client.post(API + "/tasks", json=other).status_code == 200
    edited = client.post(API + "/promotion-preview", json={
        "spec": promotion_at(midnight, 1), "task_id": created["id"], "version": created["version"],
    }).json()
    assert edited["today_demand"] == 24 + 11 + 24
    assert edited["today_notify_demand"] == 24 * 6
    assert edited["today_manual_demand"] == 0


def test_preview_limits_budget_to_ledger_day(client, midnight):
    for hours, applies, demand in [(23, True, 35), (24, False, 24)]:
        spec = promotion_at(midnight + timedelta(hours=hours))
        preview = client.post(API + "/promotion-preview", json={"spec": spec}).json()
        assert preview["additional_demand"] == 22
        assert preview["budget_applicable"] is applies
        assert preview["today_demand"] == demand


def test_only_accelerated_detail_promotions_overlap(client, midnight):
    spec = promotion_at(midnight)
    same = dict(spec, interval_minutes=5)
    calendar = dict(SPEC, mode="calendar", interval_minutes=120,
                    promotion=dict(spec["promotion"], interval_minutes=60))
    for task in (same, calendar, spec):
        assert client.post(API + "/tasks", json=task).status_code == 200
    for task, count in [(same, 0), (calendar, 0), (spec, 1)]:
        preview = client.post(API + "/promotion-preview", json={"spec": task}).json()
        assert preview["overlap_count"] == count


def test_health_counts_only_remaining_promotion_inside_24_hours(client, midnight):
    for offset, expected in [(-2, 24), (-1, 35), (1, 46), (23, 35), (24, 24)]:
        spec = promotion_at(midnight + timedelta(hours=offset))
        task = client.post(API + "/tasks", json=spec).json()
        health = client.get(API + "/health?task_id=" + task["id"]).json()
        assert health["task_daily_demand"] == expected


def test_unknown_peer_demand_is_not_zero(client, data, midnight):
    import sqlite3

    spec = promotion_at(midnight)
    assert client.post(API + "/tasks", json=spec).status_code == 200
    with sqlite3.connect(data / "monitor.sqlite3") as conn:
        conn.execute("UPDATE monitor_tasks SET spec='{}'")
    preview = client.post(API + "/promotion-preview", json={"spec": spec}).json()
    assert preview["additional_demand"] == 22
    assert preview["today_demand"] is preview["overlap_count"] is None
    assert preview["today_notify_demand"] is preview["today_manual_demand"] is None


def test_preview_enabling_paused_task_counts_new_cost(client, midnight):
    spec = promotion_at(midnight)
    paused = client.post(API + "/tasks", json=dict(spec, enabled=False)).json()
    preview = client.post(API + "/promotion-preview", json={
        "spec": dict(spec, enrichment="manual"), "task_id": paused["id"], "version": paused["version"],
    }).json()
    assert preview["status"] == "active" and preview["budget_applicable"]
    assert preview["today_demand"] == 46
    assert preview["today_manual_demand"] == 46 * 6
    assert preview["today_notify_demand"] == 0


@pytest.mark.parametrize("retired", [True, False])
def test_preview_extension_distinguishes_naturally_retired_from_manual(client, data, midnight, retired):
    import sqlite3

    spec = promotion_at(midnight)
    del spec["rolling_days"]
    day = midnight.date()
    spec.update(timezone="UTC", start_date=day.isoformat(), end_date=day.isoformat())
    task = client.post(API + "/tasks", json=spec).json()
    with sqlite3.connect(data / "monitor.sqlite3") as conn:
        conn.execute(
            "UPDATE monitor_tasks SET next_run_at=NULL, schedule_retired=? WHERE id=?",
            (retired, task["id"]),
        )
    edit = dict(spec, end_date=(day + timedelta(days=1)).isoformat())
    preview = client.post(API + "/promotion-preview", json={
        "spec": edit, "task_id": task["id"], "version": task["version"],
    }).json()
    assert preview["status"] == ("active" if retired else "manual")
    assert preview["budget_applicable"] is retired
    assert preview["today_demand"] == (92 if retired else 0)


def test_preview_and_health_restore_same_due_at_end_without_sweep(client, data, midnight):
    import sqlite3

    spec = promotion_at(midnight - timedelta(hours=2))
    task = client.post(API + "/tasks", json=spec).json()
    accelerated = (midnight - timedelta(minutes=10)).isoformat()
    normal = midnight + timedelta(minutes=40)
    with sqlite3.connect(data / "monitor.sqlite3") as conn:
        conn.execute(
            "UPDATE monitor_tasks SET next_run_at=?, normal_due_at=? WHERE id=?",
            (accelerated, normal.isoformat(), task["id"]),
        )
    preview = client.post(API + "/promotion-preview", json={
        "spec": spec, "task_id": task["id"], "version": task["version"],
    }).json()
    assert preview["status"] == "ended"
    assert datetime.fromisoformat(preview["next_run_at"]) == normal
    assert client.get(API + "/health").json()["next_run_at"] == preview["next_run_at"]
    with sqlite3.connect(data / "monitor.sqlite3") as conn:
        assert conn.execute("SELECT next_run_at FROM monitor_tasks").fetchone() == (accelerated,)


@pytest.mark.parametrize("retired", [False, True])
def test_unscheduled_peer_without_promotion_has_no_scheduled_cost(client, data, midnight, retired):
    import sqlite3

    peer = client.post(API + "/tasks", json=dict(SPEC, retry_timeouts=True, enrichment="always")).json()
    with sqlite3.connect(data / "monitor.sqlite3") as conn:
        conn.execute(
            "UPDATE monitor_tasks SET next_run_at=NULL, schedule_retired=? WHERE id=?",
            (retired, peer["id"]),
        )
    health = client.get(API + "/health?task_id=" + peer["id"]).json()
    assert health["demand_task_version"] == peer["version"]
    assert health["task_daily_demand"] == health["daily_demand"] == 0
    assert health["daily_base_demand"] == health["daily_retry_demand"] == health["daily_always_demand"] == 0
    preview = client.post(API + "/promotion-preview", json={"spec": promotion_at(midnight)}).json()
    assert preview["today_demand"] == 46
