from datetime import UTC, datetime, timedelta

import pytest

from backend.contracts import TaskSpec
from backend.database import migrate
from backend.services import MonitorService, _forecast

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
    assert _forecast(live, NOW, timedelta(hours=1), True)["base"] == 60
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
