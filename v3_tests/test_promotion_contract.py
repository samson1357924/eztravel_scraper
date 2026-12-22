"""Offline HTTP contract for promotion persistence and validation."""

import pytest

from v3_tests.test_api import API, SPEC
from v3_tests.test_api import client as api_client
from v3_tests.test_api import data as api_data

client = api_client
data = api_data

WINDOW = dict(start_at="2031-04-01T08:00:00+08:00", end_at="2031-04-01T10:00:00+08:00", timezone="Asia/Taipei", interval_minutes=5)


def test_promotion_round_trip_preserve_and_clear(client):
    created = client.post(API + "/tasks", json={**SPEC, "promotion": WINDOW})
    assert created.status_code == 200, created.text
    task = created.json()
    assert task["spec"]["promotion"]["interval_minutes"] == 5
    path = API + "/tasks/" + task["id"]
    assert client.get(path).json()["spec"]["promotion"] == task["spec"]["promotion"]
    edited = client.put(path, json={"version": task["version"], "spec": SPEC})
    assert edited.status_code == 200, edited.text
    assert edited.json()["spec"]["promotion"] == task["spec"]["promotion"]
    cleared = client.put(path, json={"version": edited.json()["version"], "spec": {**SPEC, "promotion": None}})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["spec"].get("promotion") is None


@pytest.mark.parametrize("changes", [
    {"start_at": "2031-04-01T08:00:00"},
    {"start_at": "invalid"},
    {"end_at": "2031-04-01T07:00:00+08:00"},
    {"timezone": "Not/A_Zone"},
    {"interval_minutes": 4},
    {"interval_minutes": 5.5},
    {"interval_minutes": True},
    {"interval_minutes": "5"},
])
def test_invalid_window_rejected(client, changes):
    response = client.post(API + "/tasks", json={**SPEC, "promotion": {**WINDOW, **changes}})
    assert response.status_code == 422, response.text


def test_multiple_windows_rejected(client):
    response = client.post(API + "/tasks", json={**SPEC, "promotion": [WINDOW, WINDOW]})
    assert response.status_code == 422, response.text


def test_promotion_cannot_exceed_base_interval(client):
    response = client.post(API + "/tasks", json={**SPEC, "interval_minutes": 10, "promotion": {**WINDOW, "interval_minutes": 15}})
    assert response.status_code == 422, response.text


def test_calendar_minimum(client):
    response = client.post(API + "/tasks", json={**SPEC, "mode": "calendar", "interval_minutes": 120, "promotion": {**WINDOW, "interval_minutes": 59}})
    assert response.status_code == 422, response.text


def test_dst_fold_compares_instants(client):
    window = {**WINDOW, "timezone": "America/New_York", "start_at": "2031-11-02T01:30:00-04:00", "end_at": "2031-11-02T01:15:00-05:00"}
    response = client.post(API + "/tasks", json={**SPEC, "promotion": window})
    assert response.status_code == 200, response.text
