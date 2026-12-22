"""Promotion writes require 0017 even when opening an older database offline."""

import json

import pytest

from backend.auth import set_password
from backend.cli import main
from backend.contracts import TaskSpec
from backend.store import PromotionMigrationRequired, Store, migrate
from v3_tests.test_api import API, NOW, PASSWORD, SPEC, browser, error, login
from v3_tests.test_promotion_preview import WINDOW

PROMOTED = {**SPEC, "promotion": WINDOW}


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path, "0016")
    return path


def test_cli_rejects_promotion_until_upgrade(legacy, capsys):
    config = legacy.parent / "new.json"
    config.write_text(json.dumps(PROMOTED))
    args = ["--data-dir", str(legacy.parent), "add", "--json", str(config)]
    assert main(args) == 1
    assert "0017" in capsys.readouterr().err
    assert Store(legacy).list_tasks() == []
    migrate(legacy)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["spec"]["promotion"]["interval_minutes"] == 5


def test_http_requires_migration_only_for_promotion(legacy):
    set_password(legacy.parent, PASSWORD)
    url = API + "/tasks"
    with browser(legacy.parent) as client:
        login(client)
        task = client.post(url, json=SPEC).json()
        edit = url + "/" + task["id"]
        plain = dict(spec={**SPEC, "name": "renamed", "promotion": None}, version=task["version"])
        updated = client.put(edit, json=plain)
        assert updated.status_code == 200
        before = client.get(url).json()
        body = dict(spec=PROMOTED, version=updated.json()["version"])
        for response in (client.post(url, json=PROMOTED), client.put(edit, json=body)):
            error(response, 503)
            assert "0017" in response.json()["error"]["message"]
        assert client.get(url).json() == before
        assert client.get(edit).json() == updated.json()
    migrate(legacy)
    with browser(legacy.parent) as client:
        login(client)
        for response in (client.post(url, json=PROMOTED), client.put(edit, json=body)):
            assert response.status_code == 200
            assert response.json()["spec"]["promotion"]["interval_minutes"] == 5


def test_old_store_cannot_preserve_or_queue_promotion(legacy):
    store = Store(legacy)
    plain = TaskSpec.model_validate(SPEC)
    key = store.create_task(plain, NOW)["id"]
    # Simulate a previous build that wrote the new JSON into an old database.
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE monitor_tasks SET spec=?", (json.dumps(PROMOTED),))
    before = store.get_task(key)
    with pytest.raises(PromotionMigrationRequired, match="0017"):
        store.update_task(key, plain, 1, NOW)
    with pytest.raises(PromotionMigrationRequired, match="0017"):
        store.enqueue(key, NOW)
    with pytest.raises(PromotionMigrationRequired, match="0017"):
        store.enqueue_due(NOW)
    assert store.get_task(key) == before
    assert store.list_runs() == []
    repaired = store.update_task(key, plain.model_copy(update={"promotion": None}), 1, NOW)
    assert "promotion" not in repaired["spec"]
    assert store.enqueue(key, NOW)["snapshot"] == repaired["spec"]
