"""Creation defaults cannot opt old tasks or queued snapshots into extra requests."""

import pytest

from backend.contracts import TaskSpec
from v3_tests import test_api
from v3_tests.test_api import API, NOW, SPEC, error

client = test_api.client
data = test_api.data


@pytest.mark.parametrize("legacy, policy", [(True, "always"), (False, "never")])
def test_legacy_snapshots_are_stable(legacy, policy):
    raw = SPEC | ({"enrich_conditions": True} if legacy else {})
    spec = TaskSpec.model_validate(raw)
    assert spec.enrichment_policy == policy
    saved = spec.model_dump(mode="json")
    assert "enrichment" not in saved and ("enrich_conditions" in saved) == legacy
    assert TaskSpec.model_validate(saved).enrichment_policy == policy
    assert TaskSpec(**SPEC, enrich_conditions=legacy).for_creation().enrichment_policy == policy
    assert TaskSpec(**SPEC).preserve_enrichment(spec) == spec
    assert TaskSpec(**SPEC, enrichment=policy).preserve_enrichment(spec) == spec


def test_detail_default_is_applied_only_to_new_tasks(client):
    path = API + "/tasks"
    task = client.post(path, json=SPEC).json()
    assert task["spec"]["enrichment"] == "notify"
    path += "/" + task["id"]
    queued = client.post(path + "/runs").json()
    assert queued["snapshot"]["enrichment"] == "notify"
    # Old clients may echo a false boolean or omit both fields.
    for version, change in enumerate([{}, {"enrich_conditions": False}, {"enrichment": "never"}], 1):
        response = client.put(path, json=dict(version=version, spec=SPEC | change))
        assert response.json()["spec"]["enrichment"] == change.get("enrichment", "notify")
    assert client.get(API + "/runs/" + queued["id"]).json()["snapshot"]["enrichment"] == "notify"


def test_policy_choices_and_validation(client):
    path = API + "/tasks"
    for policy in ["never", "manual", "notify", "always"]:
        task = client.post(path, json=SPEC | {"enrichment": policy}).json()
        assert task["spec"]["enrichment"] == policy
        snapshot = client.post(path + "/" + task["id"] + "/runs").json()["snapshot"]
        assert TaskSpec.model_validate(snapshot).enrichment_policy == policy
    for choice in ["unknown", 1, True, ""]:
        error(client.post(path, json=SPEC | {"enrichment": choice}), 422)
    for choice in ["manual", "notify", "always"]:
        error(client.post(path, json=SPEC | {"mode": "calendar", "enrichment": choice}), 422)
    for choice in ["never", "manual", "notify"]:
        error(client.post(path, json=SPEC | {"enrich_conditions": True, "enrichment": choice}), 422)
    calendar = client.post(path, json=SPEC | {"mode": "calendar"}).json()
    assert TaskSpec.model_validate(calendar["spec"]).enrichment_policy == "never"


def test_existing_legacy_run_does_not_inherit_new_policy(client):
    store = client.app.state.monitor
    key = store.create_task(TaskSpec(**SPEC), NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    changed = client.put(API + "/tasks/" + key, json=dict(version=1, spec=SPEC | {"enrichment": "manual"}))
    assert changed.json()["spec"]["enrichment"] == "manual"
    assert "enrichment" not in store.get_run(rid)["snapshot"]
    assert TaskSpec.model_validate(store.get_run(rid)["snapshot"]).enrichment_policy == "never"
