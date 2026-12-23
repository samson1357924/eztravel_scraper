from datetime import UTC, datetime, timedelta

import pytest

from backend.contracts import TaskSpec
from backend.database import migrate
from backend.services import MonitorService, _forecast
from v3_tests import test_api

data = test_api.data
client = test_api.client
API = test_api.API
error = test_api.error

NOW = datetime(2027, 2, 24, tzinfo=UTC)


def task(**extra):
    return TaskSpec(name="test", origin="SPK", destination="TPE",
                    start_date="2027-03-01", end_date="2027-03-31", **extra)


def test_live_opt_in_and_budget():
    assert not task(mode="calendar").live_calendar
    assert "live_calendar" not in task(mode="calendar").model_dump()
    with pytest.raises(ValueError):
        task(live_calendar=True)
    with pytest.raises(ValueError):
        task(mode="calendar", live_calendar=1)
    live = task(mode="calendar", live_calendar=True)
    assert _forecast(live, NOW, timedelta(hours=1), True)["base"] == 1
    assert _forecast(task(mode="calendar"), NOW, timedelta(hours=1), True)["base"] == 0


def test_paused_scheduling_blocks_live_but_not_offline(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    service = MonitorService(tmp_path)
    live = service.create_task(task(mode="calendar", live_calendar=True), NOW)
    offline = service.create_task(task(mode="calendar"), NOW)
    service.enqueue_due(NOW, pause_detail=True)
    assert service.claim(NOW, pause_detail=True)["task_id"] == offline["id"]
    assert service.get_task(live["id"])["next_run_at"] is not None


def test_paused_claim_after_queue(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    service = MonitorService(tmp_path)
    live = service.create_task(task(mode="calendar", live_calendar=True), NOW)
    service.enqueue_due(NOW)
    assert service.claim(NOW, pause_detail=True) is None
    assert service.claim(NOW)["task_id"] == live["id"]


def test_update_live_calendar_omitted_returns_409_and_explicit_changes_work(client):
    url = API + "/tasks"
    base = dict(
        name="live-cal", origin="SPK", destination="TPE", mode="calendar",
        start_date="2031-04-01", end_date="2031-04-30", enabled=False,
        live_calendar=True, promotion=None, alert_ttl_minutes=120,
        telegram_offer_count=5, notify_baggage=False,
    )
    created = client.post(url, json=base).json()
    assert created["spec"]["live_calendar"] is True
    path = url + "/" + created["id"]

    # Both when all other preserved fields are supplied and when omitting them
    # triggers preserve_enrichment(), omitting live_calendar must return 409.
    supplied = {k: v for k, v in base.items() if k != "live_calendar"}
    preserved = {
        k: v for k, v in supplied.items()
        if k not in ("promotion", "alert_ttl_minutes", "telegram_offer_count", "notify_baggage")
    }
    for payload in (supplied, preserved):
        response = client.put(path, json=dict(version=1, spec=payload | {"name": "renamed"}))
        error(response, 409)
        body = response.json()["error"]
        assert body["code"] == "flight_filter_omitted"
        assert "live_calendar" in body["message"]
        assert client.get(path).json() == created

    kept = client.put(path, json=dict(version=1, spec=base | {"name": "still-live"}))
    assert kept.status_code == 200, kept.text
    assert kept.json()["version"] == 2
    assert kept.json()["spec"]["live_calendar"] is True

    offline = client.put(path, json=dict(version=2, spec=base | {"live_calendar": False}))
    assert offline.status_code == 200, offline.text
    assert offline.json()["version"] == 3
    assert "live_calendar" not in offline.json()["spec"]

    live_again = client.post(url, json=base | {"name": "live-to-detail"}).json()
    detail_spec = {
        k: v for k, v in base.items() if k != "live_calendar"
    } | {"name": "switched-detail", "mode": "detail", "sources": ["Ct"]}
    switched = client.put(url + "/" + live_again["id"], json=dict(version=1, spec=detail_spec))
    assert switched.status_code == 200, switched.text
    assert switched.json()["spec"]["mode"] == "detail"
    assert "live_calendar" not in switched.json()["spec"]
