"""Only synthetic, temporary observations are used for destructive tests."""

from datetime import timedelta

import pytest

from backend import catalog_retention as retention, enrichment_jobs
from backend.catalog_policy import update_policy
from backend.database import Conflict, utc
from backend.schema import deliveries, notification_events
from v3_tests import test_catalog_store
from v3_tests.test_catalog_store import catalog, offer, stored
from v3_tests.test_itinerary import classify, via
from v3_tests.test_scope_record import NOW, DAY, record, others

active = test_catalog_store.active
dedicated = test_catalog_store.dedicated
LATER = NOW + timedelta(days=31)


@pytest.fixture
def ready(active):
    store, _, run = active
    record(active, catalog=catalog(*others(383400)["all"]["offers"]))
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    return active


def approve(store):
    plan = retention.preview(store, LATER)
    assert plan["batch_catalogs"] == plan["eligible_catalogs"] == 1
    return {k: plan[k] for k in ("version", "cutoff", "batch_token")}


def test_disabled_pending_and_cutoff(active):
    store, _, run = active
    record(active, catalog=catalog(*others(383400)["all"]["offers"]))
    assert retention.preview(store, LATER)["days"] is None
    update_policy(store, version=1, days=30)
    assert retention.preview(store, LATER)["eligible_catalogs"] == 0
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    stale = retention.preview(store, LATER)
    assert stale["protected_catalogs"] == 1
    store.evaluation_complete(run)
    assert retention.preview(store, NOW + timedelta(days=30))["eligible_catalogs"] == 0
    args = approve(store)
    with pytest.raises(Conflict):
        retention.prune(store, LATER, **(args | dict(batch_token=stale["batch_token"])))
    with pytest.raises(ValueError):
        retention.prune(store, NOW, **args)
    update_policy(store, version=2, days=None)
    with pytest.raises(Conflict):
        retention.prune(store, LATER, **args)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE runs SET finished_at='invalid'",
        "UPDATE runs SET status='unknown'",
        "UPDATE price_observations SET observed_at='broken'",
    ],
)
def test_ineligible_owner(ready, sql):
    store, _, _ = ready
    args = approve(store)
    with store.write() as conn:
        conn.exec_driver_sql(sql)
    assert retention.preview(store, LATER)["eligible_catalogs"] == 0
    with pytest.raises(Conflict):
        retention.prune(store, LATER, **args)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE price_observations SET price_minor=price_minor+1 WHERE scope='all'",
        "UPDATE price_observations SET price_minor=price_minor+1 WHERE selected=1",
        "UPDATE price_observations SET offers=x'ff' WHERE selected=1",
        "UPDATE price_observations SET offers=NULL WHERE selected=1",
        "DELETE FROM price_observations WHERE scope='all'",
        "DELETE FROM price_observations WHERE scope='connecting'",
        "UPDATE price_observations SET observed_at='broken' WHERE scope='all'",
        "UPDATE price_observations SET status='sold_out', price_minor=NULL WHERE scope='all'",
        "UPDATE fare_catalogs SET detail_bytes=1",
        "UPDATE fare_catalog_entries SET payload=x'ff'",
        "DELETE FROM fare_catalog_entries WHERE ordinal=0",
    ],
)
def test_damage_is_protected(ready, sql):
    store, _, _ = ready
    args = approve(store)
    with store.write() as conn:
        conn.exec_driver_sql(sql)
    before = stored(store)
    with pytest.raises(ValueError, match="damaged"):
        retention.preview(store, LATER)
    with pytest.raises(ValueError, match="damaged"):
        retention.prune(store, LATER, **args)
    assert stored(store) == before


@pytest.mark.parametrize("kind", ["manual", "pending", "retry"])
def test_pending_after_preview(ready, kind):
    store, key, run = ready
    args = approve(store)
    if kind == "manual":
        enrichment_jobs.enqueue(store.path.parent, key, run, DAY, 1, LATER)
    else:
        with store.write() as conn:
            conn.execute(
                notification_events.insert().values(
                    id="alert",
                    task_id=key,
                    run_id=run,
                    rule="summary",
                    dedupe_key="test",
                    payload={},
                    created_at=utc(NOW),
                )
            )
            conn.execute(
                deliveries.insert().values(
                    id="delivery",
                    event_id="alert",
                    channel="test",
                    status=kind,
                    updated_at=utc(NOW),
                )
            )
    with pytest.raises(Conflict):
        retention.prune(store, LATER, **args)
    assert len(stored(store)[1]) == 2


