"""Prevent new jitter settings from reaching pre-0018 task and run JSON."""

import json

import pytest

from backend.auth import set_password
from backend.cli import main
from backend.contracts import TaskSpec
from backend.store import JitterMigrationRequired, Store, migrate
from v3_tests.test_api import API, NOW, PASSWORD, SPEC, browser, error, login


CUSTOM = {
    "schedule_jitter_enabled": True, "schedule_jitter_ratio": 0.1,
    "schedule_jitter_max_seconds": 0, "request_jitter_enabled": True,
    "request_delay_min_seconds": 1.25, "request_delay_max_seconds": 3,
}
DEFAULTS = {name: TaskSpec.model_fields[name].default for name in CUSTOM}


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path, "0017")
    return path


@pytest.mark.parametrize("field,value", CUSTOM.items())
def test_nondefault_jitter_requires_upgrade_even_when_disabled(legacy, field, value):
    store = Store(legacy)
    plain = TaskSpec.model_validate({**SPEC, **DEFAULTS})
    changed = plain.model_copy(update={field: value})
    task = store.create_task(plain, NOW)
    key = task["id"]
    assert not CUSTOM.keys() & task["spec"].keys()
    with pytest.raises(JitterMigrationRequired, match="0018"):
        store.create_task(changed, NOW)
    with pytest.raises(JitterMigrationRequired, match="0018"):
        store.update_task(key, changed, 1, NOW)
    assert store.get_task(key) == task
    assert len(store.list_tasks()) == 1
    assert not CUSTOM.keys() & store.enqueue(key, NOW)["snapshot"].keys()


def test_legacy_jitter_cannot_be_preserved_or_queued(legacy, capsys):
    store = Store(legacy)
    plain = TaskSpec.model_validate(SPEC)
    key = store.create_task(plain, NOW)["id"]
    # Simulate a build which already wrote a custom bound into an old DB.
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE monitor_tasks SET spec=?", (
            json.dumps({**SPEC, "request_delay_max_seconds": 4}),
        ))
    before = store.get_task(key)
    with pytest.raises(JitterMigrationRequired, match="0018"):
        store.update_task(key, plain, 1, NOW)
    with pytest.raises(JitterMigrationRequired, match="0018"):
        store.enqueue(key, NOW)
    with pytest.raises(JitterMigrationRequired, match="0018"):
        store.enqueue_due(NOW)
    assert main(["--data-dir", str(legacy.parent), "enqueue", key]) == 1
    assert "0018" in capsys.readouterr().err
    set_password(legacy.parent, PASSWORD)
    with browser(legacy.parent) as client:
        login(client)
        response = client.post(f"{API}/tasks/{key}/runs")
        error(response, 503)
        assert response.json()["error"]["code"] == "jitter_migration_required"
    assert store.list_runs() == []
    assert store.get_task(key) == before
    repaired = store.update_task(key, plain.model_copy(update=DEFAULTS), 1, NOW)
    assert store.enqueue(key, NOW)["snapshot"] == repaired["spec"]


def test_older_promotion_guard_does_not_hide_jitter_requirement(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path, "0016")
    store = Store(path)
    with pytest.raises(JitterMigrationRequired, match="0018"):
        store.create_task(TaskSpec.model_validate({**SPEC, "schedule_jitter_enabled": True}), NOW)
    assert not store.list_tasks()


def test_cli_add_requires_upgrade_for_jitter(legacy, capsys):
    config = legacy.parent / "new.json"
    config.write_text(json.dumps({**SPEC, "request_jitter_enabled": True}))
    args = ["--data-dir", str(legacy.parent), "add", "--json", str(config)]
    assert main(args) == 1
    assert "0018" in capsys.readouterr().err
    assert Store(legacy).list_tasks() == []
    migrate(legacy)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["spec"]["request_jitter_enabled"] is True


def test_editor_defaults_remain_compatible_but_customization_requires_upgrade(legacy):
    set_password(legacy.parent, PASSWORD)
    url = API + "/tasks"
    custom = {**SPEC, **DEFAULTS, "schedule_jitter_ratio": 0.1}
    with browser(legacy.parent) as client:
        login(client)
        task = client.post(url, json={**SPEC, **DEFAULTS}).json()
        edit = url + "/" + task["id"]
        body = {"version": task["version"], "spec": custom}
        for response in (client.post(url, json=custom), client.put(edit, json=body)):
            error(response, 503)
            assert response.json()["error"]["code"] == "jitter_migration_required"
            assert "0018" in response.json()["error"]["message"]
        assert client.get(edit).json() == task
    migrate(legacy)
    with browser(legacy.parent) as client:
        login(client)
        for response in (client.post(url, json=custom), client.put(edit, json=body)):
            assert response.status_code == 200
            assert response.json()["spec"]["schedule_jitter_ratio"] == 0.1
