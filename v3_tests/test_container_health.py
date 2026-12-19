from datetime import datetime, timezone
import os
import sqlite3

from deploy import worker_health


def test_health_requires_fresh_heartbeat_from_this_container(tmp_path, monkeypatch):
    marker = tmp_path / "worker-start"
    database = tmp_path / "state.sqlite3"
    monkeypatch.setattr(worker_health.time, "time", lambda: 1000)
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE worker_state(id INTEGER, heartbeat_at TEXT, activity TEXT)")
        db.execute("INSERT INTO worker_state VALUES (1, NULL, NULL)")
        db.commit()
        assert not worker_health.healthy(database, marker)
        marker.touch()
        os.utime(marker, (950, 950))
        for stamp, expected in [(949, False), (951, True), (1001, False)]:
            value = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
            db.execute("UPDATE worker_state SET heartbeat_at = ?", (value,))
            db.commit()
            assert worker_health.healthy(database, marker) is expected


def test_worker_busy_grace_and_idle_timeout(tmp_path, monkeypatch):
    from backend.store import migrate
    from backend.worker import Worker

    marker = tmp_path / "worker-start"
    marker.touch()
    os.utime(marker, (950, 950))
    db = tmp_path / "monitor.sqlite3"
    migrate(db)
    now = datetime.fromtimestamp(1000, timezone.utc)
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.delenv("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", raising=False)
    worker = Worker(tmp_path, now=lambda: now)
    monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE")
    for activity in ("testing", "delivering", "collecting", "evaluating", "warning"):
        worker._heartbeat(activity)
        health = worker.store.health()
        assert health["activity"] == activity
        assert health["live_enabled"] is True
        assert health["heartbeat_timeout_seconds"] == 300
        monkeypatch.setattr(worker_health.time, "time", lambda: 1299)
        assert worker_health.healthy(db, marker)
        monkeypatch.setattr(worker_health.time, "time", lambda: 1300)
        assert not worker_health.healthy(db, marker)
    restarted = Worker(tmp_path, now=lambda: now)
    restarted.tick()
    health = restarted.store.health()
    assert health["activity"] == "idle"
    assert health["live_enabled"] is False
    assert health["partial_warning_threshold"] == 0
    assert health["heartbeat_timeout_seconds"] == 90
    monkeypatch.setattr(worker_health.time, "time", lambda: 1090)
    assert not worker_health.healthy(db, marker)
    with worker.store.write() as conn:
        conn.exec_driver_sql("UPDATE worker_state SET activity=CAST(X'FF' AS TEXT)")
    assert not worker_health.healthy(db, marker)
    monkeypatch.setattr(worker_health.time, "time", lambda: 1089)
    assert worker_health.healthy(db, marker)
