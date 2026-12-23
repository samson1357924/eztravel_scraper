"""Read the dashboard against real local exports, SQLite and a fake destination."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.auth import set_password
from backend.calendar import Export, OfflineCalendar
from backend.database import migrate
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


def export(directory, price=600000, stamp=NOW, name="window.json", month="2028-02-01", *, direct=False):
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
    if direct:
        payload["criteria"]["direct_only"] = True
    (directory / name).write_text(json.dumps(payload))


@pytest.fixture
def dashboard(tmp_path, monkeypatch, request):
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
        task = client.post(API + "/tasks", json=SPEC | getattr(request, "param", {})).json()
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


@pytest.mark.parametrize(
    "dashboard, direct, label",
    [({}, False, "日曆參考價"), ({"direct_only": True}, True, "直飛日曆參考價")],
    indirect=["dashboard"],
)
def test_changed_export_triggers_alert_after_repeat(dashboard, monkeypatch, direct, label):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory, stamp=NOW - timedelta(hours=2), direct=direct)
    sent = []

    def capture(provider, text, **options):
        assert options["send_gate"]()
        sent.append((text, options["rich"].line_flex))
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
            export(directory, price=490000, direct=direct)
        result = worker.tick()
        assert result["status"] == "partial" and result["requests"] == 0
        status = client.get(url).json()
        assert status["last_success_at"] == now.isoformat().replace("+00:00", "Z")
        assert status["windows"][0]["observed_at"] == (
            "2028-02-26T22:00:00Z" if hours else "2028-02-27T00:00:00Z"
        )
        assert len(sent) == int(not hours)
    ((text, flex),) = sent
    for body in (text, json.dumps(flex, ensure_ascii=False)):
        assert label in body and "明細價" not in body
        assert f"&direct={str(direct).lower()}&" in body
    (event,) = client.get(API + "/events").json()
    assert event["payload"]["price_minor"] == 490000


def test_calendar_lock_precedes_lstat_when_calendar_missing(dashboard, monkeypatch):
    client, url, root = dashboard
    assert not (root / "calendar").exists()

    real_lstat = Path.lstat

    def forbid_calendar_lstat(self, *args, **kwargs):
        if self.name == "calendar":
            raise AssertionError("lstat must not run while _calendar_lock is held")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", forbid_calendar_lstat)
    with client.app.state.monitor._calendar_lock:
        assert client.get(url).status_code == 503


def test_calendar_deleted_between_lstat_and_init_returns_missing(dashboard, monkeypatch):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)

    def remove_before_init(path, *args, **kwargs):
        path.rmdir()
        return OfflineCalendar(path, *args, **kwargs)

    monkeypatch.setattr("backend.services.OfflineCalendar", remove_before_init)
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()["missing_dates"] == [
        "2028-02-28",
        "2028-02-29",
        "2028-03-01",
    ]
    assert response.json()["fresh_days"] == 0
    assert response.json()["skipped_files"] == 0


def test_calendar_status_task_validation_auth_and_expired(dashboard):
    client, url, root = dashboard

    detail = client.post(
        API + "/tasks",
        json=dict(
            mode="detail",
            name="Detail",
            origin="TPE",
            destination="KIX",
            start_date="2028-02-28",
            end_date="2028-03-01",
        ),
    ).json()
    assert client.get(API + f"/tasks/{detail['id']}/calendar-status").status_code == 422

    assert client.get(API + "/tasks/nonexistent/calendar-status").status_code == 404

    deleted = client.post(API + "/tasks", json=SPEC).json()
    assert (
        client.delete(API + f"/tasks/{deleted['id']}?version={deleted['version']}").status_code
        == 200
    )
    assert client.get(API + f"/tasks/{deleted['id']}/calendar-status").status_code == 404

    expired = client.post(
        API + "/tasks",
        json=dict(
            mode="calendar",
            name="Past",
            origin="TPE",
            destination="KIX",
            start_date="2028-02-20",
            end_date="2028-02-26",
        ),
    ).json()
    expired_status = client.get(API + f"/tasks/{expired['id']}/calendar-status").json()
    assert expired_status["total_days"] == 0
    assert expired_status["fresh_days"] == 0
    assert expired_status["stale_days"] == 0
    assert expired_status["missing_dates"] == []
    assert expired_status["windows"] == []

    with browser(root) as unauth:
        assert unauth.get(url).status_code == 401


def test_calendar_status_task_mutated_during_scan(dashboard, monkeypatch):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory)
    task_id = url.split("/tasks/")[1].split("/")[0]

    real_scan = OfflineCalendar.scan

    def edit_during_scan(self, *args, **kwargs):
        task = client.get(API + f"/tasks/{task_id}").json()
        assert (
            client.put(
                API + f"/tasks/{task_id}",
                json={"spec": {**task["spec"], "name": "Edited"}, "version": task["version"]},
            ).status_code
            == 200
        )
        return real_scan(self, *args, **kwargs)

    monkeypatch.setattr(OfflineCalendar, "scan", edit_during_scan)
    assert client.get(url).status_code == 409

    def delete_during_scan(self, *args, **kwargs):
        task = client.get(API + f"/tasks/{task_id}").json()
        assert (
            client.delete(API + f"/tasks/{task_id}?version={task['version']}").status_code
            == 200
        )
        return real_scan(self, *args, **kwargs)

    monkeypatch.setattr(OfflineCalendar, "scan", delete_during_scan)
    assert client.get(url).status_code == 404


def test_calendar_status_timeout_rolls_back_cache(dashboard, monkeypatch):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory)
    assert client.get(url).json()["fresh_days"] == 2
    previous_entries = dict(client.app.state.monitor._exports._entries)
    assert len(previous_entries) == 1

    # Add a second file and trigger the 2s deadline during scan.
    export(directory, price=700000, name="extra.json", month="2028-03-01")
    ticks = iter([100.0, 100.0, 103.0])
    monkeypatch.setattr(
        "backend.services.time",
        SimpleNamespace(monotonic=lambda: next(ticks, 103.0)),
    )
    assert client.get(url).status_code == 503
    assert dict(client.app.state.monitor._exports._entries) == previous_entries


def test_calendar_status_rejects_bad_perms_and_symlink(dashboard, tmp_path):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory)

    directory.chmod(0o755)
    assert client.get(url).status_code == 503
    directory.chmod(0o700)

    moved = tmp_path / "moved-calendar"
    directory.rename(moved)
    directory.symlink_to(moved)
    assert client.get(url).status_code == 503


def test_calendar_status_non_price_statuses_and_cross_window_overlap(dashboard):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)

    # Older 1-2 month export has 2028-02-29 priced.
    export(directory, price=600000, stamp=NOW - timedelta(hours=3), name="jan.json", month="2028-01-01")

    # Newer 2-3 month export has 2028-02-28 blank, 2028-02-29 not_loaded, 2028-03-01 error.
    newer = dict(
        criteria=dict(origin="TPE", destination="KIX"),
        first_month="2028-02-01",
        observed_at=(NOW - timedelta(hours=1)).isoformat(),
        currency="TWD",
        verified=False,
        days=[
            dict(date="2028-02-28", status="blank"),
            dict(date="2028-02-29", status="not_loaded"),
            dict(date="2028-03-01", status="error"),
        ],
    )
    (directory / "feb.json").write_text(json.dumps(newer))

    status = client.get(url).json()
    assert status["fresh_days"] == 0
    assert status["stale_days"] == 0
    assert status["missing_dates"] == ["2028-02-28", "2028-02-29", "2028-03-01"]
    assert [w["first_month"] for w in status["windows"]] == ["2028-02-01"]


def test_last_success_at_ignores_older_versions(dashboard):
    client, url, root = dashboard
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory)
    task_id = url.split("/tasks/")[1].split("/")[0]

    worker = Worker(root, now=lambda: NOW)
    assert client.post(API + f"/tasks/{task_id}/runs").status_code == 200
    worker.tick()
    assert client.get(url).json()["last_success_at"] == "2028-02-27T00:00:00Z"

    task = client.get(API + f"/tasks/{task_id}").json()
    updated = client.put(
        API + f"/tasks/{task_id}",
        json={"spec": {**task["spec"], "name": "v2"}, "version": task["version"]},
    ).json()
    assert updated["version"] == 2
    assert client.get(url).json()["last_success_at"] is None
    assert client.get(url + "?version=1").status_code == 409


def test_calendar_direct_status_and_history_are_isolated(dashboard):
    client, url, root = dashboard
    direct = client.post(API + "/tasks", json=dict(SPEC, name="Direct", direct_only=True)).json()
    direct_url = API + f"/tasks/{direct['id']}/calendar-status"
    directory = root / "calendar"
    directory.mkdir(mode=0o700)
    export(directory)
    assert client.get(direct_url).json()["fresh_days"] == 0
    export(directory, price=700000, name="direct.json", direct=True)
    assert client.get(direct_url).json()["fresh_days"] == 2
    worker = Worker(root, now=lambda: NOW)
    for _ in range(2):
        result = worker.tick()
        assert result["status"] == "partial" and result["requests"] == 0
    for endpoint, expected in ((url, 600000), (direct_url, 700000)):
        rows = client.get(endpoint.replace("calendar-status", "prices")).json()
        assert [r["price_minor"] for r in rows if r["status"] == "price"] == [expected]


@pytest.mark.parametrize("dashboard", [{"live_calendar": True}], indirect=True)
def test_live_calendar_does_not_report_import_freshness(dashboard):
    client, url, root = dashboard
    assert client.get(url).status_code == 422
    assert not (root / "calendar").exists()
