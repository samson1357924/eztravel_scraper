from datetime import datetime, timezone

import pytest

from backend.contracts import TaskSpec
from backend.detail import StopQuery
from backend.store import migrate
from backend.worker import Worker

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


class Channels:
    def enabled(self):
        return []

    def send(self, channel, text):
        return True

    def send_tests(self):
        pass


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("empty", "empty"),
        ("partial", "partial"),
        ("degraded", "partial"),
        ("config", "config_error"),
        ("stop", "cancelled"),
        ("cancel", "cancelled"),
        ("timeout", "failed"),
        ("budget", "failed"),
    ],
)
def test_worker_boundaries(tmp_path, kind, expected):
    directory = tmp_path / "private"
    migrate(directory / "monitor.sqlite3")

    class Provider:
        def __init__(self, *args, **kwargs):
            self.calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def fetch(self, spec, day, source, now):
            self.calls += 1
            if kind == "degraded":
                return dict(
                    status="price",
                    price_minor=2000,
                    complete=False,
                    verified=False,
                    observed_at=NOW,
                    requests=1,
                )
            if kind in ("config", "budget"):
                raise StopQuery(kind, 0)
            if kind == "stop":
                worker.stop.set()
            if kind == "cancel":
                worker.store.cancel(run["id"], NOW)
            status = "error" if kind == "partial" and self.calls == 2 else "sold_out"
            return dict(
                status=status,
                price_minor=None,
                complete=status != "error",
                verified=False,
                observed_at=NOW,
                requests=0,
            )

    worker = Worker(
        directory,
        provider_factory=Provider,
        channels=Channels(),
        now=lambda: NOW,
        timeout=0 if kind == "timeout" else 300,
    )
    spec = TaskSpec(name="trip", origin="TPE", destination="NRT", rolling_days=1)
    task = worker.store.create_task(spec, NOW)
    run = worker.store.enqueue(task["id"], NOW)
    run = worker.store.claim(NOW)
    result = worker.run_one(run)
    assert result["status"] == expected


@pytest.mark.parametrize("cache", ["absent", "public", "symlink"])
def test_calendar_first_run(tmp_path, cache):
    directory = tmp_path / "private"
    migrate(directory / "monitor.sqlite3")
    calendar = directory / "calendar"
    if cache == "public":
        calendar.mkdir()
        calendar.chmod(0o755)
    elif cache == "symlink":
        target = tmp_path / "target"
        target.mkdir(mode=0o700)
        calendar.symlink_to(target)
    else:
        assert not calendar.exists()

    worker = Worker(directory, channels=Channels(), now=lambda: NOW)
    spec = TaskSpec(
        name="trip", origin="TPE", destination="NRT", mode="calendar", rolling_days=2
    )
    task = worker.store.create_task(spec, NOW)
    run = worker.store.enqueue(task["id"], NOW)
    worker.run_one(worker.store.claim(NOW))

    store = Worker(directory, channels=Channels(), now=lambda: NOW).store
    result = store.get_run(run["id"])
    prices = store.list_prices(task["id"], run_id=run["id"])
    assert result["requests"] == 0
    if cache == "absent":
        assert calendar.stat().st_mode & 0o777 == 0o700
        assert result["error"] is None
        assert result["completed"] == 2
        assert [row["status"] for row in prices] == ["missing", "missing"]
    else:
        assert result["error"] == "internal"
        assert prices == []


@pytest.mark.parametrize("during_scan", [False, True])
def test_cancel_before_calendar_import(tmp_path, monkeypatch, during_scan):
    from backend.calendar import Export

    migrate(tmp_path / "monitor.sqlite3")
    directory = tmp_path / "calendar"
    directory.mkdir(mode=0o700)
    (directory / "first.json").write_text("{}")
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    spec = TaskSpec(
        name="trip", origin="TPE", destination="NRT", mode="calendar", rolling_days=1
    )
    task = worker.store.create_task(spec, NOW)
    worker.store.enqueue(task["id"], NOW)
    run = worker.store.claim(NOW)
    if during_scan:
        for i in range(70):
            (directory / str(i)).touch()
        heartbeat = worker.store.heartbeat
        checks = []

        def cancel_on_second_check(now, **kwargs):
            heartbeat(now, **kwargs)
            checks.append(now)
            if len(checks) == 2:
                worker.store.cancel(run["id"], NOW)

        monkeypatch.setattr(worker.store, "heartbeat", cancel_on_second_check)
    else:
        worker.store.cancel(run["id"], NOW)

    def forbidden(*args, **kwargs):
        pytest.fail("cancelled run parsed an export")

    monkeypatch.setattr(Export, "from_bytes", forbidden)
    result = worker.run_one(run)
    assert result["status"] == "cancelled"
    assert result["completed"] == result["requests"] == 0


