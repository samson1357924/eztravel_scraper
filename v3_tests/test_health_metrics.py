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


def test_heartbeat_committed_before_first_snapshot_read(service, monkeypatch):
    later = NOW + timedelta(milliseconds=1)
    original = service._health

    def interleave(conn, current):
        assert current == NOW
        service.heartbeat(later, activity="collecting")
        return original(conn, current)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return next(times).astimezone(tz)

    times = iter([NOW, later])
    monkeypatch.setattr("backend.services.datetime", Clock)
    monkeypatch.setattr(service, "_health", interleave)
    assert service.health()["worker_status"] == "busy"


def test_startup_heartbeat_includes_configuration(service, monkeypatch, tmp_path):
    from backend.worker import Worker

    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setenv("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", "7")
    worker = Worker(tmp_path, now=lambda: NOW)
    worker.stop.set()
    worker.serve()
    health = service.health()
    assert health["live_enabled"] is True
    assert health["partial_warning_threshold"] == 7


def test_mixed_queue_timestamps_and_invalid_counts(service):
    for stamp in ("!bad", "2031-04-01T00:00:00Z", "2031-04-01T01:00:00+08:00"):
        key = service.create_task(SPEC, NOW)["id"]
        rid = service.enqueue(key, NOW)["id"]
        with service.write() as conn:
            conn.exec_driver_sql(
                "UPDATE runs SET created_at=? WHERE id=?", (stamp, rid)
            )
    health = service.health()
    assert health["queue_depth"] == 3
    assert datetime.fromisoformat(health["oldest_queued_at"]) == NOW - timedelta(
        hours=7
    )
    with service.write() as conn:
        conn.exec_driver_sql(
            "UPDATE runs SET status='running', completed=0.5, planned=1.5 WHERE id=?",
            (rid,),
        )
    health = service.health()
    assert health["running_completed"] is health["running_planned"] is None
    with service.write() as conn:
        conn.exec_driver_sql(
            "UPDATE runs SET status='partial', requests=CAST(X'FF' AS TEXT) WHERE id=?",
            (rid,),
        )
    health = service.health()
    assert health["latest_completed"] == health["latest_planned"] == 0
    assert health["max_partial_streak"] == 1


def test_last_finished_ignores_bad_values_and_orders_offsets(service):
    key = service.create_task(SPEC, NOW)["id"]
    for stamp in ("2031-04-01T01:00:00+08:00", "2031-04-01T00:00:00Z", "zzz"):
        rid = service.enqueue(key, NOW)["id"]
        service.claim(NOW)
        service.finish(rid, "failed", NOW)
        with service.write() as conn:
            conn.exec_driver_sql("UPDATE runs SET finished_at=? WHERE id=?", (stamp, rid))
    assert datetime.fromisoformat(service.health()["last_failure_at"]) == NOW


def test_invalid_running_identifier_does_not_hide_queue(service):
    for _ in range(2):
        service.enqueue(service.create_task(SPEC, NOW)["id"], NOW)
    service.claim(NOW)
    with service.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET id=CAST(X'FF' AS TEXT) WHERE status='running'")
    health = service.health()
    assert health["running_id"] is None
    assert health["queue_depth"] == 1


def test_extra_demand_per_departure_day_shared_across_sources(service):
    assert "enrich_conditions" not in SPEC.model_dump()
    for sources in (["Ct"], ["Ct", "EzTravel"]):
        spec = TaskSpec(**{**SPEC.model_dump(), "sources": sources,
                           "interval_minutes": 100, "enrich_conditions": True})
        service.create_task(spec, NOW)
    assert service.health()["daily_demand"] == 2 * ((1 + 6) + (2 + 6)) * 15


@pytest.mark.parametrize("enrich", [False, True])
def test_retry_demand_is_per_run_not_per_day_or_source(service, enrich):
    assert "retry_timeouts" not in SPEC.model_dump()
    spec = SPEC.model_copy(update={"interval_minutes": 100, "retry_timeouts": True,
                                   "enrich_conditions": enrich})
    service.create_task(spec, NOW)
    per_day = 2 + (6 if enrich else 0)
    assert service.health()["daily_demand"] == (2 * per_day + 1) * 15
    assert service.health()["daily_retry_demand"] == 15


@pytest.mark.parametrize("policy", ["never", "manual", "notify", "always"])
def test_scheduled_demand_counts_unconditional_supplements_only(service, policy):
    spec = SPEC.model_copy(update={"enrichment": policy, "interval_minutes": 100})
    service.create_task(spec, NOW)
    assert service.health()["daily_demand"] == 2 * (2 + (6 if policy == "always" else 0)) * 15
    health = service.health()
    assert health["daily_base_demand"] == 60
    assert health["daily_retry_demand"] == 0
    for mode in ("always", "notify", "manual"):
        assert health[f"daily_{mode}_demand"] == (180 if mode == policy else 0)


