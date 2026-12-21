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
        version=1, run_id=run, departure_date=str(DAY), source="Ct", ordinal=0, page=0,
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
    error(client.post(path, json=dict(body, ordinal=2)), 404)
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
