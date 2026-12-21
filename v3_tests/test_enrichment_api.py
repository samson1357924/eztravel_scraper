"""Manual requests use the original complete search, never another observation."""

from datetime import UTC, datetime, timedelta

import pytest

from backend import enrichment_jobs
from backend.contracts import TaskSpec
from v3_tests import test_api
from v3_tests.test_api import API, SPEC, browser, error

data = test_api.data
client = test_api.client


def seed(store, policy="manual", *, minutes=0, partial=False):
    now = datetime.now(UTC) - timedelta(minutes=minutes)
    day = now.date() + timedelta(days=1)
    spec = TaskSpec(
        **(SPEC | dict(rolling_days=None, start_date=day, end_date=day)),
        enrichment=policy, enabled=False, alert_ttl_minutes=60,
    )
    key = store.create_task(spec, now)["id"]
    rid = store.enqueue(key, now)["id"]
    assert store.claim(now)["id"] == rid
    store.record_price(
        rid, day, "Ct", now, "price", 420100, offers=[dict(source="Ct", price_minor=420100)]
    )
    if partial:
        store.record_price(rid, day, "EzTravel", now, "error", complete=False)
    else:
        store.record_price(rid, day, "EzTravel", now, "sold_out")
    store.finish(rid, "partial" if partial else "succeeded", now, completed=2)
    path = f"{API}/tasks/{key}/enrichment?run_id={rid}&departure_date={day}&version=1"
    return path, key, rid


def test_manual_request_is_explicit_authorized_and_idempotent(client, data):
    store = client.app.state.monitor
    path, key, rid = seed(store)
    before = store.get_run(rid), store.list_prices(key), store.list_events(key)
    with browser(data) as anon:
        error(anon.get(path), 401)
        error(anon.post(path), 401)
    error(client.post(path, headers={"X-CSRF-Token": "bad"}), 403)
    error(client.post(path.replace("&version=1", "")), 422)
    error(client.post(path.replace("version=1", "version=2")), 409)
    error(client.post(path.replace("departure_date=", "departure_date=bad")), 422)
    assert client.get(path).json() is None
    assert not (data / ".enrichment-jobs.json").exists()
    queued = client.post(path).json()
    assert queued["status"] == "queued" and queued["requests"] == 0
    assert queued["task_id"] == key and queued["run_id"] == rid
    assert client.post(path).json() == client.get(path).json() == queued
    now = datetime.now(UTC)
    claim = enrichment_jobs.claim(data, now)
    assert client.get(path).json()["status"] == "running"
    enrichment_jobs.finish(data, claim, "partial", 2, now)
    result = client.post(path).json()
    assert result == client.get(path).json()
    assert result["status"] == "partial" and result["requests"] == 2
    assert enrichment_jobs.claim(data, now) is None
    assert (store.get_run(rid), store.list_prices(key), store.list_events(key)) == before


@pytest.mark.parametrize("changes", [
    dict(policy="never"), dict(policy="notify"), dict(policy="always"),
    dict(minutes=60), dict(partial=True),
])
def test_ineligible_manual_request_is_rejected(client, changes):
    path, _, _ = seed(client.app.state.monitor, **changes)
    error(client.post(path), 409)
    assert client.get(path).json() is None


def test_manual_queue_isolated_by_task_and_version(client, data):
    store = client.app.state.monitor
    path, key, _ = seed(store)
    _, other, _ = seed(store)
    for method in (client.get, client.post):
        error(method(path.replace(key, other)), 404)
    changed = TaskSpec(**SPEC, enrichment="manual", enabled=False)
    store.update_task(key, changed, 1, datetime.now(UTC))
    error(client.post(path), 409)
    error(client.post(path.replace("version=1", "version=2")), 409)
    assert not (data / ".enrichment-jobs.json").exists()


def test_corrupt_queue_is_not_replaced_or_exposed(client, data):
    path, _, _ = seed(client.app.state.monitor)
    mailbox = data / ".enrichment-jobs.json"
    mailbox.write_text("synthetic-private-marker")
    for method in (client.get, client.post):
        response = method(path)
        error(response, 503)
        assert "synthetic-private-marker" not in response.text
    assert mailbox.read_text() == "synthetic-private-marker"


def test_full_manual_queue_has_distinct_response(client, monkeypatch):
    path, _, _ = seed(client.app.state.monitor)
    monkeypatch.setattr(enrichment_jobs, "_LIMIT", 0)
    response = client.post(path)
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "enrichment_queue_full"


def test_retry_of_accepted_post_after_price_expires(client, data):
    store = client.app.state.monitor
    path, key, rid = seed(store, minutes=65)
    error(client.post(path), 409)
    day = store.list_prices(key)[0]["departure_date"]
    then = datetime.now(UTC) - timedelta(minutes=65)
    enrichment_jobs.enqueue(data, key, rid, day, 1, then)
    claim = enrichment_jobs.claim(data, then)
    saved = enrichment_jobs.finish(data, claim, "partial", 2, then)
    replay = client.post(path).json()
    assert replay == client.get(path).json()
    assert (replay["status"], replay["requests"]) == (saved["status"], saved["requests"])
    assert enrichment_jobs.claim(data, datetime.now(UTC)) is None