def test_schema_guard(ready):
    store, _, _ = ready
    args = approve(store)
    with store.write() as conn:
        conn.exec_driver_sql("""
            CREATE TRIGGER unexpected AFTER UPDATE ON fare_catalogs
            BEGIN DELETE FROM price_observations; END
        """)
    with pytest.raises(ValueError, match="trigger"):
        retention.prune(store, LATER, **args)


def test_revalidate_during_write(ready, monkeypatch):
    store, _, run = ready
    args = approve(store)
    original = retention._manual
    calls = 0

    def race(*params, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            with store.write() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO pending_evaluations VALUES (?)", (run,)
                )
        return original(*params, **kwargs)

    monkeypatch.setattr(retention, "_manual", race)
    with pytest.raises(Conflict):
        retention.prune(store, LATER, **args)
    assert len(stored(store)[1]) == 2


def test_preserve_summary_and_original_header(ready):
    store, key, _ = ready
    before = store.list_prices(key)
    header, rows = stored(store)
    result = retention.prune(store, LATER, **approve(store))
    assert result == dict(
        pruned_catalogs=1,
        pruned_offers=2,
        pruned_bytes=sum(len(row["payload"]) for row in rows),
    )
    assert stored(store) == ([dict(header[0], pruned=True)], [])
    assert store.list_prices(key) == before
    assert retention.preview(store, LATER)["eligible_catalogs"] == 0


def test_interrupted_before_header_mark_rolls_back(ready):
    from sqlalchemy import event

    store, _, _ = ready
    before = stored(store)

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        if statement.strip().startswith("UPDATE fare_catalogs"):
            raise InterruptedError()

    event.listen(store.engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(InterruptedError):
            retention.prune(store, LATER, **approve(store))
    finally:
        event.remove(store.engine, "before_cursor_execute", interrupt)
    assert stored(store) == before


@pytest.mark.parametrize("existing", [False, True])
def test_queue_locked_through_commit_without_rewriting(ready, existing):
    import fcntl
    from sqlalchemy import event

    store, key, run = ready
    path = store.path.parent / ".enrichment-jobs.json"
    lock = path.with_suffix(".json.lock")
    if existing:
        enrichment_jobs.enqueue(store.path.parent, key, run, DAY, 1, NOW)
    before = path.read_bytes() if existing else None
    args = approve(store)
    checked = []

    def verify_lock(conn):
        with lock.open("rb") as fd, pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked.append(True)

    event.listen(store.engine, "commit", verify_lock)
    try:
        retention.prune(store, LATER, **args)
    finally:
        event.remove(store.engine, "commit", verify_lock)
    assert checked == [True]
    assert (path.read_bytes() if path.exists() else None) == before
    with lock.open("rb") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_enriched_selected_summary_survives(active):
    store, key, run = active
    row = record(active, catalog=catalog(*others(383400)["all"]["offers"]))
    store.enrich_offers(run, DAY, "Ct", [dict(row["offers"][0], baggage_kg=20)])
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    retention.prune(store, LATER, **approve(store))
    assert store.list_prices(key)[0]["offers"][0]["baggage_kg"] == 20


def test_dedicated_enrichment_preserves_catalog_validation(dedicated):
    store, _, run = dedicated
    summary = offer(100)
    store.record_price(
        run,
        DAY,
        "Ct",
        NOW,
        "price",
        100,
        offers=[summary],
        catalog=catalog(dict(summary, itinerary=classify(via()))),
    )
    other = dict(summary, source="EzTravel")
    store.record_price(run, DAY, "EzTravel", NOW, "price", 100, catalog=catalog(other))
    store.finish(run, "succeeded", NOW, completed=2, requests=2)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    assert retention.preview(store, LATER)["eligible_catalogs"] == 2
    store.enrich_offers_batch(
        run, DAY, {"Ct": [dict(summary, condition_status="matched")]}, deferred="manual"
    )
    plan = retention.preview(store, LATER)
    assert plan["eligible_catalogs"] == 2
    with store.write() as conn:
        conn.exec_driver_sql(
            """UPDATE price_observations SET flight='{"number":"AB123"}' WHERE source='Ct'"""
        )
    with pytest.raises(ValueError, match="damaged"):
        retention.preview(store, LATER)
    with pytest.raises(ValueError, match="damaged"):
        retention.prune(
            store, LATER, **{k: plan[k] for k in ("version", "cutoff", "batch_token")}
        )
