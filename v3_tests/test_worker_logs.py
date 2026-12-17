import json
from unittest.mock import Mock

from backend.contracts import TaskSpec
from backend.store import Store, migrate
from backend.worker import Worker, clock, main


def records(capsys):
    output = capsys.readouterr()
    assert not output.out
    assert "secret" not in output.err
    return [json.loads(line) for line in output.err.splitlines()]


def test_service_events(tmp_path, capsys, monkeypatch):
    directory = tmp_path / "private"
    migrate(directory / "monitor.sqlite3")
    provider = Mock(side_effect=RuntimeError("secret provider response"))
    worker = Worker(directory, provider_factory=provider, channels=Mock())
    worker.tick()
    assert records(capsys) == []

    spec = TaskSpec(name="secret trip", origin="TPE", destination="NRT", rolling_days=1)
    task = worker.store.create_task(spec, clock())
    run = worker.store.enqueue(task["id"], clock())
    monkeypatch.setattr(
        "backend.alerts.deliver_due",
        lambda *args, **kwargs: [{"status": "retry", "payload": "secret"}],
    )
    worker.serve(once=True)
    events = records(capsys)
    assert [row["event"] for row in events] == [
        "worker_started",
        "run_started",
        "run_finished",
        "deliveries",
        "worker_stopped",
    ]
    assert events[1]["run_id"] == events[2]["run_id"] == run["id"]
    assert events[2]["status"] == "failed"
    assert events[2]["error"] == "internal"
    assert events[3]["retry"] == 1


def test_worker_requires_migration_before_startup(tmp_path, capsys, monkeypatch):
    db = tmp_path / "monitor.sqlite3"
    migrate(db, "0004")
    store = Store(db)
    spec = TaskSpec(name="secret trip", origin="TPE", destination="NRT", rolling_days=1)
    task = store.create_task(spec, clock())
    run = store.enqueue(task["id"], clock())
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr("backend.worker.signal.signal", Mock())
    post = Mock()
    monkeypatch.setattr("requests.post", post)
    send_tests = Mock()
    monkeypatch.setattr("backend.worker.Channels.send_tests", send_tests)

    assert main(["--data-dir", str(tmp_path), "--once"]) == 1
    (failure,) = records(capsys)
    assert failure["event"] == "worker_failed"
    assert "migrate" in failure["error"]
    assert store.health()["heartbeat_at"] is None
    assert store.get_run(run["id"]) == run
    assert not store.schema_ready()
    post.assert_not_called()
    send_tests.assert_not_called()

    migrate(db)
    assert Worker(tmp_path).store.schema_ready()


def test_service_errors(tmp_path, capsys, monkeypatch):
    directory = tmp_path / "private"
    migrate(directory / "monitor.sqlite3")
    worker = Worker(directory, channels=Mock())
    monkeypatch.setattr("backend.worker.Worker", lambda path: worker)
    monkeypatch.setattr("backend.worker.signal.signal", Mock())
    args = ["--data-dir", str(directory), "--once"]
    with worker.store.worker_lock(clock()):
        assert main(args) == 1
    assert records(capsys)[0]["error"] == "worker already running"

    worker.tick = Mock(side_effect=RuntimeError("secret token"))
    assert main(args) == 1
    failure = records(capsys)[-1]
    assert failure["event"] == "worker_failed"
    assert failure["error"] == "internal"


def test_channel_io_failure_does_not_stop_worker(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "private"
    migrate(directory / "monitor.sqlite3")
    worker = Worker(directory, provider_factory=Mock(side_effect=RuntimeError()))
    worker.channels.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="fake")
    )
    monkeypatch.setattr(
        worker.channels, "send_tests", Mock(side_effect=OSError("secret"))
    )
    monkeypatch.setattr(
        "backend.channels.atomic_write_json", Mock(side_effect=OSError("secret"))
    )
    send = Mock()
    monkeypatch.setattr(worker.channels, "send", send)
    spec = TaskSpec(name="trip", origin="TPE", destination="NRT", rolling_days=1)
    task = worker.store.create_task(spec, clock())
    worker.store.enqueue(task["id"], clock())
    assert worker.tick()["status"] == "failed"
    worker.tick()
    send.assert_not_called()
    events = [r["event"] for r in records(capsys)]
    assert "worker_warning_error" in events and "channel_test_error" in events


def test_closed_log_stream_does_not_abort_worker(tmp_path, monkeypatch):
    import io

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path, channels=Mock())
    stream = io.StringIO()
    stream.close()
    monkeypatch.setattr("backend.worker.sys.stderr", stream)
    worker.serve(once=True)


def test_unavailable_queue_operations_are_isolated(tmp_path, monkeypatch, capsys):
    import sqlite3

    migrate(tmp_path / "monitor.sqlite3")
    worker = Worker(tmp_path, channels=Mock())
    with monkeypatch.context() as patch:
        for name in ("unfinished_evaluations", "enqueue_due", "claim"):
            patch.setattr(
                worker.store, name, Mock(side_effect=sqlite3.OperationalError("secret"))
            )
        worker.tick()
    worker.tick()
    assert [row["event"] for row in records(capsys)] == [
        "evaluation_read_error",
        "schedule_error",
        "claim_error",
    ]


def test_run_finished_even_if_evaluation_deferred(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext

    migrate(tmp_path / "monitor.sqlite3")
    provider = Mock()
    now = clock()
    provider.fetch.return_value = dict(
        status="price",
        price_minor=30000,
        complete=True,
        verified=False,
        observed_at=now,
        requests=0,
    )
    worker = Worker(
        tmp_path,
        provider_factory=lambda *a, **k: nullcontext(provider),
        channels=Mock(),
        now=lambda: now,
    )
    worker.channels.enabled.return_value = ["line"]
    spec = TaskSpec(
        name="secret trip",
        origin="TPE",
        destination="NRT",
        rolling_days=1,
        sources=["Ct"],
    )
    task = worker.store.create_task(spec, now)
    run = worker.store.enqueue(task["id"], now)
    monkeypatch.setattr(
        "backend.alerts.evaluate_run", Mock(side_effect=KeyError("secret"))
    )
    worker.tick()
    assert worker.store.unfinished_evaluations() == [run["id"]]
    events = records(capsys)
    assert [row["event"] for row in events] == [
        "run_started",
        "evaluation_deferred",
        "run_finished",
    ]
    assert events[-1]["status"] == "succeeded"
