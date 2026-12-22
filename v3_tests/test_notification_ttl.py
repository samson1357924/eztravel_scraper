"""Offline coverage for new-task TTL defaults and freshness boundaries."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from backend.cli import main
from backend.contracts import TaskSpec
from v3_tests.test_api import API, SPEC
from v3_tests.test_api import client as api_client
from v3_tests.test_api import data as api_data

client = api_client
data = api_data


@pytest.mark.parametrize("ttl", [None, 60, 240])
def test_http_creation_and_omitted_edit_preserve_ttl(client, ttl):
    payload = dict(SPEC)
    if ttl is not None:
        payload["alert_ttl_minutes"] = ttl
    created = client.post(API + "/tasks", json=payload)
    assert created.status_code == 200, created.text
    task = created.json()
    expected = 60 if ttl is None else ttl
    assert task["spec"]["alert_ttl_minutes"] == expected
    path = API + "/tasks/" + task["id"]
    edited = client.put(path, json={"version": task["version"], "spec": SPEC})
    assert edited.status_code == 200, edited.text
    assert edited.json()["spec"]["alert_ttl_minutes"] == expected
    updated = client.put(path, json={
        "version": edited.json()["version"], "spec": dict(SPEC, alert_ttl_minutes=60),
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["spec"]["alert_ttl_minutes"] == 60
    copy = client.post(API + "/tasks", json=task["spec"])
    assert copy.status_code == 200, copy.text
    assert copy.json()["spec"]["alert_ttl_minutes"] == expected


def test_cli_add_default(tmp_path, capsys):
    args = ["--data-dir", str(tmp_path)]
    assert main(args + ["init"]) == 0
    config = tmp_path / "task.json"
    config.write_text(json.dumps(SPEC))
    capsys.readouterr()
    assert main(args + ["add", "--json", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["spec"]["alert_ttl_minutes"] == 60


def test_legacy_default_and_freshness_boundaries():
    spec = TaskSpec.model_validate(SPEC)
    assert spec.alert_ttl_minutes == 1440
    spec = spec.model_copy(update={"alert_ttl_minutes": 60, "timezone": "Asia/Taipei"})
    observed = datetime(2031, 4, 1, 12, 0, tzinfo=UTC)
    row = {"departure_date": "2031-04-01", "observed_at": observed.isoformat()}
    # Cache/event creation later than the observation does not restart the clock.
    created = (observed + timedelta(minutes=30)).isoformat()
    assert spec.alert_fresh(row, observed + timedelta(minutes=59), created_at=created)
    assert not spec.alert_fresh(row, observed + timedelta(minutes=60), created_at=created)
    # Midnight in the task timezone also ends eligibility before the TTL.
    observed = datetime(2031, 4, 1, 15, 59, tzinfo=UTC)
    row["observed_at"] = observed.isoformat()
    assert spec.alert_fresh(row, observed)
    assert not spec.alert_fresh(row, observed + timedelta(minutes=1))


def test_openapi_creation_default_and_update_omission(client):
    schemas = client.app.openapi()["components"]["schemas"]
    assert schemas["CreateTaskSpec"]["properties"]["alert_ttl_minutes"]["default"] == 60
    update_ref = schemas["TaskUpdate"]["properties"]["spec"]["$ref"]
    update = schemas[update_ref.rsplit("/", 1)[-1]]
    assert "alert_ttl_minutes" not in update["required"]
    ttl = update["properties"]["alert_ttl_minutes"]
    assert "default" not in ttl
    assert "preserves" in ttl["description"]
    assert "alert_ttl_minutes" in schemas["TaskSnapshot"]["required"]


def test_legacy_queued_snapshot_keeps_original_ttl(tmp_path):
    from backend.alerts import deliver_due
    from backend.channels import Channels
    from backend.store import Store, migrate
    from v3_tests.test_alerts import MINUTE, NOW, collect, task

    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    settings = Channels(tmp_path)
    settings.update("line", True, {"LINE_CHANNEL_ACCESS_TOKEN": "fake", "LINE_USER_ID": "test"})
    key = task(store, notify_first=True, target_price_minor=500000)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE monitor_tasks SET spec=json_remove(spec, '$.alert_ttl_minutes')")
    (event,) = collect(store, key, 0, 400000, channels=settings.enabled_revisions())
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET snapshot=json_remove(snapshot, '$.alert_ttl_minutes')")
    spec = store.get_task(key)["spec"]
    store.update_task(key, TaskSpec(**{**spec, "alert_ttl_minutes": 60}), 1, NOW)
    calls = []
    (delivery,) = deliver_due(store, NOW + 61 * MINUTE, lambda *args: calls.append(args) or True)
    assert delivery["status"] == "sent"
    assert calls
    assert store.list_deliveries(event["id"])[0]["status"] == "sent"


@pytest.mark.parametrize("age,ttl,expected", [(59, None, 1), (60, None, 0), (60, 120, 1)])
def test_offline_calendar_price_can_outlive_alert(tmp_path, monkeypatch, age, ttl, expected):
    from unittest.mock import Mock

    from backend.contracts import CreateTaskSpec
    from backend.store import Store, migrate
    from backend.worker import Worker

    monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE", raising=False)
    observed = datetime(2028, 1, 2, 8, tzinfo=UTC)
    now = observed + timedelta(minutes=age)
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    day = "2028-02-29"
    spec = CreateTaskSpec(
        name="calendar", mode="calendar", origin="TPE", destination="KIX",
        start_date=day, end_date=day, target_price_minor=500000, notify_first=True,
        **({} if ttl is None else {"alert_ttl_minutes": ttl}),
    )
    task = store.create_task(spec.for_creation(), now)
    directory = tmp_path / "calendar"
    directory.mkdir(mode=0o700)
    export = dict(
        criteria={"origin": "TPE", "destination": "KIX"},
        first_month="2028-01-01", observed_at=observed.isoformat(),
        currency="TWD", verified=False,
        days=[dict(date=day, status="price", price_minor=480000)],
    )
    (directory / "window.json").write_text(json.dumps(export))
    channels = Mock()
    channels.enabled.return_value = ["line"]
    channels.send.return_value = True
    worker = Worker(tmp_path, now=lambda: now, channels=channels)
    assert worker.tick()["status"] == "succeeded"
    (price,) = store.list_prices(task["id"])
    assert price["price_minor"] == 480000
    assert datetime.fromisoformat(price["observed_at"]) == observed
    assert len(store.list_events(task["id"])) == channels.send.call_count == expected
