"""Explicit expansion against a synthetic catalog and private mailbox."""
from datetime import datetime, timedelta

import pytest

from backend import expansion_jobs, services
from backend.contracts import TaskSpec
from v3_tests import test_api
from v3_tests.test_api import API, browser, error
from v3_tests.test_expansion_jobs import sample
from v3_tests.test_expansion_lookup import setup
from v3_tests.test_scope_record import DAY, NOW

client = test_api.client
data = test_api.data


class Clock(datetime):
    instant = NOW

    @classmethod
    def now(cls, tz):
        return cls.instant.astimezone(tz)


@pytest.fixture
def target(client, monkeypatch):
    monkeypatch.setattr(services, "datetime", Clock)
    monkeypatch.setattr(Clock, "instant", NOW)
    store = client.app.state.monitor
    spec = TaskSpec(
        name="Synthetic", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        direct_only=True, retain_connecting=True, enrich_conditions=True, sources=("Ct",),
    )
    key = store.create_task(spec, NOW)["id"]
    store.enqueue(key, NOW)
    run = store.claim(NOW)["id"]
    setup((store, key, run))
    return f"{API}/tasks/{key}/fare-expansion", dict(
        version=1, run_id=run, departure_date=str(DAY), source="Ct", ordinal=1, page=0,
    )


def test_explicit_expansion(client, data, target):
    path, body = target
    with browser(data) as anon:
        error(anon.get(path, params=body), 401)
        error(anon.post(path, json=body), 401)
    error(client.post(path, json=body, headers={"X-CSRF-Token": "bad"}), 403)
    for change in (dict(page=True), dict(ordinal="0"), dict(extra="secret"), dict(departure_date=0)):
        error(client.post(path, json=body | change), 422)
    error(client.get(path, params=dict(body, version=2)), 409)
    error(client.post(path, json=dict(body, ordinal=3)), 404)
    error(client.post(path, json=dict(body, ordinal=0)), 409)
    error(client.post(path, json=dict(body, ordinal=2)), 409)
    assert not (data / ".expansion-jobs.json").exists()
    assert client.get(path, params=body).json() is None
    assert not (data / ".expansion-jobs.json").exists()
    queued = client.post(path, json=body).json()
    assert queued["status"] == "queued"
    assert client.post(path, json=body).json() == client.get(path, params=body).json() == queued
    claim = expansion_jobs.claim(data, NOW)
    expansion_jobs.finish(data, claim, "partial", 2, NOW, sample())
    Clock.instant += timedelta(minutes=15)
    response = client.get(path, params=body).json()
    assert response["result"]["quotes"][0]["status"] == "unknown_source"
    assert response["requests"] == 2
    assert client.post(path, json=body).json() == response
    error(client.post(path, json=dict(body, page=1)), 409)
    Clock.instant += timedelta(days=1)
    assert client.get(path, params=body).json() is None


def test_queue_errors(client, data, target, monkeypatch):
    path, body = target
    monkeypatch.setattr(expansion_jobs, "_LIMIT", 0)
    error(client.post(path, json=body), 429)
    (data / ".expansion-jobs.json").write_text("secret")
    response = client.get(path, params=body)
    error(response, 503)
    assert "secret" not in response.text


def test_saved_terminal_job_returned_after_edit_and_unknown_task_404s(client, data, target):
    path, body = target
    assert client.post(path, json=body).json()["status"] == "queued"
    claim = expansion_jobs.claim(data, NOW)
    large = 2**54 + 1
    result = dict(
        sample(),
        candidates=[dict(status="verified", offer=dict(
            source="Ct", price_minor=large, change_fee_minor=large, change_currency="TWD",
        ))],
        quotes=[dict(status="new", offer=dict(
            source="Ct", price_minor=large, change_fee_minor=large, change_currency="TWD",
        ))],
    )
    expansion_jobs.finish(data, claim, "complete", 2, NOW, result)
    # Task is edited to version 2 and pairing window has elapsed.
    store = client.app.state.monitor
    task_id = path.split("/")[-2]
    task = store.get_task(task_id)
    updated = TaskSpec.model_validate(task["spec"]).model_copy(update={"name": "Edited"})
    store.update_task(task_id, updated, 1, NOW)
    Clock.instant += timedelta(minutes=20)
    saved = client.get(path, params=body).json()
    assert saved["status"] == "complete" and saved["requests"] == 2
    assert saved["result"]["candidates"][0]["offer"]["price_minor"] == str(large)
    assert saved["result"]["candidates"][0]["offer"]["change_fee_minor"] == str(large)
    assert saved["result"]["quotes"][0]["offer"]["price_minor"] == str(large)
    assert saved["result"]["quotes"][0]["offer"]["change_fee_minor"] == str(large)
    assert client.post(path, json=body).json() == saved
    # Verify on-disk representation retains raw integers.
    import json
    disk = json.loads((data / ".expansion-jobs.json").read_text())
    assert type(disk["jobs"][0]["result"]["candidates"][0]["offer"]["price_minor"]) is int
    assert disk["jobs"][0]["result"]["candidates"][0]["offer"]["price_minor"] == large
    # Unknown task ID must still return 404.
    error(client.get(f"{API}/tasks/{'f' * 32}/fare-expansion", params=body), 404)


def test_unsent_expired_retry_and_sequential_page_guard(client, data, target):
    path, body = target
    # Cannot skip directly to page 1.
    error(client.post(path, json=dict(body, page=1)), 409)
    queued = client.post(path, json=body).json()
    assert queued["status"] == "queued" and queued["claimed"] is False
    # Expire while queued (never claimed) inside the 15-min pairing window.
    Clock.instant = NOW + timedelta(minutes=11)
    expired = client.get(path, params=body).json()
    assert expired["status"] == "unavailable" and expired["requests"] == 0 and expired["claimed"] is False
    retried = client.post(path, json=body).json()
    assert retried["status"] == "queued" and retried["claimed"] is False
    assert retried["created_at"] == Clock.instant.isoformat()
    # Claim and complete page 0 with has_more=True -> page 1 allowed.
    claim = expansion_jobs.claim(data, Clock.instant)
    page0 = dict(sample(), status="partial", page=0, total=4, has_more=True, quotes=sample()["quotes"] * 3)
    expansion_jobs.finish(data, claim, "partial", 2, Clock.instant, page0)
    page1 = client.post(path, json=dict(body, page=1)).json()
    assert page1["status"] == "queued" and page1["page"] == 1
    # Expire page 1 past the 15-min pairing window: POST returns terminal without retrying.
    Clock.instant = NOW + timedelta(minutes=22)
    still_unavailable = client.post(path, json=dict(body, page=1)).json()
    assert still_unavailable["status"] == "unavailable" and still_unavailable["requests"] == 0
