"""Exercise retention only against temporary synthetic databases."""

from datetime import datetime

from backend import api, catalog_policy
from v3_tests import test_api, test_catalog_retention
from v3_tests.test_api import API, browser, error, login

data = test_api.data
client = test_api.client
active = test_catalog_retention.active
ready = test_catalog_retention.ready
PATH = API + "/catalog-retention"
PREVIEW = PATH + "/preview"
PRUNE = PATH + "/prune"


def test_retention_access(data):
    with browser(data) as c:
        error(c.get(PATH), 401)
        writes = [("PUT", PATH), ("POST", PREVIEW), ("POST", PRUNE)]
        for method, path in writes:
            error(c.request(method, path, json={}), 401)
        login(c)
        del c.headers["X-CSRF-Token"]
        for method, path in writes:
            error(c.request(method, path, json={}), 403)


def test_policy(client):
    status = client.get(PATH).json()
    assert status["policy"] == dict(version=1, days=None)
    assert status["capacity"]["active_bytes"] == 0
    assert client.post(PREVIEW).json()["cutoff"] is None
    valid = dict(version=1, days=30)
    for changes in [
        dict(version=True),
        dict(days="3"),
        dict(days=0),
        dict(days=3651),
        dict(confirm=True),
    ]:
        error(client.put(PATH, json=valid | changes), 422)
    assert client.put(PATH, json=valid).json() == dict(version=2, days=30)
    error(client.put(PATH, json=valid), 409)
    assert client.put(PATH, json=dict(version=2, days=None)).json()["days"] is None


def test_confirmed_batch(client, ready, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return test_catalog_retention.LATER.astimezone(tz)

    monkeypatch.setattr(api, "datetime", Clock)
    client.app.state.monitor = ready[0]
    preview = client.post(PREVIEW).json()
    assert preview["batch_catalogs"] == 1
    assert preview["not_eligible_catalogs"] == 0
    assert "protected_catalogs" not in preview
    args = {k: preview[k] for k in ("version", "cutoff", "batch_token")}
    error(client.post(PRUNE, json=args), 422)
    args["confirm"] = True
    for changes in [
        dict(confirm=False),
        dict(confirm=1),
        dict(limit=100),
        dict(cutoff="invalid"),
        dict(batch_token=""),
    ]:
        error(client.post(PRUNE, json=args | changes), 422)
    error(client.post(PRUNE, json=args | dict(batch_token="0" * 64)), 409)
    assert client.get(PATH).json()["capacity"]["active_catalogs"] == 1
    assert client.post(PRUNE, json=args).json() == dict(
        pruned_catalogs=1,
        pruned_bytes=preview["batch_bytes"],
        pruned_offers=preview["batch_offers"],
    )
    error(client.post(PRUNE, json=args), 409)
    assert client.get(PATH).json()["capacity"]["pruned_catalogs"] == 1


def test_capacity_error_is_sanitized(client, monkeypatch):
    def unavailable(*args):
        raise OSError("/private/monitor.sqlite3")

    monkeypatch.setattr(catalog_policy, "capacity", unavailable)
    response = client.get(PATH)
    error(response, 500)
    assert "private" not in response.text
