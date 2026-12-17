"""Worker calendar imports remain offline and are shared across tasks."""

from datetime import UTC, datetime, timedelta
import json

from backend.calendar import Export
from backend.contracts import TaskSpec
from backend.store import Store, migrate
from backend.worker import Worker


def test_overlapping_tasks_reuse_export_offline(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE", raising=False)
    now = datetime(2028, 1, 1, tzinfo=UTC)
    migrate(tmp_path / "monitor.sqlite3")
    store = Store(tmp_path / "monitor.sqlite3")
    tasks = [
        store.create_task(
            TaskSpec(
                name=f"calendar-{i}",
                mode="calendar",
                origin="TPE",
                destination="KIX",
                start_date="2028-01-01",
                end_date="2028-02-29",
            ),
            now,
        )
        for i in range(2)
    ]
    directory = tmp_path / "calendar"
    directory.mkdir(mode=0o700)
    days = [
        dict(
            date=(datetime(2028, 1, 1) + timedelta(days=i)).date().isoformat(),
            status="price",
            price_minor=10000 + i,
        )
        for i in range(60)
    ]
    (directory / "window.json").write_text(
        json.dumps(
            dict(
                criteria=dict(origin="TPE", destination="KIX"),
                first_month="2028-01-01",
                observed_at=now.isoformat(),
                currency="TWD",
                verified=False,
                days=days,
            )
        )
    )
    original = Export.from_bytes
    calls = []

    def validate(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        return result

    monkeypatch.setattr(Export, "from_bytes", validate)

    def no_provider(*args, **kwargs):
        raise AssertionError("calendar tasks must not create a provider")

    worker = Worker(tmp_path, now=lambda: now, provider_factory=no_provider)
    worker.serve(once=True)
    worker.serve(once=True)
    assert len(calls) == 1
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    metrics = [event for event in events if event.get("event") == "calendar_import"]
    assert len(metrics) == 2
    for event, reads, hits in zip(metrics, (1, 0), (0, 1)):
        assert {key: event[key] for key in (
            "files_read", "cache_hits", "windows_used", "days_requested",
            "priced_days", "sold_out_days", "page_navigations", "http_requests", "detail_queries"
        )} == dict(files_read=reads, cache_hits=hits, windows_used=1, days_requested=60,
                   priced_days=60, sold_out_days=0, page_navigations=0, http_requests=0, detail_queries=0)
    assert isinstance(calls[0].days, tuple)
    for task in tasks:
        runs = store.list_runs(task["id"])
        assert len(runs) == 1
        assert runs[0]["status"] == "succeeded"
        assert runs[0]["requests"] == 0
        assert len(store.list_prices(task["id"], limit=100)) == 60


def test_file_changes_and_route_isolation(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE", raising=False)
    now = datetime(2028, 1, 1, tzinfo=UTC)
    migrate(tmp_path / "monitor.sqlite3")
    store = Store(tmp_path / "monitor.sqlite3")
    task = store.create_task(
        TaskSpec(
            name="changes",
            mode="calendar",
            origin="TPE",
            destination="KIX",
            start_date="2028-01-01",
            end_date="2028-01-01",
            enabled=False,
        ),
        now,
    )
    directory = tmp_path / "calendar"
    directory.mkdir(mode=0o700)
    path = directory / "window.json"

    def write(price, *, destination="KIX", observed=now, target=path):
        target.write_text(
            json.dumps(
                dict(
                    criteria=dict(origin="TPE", destination=destination),
                    first_month="2028-01-01",
                    observed_at=observed.isoformat(),
                    currency="TWD",
                    verified=False,
                    days=[dict(date="2028-01-01", status="price", price_minor=price)],
                )
            )
        )

    def no_provider(*args, **kwargs):
        raise AssertionError("calendar must remain offline")

    worker = Worker(tmp_path, now=lambda: now, provider_factory=no_provider)

    def run():
        run_id = store.enqueue(task["id"], now)["id"]
        worker.serve(once=True)
        run = store.get_run(run_id)
        assert run["requests"] == 0
        rows = store.list_prices(task["id"], run_id=run_id)
        return run, rows

    write(10000)
    assert run()[1][0]["price_minor"] == 10000
    write(20000)
    assert run()[1][0]["price_minor"] == 20000
    replacement = directory / "replacement.tmp"
    write(30000, target=replacement)
    replacement.replace(path)
    assert run()[1][0]["price_minor"] == 30000
    write(40000, destination="NRT")
    assert run()[1][0]["status"] == "missing"
    write(50000, observed=now - timedelta(days=8))
    assert run()[1][0]["status"] == "stale"
    path.write_text("invalid json")
    invalid, rows = run()
    assert invalid["status"] == "failed" and rows == []
    path.unlink()
    assert run()[1][0]["status"] == "missing"

    write(60000)
    (directory / "a-secret.json").write_text("secret payload")
    write(70000, observed=now + timedelta(days=1), target=directory / "z-secret.json")
    (directory / "secret-link.json").symlink_to(path)
    (directory / "secret-unreadable.json").mkdir()
    valid, rows = run()
    assert valid["status"] == "succeeded"
    assert rows[0]["price_minor"] == 60000
    logs = capsys.readouterr().err
    assert "secret" not in logs and str(directory) not in logs
    assert dict(event="calendar_exports_skipped", run_id=valid["id"], count=4) in [
        {key: value for key, value in json.loads(line).items() if key != "time"}
        for line in logs.splitlines()
    ]
    write(80000, destination="NRT")
    invalid, rows = run()
    assert invalid["status"] == "failed" and rows == []
