"""Read the dashboard against real local exports, SQLite and a fake destination."""

from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from backend.auth import set_password
from backend.database import migrate
from backend.calendar import Export
from backend.worker import Worker
from v3_tests.test_api import API, PASSWORD, browser, login

NOW = datetime(2028, 2, 27, tzinfo=UTC)
SPEC = dict(
    mode="calendar",
    name="Leap",
    origin="TPE",
    destination="KIX",
    start_date="2028-02-28",
    end_date="2028-03-01",
    target_price_minor=500000,
)


def export(directory, price=600000, stamp=NOW, name="window.json", month="2028-02-01"):
    payload = dict(
        criteria=dict(origin="TPE", destination="KIX"),
        first_month=month,
        observed_at=stamp.isoformat(),
        currency="TWD",
        verified=False,
        days=[
            dict(date="2028-02-29", status="price", price_minor=price),
            dict(date="2028-02-28", status="sold_out"),
        ],
    )
    (directory / name).write_text(json.dumps(payload))


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    data = tmp_path / "data"
    migrate(data / "monitor.sqlite3")
    set_password(data, PASSWORD)

    class Clock:
        @staticmethod
        def now(tz):
            return NOW

    monkeypatch.setattr("backend.services.datetime", Clock)
    with browser(data) as client:
        login(client)
        task = client.post(API + "/tasks", json=SPEC).json()
        yield client, API + f"/tasks/{task['id']}/calendar-status", data


def test_calendar_status_coverage_and_cost(dashboard, monkeypatch):
    client, url, root = dashboard
    assert client.get(url + "?version=2").status_code == 409
    assert client.get(url + "?version=1").json()["missing_dates"] == [
        "2028-02-28",
        "2028-02-29",
        "2028-03-01",
    ]
    directory = root / "calendar"
    assert not directory.exists()
    directory.mkdir(mode=0o700)
    export(directory, stamp=datetime.fromisoformat("2028-02-27T08:00:00+08:00"))
    export(directory, 500000, NOW - timedelta(days=1), "jan.json", "2028-01-01")
    (directory / "private.json").write_text("{")
    status = client.get(url).json()
    assert status == dict(
        source="EzTravel",
        checked_at="2028-02-27T00:00:00Z",
        last_success_at=None,
        windows=[
            dict(
                first_month="2028-02-01",
                observed_at="2028-02-27T00:00:00Z",
                valid_until="2028-03-05T00:00:00Z",
            )
        ],
        total_days=3,
        fresh_days=2,
        stale_days=0,
        missing_dates=["2028-03-01"],
        http_requests=0,
        source_requests=None,
        skipped_files=1,
    )
    (directory / "private.json").unlink()
    monkeypatch.setattr(
        Export, "from_bytes", lambda *_: pytest.fail("expected cache hit")
    )
    assert client.get(url).json()["fresh_days"] == 2
    assert not client.get(API + "/runs").json()


def test_calendar_status_stale_conflict_and_lock(dashboard):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory, stamp=NOW - timedelta(days=8))
    status = client.get(url).json()
    assert status["stale_days"] == len(status["missing_dates"]) == 3
    assert status["fresh_days"] == 0
    export(directory)
    export(directory, 450000, name="conflict.json")
    response = client.get(url)
    assert response.status_code == 503 and "conflict.json" not in response.text
    (directory / "conflict.json").unlink()
    with client.app.state.monitor._calendar_lock:
        assert client.get(url).status_code == 503
    assert client.get(url).json()["fresh_days"] == 2


def test_changed_export_triggers_alert_after_repeat(dashboard, monkeypatch):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory, stamp=NOW - timedelta(hours=2))
    sent = []

    def capture(provider, text, **options):
        assert options["send_gate"]()
        sent.append(text)
        return SimpleNamespace(line="sent")

    monkeypatch.setattr("backend.channels.send_notification", capture)
    settings = client.app.state.monitor.channels
    settings.update(
        "line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fake", LINE_USER_ID="user")
    )
    worker = Worker(root, now=lambda: now)
    for hours in [2, 1, 0]:
        now = NOW - timedelta(hours=hours)
        if not hours:
            export(directory, price=490000)
        result = worker.tick()
        assert result["status"] == "partial" and result["requests"] == 0
        status = client.get(url).json()
        assert status["last_success_at"] == now.isoformat().replace("+00:00", "Z")
        assert status["windows"][0]["observed_at"] == (
            "2028-02-26T22:00:00Z" if hours else "2028-02-27T00:00:00Z"
        )
        assert len(sent) == int(not hours)
    (event,) = client.get(API + "/events").json()
    assert event["payload"]["price_minor"] == 490000
