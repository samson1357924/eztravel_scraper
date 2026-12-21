"""Compatibility at the HTTP/snapshot boundary for configurable notifications."""

import pytest

from backend.contracts import TaskSpec
from v3_tests import test_api
from v3_tests.test_api import API, SPEC, error

data = test_api.data
client = test_api.client
TASKS = API + "/tasks"


def test_legacy_and_explicit_opt_in_roundtrip(client):
    legacy = client.post(TASKS, json=SPEC).json()
    assert "rules" not in legacy["spec"]
    key = TASKS + "/" + legacy["id"]
    spec = legacy["spec"] | {"rules": {}, "notify_first": True}
    current = client.put(key, json=dict(version=1, spec=spec)).json()
    assert current["spec"]["rules"]["mode"] == "or"
    assert current["spec"]["rules"]["dedupe"] is True
    omitted = client.put(key, json=dict(version=2, spec=legacy["spec"]))
    error(omitted, 409)
    assert omitted.json()["error"]["code"] == "flight_filter_omitted"
    previous = client.put(key, json=dict(version=2, spec=spec | {"rules": None})).json()
    assert "rules" not in previous["spec"]


def test_history_guards_comparison_but_not_threshold_edits(client):
    spec = SPEC | {"rules": {"baseline": "notified"}, "min_drop_minor": 10000}
    key = TASKS + "/" + client.post(TASKS, json=spec).json()["id"]
    run = client.post(key + "/runs").json()
    change = spec | {"sources": ["Ct"]}
    error(client.put(key, json=dict(version=1, spec=change)), 409)
    updated = client.put(key, json=dict(version=1, spec=spec | {"min_drop_minor": 5000})).json()
    assert updated["spec"]["min_drop_minor"] == 5000
    assert client.app.state.monitor.get_run(run["id"])["snapshot"]["min_drop_minor"] == 10000
    assert client.post(TASKS, json=change).json()["spec"]["sources"] == ["Ct"]


def test_custom_best_is_explicit_and_scope_independent(client):
    spec = dict(name="fixture", origin="TPE", destination="BKI", best_fare=True,
                start_date="2035-01-01", end_date="2035-01-01", history_low=True,
                target_price_minor=650000, retain_connecting=True, connecting_only=True)
    error(client.post(TASKS, json=spec), 422)
    spec["rules"] = {"mode": "and", "low_drop_minor": 10000}
    result = client.post(TASKS, json=spec).json()["spec"]
    assert TaskSpec.model_validate(result).fare_scope == "connecting"
    assert result["rules"]["low_drop_minor"] == 10000
    assert not result["notify_first"]


@pytest.mark.parametrize("rules", [
    {"mode": "and"}, {"dedupe": 1}, {"baseline": "observation_mean"},
    {"summary_time": "24:00"}, {"unknown": True}, {"low_drop_minor": 0},
])
def test_invalid_combination_rejected(client, rules):
    error(client.post(TASKS, json=SPEC | {
        "rules": rules, "notify_first": True, "history_low": True, "daily_summary": True,
    }), 422)


def test_backup_preserves_legacy_and_new_pending_snapshots(client, tmp_path):
    from backend.maintenance import backup_database, restore_database
    from backend.store import Store

    expected = {}
    for options in ({}, {"rules": {"mode": "and", "baseline": "low"}}):
        task = client.post(TASKS, json=SPEC | options).json()
        run = client.post(f"{TASKS}/{task['id']}/runs").json()
        expected[task["id"]] = (run["id"], TaskSpec.model_validate(task["spec"]))
    backup, copy = tmp_path / "backup.db", tmp_path / "restored.db"
    backup_database(client.app.state.monitor.path, backup)
    restore_database(backup, copy)
    store = Store(copy)
    for key, (rid, spec) in expected.items():
        assert TaskSpec.model_validate(store.get_task(key)["spec"]) == spec
        assert TaskSpec.model_validate(store.get_run(rid)["snapshot"]) == spec


def test_returning_to_legacy_cannot_unlock_custom_source_history(client):
    task = client.post(TASKS, json=SPEC | {"rules": {}}).json()
    key = TASKS + "/" + task["id"]
    run = client.post(key + "/runs").json()
    store = client.app.state.monitor
    store.cancel(run["id"], test_api.NOW)
    legacy = SPEC | {"rules": None}
    changed = client.put(key, json=dict(version=1, spec=legacy)).json()
    assert changed["custom_source_lock"]
    assert client.get(key).json()["custom_source_lock"]
    assert client.get(TASKS).json()[0]["custom_source_lock"]
    response = client.put(key, json=dict(version=2, spec=legacy | {"sources": ["Ct"]}))
    error(response, 409)
    assert response.json()["error"]["code"] == "flight_filter_history"
