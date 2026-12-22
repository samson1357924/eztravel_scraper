"""Exercise retention only against temporary synthetic databases."""

from datetime import datetime

from sqlalchemy import event, select

from backend import api, catalog_policy
from backend.schema import fare_catalog_entries as entries
from v3_tests import test_api, test_catalog_retention
from v3_tests.test_api import API, browser, error, login
from v3_tests.test_catalog_store import catalog, offer, stored
from v3_tests.test_scope_record import DAY, NOW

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
        dict(version=2**53 - 1),
        dict(days="3"),
        dict(days=0),
        dict(days=3651),
        dict(confirm=True),
    ]:
        error(client.put(PATH, json=valid | changes), 422)
    assert client.put(PATH, json=dict(version=1, days=None)).json() == dict(
        version=1, days=None
    )
    assert client.put(PATH, json=valid).json() == dict(version=2, days=30)
    assert client.put(PATH, json=dict(version=2, days=30)).json() == dict(
        version=2, days=30
    )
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
        dict(cutoff="2030-02-30T00:00:00+00:00"),
        dict(cutoff="2030-01-01T24:00:00+00:00"),
        dict(cutoff="2030-01-01T00:00:00.000000+00:00"),
        dict(cutoff="2099-01-01T00:00:00+00:00"),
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
    def unavailable(*args, **kwargs):
        raise OSError("/private/monitor.sqlite3")

    monkeypatch.setattr(catalog_policy, "capacity", unavailable)
    response = client.get(PATH)
    error(response, 500)
    assert "private" not in response.text


def test_retention_status_reads_policy_and_capacity_in_one_transaction(client, ready):
    store = ready[0]
    client.app.state.monitor = store
    begins = 0

    def count_begin(conn, cursor, sql, *args):
        nonlocal begins
        if sql.strip().upper().startswith("BEGIN"):
            begins += 1

    event.listen(store.engine, "before_cursor_execute", count_begin)
    try:
        response = client.get(PATH)
    finally:
        event.remove(store.engine, "before_cursor_execute", count_begin)
    assert response.status_code == 200
    assert begins == 1


def test_corrupt_data_returns_503_catalog_retention_blocked(client, ready, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return test_catalog_retention.LATER.astimezone(tz)

    monkeypatch.setattr(api, "datetime", Clock)
    store = ready[0]
    client.app.state.monitor = store
    preview = client.post(PREVIEW).json()
    args = {k: preview[k] for k in ("version", "cutoff", "batch_token")} | {
        "confirm": True
    }
    obs_id = stored(store)[0][0]["observation_id"]
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE fare_catalog_entries SET payload=x'ff' WHERE observation_id=?",
            (obs_id,),
        )
    before = stored(store)
    for path, body in ((PREVIEW, None), (PRUNE, args)):
        response = client.post(path, json=body)
        error(response, 503)
        payload = response.json()["error"]
        assert payload["code"] == "catalog_retention_blocked"
        assert "damaged_catalog_batch" in payload["message"]
        assert obs_id in payload["message"]
        assert "請勿重試" in payload["message"]
    assert stored(store) == before


def test_equal_byte_payload_replacement_returns_409_retention_conflict(
    client, monkeypatch
):
    from v3_tests.test_scoped_round import task_spec

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return test_catalog_retention.LATER.astimezone(tz)

    monkeypatch.setattr(api, "datetime", Clock)
    store = client.app.state.monitor
    key = store.create_task(task_spec(sources=("Ct",)), NOW)["id"]
    store.enqueue(key, NOW)
    run = store.claim(NOW)["id"]
    items = [offer(100 + n, ticketing_minutes=1) for n in range(4)]
    owner = store.record_price(
        run, DAY, "Ct", NOW, "price", 100, offers=items[:3], catalog=catalog(*items)
    )
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    catalog_policy.update_policy(store, version=1, days=30)
    preview = client.post(PREVIEW).json()
    args = {k: preview[k] for k in ("version", "cutoff", "batch_token")} | {
        "confirm": True
    }
    with store.write() as conn:
        raw = conn.scalar(
            select(entries.c.payload).where(
                entries.c.observation_id == owner["id"], entries.c.ordinal == 3
            )
        )
        replacement = raw.replace(b'"ticketing_minutes":1', b'"ticketing_minutes":2')
        assert replacement != raw and len(replacement) == len(raw)
        conn.execute(
            entries.update()
            .where(entries.c.observation_id == owner["id"], entries.c.ordinal == 3)
            .values(payload=replacement)
        )
    before = stored(store)
    response = client.post(PRUNE, json=args)
    error(response, 409)
    assert response.json()["error"]["code"] == "retention_conflict"
    assert stored(store) == before


