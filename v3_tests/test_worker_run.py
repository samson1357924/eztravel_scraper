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
