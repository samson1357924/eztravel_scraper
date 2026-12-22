"""Offline HTTP checks for promotion preview."""

from datetime import UTC, datetime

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
    assert client.get(url).json()["task_daily_demand"] == 288 * 4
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
