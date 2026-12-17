from datetime import datetime, timezone
import os
import sqlite3

from deploy import worker_health


def test_health_requires_fresh_heartbeat_from_this_container(tmp_path, monkeypatch):
    marker = tmp_path / "worker-start"
    database = tmp_path / "state.sqlite3"
    monkeypatch.setattr(worker_health.time, "time", lambda: 1000)
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE worker_state(id INTEGER, heartbeat_at TEXT)")
        db.execute("INSERT INTO worker_state VALUES (1, NULL)")
        db.commit()
        assert not worker_health.healthy(database, marker)
        marker.touch()
        os.utime(marker, (950, 950))
        for stamp, expected in [(949, False), (951, True), (1001, False)]:
            value = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
            db.execute("UPDATE worker_state SET heartbeat_at = ?", (value,))
            db.commit()
            assert worker_health.healthy(database, marker) is expected
