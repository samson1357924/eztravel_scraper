import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from backend import expansion_jobs as jobs
from backend.database import Conflict

NOW = datetime(2026, 1, 1, tzinfo=UTC)
KEY = ("a" * 32, "b" * 32, "2027-01-31", 1, "Ct", 0, 0)
FILE = ".expansion-jobs.json"


def sample():
    return dict(status="partial", page=0, total=1, has_more=False,
                candidates=[dict(status="missing", offer=dict(
                    source="Ct", price_minor=100, baggage_code=3, ticketing_minutes=minutes,
                    flight=dict(airline="label"))) for minutes in (45, 60)],
                quotes=[dict(status="unknown_source", offer=dict(
                    price_minor=120, checked_baggage=True, penalties_status="skipped"))])


def test_race_and_crashed_worker(tmp_path):
    assert jobs.lookup(tmp_path, *KEY, NOW) is None
    assert not list(tmp_path.iterdir())
    with ThreadPoolExecutor(4) as pool:
        queued = list(pool.map(lambda _: jobs.enqueue(tmp_path, *KEY, NOW), range(8)))
        claims = list(pool.map(lambda _: jobs.claim(tmp_path, NOW), range(8)))
    assert queued == [queued[0]] * 8
    assert claims.count(None) == 7
    claim = next(filter(None, claims))
    later = NOW + timedelta(minutes=10)
    assert jobs.claim(tmp_path, later) is None
    failed = jobs.enqueue(tmp_path, *KEY, later)
    assert failed["status"] == "failed" and failed["requests"] is None
    with pytest.raises(Conflict):
        jobs.finish(tmp_path, claim, "failed", 1, later)
    assert jobs.lookup(tmp_path, *KEY, later + timedelta(days=1)) is None


def test_round_trip_and_identity(tmp_path):
    jobs.enqueue(tmp_path, *KEY, NOW)
    for i, value in enumerate((2, "EzTravel", 2, 2), 3):
        key = list(KEY)
        key[i] = value
        assert jobs.lookup(tmp_path, *key, NOW) is None
    job = jobs.claim(tmp_path, NOW)
    row = jobs.finish(tmp_path, job, "partial", 4, NOW, sample())
    assert row == jobs.lookup(tmp_path, *KEY, NOW)
    assert row == jobs.enqueue(tmp_path, *KEY, NOW)
    assert "source" not in row["result"]["quotes"][0]["offer"]
    assert [c["offer"]["ticketing_minutes"] for c in row["result"]["candidates"]] == [45, 60]
    assert "label" not in (tmp_path / FILE).read_text()
    assert (tmp_path / FILE).stat().st_mode & 0o777 == 0o600
    assert jobs.lookup(tmp_path, *KEY, NOW + timedelta(days=1)) is None


def test_reject_forged_results(tmp_path):
    jobs.enqueue(tmp_path, *KEY, NOW)
    job = jobs.claim(tmp_path, NOW)
    for field in ("quotes", "candidates"):
        result = sample()
        result[field][0]["offer"]["remarkId"] = "synthetic"
        with pytest.raises(ValueError):
            jobs.finish(tmp_path, job, "partial", 0, NOW, result)
    for bad in (None, {}, dict(sample(), page=1), dict(sample(), has_more=True)):
        with pytest.raises(ValueError):
            jobs.finish(tmp_path, job, "partial", 1, NOW, bad)
    for count in (True, -1, 5):
        with pytest.raises(ValueError):
            jobs.finish(tmp_path, job, "partial", count, NOW, sample())
    assert jobs.lookup(tmp_path, *KEY, NOW) == job
    data = json.loads((tmp_path / FILE).read_text())
    data["jobs"][0]["result"] = sample()
    (tmp_path / FILE).write_text(json.dumps(data))
    with pytest.raises(ValueError):
        jobs.claim(tmp_path, NOW)


def test_file_limits(tmp_path, monkeypatch):
    jobs.enqueue(tmp_path, *KEY, NOW)
    job = jobs.claim(tmp_path, NOW)
    original = (tmp_path / FILE).read_bytes()
    monkeypatch.setattr(jobs, "_MAX_BYTES", len(original))
    with pytest.raises(jobs.QueueFull):
        jobs.finish(tmp_path, job, "partial", 1, NOW, sample())
    assert (tmp_path / FILE).read_bytes() == original
    (tmp_path / FILE).write_bytes(original + b" ")
    with pytest.raises(ValueError):
        jobs.lookup(tmp_path, *KEY, NOW)


