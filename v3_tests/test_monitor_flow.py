"""A real worker, migrated SQLite, an offline calendar and a fake last-mile adapter."""

from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

from backend.channels import Channels
from backend.contracts import TaskSpec
from backend.store import Store, migrate
from backend.worker import Worker


def test_restarts_preserve_threshold_crossing_and_delivery(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE", raising=False)
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    now = datetime(2028, 1, 2, 8, tzinfo=UTC)
    spec = TaskSpec(
        name="春節",
        mode="calendar",
        origin="TPE",
        destination="KIX",
        start_date="2028-02-29",
        end_date="2028-02-29",
        history_low=True,
        target_price_minor=500000,
    )
    task = store.create_task(spec, now)
    directory = tmp_path / "calendar"
    directory.mkdir(mode=0o700)
    settings = Channels(tmp_path)
    settings.update(
        "line",
        True,
        {"LINE_CHANNEL_ACCESS_TOKEN": "synthetic", "LINE_USER_ID": "fake-recipient"},
    )
    sent = []

    def capture(provider, text, **options):
        assert options["send_gate"]()
        sent.append(text)
        return SimpleNamespace(line="sent")

    monkeypatch.setattr("backend.channels.send_notification", capture)
    for price in [600000, 480000, 480000]:
        export = dict(
            criteria={"origin": "TPE", "destination": "KIX"},
            first_month="2028-01-01",
            observed_at=now.isoformat(),
            currency="TWD",
            verified=False,
            days=[dict(date="2028-02-29", status="price", price_minor=price)],
        )
        (directory / "window.json").write_text(json.dumps(export))
        Worker(tmp_path, now=lambda: now).serve(once=True)
        runs = store.list_runs(task["id"])
        assert runs[0]["status"] == "succeeded" and runs[0]["requests"] == 0
        now += timedelta(hours=1)
    assert len(store.list_prices(task["id"])) == 3
    events = store.list_events(task["id"])
    assert len(events) == len(sent) == 1
    assert events[0]["payload"]["price_minor"] == 480000
    assert store.list_deliveries(events[0]["id"])[0]["status"] == "sent"

    from backend.cli import main

    args = [
        "--data-dir",
        str(tmp_path),
        "events",
        "--task-id",
        task["id"],
        "--limit",
        "1",
    ]
    assert main(args) == 0
    output = capsys.readouterr().out
    assert "synthetic" not in output and "fake-recipient" not in output
    page = json.loads(output)
    assert len(page) == 1 and page[0]["id"] == events[0]["id"]
    assert page[0]["task_id"] == task["id"]
    assert page[0]["deliveries"][0]["status"] == "sent"
    assert main(args + ["--offset", "1"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["--data-dir", str(tmp_path), "events", "--task-id", "other"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_finished_run_recovers_alert_without_refetch(tmp_path, monkeypatch):
    now = datetime(2028, 1, 2, 8, tzinfo=UTC)
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    task = store.create_task(
        TaskSpec(
            name="test",
            origin="TPE",
            destination="KIX",
            rolling_days=1,
            enabled=False,
            notify_first=True,
            target_price_minor=20000,
        ),
        now,
    )
    rid = store.enqueue(task["id"], now)["id"]
    store.claim(now)
    store.record_price(rid, now.date(), "Ct", now, "price", 12000)
    store.finish(rid, "partial", now, completed=1)
    settings = Channels(tmp_path)
    settings.update(
        "line", True, {"LINE_CHANNEL_ACCESS_TOKEN": "test", "LINE_USER_ID": "fake"}
    )
    sent = []
    monkeypatch.setattr(
        Channels,
        "send",
        lambda self, channel, text, *, revision, fresh, rich=None: sent.append(channel) is None,
    )
    for _ in range(2):
        Worker(tmp_path, now=lambda: now).serve(once=True)
    assert len(store.list_runs()) == 1
    assert store.unfinished_evaluations() == []
    assert sent == ["line"]
