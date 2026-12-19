"""Offline checks for the authenticated worker read model."""

from datetime import UTC, datetime, timedelta
import json

import pytest

from backend.contracts import TaskSpec
from backend.database import migrate
from backend.services import MonitorService

NOW = datetime(2031, 4, 1, tzinfo=UTC)
SPEC = TaskSpec(name="trip", origin="TPE", destination="KIX", rolling_days=2)


@pytest.fixture
def service(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NOW.astimezone(tz)

    monkeypatch.setattr("backend.services.datetime", Clock)
    migrate(tmp_path / "monitor.sqlite3")
    return MonitorService(tmp_path)


def test_shared_budget_is_read_only_and_excludes_expired_and_disabled(
    service, tmp_path
):
    for update in (
        {},
        {"interval_minutes": 90, "sources": ["Ct"]},
        {"enabled": False},
        {"mode": "calendar", "sources": ["EzTravel"]},
        {"rolling_days": None, "start_date": "2031-03-01", "end_date": "2031-03-02"},
    ):
        service.create_task(TaskSpec(**{**SPEC.model_dump(), **update}), NOW)
    from request_ledger import record_attempt

    ledger = tmp_path / ".request_ledger.json"
    record_attempt(ledger)
    original = ledger.read_bytes()
    for _ in range(2):
        health = service.health()
        assert health["daily_demand"] == 4 * 24 + 2 * 16
        assert health["daily_remaining"] == 799
        assert health["worker_status"] == "offline"
        assert health["live_enabled"] is None
        assert ledger.read_bytes() == original
    ledger.write_text("{")
    (tmp_path / ".scraper_state.json").write_text(
        json.dumps({"request_blocked": "detail_in_flight"})
    )
    health = service.health()
    assert health["daily_remaining"] is None
    assert health["pause_reasons"] == ["ledger", "in_flight"]


def test_streak_and_last_round_only_for_current_version(service, tmp_path):
    key = service.create_task(SPEC, NOW)["id"]
    for reason in ("provider", "budget", "timeout", "provider"):
        rid = service.enqueue(key, NOW)["id"]
        service.claim(NOW)
        price = service.record_price(rid, NOW.date(), "Ct", NOW, "price", 100000)
        service.finish(rid, "partial", NOW, completed=1, requests=0, error=reason)
    service.queue_event(price["id"], ["target"], ["line"], NOW)
    service.enqueue(key, NOW)
    health = MonitorService(tmp_path).health()
    assert health["max_partial_streak"] == service.partial_streak(key, 1) == 2
    assert health["latest_completed"] == health["latest_cache_hits_estimate"] == 1
    assert health["latest_planned"] == 4
    assert health["pending_evaluations"] == 4
    assert health["queue_depth"] == health["pending_deliveries"] == 1
    for field in ("oldest_queued_at", "oldest_delivery_at", "oldest_evaluation_at"):
        assert datetime.fromisoformat(health[field]) == NOW
    service.update_task(key, SPEC, 1, NOW)
    assert service.health()["max_partial_streak"] == 0
    assert service.health()["latest_planned"] == 0
    running = service.claim(NOW)
    health = service.health()
    assert health["running_id"] == running["id"]
    assert health["running_completed"] == 0 and health["running_planned"] == 4


@pytest.mark.parametrize("activity,limit", [("idle", 90), ("delivering", 300)])
def test_activity_deadline_and_real_worker_flag(service, activity, limit):
    for age in (limit - 1, limit, -1):
        service.heartbeat(
            NOW - timedelta(seconds=age),
            activity=activity,
            live_enabled=False,
            partial_warning_threshold=4,
        )
        health = service.health()
        expected = "idle" if activity == "idle" else "busy"
        assert health["worker_status"] == (expected if 0 <= age < limit else "offline")
        assert health["heartbeat_timeout_seconds"] == limit
        assert health["partial_warning_threshold"] == 4
        assert health["pause_reasons"] == ["live_disabled"]
        assert not health["blocked"]


@pytest.mark.parametrize(
    "bad",
    [
        "CAST(X'FF' AS TEXT)",
        "X'FF'",
        "'2027-01-01T00:00:00'",
        "'0001-01-01T00:00:00+09:00'",
    ],
)
def test_corrupt_timestamps_do_not_hide_backlog(service, bad):
    from backend.dto import Health

    key = service.create_task(SPEC, NOW)["id"]
    rid = service.enqueue(key, NOW)["id"]
    service.claim(NOW)
    price = service.record_price(rid, NOW.date(), "Ct", NOW, "price", 100000)
    service.finish(rid, "partial", NOW, completed=1)
    service.queue_event(price["id"], ["target"], ["line"], NOW)
    service.enqueue(key, NOW)
    service.heartbeat(NOW)
    with service.write() as conn:
        conn.exec_driver_sql(f"UPDATE worker_state SET heartbeat_at={bad}")
        conn.exec_driver_sql(f"UPDATE notification_events SET created_at={bad}")
        conn.exec_driver_sql(f"UPDATE runs SET created_at={bad} WHERE status='queued'")
        conn.exec_driver_sql(
            f"UPDATE runs SET finished_at={bad} WHERE status='partial'"
        )

    health = Health.model_validate(service.health())
    assert (
        health.queue_depth
        == health.pending_deliveries
        == health.pending_evaluations
        == 1
    )
    assert (
        health.oldest_delivery_at
        is health.oldest_queued_at
        is health.oldest_evaluation_at
        is None
    )
    assert health.heartbeat_at is None
    assert health.worker_status == "offline"