def test_transient_heartbeat_failure_does_not_abort_collection(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    migrate(tmp_path / "monitor.sqlite3")
    provider = MagicMock()
    provider.return_value.__enter__.return_value.fetch.return_value = dict(
        status="price",
        price_minor=12300,
        complete=True,
        verified=False,
        observed_at=NOW,
        requests=1,
    )
    worker = Worker(
        tmp_path, channels=Channels(), provider_factory=provider, now=lambda: NOW
    )
    spec = TaskSpec(
        name="trip", origin="TPE", destination="NRT", rolling_days=1, sources=["Ct"]
    )
    task = worker.store.create_task(spec, NOW)
    worker.store.enqueue(task["id"], NOW)
    monkeypatch.setattr(
        worker.store, "heartbeat", MagicMock(side_effect=OSError("unavailable"))
    )
    result = worker.run_one(worker.store.claim(NOW))
    assert result["status"] == "succeeded"
    assert result["requests"] == result["completed"] == 1


@pytest.mark.parametrize("rolling", [False, True])
def test_queued_window_elapsed_without_provider_or_failure(tmp_path, rolling, capsys):
    directory = tmp_path / "private"
    migrate(directory / "monitor.sqlite3")
    midnight = NOW.replace(hour=16)  # Next day in Taipei.
    worker = Worker(
        directory,
        provider_factory=lambda *a, **kw: pytest.fail("expired run queried provider"),
        channels=Channels(),
        now=lambda: midnight,
    )
    window = (
        {"rolling_days": 1}
        if rolling
        else {"start_date": NOW.date(), "end_date": NOW.date()}
    )
    spec = TaskSpec(name="trip", origin="TPE", destination="NRT", **window)
    task = worker.store.create_task(spec, NOW)
    worker.store.enqueue(task["id"], NOW)
    result = worker.run_one(worker.store.claim(midnight))
    assert result["status"] == "cancelled"
    assert result["error"] is None
    assert result["planned"] == result["completed"] == result["requests"] == 0
    assert "run_window_expired" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["-1", "101", "1.0", "", "３"])
def test_bad_warning_threshold(tmp_path, monkeypatch, bad):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", bad)
    with pytest.raises(ValueError, match="threshold"):
        Worker(tmp_path)


def test_partial_worker_warning_across_restarts(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    from datetime import timedelta
    from backend.channels import Channels as RealChannels

    migrate(tmp_path / "monitor.sqlite3")
    now = NOW
    sent = []
    monkeypatch.setenv("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", "2")

    class Degraded:
        def fetch(self, spec, day, source, observed):
            assert worker.store.health()["activity"] == "collecting"
            return dict(
                status="price",
                price_minor=2000,
                complete=source == "Ct",
                verified=False,
                observed_at=observed,
                requests=0,
            )

    def send(self, channel, text, *, revision):
        assert worker.store.health()["activity"] == "warning"
        sent.append(text)
        return True

    monkeypatch.setattr(RealChannels, "send", send)
    spec = TaskSpec(name="private", origin="TPE", destination="NRT", rolling_days=1)
    for hour in (0, 1, 2, 3, 8, 9, 10):
        now = NOW + timedelta(hours=hour)
        worker = Worker(
            tmp_path,
            now=lambda: now,
            provider_factory=lambda *a, **kw: nullcontext(Degraded()),
        )
        if not hour:
            key = worker.store.create_task(spec, now)["id"]
        if hour == 2:
            assert not (tmp_path / ".worker-partial-alert.json").exists()
            worker.channels.update(
                "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="secret")
            )
        if hour == 9:
            worker.store.update_task(key, spec, 1, now)
        result = worker.tick()
        assert result["status"] == "partial"
        assert len(sent) == (0 if hour < 2 else 1 if hour < 8 else 2)
        assert worker.store.health()["partial_warning_threshold"] == 2
        if hour == 9:
            assert worker.store.partial_streak(key, 2) == 1
    assert "連續至少 2 輪" in sent[0]
    assert "secret" not in capsys.readouterr().err
    monkeypatch.setenv("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", "0")
    now += timedelta(hours=7)
    worker = Worker(
        tmp_path,
        now=lambda: now,
        provider_factory=lambda *a, **kw: nullcontext(Degraded()),
    )
    assert worker.tick()["status"] == "partial"
    assert worker.store.health()["partial_warning_threshold"] == 0
    assert len(sent) == 2


def test_worker_passes_deadline_to_detail_provider(tmp_path, monkeypatch):
    from backend.detail import DetailProvider

    directory = tmp_path / "private"
    migrate(directory / "monitor.sqlite3")
    worker = Worker(directory, now=lambda: NOW, timeout=30)
    spec = TaskSpec(name="trip", origin="TPE", destination="NRT", rolling_days=1)
    task = worker.store.create_task(spec, NOW)
    worker.store.enqueue(task["id"], NOW)
    run = worker.store.claim(NOW)
    deadlines = []

    def stop_before_request(provider, *args):
        deadlines.append(provider.deadline)
        raise StopQuery("timeout")

    monkeypatch.setattr(DetailProvider, "fetch", stop_before_request)
    monkeypatch.setattr("backend.worker.time.monotonic", lambda: 100.0)
    result = worker.run_one(run)
    assert deadlines == [130.0]
    assert result["status"] == "failed" and result["error"] == "timeout"
    assert result["requests"] == 0
