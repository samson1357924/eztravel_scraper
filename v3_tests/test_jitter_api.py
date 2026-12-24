"""Offline HTTP regression coverage for partial jitter setting updates."""
from v3_tests.test_api import API, SPEC, client as api_client, data as api_data

client = api_client
data = api_data


def test_partial_jitter_updates_preserve_then_validate(client):
    created = client.post(API + '/tasks', json={**SPEC, 'request_delay_min_seconds': 5, 'request_delay_max_seconds': 10})
    assert created.status_code == 200, created.text
    current = created.json()
    path = API + '/tasks/' + current['id']
    for changes, expected in [({'request_delay_min_seconds': 6}, (6, 10)),
                              ({'request_delay_max_seconds': 8}, (6, 8)),
                              ({}, (6, 8)),
                              ({'request_delay_min_seconds': 1, 'request_delay_max_seconds': 1.5}, (1, 1.5))]:
        response = client.put(path, json={'version': current['version'], 'spec': {**SPEC, **changes}})
        assert response.status_code == 200, response.text
        current = response.json()
        assert (current['spec']['request_delay_min_seconds'], current['spec']['request_delay_max_seconds']) == expected


def test_partial_jitter_invalid_merged_range_is_rejected(client):
    current = client.post(API + '/tasks', json={**SPEC, 'request_delay_min_seconds': 5, 'request_delay_max_seconds': 10}).json()
    path = API + '/tasks/' + current['id']
    for changes in ({'request_delay_max_seconds': 4}, {'request_delay_min_seconds': 11},
                    {'request_delay_min_seconds': 5, 'request_delay_max_seconds': 4}):
        response = client.put(path, json={'version': current['version'], 'spec': {**SPEC, **changes}})
        assert response.status_code in (400, 422), response.text
    assert client.get(path).json()['version'] == current['version']


def test_creation_and_disabled_settings_still_validate(client):
    for changes in ({'request_delay_min_seconds': 5},
                    {'request_jitter_enabled': False, 'request_delay_min_seconds': 5, 'request_delay_max_seconds': 4}):
        response = client.post(API + '/tasks', json={**SPEC, **changes})
        assert response.status_code == 422, response.text
    assert client.post(API + '/tasks', json=SPEC).status_code == 200


def test_promotion_preview_uses_effective_update_range(client):
    current = client.post(API + '/tasks', json={**SPEC, 'request_delay_min_seconds': 5, 'request_delay_max_seconds': 10}).json()
    payload = {'task_id': current['id'], 'version': current['version'],
               'spec': {**SPEC, 'request_delay_min_seconds': 6}}
    response = client.post(API + '/promotion-preview', json=payload)
    assert response.status_code == 200, response.text
    payload['spec'] = {**SPEC, 'request_delay_max_seconds': 4}
    response = client.post(API + '/promotion-preview', json=payload)
    assert response.status_code == 422, response.text
    response = client.post(API + '/promotion-preview', json={'spec': {**SPEC, 'request_delay_min_seconds': 5}})
    assert response.status_code == 422, response.text