def test_damaged_policy_is_blocked_on_all_routes(client, ready):
    store = ready[0]
    client.app.state.monitor = store
    args = test_catalog_retention.approve(store) | {"confirm": True}
    before = stored(store)
    for damage in (
        "UPDATE catalog_policy SET days='private'",
        "UPDATE catalog_policy SET days=30, version=0",
        "DELETE FROM catalog_policy",
    ):
        with store.write() as conn:
            conn.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
            conn.exec_driver_sql(damage)
        for response in (
            client.get(PATH),
            client.put(PATH, json=dict(version=2, days=7)),
            client.post(PREVIEW),
            client.post(PRUNE, json=args),
        ):
            error(response, 503)
            payload = response.json()["error"]
            assert payload["code"] == "catalog_retention_blocked"
            assert "invalid_catalog_policy" in payload["message"]
            assert "private" not in response.text
        assert stored(store) == before


def test_busy_writer_stops_prune_and_allows_fresh_preview(client, ready, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return test_catalog_retention.LATER.astimezone(tz)

    monkeypatch.setattr(api, "datetime", Clock)
    store = ready[0]
    client.app.state.monitor = store
    args = test_catalog_retention.approve(store) | {"confirm": True}
    before = stored(store)

    def short_timeout(db, record):
        db.execute("PRAGMA busy_timeout=0")

    event.listen(store.engine, "connect", short_timeout)
    try:
        with store.write():
            for response in (
                client.put(PATH, json=dict(version=2, days=7)),
                client.post(PRUNE, json=args),
            ):
                error(response, 503)
                payload = response.json()["error"]
                assert payload["code"] == "catalog_retention_busy"
                assert "部分完成" in payload["message"]
                assert "稍後" in payload["message"] and "重新預覽" in payload["message"]
                assert "請勿重試" not in payload["message"]
    finally:
        event.remove(store.engine, "connect", short_timeout)
    assert stored(store) == before
    assert client.post(PREVIEW).json()["batch_catalogs"] == 1


def test_unreadable_schema_and_queue_are_blocked(client, ready, monkeypatch):
    store = ready[0]
    client.app.state.monitor = store
    args = test_catalog_retention.approve(store) | {"confirm": True}
    before = stored(store)

    def unreadable_name(conn):
        conn.exec_driver_sql("SELECT CAST(x'ff' AS TEXT)").first()

    def blocked(reason):
        for response in (client.post(PREVIEW), client.post(PRUNE, json=args)):
            error(response, 503)
            payload = response.json()["error"]
            assert payload["code"] == "catalog_retention_blocked"
            assert reason in payload["message"]
        assert stored(store) == before

    with monkeypatch.context() as change:
        change.setattr(api.catalog_retention, "_check_retention_schema", unreadable_name)
        blocked("unreadable_catalog_row")
    (store.path.parent / ".enrichment-jobs.json").write_bytes(b"not JSON")
    blocked("unreadable_manual_queue")


def test_candidate_read_failures_distinguish_locks_from_storage_faults(client, ready, monkeypatch):
    import sqlite3
    from sqlalchemy.exc import OperationalError

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return test_catalog_retention.LATER.astimezone(tz)

    monkeypatch.setattr(api, "datetime", Clock)
    store = ready[0]
    client.app.state.monitor = store
    args = test_catalog_retention.approve(store) | {"confirm": True}
    before = stored(store)

    def temporary_failure(*args):
        exc = sqlite3.OperationalError("private")
        exc.sqlite_errorcode = code
        raise OperationalError("private", (), exc)

    monkeypatch.setattr(api.catalog_retention, "_validate_batch_item", temporary_failure)
    for code, expected in (
        (sqlite3.SQLITE_LOCKED, "catalog_retention_busy"),
        (sqlite3.SQLITE_BUSY_SNAPSHOT, "catalog_retention_busy"),
        (sqlite3.SQLITE_IOERR_READ, "catalog_retention_storage"),
        (sqlite3.SQLITE_FULL, "catalog_retention_storage"),
    ):
        for response in (client.post(PREVIEW), client.post(PRUNE, json=args)):
            error(response, 503)
            assert response.json()["error"]["code"] == expected
            assert "private" not in response.text
        assert stored(store) == before
