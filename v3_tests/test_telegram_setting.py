import pytest
from pydantic import ValidationError

from backend.contracts import TaskSpec
from backend.dto import TaskSnapshot


def spec(**values):
    return TaskSpec(name='test', origin='TPE', destination='TYO', rolling_days=1, **values)


def test_legacy_snapshot_and_edits():
    legacy = spec()
    assert legacy.telegram_offer_count == 3
    assert 'telegram_offer_count' not in legacy.model_dump()
    assert TaskSnapshot.model_validate(legacy.model_dump()).model_dump()['telegram_offer_count'] == 3
    previous = spec(telegram_offer_count=10)
    assert previous.model_dump()['telegram_offer_count'] == 10
    assert spec().preserve_enrichment(previous).telegram_offer_count == 10
    reset = spec(telegram_offer_count=3).preserve_enrichment(previous)
    assert reset.telegram_offer_count == 3
    assert 'telegram_offer_count' not in reset.model_dump()


@pytest.mark.parametrize('value', [0, 11, True, 1.5, '3', None])
def test_invalid_count(value):
    with pytest.raises(ValidationError):
        spec(telegram_offer_count=value)


def test_http_create_edit_reset_and_invalid(tmp_path):
    from fastapi.testclient import TestClient
    from backend.api import create_app
    from backend.auth import set_password
    from backend.database import migrate

    root = tmp_path / 'data'
    migrate(root / 'monitor.sqlite3')
    set_password(root, 'offline fixture password')
    base = 'http://127.0.0.1:8000'
    payload = dict(name='test', origin='TPE', destination='TYO', rolling_days=1)
    with TestClient(create_app(root), base_url=base, headers={'Origin': base}) as client:
        login = client.post('/api/v1/login', json={'password': 'offline fixture password'})
        assert login.status_code == 200
        client.headers['X-CSRF-Token'] = login.json()['csrf']
        for value in (0, 11, True, '3'):
            assert client.post('/api/v1/tasks', json=payload | {'telegram_offer_count': value}).status_code == 422
        created = client.post('/api/v1/tasks', json=payload | {'telegram_offer_count': 7})
        assert created.status_code in (200, 201), created.text
        task = created.json()
        assert task['spec']['telegram_offer_count'] == 7
        path = '/api/v1/tasks/' + task['id']
        edited = client.put(path, json={'spec': payload, 'version': task['version']})
        assert edited.status_code == 200, edited.text
        assert edited.json()['spec']['telegram_offer_count'] == 7
        reset = client.put(path, json={'spec': payload | {'telegram_offer_count': 3}, 'version': edited.json()['version']})
        assert reset.status_code == 200, reset.text
        assert reset.json()['spec']['telegram_offer_count'] == 3
        assert client.get(path).json()['spec']['telegram_offer_count'] == 3
        legacy = client.post('/api/v1/tasks', json=payload)
        assert legacy.json()['spec']['telegram_offer_count'] == 3
