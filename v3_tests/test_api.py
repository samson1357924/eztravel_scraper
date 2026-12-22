"""Exercise the HTTP boundary against a migrated temporary monitor, offline."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
import sqlite3
from contextlib import closing

from fastapi.testclient import TestClient
import pytest

from backend.api import create_app
from backend.auth import set_password
from backend.database import migrate

BASE = "http://127.0.0.1:8000"
API = "/api/v1"
PASSWORD = "offline fixture password"
SPEC = dict(name="關西", origin="TPE", destination="KIX", rolling_days=2)
DAY = "2031-04-01"
NOW = datetime(2031, 4, 1, tzinfo=UTC)


@pytest.fixture
def data(tmp_path):
    root = tmp_path / "data"
    migrate(root / "monitor.sqlite3")
    set_password(root, PASSWORD)
    return root


def browser(data, **kwargs):
    return TestClient(
        create_app(data, **kwargs), base_url=BASE, headers={"Origin": BASE}
    )


def login(client):
    response = client.post(API + "/login", json={"password": PASSWORD})
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == client.get(API + "/session").json()
    client.headers["X-CSRF-Token"] = response.json()["csrf"]


@pytest.fixture
def client(data):
    with browser(data) as c:
        login(c)
        yield c


def error(response, status):
    assert response.status_code == status, response.text
    assert response.json().keys() == {"error"}
    assert response.json()["error"].keys() == {"code", "message"}


def test_channel_routes_use_application_service(client):
    class Service:
        def __init__(self):
            self.calls = []

        def channel_summary(self):
            return [{"channel": "line", "configured": False, "enabled": False, "test": None}]

        def configure_channel(self, channel, enabled, values):
            self.calls.append((channel, enabled, values))

        def queue_channel_test(self, channel):
            self.calls.append((channel,))

    service = Service()
    client.app.state.monitor = service
    assert client.get(API + "/channels").json()[0]["channel"] == "line"
    assert client.put(API + "/channels/line", json={"enabled": True, "values": {"token": "secret"}}).status_code == 200
    assert client.post(API + "/channels/line/test").status_code == 200
    assert service.calls == [("line", True, {"token": "secret"}), ("line",)]


@pytest.mark.parametrize(
    "filename, damage",
    [
        (
            "monitor.sqlite3",
            "UPDATE alembic_version SET version_num = 'obsolete_revision'",
        ),
        ("monitor.sqlite3", "DROP TABLE monitor_tasks"),
        ("web-auth.sqlite3", "DELETE FROM admin"),
        ("web-auth.sqlite3", "INSERT INTO admin SELECT * FROM admin"),
        ("web-auth.sqlite3", "UPDATE admin SET salt = zeroblob(15)"),
        ("web-auth.sqlite3", "UPDATE admin SET digest = zeroblob(31)"),
        ("web-auth.sqlite3", "UPDATE admin SET salt = hex(zeroblob(8))"),
        ("web-auth.sqlite3", "UPDATE admin SET digest = hex(zeroblob(16))"),
        ("web-auth.sqlite3", "DROP TABLE sessions"),
        ("monitor.sqlite3", None),
        ("web-auth.sqlite3", None),
    ],
)
def test_readiness_rechecks_local_state(data, filename, damage):
    with browser(data) as c:
        ready = c.get("/readyz")
        assert ready.status_code == 200
        assert ready.json() == {"ok": True}
        path = data / filename
        if damage:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(damage)
        else:
            path.unlink()
        failed = c.get("/readyz")
        assert failed.status_code == 503
        assert failed.json() == {"ok": False}
        assert c.get("/healthz").json() == {"ok": True}
        if not damage:
            assert not path.exists()


def test_readiness_missing_migrations(data, monkeypatch):
    with browser(data) as c:
        monkeypatch.setattr("backend.database.MIGRATIONS", data / "missing")
        failed = c.get("/readyz")
        assert failed.status_code == 503
        assert failed.json() == {"ok": False}


def test_all_management_routes_require_session_and_csrf(data):
    with browser(data) as c:
        assert c.get("/healthz").json() == {"ok": True}
        schema = c.app.openapi()
        for authenticated in [False, True]:
            if authenticated:
                login(c)
                del c.headers["X-CSRF-Token"]
            for path, methods in schema["paths"].items():
                if path in ("/healthz", "/readyz", API + "/login"):
                    continue
                for method, operation in methods.items():
                    assert operation["security"]
                    assert operation["responses"]["422"]["content"]["application/json"][
                        "schema"
                    ] == {"$ref": "#/components/schemas/ErrorResponse"}
                    if authenticated and method == "get":
                        continue
                    # Invalid JSON would give 422 if parsed before authorization.
                    url = path.format(id="missing", channel="line")
                    error(
                        c.request(method, url, json={}), 403 if authenticated else 401
                    )


def test_openapi_csrf_header_on_protected_mutations_only():
    from pathlib import Path

    for path, methods in create_app(Path(".")).openapi()["paths"].items():
        for method, operation in methods.items():
            required = method not in {"get", "head"} and path != API + "/login"
            headers = [
                param["required"]
                for param in operation.get("parameters", [])
                if param["in"] == "header" and param["name"] == "X-CSRF-Token"
            ]
            assert headers == ([True] if required else []), (method, path)


def test_logout_and_invalid_input(client):
    url = API + "/tasks"
    error(client.post(url, headers={"origin": "https://other.test"}, json=SPEC), 403)
    error(client.post(url, content="bad"), 415)
    error(client.post(url, json={"name": "x" * 65536}), 413)
    error(client.post(url, json=SPEC | {"rolling_days": 63}), 422)
    error(client.post(url, json=SPEC | {"unknown": True}), 422)
    for suffix in ("?limit=501", "?offset=-1", "?limit=0"):
        error(client.get(url + suffix), 422)
    assert client.get(url).json() == []
    old = client.cookies["eztravel_session"]
    assert client.post(API + "/logout").json() == {"ok": True}
    client.cookies.set("eztravel_session", old)
    error(client.get(url), 401)


def test_concurrent_submission_restart_crud_and_cancellation(client, data):
    url = API + "/tasks"
    task = client.post(url, json=SPEC).json()
    path = url + "/" + task["id"]
    assert task == client.get(path).json()
    assert client.get(url).json() == [task | {"latest_status": None}]
    assert task["next_run_at"] and task["spec"]["enabled"]
    assert client.get(url + "?offset=1").json() == []
    with browser(data) as second, ThreadPoolExecutor(2) as pool:
        login(second)
        runs = list(pool.map(lambda c: c.post(path + "/runs").json(), [client, second]))
        assert runs[0] == runs[1]
    run = runs[0]
    assert run["status"] == "queued"
    assert client.get(API + "/health").json()["queue_depth"] == 1
    error(client.delete(path + "?version=1"), 409)
    change = {"spec": SPEC | {"enabled": False}, "version": 1}
    update = client.put(path, json=change).json()
    assert update["version"] == 2 and update["next_run_at"] is None
    error(client.put(path, json=change), 409)
    with browser(data) as restarted:
        login(restarted)
        assert restarted.get(path).json() == update
        runs_url = API + "/runs"
        assert restarted.get(runs_url + "?task_id=other").json() == []
        assert restarted.get(runs_url + "?task_id=" + task["id"]).json() == [run]
        run_url = runs_url + "/" + run["id"]
        assert restarted.get(run_url).json() == run
        assert restarted.post(run_url + "/cancel").json()["status"] == "cancelled"
        error(restarted.delete(path + "?version=1"), 409)
        assert restarted.delete(path + "?version=2").json() == {"ok": True}
        error(restarted.get(path), 404)


def test_task_latest_status_independent_of_global_run_page(client):
    url = API + "/tasks"
    quiet, busy = [
        client.post(url, json=SPEC | {"name": name}).json()["id"]
        for name in ("quiet", "busy")
    ]
    store = client.app.state.monitor
    old = store.enqueue(quiet, NOW)
    store.cancel(old["id"], NOW)
    later = NOW.replace(minute=1)
    for _ in range(51):
        run = store.enqueue(busy, later)
        store.cancel(run["id"], later)
    store.enqueue(busy, NOW.replace(minute=2))
    assert all(r["task_id"] == busy for r in client.get(API + "/runs").json())
    assert {t["id"]: t["latest_status"] for t in client.get(url).json()} == {
        quiet: "cancelled",
        busy: "queued",
    }


def test_history_calendar_and_delivery_snapshots(client):
    spec = dict(
        name="春季", origin="TPE", destination="KIX", start_date=DAY, end_date=DAY
    )
    task = client.post(API + "/tasks", json=spec).json()
    path = API + "/tasks/" + task["id"]
    run = client.post(path + "/runs").json()
    store = client.app.state.monitor
    assert store.claim(NOW)["id"] == run["id"]
    price = store.record_price(run["id"], NOW.date(), "Ct", NOW, "price", 123400)
    store.record_price(
        run["id"], NOW.date(), "EzTravel", NOW, "missing", complete=False
    )
    store.finish(run["id"], "partial", NOW, completed=2)
    store.queue_event(price["id"], ["target"], ["telegram", "email"], NOW)
    calendar = path + f"/calendar?start={DAY}&end={DAY}"
    rows = client.get(calendar).json()
    assert [row["low_minor"] for row in rows] == [123400, None]
    prices = path + "/prices"
    assert client.get(prices + "?source=Ct").json()[0]["id"] == price["id"]
    assert client.get(prices + "?start=2031-04-02").json() == []
    assert len(client.get(prices + "?limit=1&offset=1").json()) == 1
    error(client.get(prices + "?source=bad"), 422)
    error(client.get(prices + "?start=20310401"), 422)
    error(client.get(path + "/calendar?start=2031-04-01&end=2032-04-01"), 422)
    events = API + "/events"
    (event,) = client.get(events + "?task_id=" + task["id"]).json()
    assert event["payload"]["price_minor"] == 123400
    assert [d["channel"] for d in event["deliveries"]] == ["email", "telegram"]
    store.record_delivery(event["deliveries"][0]["id"], "sent", NOW)
    assert client.get(events).json()[0]["deliveries"][0]["status"] == "sent"
    assert client.get(events + "?offset=1").json() == []
    assert client.get(events + "?task_id=other").json() == []
    client.put(
        path, json={"spec": spec | {"origin": "KHH"}, "version": 1}
    ).raise_for_status()
    assert client.get(prices).json() == client.get(calendar).json() == []


def test_source_edit_filters_history_before_pagination(client):
    spec = dict(
        name="來源", origin="TPE", destination="KIX", start_date=DAY, end_date=DAY
    )
    task = client.post(API + "/tasks", json=spec).json()
    path = API + "/tasks/" + task["id"]
    run = client.post(path + "/runs").json()
    store = client.app.state.monitor
    store.claim(NOW)
    store.record_price(run["id"], NOW.date(), "Ct", NOW, "price", 10000)
    later = NOW.replace(minute=1)
    store.record_price(run["id"], NOW.date(), "EzTravel", later, "price", 20000)
    store.finish(run["id"], "succeeded", later, completed=2)
    prices = path + "/prices?limit=1"
    latest = client.get(prices).json()[0]
    assert latest["source"] == "EzTravel"
    assert latest["offer_comparison_available"] is True
    client.put(
        path, json={"spec": spec | {"sources": ["Ct"]}, "version": 1}
    ).raise_for_status()
    old = client.get(prices).json()[0]
    assert old["source"] == "Ct"
    assert old["offer_comparison_available"] is False
    assert client.get(prices + "&offset=1").json() == []
    assert client.get(prices + "&source=EzTravel").json() == []


def test_secrets_never_returned_or_logged(client, caplog, monkeypatch):
    path = API + "/channels"
    line = path + "/line"
    values = {
        "LINE_CHANNEL_ACCESS_TOKEN": "fixture-key",
        "LINE_USER_ID": "fixture-recipient",
    }
    body = {"enabled": True, "values": values}
    invalid = client.put(line, json=body | {"token": "fixture-key"})
    error(invalid, 422)
    assert client.put(line, json=body).json() == {"ok": True}
    assert client.post(line + "/test").json() == {"ok": True}
    view = client.get(path)
    assert view.json()[0] == dict(
        enabled=True, configured=True, channel="line", test="pending"
    )
    assert client.put(line, json={"enabled": False}).json() == {"ok": True}
    error(client.post(line + "/test"), 422)
    client.put(line, json={"enabled": True}).raise_for_status()
    cooldown = client.post(line + "/test")
    error(cooldown, 429)
    assert cooldown.json()["error"]["code"] == "test_cooldown"

    def fail():
        raise OSError(str(values))

    monkeypatch.setattr(client.app.state.monitor.channels, "summary", fail)
    internal = client.get(path)
    error(internal, 500)
    for token in values.values():
        assert token not in caplog.text + invalid.text + view.text + internal.text


def test_budget_visibility(client, data):
    state = data / ".scraper_state.json"
    url = API + "/health"
    assert client.get(url).json()["daily_used"] == 0
    state.write_text(json.dumps({"rate_limit_until": 4102444800}))
    health = client.get(url).json()
    assert health["blocked"] and health["cooldown_until"] == "2100-01-01T00:00:00Z"
    state.write_text("{")
    assert client.get(url).json()["blocked"]


def test_unverifiable_budget_is_unknown_and_blocked(client, data):
    ledger = data / ".request_ledger.json"
    for raw in (b"{", b'{"version":1,"date_local":"2025-01-01","used":800,"used":0}'):
        ledger.write_bytes(raw)
        health = client.get(API + "/health").json()
        assert health["daily_used"] is None and health["blocked"] is True
        assert ledger.read_bytes() == raw


def test_spa_never_masks_api_errors_or_serves_private_files(data, tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("SPA")
    (dist / "assets" / "app.js").write_text("JS")
    (dist / "leak.txt").symlink_to(data / "web-auth.sqlite3")
    with browser(data, dist=dist) as c:
        assert c.get("/").text == c.get("/tasks/example").text == "SPA"
        assert c.get("/assets/app.js").text == "JS"
        for url in [
            "/api",
            "/api/v2/tasks",
            API + "/missing",
            "/assets/missing.js",
            "/leak.txt",
        ]:
            error(c.get(url), 404)
        error(c.get(API + "/tasks"), 401)
    (tmp_path / "index.html").write_text("unsafe")
    with pytest.raises(ValueError), browser(data, dist=tmp_path):
        pass


def test_startup_bind_and_credentials(tmp_path, monkeypatch):
    from backend.api import main
    from backend.auth import AuthError

    with pytest.raises(AuthError), browser(tmp_path):
        pass
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: calls.append(options))
    args = ["--data-dir", str(tmp_path)]
    main(args)
    assert calls == [
        dict(host="127.0.0.1", port=8000, proxy_headers=False, access_log=False)
    ]
    with pytest.raises(SystemExit):
        main(args + ["--host", "0.0.0.0"])
    main(args + ["--host", "0.0.0.0", "--container-loopback"])
    assert calls[-1]["host"] == "0.0.0.0"


def test_versioned_queries_and_submission(client):
    task = client.post(API + "/tasks", json=SPEC).json()
    path = API + "/tasks/" + task["id"]
    change = {"spec": SPEC | {"destination": "NRT"}, "version": 1}
    assert client.put(path, json=change).json()["version"] == 2
    for url in (path + "/prices?", path + f"/calendar?start={DAY}&end={DAY}&"):
        error(client.get(url + "version=0"), 422)
        error(client.get(url + "version=1"), 409)
        assert client.get(url + "version=2").json() == []
    runs = path + "/runs?version="
    error(client.post(runs + "0"), 422)
    error(client.post(runs + "1"), 409)
    assert client.get(API + "/runs").json() == []
    assert client.post(runs + "2").json()["task_version"] == 2
    assert client.put(path, json={"version": 2, "spec": SPEC}).json()["version"] == 3
    error(client.post(runs + "3"), 409)


@pytest.mark.parametrize("endpoint", ["prices", "calendar"])
def test_edit_during_versioned_read(client, monkeypatch, endpoint):
    from backend import services
    from backend.contracts import TaskSpec

    task = client.post(API + "/tasks", json=SPEC).json()
    monitor = client.app.state.monitor
    target, name = (
        (services, "calendar_rows")
        if endpoint == "calendar"
        else (monitor, "list_prices")
    )
    read = getattr(target, name)

    def concurrent_edit(*args, **kwargs):
        spec = TaskSpec.model_validate(SPEC | {"destination": "NRT"})
        monitor.update_task(task["id"], spec, 1, NOW)
        return read(*args, **kwargs)

    monkeypatch.setattr(target, name, concurrent_edit)
    url = f"{API}/tasks/{task['id']}/{endpoint}?start={DAY}&end={DAY}&version=1"
    error(client.get(url), 409)


def test_detail_guard_is_visible_without_unblocking(client, data):
    state = data / ".scraper_state.json"
    for marker in ("detail_in_flight", "http_403"):
        state.write_text(json.dumps({"request_blocked": marker}))
        health = client.get(API + "/health").json()
        assert health["blocked"]
        assert health["detail_in_flight"] == (marker == "detail_in_flight")


def test_readiness_rechecks_monitor_permissions(data):
    path = data / "monitor.sqlite3"
    with browser(data) as c:
        assert c.get("/readyz").status_code == 200
        path.chmod(0o644)
        try:
            assert c.get("/readyz").status_code == 503
        finally:
            path.chmod(0o600)
        assert c.get("/readyz").status_code == 200


@pytest.mark.parametrize("filename", ["web-auth.sqlite3", "monitor.sqlite3"])
def test_readiness_cold_start_missing_file_fails_startup(data, filename):
    (data / filename).unlink()
    with pytest.raises(Exception):
        with browser(data):
            pass
    assert not (data / filename).exists()


def test_readiness_auth_locked_returns_503(data):
    with browser(data) as c, closing(sqlite3.connect(data / "web-auth.sqlite3")) as db:
        db.execute("BEGIN EXCLUSIVE")
        try:
            assert c.get("/readyz").status_code == 503
        finally:
            db.rollback()
        assert c.get("/readyz").status_code == 200


def test_concurrent_readiness_does_not_queue_database_probes(data, monkeypatch):
    from threading import Event

    entered, release = Event(), Event()

    def slow_probe():
        entered.set()
        assert release.wait(15)
        return True

    with browser(data) as c, ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(c.app.state.monitor, "schema_ready", slow_probe)
        pending = pool.submit(c.get, "/readyz")
        try:
            assert entered.wait(10)
            result = c.get("/readyz")
            assert result.status_code == 503 and result.json() == {"ok": False}
            assert c.get("/healthz").status_code == 200
        finally:
            release.set()
        assert pending.result().status_code == 200
        assert c.get("/readyz").status_code == 200


@pytest.fixture
def exhausted_delivery(client, monkeypatch):
    from backend.alerts import deliver_due
    from datetime import timedelta

    class Clock:
        @staticmethod
        def now(tz):
            return NOW + timedelta(minutes=7)

    monkeypatch.setattr("backend.services.datetime", Clock)
    store = client.app.state.monitor
    store.configure_channel(
        "line", True, {"LINE_CHANNEL_ACCESS_TOKEN": "private", "LINE_USER_ID": "target"}
    )
    task = client.post(
        API + "/tasks",
        json=dict(name="trip", origin="TPE", destination="KIX", start_date=DAY, end_date=DAY),
    ).json()
    rid = store.enqueue(task["id"], NOW)["id"]
    store.claim(NOW)
    price = store.record_price(rid, NOW.date(), "Ct", NOW, "price", 123400)
    store.finish(rid, "partial", NOW, completed=1)
    store.queue_event(price["id"], ["target"], store.channels.enabled_revisions(), NOW)
    for minutes in (0, 1, 6):
        deliver_due(store, NOW + timedelta(minutes=minutes), lambda *a: False)
    delivery = client.get(API + "/events").json()[0]["deliveries"][0]
    assert delivery["failure_reason"] == "exhausted"
    assert "channel_revision" not in delivery
    return delivery["id"]


def test_http_recovery_needs_confirmation_and_current_binding(client, exhausted_delivery):
    url = API + f"/deliveries/{exhausted_delivery}/recover"
    body = {"confirm": True}
    error(client.post(url, json=body, headers={"X-CSRF-Token": "bad"}), 403)
    for invalid in ({}, {"confirm": 1}, {"confirm": False}, body | {"revision": "bad"}):
        error(client.post(url, json=invalid), 422)
    settings = client.app.state.monitor.channels.path
    saved = settings.read_bytes()
    settings.write_bytes(b"{")
    error(client.post(url, json=body), 409)
    settings.write_bytes(saved)
    response = client.post(url, json=body)
    response.raise_for_status()
    delivery = response.json()
    assert delivery["status"] == "retry"
    assert delivery["recovered_at"] and delivery["attempts"] == 3
    assert "channel_revision" not in delivery and "private" not in response.text
    error(client.post(url, json=body), 409)


def test_cli_recovery_requires_explicit_confirmation(data, exhausted_delivery, capsys):
    from backend.cli import main

    args = ["--data-dir", str(data), "recover-delivery", exhausted_delivery]
    with pytest.raises(SystemExit):
        main(args)
    assert main(args + ["--confirm"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["recovered_at"] and result["status"] == "retry"
    assert "channel_revision" not in result
    assert main(args + ["--confirm"]) == 1


@pytest.mark.parametrize(
    "case",
    ["eligible", "changed_channel", "already_recovered", "corrupt_channels"],
)
def test_deleted_task_recovery_returns_404_across_states(
    client, data, exhausted_delivery, capsys, case
):
    from backend.cli import main
    from backend.schema import deliveries, notification_events

    store = client.app.state.monitor
    url = API + f"/deliveries/{exhausted_delivery}/recover"
    with store.engine.connect() as conn:
        event_id = conn.execute(
            deliveries.select().where(deliveries.c.id == exhausted_delivery)
        ).mappings().one()["event_id"]
        task_id = conn.execute(
            notification_events.select().where(notification_events.c.id == event_id)
        ).mappings().one()["task_id"]

    if case == "changed_channel":
        store.configure_channel("line", False, None)
    elif case == "already_recovered":
        client.post(url, json={"confirm": True}).raise_for_status()
    elif case == "corrupt_channels":
        store.channels.path.write_bytes(b"{")

    client.delete(API + f"/tasks/{task_id}?version=1").raise_for_status()
    error(client.post(url, json={"confirm": True}), 404)
    assert main(["--data-dir", str(data), "recover-delivery", exhausted_delivery, "--confirm"]) == 1
    assert "NotFound" in capsys.readouterr().err


def test_missing_delivery_with_corrupt_channels_returns_404(client, data, capsys):
    from backend.cli import main

    client.app.state.monitor.channels.path.write_bytes(b"{")
    error(client.post(API + "/deliveries/nonexistent/recover", json={"confirm": True}), 404)
    assert main(["--data-dir", str(data), "recover-delivery", "nonexistent", "--confirm"]) == 1
    assert "NotFound" in capsys.readouterr().err


@pytest.mark.parametrize(
    "corrupt_target",
    ["snapshot", "payload", "mismatched_route", "legacy_null_reason"],
)
def test_corrupt_snapshot_payload_and_legacy_null_reason_return_409(
    client, exhausted_delivery, corrupt_target
):
    from backend.schema import deliveries, notification_events

    store = client.app.state.monitor
    url = API + f"/deliveries/{exhausted_delivery}/recover"
    with store.engine.connect() as conn:
        event_id = conn.execute(
            deliveries.select().where(deliveries.c.id == exhausted_delivery)
        ).mappings().one()["event_id"]
        run_id = conn.execute(
            notification_events.select().where(notification_events.c.id == event_id)
        ).mappings().one()["run_id"]
    with store.write() as conn:
        if corrupt_target == "snapshot":
            conn.exec_driver_sql(
                "UPDATE runs SET snapshot = '{' WHERE id = ?", (run_id,)
            )
        elif corrupt_target == "mismatched_route":
            conn.exec_driver_sql(
                "UPDATE notification_events SET payload=json_set(payload, '$.origin', 'KHH') WHERE id=?",
                (event_id,),
            )
        elif corrupt_target == "payload":
            conn.exec_driver_sql(
                "UPDATE notification_events SET payload = '{' WHERE id = ?",
                (event_id,),
            )
        else:
            conn.execute(
                deliveries.update()
                .where(deliveries.c.id == exhausted_delivery)
                .values(failure_reason=None)
            )
    error(client.post(url, json={"confirm": True}), 409)


@pytest.mark.parametrize("deleted", [False, True])
def test_corrupt_task_spec_recovery_behavior(client, exhausted_delivery, deleted):
    from backend.schema import deliveries, notification_events

    store = client.app.state.monitor
    url = API + f"/deliveries/{exhausted_delivery}/recover"
    with store.engine.connect() as conn:
        event_id = conn.execute(
            deliveries.select().where(deliveries.c.id == exhausted_delivery)
        ).mappings().one()["event_id"]
        task_id = conn.execute(
            notification_events.select().where(notification_events.c.id == event_id)
        ).mappings().one()["task_id"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE monitor_tasks SET spec = '{', deleted = ? WHERE id = ?",
            (1 if deleted else 0, task_id),
        )
    response = client.post(url, json={"confirm": True})
    if deleted:
        error(response, 404)
    else:
        response.raise_for_status()
        assert response.json()["status"] == "retry"


def test_expired_task_keeps_history_access_but_rejects_new_run(client):
    spec = dict(name="expired", origin="TPE", destination="KIX",
                start_date="2000-01-01", end_date="2000-01-02")
    task = client.post(API + "/tasks", json=spec).json()
    assert task["next_run_at"] is None
    base = API + "/tasks/" + task["id"]
    rejected = client.post(base + "/runs")
    error(rejected, 409)
    assert "出發日皆已過期" in rejected.json()["error"]["message"]
    assert client.get(base + "/prices").json() == []
    updated = client.put(base, json={"spec": SPEC, "version": task["version"]}).json()
    assert updated["next_run_at"]
    assert client.post(base + "/runs").json()["status"] == "queued"


def test_schedule_preview_conflict_does_not_replace_spec(client, data):
    from backend.store import Store

    spec = dict(name="trip", origin="TPE", destination="KIX",
                start_date="2096-02-29", end_date="2096-02-29")
    key = client.post(API + "/tasks", json=spec).json()["id"]
    path = API + "/tasks/" + key
    preview = client.get(path).json()
    change = dict(spec=dict(spec, end_date="2096-03-01", interval_minutes=180),
                  version=1, expected_next_run_at=None)
    error(client.put(path, json=change), 409)
    store = Store(data / "monitor.sqlite3")
    store.enqueue_due(datetime(2096, 2, 29, 15, 30, tzinfo=UTC))
    stale = client.put(path, json=dict(change, expected_next_run_at=preview["next_run_at"]))
    error(stale, 409)
    assert stale.json()["error"]["code"] == "schedule_conflict"
    current = client.get(path).json()
    assert current["version"] == 1 and current["next_run_at"] is None
    assert current["spec"] == preview["spec"]
    assert client.put(path, json=change).json()["version"] == 2


def test_corrupt_slot_readable_before_worker_starts(client, data):
    key = client.post(API + "/tasks", json=SPEC).json()["id"]
    with closing(sqlite3.connect(data / "monitor.sqlite3")) as db:
        db.execute("UPDATE monitor_tasks SET next_run_at = CAST(X'FF' AS TEXT)")
        db.commit()
    path = API + "/tasks/" + key
    assert client.get(path).json()["next_run_at"] is None
    assert client.get(API + "/tasks").json()[0]["next_run_at"] is None
    repaired = client.put(path, json=dict(spec=SPEC, version=1, expected_next_run_at=None))
    assert repaired.json()["next_run_at"]


@pytest.mark.parametrize(
    "damage",
    [
        "payload=CAST(X'FF' AS TEXT)",
        "payload='{'",
        "payload=json_set(payload, '$.price_minor', -1)",
        "payload=json_set(payload, '$.origin', 'KHH')",
        "rule=CAST(X'FF' AS TEXT)",
        "dedupe_key=CAST(X'FF' AS TEXT)",
        "created_at=CAST(X'FF' AS TEXT)",
        "created_at='2031-04-01T00:00:00'",
    ],
)
def test_invalid_event_preserves_delivery_summary_and_page(client, exhausted_delivery, damage):
    store = client.app.state.monitor
    events = API + "/events"
    original = client.get(events).json()[0]
    run = store.enqueue(original["task_id"], NOW)
    store.claim(NOW)
    price = store.record_price(run["id"], NOW.date(), "Ct", NOW, "price", 210000)
    store.finish(run["id"], "partial", NOW, completed=1)
    good = store.queue_event(price["id"], ["target"], ["email"], NOW)
    with store.write() as conn:
        conn.exec_driver_sql(
            f"UPDATE notification_events SET {damage} WHERE id=?", (original["id"],)
        )
    page = client.get(events).json()
    assert len(page) == 2
    lookup = {event["id"]: event for event in page}
    bad = lookup[original["id"]]
    if damage.startswith(("rule=", "dedupe_key=")):
        assert bad["payload"] is None
    else:
        assert bad[damage.split("=")[0]] is None
    assert bad["deliveries"] == original["deliveries"]
    assert lookup[good["id"]]["payload"]["price_minor"] == 210000
    assert client.get(events + "?limit=1&offset=1").json() == page[1:]
    error(client.post(API + f"/deliveries/{exhausted_delivery}/recover", json={"confirm": True}), 409)


def test_invalid_delivery_metadata_is_not_recoverable(client, exhausted_delivery):
    store = client.app.state.monitor
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE deliveries SET channel=CAST(X'FF' AS TEXT) WHERE id=?",
            (exhausted_delivery,),
        )
    (event,) = client.get(API + "/events").json()
    assert event["payload"]["price_minor"] == 123400
    (delivery,) = event["deliveries"]
    assert delivery["id"] == exhausted_delivery
    assert delivery["channel"] is None and delivery["failure_reason"] is None
    assert "channel_revision" not in delivery
    error(
        client.post(API + f"/deliveries/{exhausted_delivery}/recover", json={"confirm": True}),
        409,
    )


@pytest.mark.parametrize("activity", ["CAST(X'FF' AS TEXT)", "'future_activity'"])
def test_health_isolates_invalid_worker_fields(client, activity):
    from backend.contracts import TaskSpec

    store = client.app.state.monitor
    store.enqueue(store.create_task(TaskSpec(**SPEC), NOW)["id"], NOW)
    store.heartbeat(datetime.now(UTC))
    with store.write() as conn:
        conn.exec_driver_sql(
            f"UPDATE worker_state SET activity={activity}, live_enabled='false', "
            "partial_warning_threshold=1.5"
        )
    response = client.get(API + "/health")
    assert response.status_code == 200
    health = response.json()
    assert health["activity"] is health["live_enabled"] is health["partial_warning_threshold"] is None
    assert health["heartbeat_timeout_seconds"] == 90
    assert health["worker_status"] == "idle"
    assert health["queue_depth"] == 1
    assert health["daily_remaining"] == health["daily_limit"]


@pytest.mark.parametrize("option", ["enrich_conditions", "retry_timeouts"])
def test_detail_strict_opt_in_and_snapshot(client, option):
    path = API + "/tasks"
    for options in (
        {option: 1},
        {option: "true"},
        {"mode": "calendar", option: True},
    ):
        error(client.post(path, json={**SPEC, **options}), 422)
    task = client.post(path, json=SPEC).json()
    assert task["spec"][option] is False
    path += "/" + task["id"]
    spec = {**SPEC, option: True}
    task = client.put(path, json={"version": 1, "spec": spec}).json()
    assert task["spec"][option] is True
    assert client.post(path + "/runs").json()["snapshot"][option] is True


@pytest.mark.parametrize("facts", [
    None, dict(cached=False, http_status=200, duration_ms=170, reason=None, cache_expires_at=None),
])
def test_request_diagnostic_belongs_to_one_observation(client, facts):
    spec = dict(SPEC, rolling_days=None, start_date=DAY, end_date=DAY)
    task = client.post(API + "/tasks", json=spec).json()
    path = API + "/tasks/" + task["id"]
    store = client.app.state.monitor
    rid = store.enqueue(task["id"], NOW)["id"]
    store.claim(NOW)
    store.record_price(rid, NOW.date(), "Ct", NOW, "price", 11500, diagnostic=facts)
    store.record_price(
        rid, NOW.date(), "EzTravel", NOW, "error", complete=False,
        diagnostic=dict(reason="read_timeout", duration_ms=25995, cached=True, retry_count=1,
                        cache_expires_at="2031-04-01T00:15:00+00:00"),
    )
    store.finish(rid, "partial", NOW, completed=2)
    for suffix in ("/prices", f"/calendar?start={DAY}&end={DAY}"):
        rows = {r["source"]: r for r in client.get(path + suffix).json()}
        assert rows["Ct"]["diagnostic"] == facts and rows["Ct"]["price_minor"] == 11500
        error_row = rows["EzTravel"]
        assert error_row["run_id"] == rid and error_row["status"] == "error"
        details = error_row["diagnostic"]
        assert details["retry_count"] == 1
        assert details["cached"] and details["duration_ms"] == 25995
        assert details["reason"] == "read_timeout" and details.get("http_status") is None
        assert datetime.fromisoformat(details["cache_expires_at"]) == NOW.replace(minute=15)
    point, = client.get(path + f"/price-trend?departure_date={DAY}").json()
    assert point["source"] == "Ct" and point["run_id"] == rid
    assert point["diagnostic"] == facts


def test_legacy_task_can_switch_filters_until_run_is_queued(client, data):
    url = API + "/tasks"
    spec = dict(name="明細", origin="TPE", destination="KIX", start_date=DAY, end_date=DAY,
                enabled=False, history_low=True, notify_first=True, enrich_conditions=True)
    task = client.post(url, json=spec).json()
    assert task["flight_filter_lock"] is None
    assert task["spec"]["alert_ttl_minutes"] == 60
    path = url + "/" + task["id"]
    with closing(sqlite3.connect(data / "monitor.sqlite3")) as db, db:
        db.execute("UPDATE monitor_tasks SET spec = ?", (json.dumps(spec),))
    task = task | {"spec": task["spec"] | {"alert_ttl_minutes": 1440}}
    assert client.get(path).json() == task
    change = dict(spec, direct_only=True, best_fare=True)
    body = dict(spec=change, version=task["version"])
    edited = client.put(path, json=body).json()
    assert edited["flight_filter_lock"] is None
    assert edited["spec"]["alert_ttl_minutes"] == 1440
    assert edited["spec"] == task["spec"] | {"direct_only": True, "best_fare": True}
    error(client.put(path, json=body), 409)

    # Enqueue after the edit form loaded. The task version is still current.
    run = client.post(path + "/runs").json()
    for reason in ("active", "history"):
        current = client.get(path).json()
        assert current == edited | {"flight_filter_lock": reason}
        assert client.get(url).json()[0]["flight_filter_lock"] == reason
        for key in ("direct_only", "best_fare"):
            response = client.put(path, json=dict(spec=change | {key: False}, version=edited["version"]))
            error(response, 409)
            assert response.json()["error"]["code"] == "flight_filter_" + reason
        assert client.get(path).json() == current
        if reason == "active":
            assert client.post(API + "/runs/" + run["id"] + "/cancel").json()["status"] == "cancelled"


def test_outbound_filter_locked_until_return_unpaired(client):
    url = API + "/tasks"
    spec = dict(name="去程", origin="TPE", destination="KIX", start_date=DAY, end_date=DAY,
                enabled=False, history_low=True, notify_first=True, best_fare=True)
    outbound = client.post(url, json=spec).json()
    path = url + "/" + outbound["id"]
    back = dict(spec, name="回程", origin="KIX", destination="TPE", pair_with=outbound["id"])
    inbound = client.post(url, json=back).json()
    assert client.get(path).json()["flight_filter_lock"] == "paired"
    change = dict(spec=dict(spec, direct_only=True), version=1)
    response = client.put(path, json=change)
    error(response, 409)
    assert response.json()["error"]["code"] == "flight_filter_paired"
    client.put(url + "/" + inbound["id"], json=dict(spec=dict(back, pair_with=None), version=1)).raise_for_status()
    assert client.put(path, json=change).json()["flight_filter_lock"] is None


def test_disabling_filters_requires_explicit_false_and_allows_combined_edit(client):
    url = API + "/tasks"
    spec = dict(name="去程", origin="TPE", destination="KIX", start_date=DAY, end_date=DAY,
                history_low=True, notify_first=True, direct_only=True, best_fare=True)
    task = client.post(url, json=spec).json()
    path = url + "/" + task["id"]
    renamed = dict(spec, name="改名")
    for omitted in (("direct_only",), ("best_fare",), ("direct_only", "best_fare")):
        partial = {k: v for k, v in renamed.items() if k not in omitted}
        response = client.put(path, json=dict(version=1, spec=partial))
        error(response, 409)
        assert response.json()["error"]["code"] == "flight_filter_omitted"
        assert client.get(path).json() == task

    change = dict(renamed, destination="NRT", start_date="2031-05-01", end_date="2031-05-02",
                  timezone="Asia/Tokyo", sources=["Ct"], best_fare=False, direct_only=False)
    edited = client.put(path, json=dict(version=1, spec=change)).json()
    assert edited["spec"] == task["spec"] | change
    assert edited["version"] == 2


def test_timeout_expiry_matches_original_request_across_api_runs(client, data, monkeypatch):
    from unittest.mock import Mock
    import requests
    from backend.worker import Worker
    from v3_tests.test_detail import response
    from v3_tests.test_worker_run import Channels

    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    stream = response()
    stream.json.side_effect = requests.ReadTimeout()
    post = Mock(side_effect=[stream, response([{"prices": [{"price": 50}]}]), response()])
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr("backend.detail.time.sleep", Mock())
    task = client.post(API + "/tasks", json=dict(SPEC, rolling_days=1, enabled=False)).json()
    path = API + "/tasks/" + task["id"]
    for minute, second, count in [(0, 0, 2), (0, 59, 0), (1, 0, 1)]:
        now = NOW.replace(minute=minute, second=second)
        worker = Worker(data, now=lambda: now, channels=Channels())
        worker.store.enqueue(task["id"], now)
        run = worker.run_one(worker.store.claim(now))
        assert run["requests"] == count
        rows = {r["source"]: r for r in client.get(path + "/prices").json() if r["run_id"] == run["id"]}
        assert rows["EzTravel"]["price_minor"] == 5000
        assert rows["EzTravel"]["diagnostic"]["cached"] is (count != 2)
        ct = rows["Ct"]["diagnostic"]
        assert ct["cached"] is (not count)
        assert ct["http_status"] == 200
        if minute == 0:
            assert ct["reason"] == "read_timeout"
            assert datetime.fromisoformat(ct["cache_expires_at"]) == NOW.replace(minute=1)
        else:
            assert rows["Ct"]["status"] == "sold_out"
            assert datetime.fromisoformat(ct["cache_expires_at"]) == NOW.replace(minute=16)
    assert post.call_count == 3


def test_budget_policy_get_update_conflict_and_health_projection(client, data):
    response = client.get(API + "/budget")
    assert response.status_code == 200
    policy = response.json()
    assert policy == {"version": 0, "daily_limit": 800, "warning_percent": 80, "reserve_percent": 10}
    updated = client.put(API + "/budget", json={**policy, "daily_limit": 1000, "reserve_percent": 15})
    assert updated.status_code == 200
    assert updated.json()["version"] == 1
    assert updated.json()["daily_limit"] == 1000
    stale = client.put(API + "/budget", json=policy)
    assert stale.status_code == 409
    health = client.get(API + "/health").json()
    assert health["daily_limit"] == 1000
    assert health["daily_warning_percent"] == 80
    assert health["reserve_percent"] == 15
    assert health["general_remaining"] == 850

    for name in (".request_ledger.json", ".request_ledger.json.policy.json"):
        path = data / name
        saved = path.rename(data / "saved")
        assert client.get(API + "/budget").status_code == 503
        assert client.put(API + "/budget", json=updated.json()).status_code == 503
        health = client.get(API + "/health").json()
        assert health["blocked"] and "ledger" in health["pause_reasons"]
        assert health["general_remaining"] is None
        assert not path.exists()
        saved.replace(path)
        assert client.get(API + "/budget").json() == updated.json()
        assert client.get(API + "/health").json()["general_remaining"] == 850


def test_budget_rejects_coercion_and_corrupt_policy(client, data):
    url = API + "/budget"
    policy = client.get(url).json()
    for key, value in (("version", 2**53), ("version", False), ("daily_limit", "500"), ("warning_percent", 10.0),
                       ("reserve_percent", True), ("daily_limit", 100001), ("reserve_percent", 100)):
        assert client.put(url, json={**policy, key: value}).status_code == 422
    assert client.get(url).json() == policy
    path = data / ".request_ledger.json.policy.json"
    path.write_text("{")
    assert client.get(url).status_code == client.put(url, json=policy).status_code == 503
    health = client.get(API + "/health").json()
    assert health["blocked"] and "ledger" in health["pause_reasons"]
    for field in ("daily_limit", "general_limit", "daily_remaining", "general_remaining",
                  "notification_remaining", "daily_warning_percent", "reserve_percent"):
        assert health[field] is None
    assert path.read_text() == "{"


def test_budget_reserve_and_exhaustion(client, data):
    import request_ledger

    path = data / request_ledger.LEDGER_FILENAME
    request_ledger.record_attempt(path)
    path.write_text(json.dumps({**json.loads(path.read_text()), "used": 720}))
    health = client.get(API + "/health").json()
    assert "general_budget" in health["pause_reasons"]
    assert health["general_remaining"] == 0
    assert health["notification_remaining"] == 80
    url = API + "/budget"
    assert client.put(url, json={**client.get(url).json(), "daily_limit": 700}).status_code == 200
    health = client.get(API + "/health").json()
    assert "budget" in health["pause_reasons"]
    assert health["notification_remaining"] == 0


@pytest.mark.parametrize("replaced", [False, True])
def test_budget_write_error_requires_reread(client, monkeypatch, replaced):
    import state_util

    url = API + "/budget"
    configured = client.put(url, json=client.get(url).json())
    assert configured.status_code == 200
    policy = configured.json()
    write = state_util.atomic_write_json

    def fail_write(*args, **kwargs):
        if replaced:
            write(*args, **kwargs)
        raise OSError("disk error")

    monkeypatch.setattr(state_util, "atomic_write_json", fail_write)
    response = client.put(url, json={**policy, "daily_limit": 600})
    assert response.status_code == 503
    assert response.json()["error"]["message"] == "無法確認請求額度是否已更新，請重新讀取設定與用量。"
    assert client.get(url).json()["daily_limit"] == (600 if replaced else policy["daily_limit"])


@pytest.mark.parametrize("minutes,status", [(4, 422), (5, 200)])
def test_detail_interval_api_boundary(client, minutes, status):
    response = client.post(API + "/tasks", json={**SPEC, "interval_minutes": minutes})
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["spec"]["interval_minutes"] == minutes


def test_interrupted_first_budget_write_needs_offline_repair(client, data, monkeypatch):
    import subprocess
    from pathlib import Path
    import sys
    import request_ledger as ledger
    import state_util

    path = data / ledger.LEDGER_FILENAME
    ledger.record_attempt(path, today="2000-01-01")
    ledger.record_attempt(path)
    settings = dict(daily_limit=3, warning_percent=75, reserve_percent=0)
    write = state_util.atomic_write_json

    def fail_policy(target, *args, **kwargs):
        if str(target).endswith(".policy.json"):
            raise OSError("interrupted before first policy publication")
        write(target, *args, **kwargs)

    url = API + "/budget"
    with monkeypatch.context() as patch:
        patch.setattr(state_util, "atomic_write_json", fail_policy)
        assert client.put(url, json=dict(version=0, **settings)).status_code == 503
    marked = path.read_bytes()
    assert json.loads(marked)["policy_required"]
    assert client.get(url).status_code == 503
    assert client.put(url, json=dict(version=0, **settings)).status_code == 503
    with pytest.raises(OSError):
        ledger.record_attempt(path, budget="general")
    with pytest.raises(ValueError):
        ledger.repair_first_policy_offline(path, confirmed_first_write=False, **settings)

    # A fresh interpreter has no in-memory evidence of the failed attempt.
    subprocess.run([
        sys.executable, "-c",
        "import request_ledger as r, sys, json; "
        "r.repair_first_policy_offline(sys.argv[1], confirmed_first_write=True, **json.loads(sys.argv[2]))",
        str(path), json.dumps(settings),
    ], check=True, cwd=Path(ledger.__file__).parent)
    assert path.read_bytes() == marked
    assert ledger.read_used(path, today="2000-01-01") == 1
    assert client.get(url).json() == dict(version=1, **settings)
    with pytest.raises(FileExistsError):
        ledger.repair_first_policy_offline(path, confirmed_first_write=True, **settings)
    assert ledger.record_attempt(path, budget="general") == 2


def test_budget_rejects_policy_paired_with_preconfiguration_ledger(client, data):
    import request_ledger as ledger

    path = data / ledger.LEDGER_FILENAME
    policy_path = data / (ledger.LEDGER_FILENAME + ".policy.json")
    ledger.record_attempt(path)
    old = path.read_bytes()
    url = API + "/budget"
    policy = client.put(url, json=client.get(url).json()).json()
    assert ledger.record_attempt(path, budget="general") == 2
    current, configured = path.read_bytes(), policy_path.read_bytes()
    path.write_bytes(old)

    assert client.get(url).status_code == client.put(url, json=policy).status_code == 503
    health = client.get(API + "/health").json()
    assert health["blocked"] and "ledger" in health["pause_reasons"]
    assert health["daily_remaining"] is None
    with pytest.raises(OSError):
        ledger.read_used(path)
    for budget in ("general", "notification", 800):
        with pytest.raises(OSError):
            ledger.check_planned(path, 1, budget=budget)
        with pytest.raises(OSError):
            ledger.record_attempt(path, budget=budget)
    assert (path.read_bytes(), policy_path.read_bytes()) == (old, configured)

    path.write_bytes(current)
    assert ledger.read_budget_snapshot(path) == (2, policy)


def test_update_rejects_incompatible_preserved_baggage(client):
    created = client.post(API + "/tasks", json=SPEC | {"enrichment": "never", "notify_baggage": True}).json()
    path = API + "/tasks/" + created["id"]
    response = client.put(path, json={"spec": SPEC | {"enrichment": "manual"}, "version": 1})
    error(response, 422)
    assert client.get(path).json()["spec"]["notify_baggage"] is True
    created = client.post(API + "/tasks", json=SPEC).json()
    assert created["spec"]["notify_baggage"] is False


def test_health_selected_task_demand_is_exposed(client):
    task = client.post(API + "/tasks", json=SPEC).json()
    health = client.get(API + "/health", params={"task_id": task["id"]}).json()
    assert health["task_daily_demand"] == health["daily_demand"] == 96
    assert health["demand_task_version"] == task["version"]
    assert datetime.fromisoformat(health["daily_demand_at"]).utcoffset() == UTC.utcoffset(None)