@pytest.mark.parametrize("policy, expected", [("never", 90), ("notify", 180), ("always", 0)])
def test_notification_baggage_reuses_rule_demand(service, policy, expected):
    spec = SPEC.model_copy(update={"enrichment": policy, "interval_minutes": 100,
                                   "notify_baggage": True})
    service.create_task(spec, NOW)
    health = service.health()
    assert health["daily_notify_demand"] == expected
    assert health["daily_demand"] == 60 + (180 if policy == "always" else 0)


def test_five_minute_two_source_daily_base_excludes_disabled(service):
    fast = TaskSpec(name="fast", origin="TPE", destination="KIX", rolling_days=1,
                    interval_minutes=5, enrichment="never")
    service.create_task(fast, NOW)
    service.create_task(fast.model_copy(update={"enabled": False}), NOW)
    health = service.health()
    assert health["daily_base_demand"] == 576
    assert health["daily_demand"] == 576


def test_health_reads_usage_and_policy_under_one_lock(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import request_ledger as ledger
    import state_util
    from backend.services import _request_status

    path = tmp_path / ledger.LEDGER_FILENAME
    ledger.update_policy(path, version=0, daily_limit=2, warning_percent=80, reserve_percent=0)
    ledger.record_attempt(path, budget="general")
    read = ledger._read_ledger
    sampled, checked = Event(), Event()

    def pause_after_sampling(target):
        data = read(target)
        if not sampled.is_set():
            sampled.set()
            assert checked.wait(5)
        return data

    monkeypatch.setattr(ledger, "_read_ledger", pause_after_sampling)
    with ThreadPoolExecutor() as pool:
        snapshot = pool.submit(_request_status, tmp_path, NOW)
        try:
            assert sampled.wait(5)
            with open(str(path) + ".lock", "rb") as lock, pytest.raises(BlockingIOError):
                state_util.fcntl.flock(lock, state_util.fcntl.LOCK_EX | state_util.fcntl.LOCK_NB)
            writer = pool.submit(ledger.record_attempt, path, budget="general")
        finally:
            checked.set()
        assert writer.result() == 2
        ledger.update_policy(path, version=1, daily_limit=2, warning_percent=100, reserve_percent=0)
        before = snapshot.result()
    after = _request_status(tmp_path, NOW)
    assert (before["daily_used"], before["daily_warning_percent"], before["blocked"]) == (1, 80, False)
    assert (after["daily_used"], after["daily_warning_percent"], after["blocked"]) == (2, 100, True)


def test_selected_demand_uses_same_snapshot_and_counts_unknown_separately(service):
    fixed = TaskSpec(name="fixed", origin="TPE", destination="KIX", sources=["Ct", "EzTravel"],
                     rolling_days=None, start_date="2031-04-01", end_date="2031-04-01",
                     timezone="Factory", interval_minutes=60)
    task = service.create_task(fixed, NOW)
    health = service.health(task["id"])
    assert health["daily_demand_at"] == NOW
    assert health["daily_demand"] == health["task_daily_demand"] == 48
    assert health["demand_task_version"] == task["version"]
    missing = service.health("not-a-task")
    assert missing["task_daily_demand"] is missing["demand_task_version"] is None

    from backend.services import _task_metrics
    with service.engine.connect() as conn:
        after = _task_metrics(conn, NOW + timedelta(days=1), task["id"])
    assert after["daily_demand"] == after["task_daily_demand"] == 0
    assert after["demand_task_version"] == task["version"]


def test_selected_disabled_and_calendar_tasks_have_zero_demand(service):
    for spec in (SPEC.model_copy(update={"enabled": False}),
                 SPEC.model_copy(update={"mode": "calendar", "sources": ["EzTravel"]})):
        task = service.create_task(spec, NOW)
        health = service.health(task["id"])
        assert health["task_daily_demand"] == 0
        assert health["demand_task_version"] == task["version"]


def test_selected_invalid_spec_does_not_claim_zero_cost(service):
    from sqlalchemy import update
    from backend.schema import monitor_tasks

    task = service.create_task(SPEC, NOW)
    with service.engine.begin() as conn:
        conn.execute(update(monitor_tasks).where(monitor_tasks.c.id == task["id"]).values(spec="{}"))
    health = service.health(task["id"])
    assert health["daily_demand"] is health["task_daily_demand"] is None
    assert health["demand_task_version"] == task["version"]


def test_selected_invalid_version_is_unknown_without_breaking_health(service):
    from sqlalchemy import update
    from backend.dto import Health
    from backend.schema import monitor_tasks

    task = service.create_task(SPEC, NOW)
    with service.engine.begin() as conn:
        conn.execute(update(monitor_tasks).where(monitor_tasks.c.id == task["id"]).values(version="bad"))
    health = Health.model_validate(service.health(task["id"]))
    assert health.task_daily_demand is health.demand_task_version is None