def test_private_storage_and_bad_json(tmp_path):
    tmp_path.chmod(0o755)
    with pytest.raises(OSError):
        jobs.enqueue(tmp_path, *KEY, NOW)
    tmp_path.chmod(0o700)
    for bad in ("{", '{"jobs": [], "jobs": []}', '{"jobs": [null]}'):
        (tmp_path / FILE).write_text(bad)
        with pytest.raises(ValueError):
            jobs.enqueue(tmp_path, *KEY, NOW)
        assert (tmp_path / FILE).read_text() == bad


@pytest.mark.parametrize("running", [True, False])
def test_timeout_does_not_slide_on_read_or_write(tmp_path, running):
    jobs.enqueue(tmp_path, *KEY, NOW)
    if running:
        jobs.claim(tmp_path, NOW)
    deadline = NOW + timedelta(minutes=10)
    expired = jobs.lookup(tmp_path, *KEY, deadline + timedelta(hours=1))
    assert expired["updated_at"] == deadline.isoformat()
    assert expired == jobs.lookup(tmp_path, *KEY, deadline + timedelta(hours=5))
    assert jobs.lookup(tmp_path, *KEY, deadline + timedelta(days=1)) is None
    assert jobs.claim(tmp_path, deadline + timedelta(hours=23)) is None
    assert jobs.lookup(tmp_path, *KEY, deadline + timedelta(days=1)) is None


def test_invalidate_only_published_results_within_day_and_version(tmp_path):
    keys = [KEY, (*KEY[:4], "EzTravel", 1, 0), (*KEY[:3], 2, *KEY[4:]),
            (*KEY[:2], "2027-02-01", *KEY[3:])]
    for count, key in enumerate(keys):
        jobs.enqueue(tmp_path, *key, NOW)
        jobs.finish(tmp_path, jobs.claim(tmp_path, NOW), "partial", count, NOW, sample())
    active = (*KEY[:-1], 1)
    waiting = (*KEY[:-1], 2)
    jobs.enqueue(tmp_path, *active, NOW)
    running = jobs.claim(tmp_path, NOW)
    queued = jobs.enqueue(tmp_path, *waiting, NOW)
    later = NOW + timedelta(minutes=1)
    jobs.invalidate_day(tmp_path, *KEY[:4], later)
    for count, key in enumerate(keys):
        row = jobs.lookup(tmp_path, *key, later)
        assert row["requests"] == count
        assert row["status"] == ("unavailable" if count < 2 else "partial")
        assert (row["result"] is None) == (count < 2)
    assert jobs.lookup(tmp_path, *active, later) == running
    assert jobs.lookup(tmp_path, *waiting, later) == queued
    assert jobs.lookup(tmp_path, *KEY, NOW + timedelta(days=1)) is None


def test_full_catalog_pagination(tmp_path):
    result = sample()
    candidates = result["candidates"] * 250
    quotes = result["quotes"] * 500
    for page in range(167):
        key = (*KEY[:-1], page)
        jobs.enqueue(tmp_path, *key, NOW)
        job = jobs.claim(tmp_path, NOW)
        start = 3 * page
        jobs.finish(tmp_path, job, "partial", 4, NOW, dict(
            result, candidates=candidates, page=page, total=500,
            has_more=start + 3 < 500, quotes=quotes[start:start + 3]))
    assert (tmp_path / FILE).stat().st_size < 8 * 1024 * 1024
    last = jobs.lookup(tmp_path, *key, NOW)["result"]
    assert len(last["quotes"]) == 2 and not last["has_more"]
    assert last["candidates"] == jobs.lookup(tmp_path, *KEY, NOW)["result"]["candidates"]
    assert len(last["candidates"]) == 500


def test_snapshot_expiry_and_invalid_reference(tmp_path):
    for page in range(2):
        now = NOW + timedelta(minutes=page)
        key = (*KEY[:-1], page)
        jobs.enqueue(tmp_path, *key, now)
        job = jobs.claim(tmp_path, now)
        result = dict(sample(), page=page, total=4, has_more=page == 0,
                      quotes=sample()["quotes"] * (3 if page == 0 else 1))
        row = jobs.finish(tmp_path, job, "partial", 4, now, result)
    path = tmp_path / FILE
    original = path.read_bytes()
    data = json.loads(original)
    assert data["jobs"][1]["result"]["candidates_page"] == 0
    data["jobs"][1]["ordinal"] = 1
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        jobs.lookup(tmp_path, *key, now)
    path.write_bytes(original)
    later = NOW + timedelta(days=1)
    assert jobs.enqueue(tmp_path, *key, later) == row
    assert jobs.lookup(tmp_path, *key, later) == row
    assert jobs.lookup(tmp_path, *KEY, later) is None
