"""Offline HTTP integration tests for draft notification replay."""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
import sqlite3

import pytest
from fastapi.testclient import TestClient

from backend.api import create_app
from backend.auth import set_password
from backend.database import migrate
from v3_tests.test_alerts import NOW, task
from v3_tests.test_source_rule_engine import collect
from v3_tests.test_api import API, BASE, PASSWORD, login


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / 'data'
    migrate(root / 'monitor.sqlite3')
    set_password(root, PASSWORD)
    app = create_app(root)
    with TestClient(app, base_url=BASE, headers={'Origin': BASE}) as client:
        login(client)
        yield client, root, app.state.monitor


def payload(store, key):
    saved = store.get_task(key)
    return {'version': saved['version'], 'spec': saved['spec'],
            'start': NOW.isoformat(), 'end': (NOW + timedelta(days=1)).isoformat()}


def test_draft_replay_is_read_only(setup):
    client, root, store = setup
    key = task(store, sources=('EzTravel',))
    collect(store, key, 0, 700000)
    collect(store, key, 1, 500000)
    body = payload(store, key)
    path = f'{API}/tasks/{key}/notification-simulation'
    baseline = client.post(path, json=body)
    assert baseline.status_code == 200
    assert baseline.json()['hit_count'] == 0
    body['spec']['target_price_minor'] = 600000
    with closing(sqlite3.connect(root / 'monitor.sqlite3')) as db:
        before = list(db.iterdump())
    response = client.post(f'{API}/tasks/{key}/notification-simulation', json=body)
    assert response.status_code == 200, response.text
    assert response.json()['hit_count'] > 0
    with closing(sqlite3.connect(root / 'monitor.sqlite3')) as db:
        assert list(db.iterdump()) == before
    assert store.get_task(key)['spec']['target_price_minor'] != 600000


def test_validation_and_authorization(setup):
    client, _, store = setup
    key = task(store)
    path = f'{API}/tasks/{key}/notification-simulation'
    body = payload(store, key)
    assert client.post(f'{API}/tasks/missing/notification-simulation', json=body).status_code == 404
    assert client.post(path, json=body | {'version': body['version'] + 1}).status_code == 409
    for patch in ({'version': True}, {'version': 0}, {'start': 1234567890}, {'extra': 1},
                  {'start': '2027-01-01T00:00:00'},
                  {'end': body['start']}, {'end': (NOW + timedelta(days=367)).isoformat()}):
        assert client.post(path, json=body | patch).status_code == 422
    csrf = client.headers.pop('X-CSRF-Token')
    assert client.post(path, json=body).status_code == 403
    client.headers['X-CSRF-Token'] = csrf
    client.cookies.clear()
    assert client.post(path, json=body).status_code == 401


def test_busy_lock_and_release_after_exception(setup, monkeypatch):
    client, _, store = setup
    key = task(store)
    body = payload(store, key)
    path = f'{API}/tasks/{key}/notification-simulation'
    entered, release = Event(), Event()
    original = store.notification_simulation

    def blocked(*args):
        entered.set()
        assert release.wait(5)
        raise RuntimeError('synthetic failure')

    monkeypatch.setattr(store, 'notification_simulation', blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, path, json=body)
        try:
            assert entered.wait(5)
            response = client.post(path, json=body)
            assert response.status_code == 503
            assert response.json()['error']['code'] == 'simulation_busy'
        finally:
            release.set()
        failed = pending.result()
        assert failed.status_code == 500
        assert 'synthetic failure' not in failed.text
    monkeypatch.setattr(store, 'notification_simulation', original)
    assert client.post(path, json=body).status_code == 200
