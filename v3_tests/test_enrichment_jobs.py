from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json

import pytest

from backend import enrichment_jobs as jobs
from backend.database import Conflict

NOW = datetime(2030, 1, 1, tzinfo=UTC)
KEY = ("a" * 32, "b" * 32, NOW.date())


def test_manual_queue_atomic_and_private(tmp_path):
    assert jobs.lookup(tmp_path, *KEY, NOW) is None
    assert not list(tmp_path.iterdir())
    with ThreadPoolExecutor(4) as pool:
        queued = list(pool.map(lambda _: jobs.enqueue(tmp_path, *KEY, 1, NOW), range(8)))
        claimed = list(pool.map(lambda _: jobs.claim(tmp_path, NOW), range(8)))
    assert all(row == queued[0] for row in queued)
    active, = filter(None, claimed)
    assert active["status"] == "running"
    assert jobs.enqueue(tmp_path, *KEY, 1, NOW) == active
    with pytest.raises(Conflict):
        jobs.enqueue(tmp_path, *KEY, 2, NOW)
    with pytest.raises(ValueError):
        jobs.finish(tmp_path, active, "failed", 7, NOW)
    done = jobs.finish(tmp_path, active, "partial", 3, NOW)
    with pytest.raises(Conflict):
        jobs.finish(tmp_path, active, "complete", 3, NOW)
    assert jobs.enqueue(tmp_path, *KEY, 1, NOW) == done
    assert jobs.lookup(tmp_path, *KEY, NOW) == done
    assert jobs.claim(tmp_path, NOW) is None
    path = tmp_path / ".enrichment-jobs.json"
    assert not path.stat().st_mode & 0o077
    assert set(json.loads(path.read_bytes())["jobs"][0]) == {
        "task_id", "run_id", "version", "departure_date", "status", "requests", "created_at", "updated_at",
    }


def test_stale_running_job_is_not_retried(tmp_path):
    jobs.enqueue(tmp_path, *KEY, 1, NOW)
    assert jobs.claim(tmp_path, NOW - timedelta(seconds=1)) is None
    active = jobs.claim(tmp_path, NOW)
    second = (*KEY[:2], "2030-01-02")
    jobs.enqueue(tmp_path, *second, 1, NOW)
    later = NOW + timedelta(minutes=10)
    assert jobs.claim(tmp_path, later) is None
    assert jobs.lookup(tmp_path, *second, later)["status"] == "unavailable"
    failed = jobs.lookup(tmp_path, *KEY, later)
    assert failed["status"] == "failed" and failed["requests"] is None
    with pytest.raises(Conflict):
        jobs.finish(tmp_path, active, "complete", 1, later)
    assert jobs.lookup(tmp_path, *KEY, later + timedelta(days=1)) is None


def test_capacity_and_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "_LIMIT", 1)
    jobs.enqueue(tmp_path, *KEY, 1, NOW)
    second = (*KEY[:2], "2030-01-02")
    with pytest.raises(Conflict):
        jobs.enqueue(tmp_path, *second, 1, NOW)
    active = jobs.claim(tmp_path, NOW)
    jobs.finish(tmp_path, active, "unavailable", 0, NOW)
    assert jobs.enqueue(tmp_path, *second, 1, NOW + timedelta(days=1))["status"] == "queued"


@pytest.mark.parametrize("damage", ["large", "unknown", "duplicate", "time", "link"])
def test_bad_mailbox_fails_closed(tmp_path, damage):
    path = tmp_path / ".enrichment-jobs.json"
    row = jobs.enqueue(tmp_path, *KEY, 1, NOW)
    if damage == "link":
        path.symlink_to(path.rename(tmp_path / "other"))
    elif damage == "large":
        path.write_bytes(b" " * 65537 + path.read_bytes())
    else:
        if damage == "time":
            row["updated_at"] = "tomorrow"
        if damage == "unknown":
            row["extra"] = "invalid"
        path.write_text(json.dumps({"jobs": [row, row] if damage == "duplicate" else [row]}))
    before = path.read_bytes()
    with pytest.raises((OSError, ValueError)):
        jobs.claim(tmp_path, NOW)
    assert before == path.read_bytes()
