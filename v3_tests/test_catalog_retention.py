"""Only synthetic, temporary observations are used for destructive tests."""

from datetime import timedelta
import json
import sqlite3

import pytest
from sqlalchemy import func, select

from backend import catalog_retention as retention, enrichment_jobs
from backend.catalog import validate_observation_catalog
from backend.catalog_policy import update_policy
from backend.catalog_read import _index_matches
from backend.contracts import TaskSpec
from backend.database import Conflict, utc
from backend.schema import (
    deliveries,
    fare_catalog_entries as entries,
    notification_events,
    pending_evaluations,
)
from v3_tests import test_catalog_store
from v3_tests.test_catalog_store import catalog, offer, stored
from v3_tests.test_catalog_migration import history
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
    assert retention.preview(store, LATER)["not_eligible_catalogs"] == 1
    update_policy(store, version=1, days=30)
    not_due = retention.preview(store, LATER)
    assert not_due["eligible_catalogs"] == 0
    assert not_due["not_eligible_catalogs"] == 1
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    stale = retention.preview(store, LATER)
    assert stale["not_eligible_catalogs"] == 1
    store.evaluation_complete(run)
    boundary = retention.preview(store, NOW + timedelta(days=30))
    assert boundary["eligible_catalogs"] == 0
    assert boundary["not_eligible_catalogs"] == 1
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


@pytest.mark.parametrize("damage", ["noncanonical", "non_top_three_duplicate"])
def test_retention_rejects_noncanonical_or_late_duplicate_without_deleting(damage, tmp_path):
    store = history(tmp_path / "monitor.sqlite3")
    with store.engine.connect() as conn:
        key = conn.exec_driver_sql("SELECT id FROM monitor_tasks").scalar_one()
    update_policy(store, version=1, days=30)
    plan = retention.preview(store, LATER)
    args = {k: plan[k] for k in ("version", "cutoff", "batch_token")}
    before_header, before_entries = stored(store)

    with store.write() as conn:
        if damage == "noncanonical":
            payload = conn.exec_driver_sql(
                "SELECT payload FROM fare_catalog_entries WHERE ordinal=3"
            ).scalar_one()
            replacement = payload + b" "
            conn.exec_driver_sql(
                "UPDATE fare_catalog_entries SET payload=? WHERE ordinal=3",
                (replacement,),
            )
            conn.exec_driver_sql(
                "UPDATE fare_catalogs SET detail_bytes=detail_bytes+1"
            )
        else:
            first = conn.exec_driver_sql(
                "SELECT payload, price_minor, kind FROM fare_catalog_entries WHERE ordinal=0"
            ).one()
            conn.exec_driver_sql(
                "UPDATE fare_catalog_entries SET payload=?, price_minor=?, kind=? "
                "WHERE ordinal=3",
                tuple(first),
            )
            conn.exec_driver_sql(
                "UPDATE fare_catalogs SET detail_bytes=(SELECT sum(length(payload)) "
                "FROM fare_catalog_entries)"
            )
    damaged_snapshot = stored(store)
    damaged_summary = store.list_prices(key)
    if damage == "non_top_three_duplicate":
        observation_id = damaged_snapshot[0][0]["observation_id"]
        with store.engine.connect() as conn:
            # Every duplicate agrees with its narrow index columns, so the old
            # aggregate/index gate passes; the old validator then deduplicates
            # this list to three offers and accepts the first-three summary.
            assert conn.scalar(
                select(func.min(_index_matches("Ct"))).where(
                    entries.c.observation_id == observation_id
                )
            ) == 1
        spec = TaskSpec.model_validate(store.get_task(key)["spec"])
        summary = damaged_summary[0]
        legacy_accepted = validate_observation_catalog(
            dict(
                offers=[json.loads(row["payload"]) for row in damaged_snapshot[1]],
                truncated=False,
            ),
            "Ct",
            spec,
            summary["departure_date"],
            {
                spec.fare_scope: {
                    key: summary[key]
                    for key in ("status", "complete", "price_minor", "offers", "flight")
                }
            },
        )
        assert len(legacy_accepted["offers"]) == 3

    with pytest.raises(ValueError, match="damaged"):
        retention.preview(store, LATER)
    with pytest.raises(ValueError, match="damaged"):
        retention.prune(store, LATER, **args)
    assert damaged_snapshot != (before_header, before_entries)
    assert stored(store) == damaged_snapshot
    assert store.list_prices(key) == damaged_summary


def test_empty_catalog_is_counted_as_not_eligible(dedicated):
    store, _, run = dedicated
    store.record_price(run, DAY, "Ct", NOW, "sold_out", catalog=catalog())
    store.finish(run, "partial", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)

    plan = retention.preview(store, LATER)
    assert plan["eligible_catalogs"] == 0
    assert plan["not_eligible_catalogs"] == 1


def test_pending_event_with_orphan_run_still_protects_its_task(ready):
    store, key, run = ready
    with store.write() as conn:
        conn.execute(
            notification_events.insert().values(
                id="orphan-run-event", task_id=key, run_id=run, rule="summary",
                dedupe_key="orphan-run", payload={}, created_at=utc(NOW),
            )
        )
        conn.execute(
            deliveries.insert().values(
                id="orphan-run-delivery", event_id="orphan-run-event", channel="test",
                status="pending", updated_at=utc(NOW),
            )
        )
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE notification_events SET run_id='missing-run' WHERE id=?",
            ("orphan-run-event",),
        )

    plan = retention.preview(store, LATER)
    assert plan["eligible_catalogs"] == 0
    assert plan["not_eligible_catalogs"] == 1


def test_pending_event_protects_both_event_task_and_run_owner(ready):
    from backend.contracts import TaskSpec

    store, event_task, _ = ready
    owner_task = store.create_task(
        TaskSpec.model_validate(store.get_task(event_task)["spec"]).model_copy(
            update={"name": "second"}
        ),
        NOW,
    )["id"]
    store.enqueue(owner_task, NOW)
    owner_run = store.claim(NOW)["id"]
    owner_records = (store, owner_task, owner_run)
    record(owner_records, catalog=catalog(*others(383400)["all"]["offers"]))
    store.finish(owner_run, "succeeded", NOW, completed=1, requests=1)
    store.evaluation_complete(owner_run)

    with store.write() as conn:
        conn.execute(
            notification_events.insert().values(
                id="mismatched-owner-event", task_id=event_task, run_id=owner_run,
                rule="summary", dedupe_key="mismatched-owner", payload={},
                created_at=utc(NOW),
            )
        )
        conn.execute(
            deliveries.insert().values(
                id="mismatched-owner-delivery", event_id="mismatched-owner-event",
                channel="test", status="pending", updated_at=utc(NOW),
            )
        )

    plan = retention.preview(store, LATER)
    assert plan["eligible_catalogs"] == 0
    assert plan["not_eligible_catalogs"] == 2


def test_pending_delivery_without_event_mapping_blocks_preview(ready):
    store, key, run = ready
    args = approve(store)
    with store.write() as conn:
        conn.execute(
            notification_events.insert().values(
                id="orphan-delivery-event", task_id=key, run_id=run, rule="summary",
                dedupe_key="orphan-delivery", payload={}, created_at=utc(NOW),
            )
        )
        conn.execute(
            deliveries.insert().values(
                id="orphan-delivery", event_id="orphan-delivery-event", channel="test",
                status="pending", updated_at=utc(NOW),
            )
        )
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE deliveries SET event_id='missing-event' WHERE id=?",
            ("orphan-delivery",),
        )
    before = stored(store)
    summary = store.list_prices(key)

    with pytest.raises(ValueError, match="unmapped pending delivery"):
        retention.preview(store, LATER)
    with pytest.raises(ValueError, match="unmapped pending delivery"):
        retention.prune(store, LATER, **args)
    assert stored(store) == before
    assert store.list_prices(key) == summary


def test_pending_notification_with_both_orphaned_owners_blocks_preview_and_prune(ready):
    store, key, run = ready
    args = approve(store)
    with store.write() as conn:
        conn.execute(
            notification_events.insert().values(
                id="ownerless-event", task_id=key, run_id=run, rule="summary",
                dedupe_key="ownerless-event", payload={}, created_at=utc(NOW),
            )
        )
        conn.execute(
            deliveries.insert().values(
                id="ownerless-delivery", event_id="ownerless-event", channel="test",
                status="pending", updated_at=utc(NOW),
            )
        )
    with sqlite3.connect(store.path) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "UPDATE notification_events SET task_id='missing-task', run_id='missing-run' "
            "WHERE id=?",
            ("ownerless-event",),
        )
    before = stored(store)
    summary = store.list_prices(key)

    with pytest.raises(ValueError, match="unowned pending notification"):
        retention.preview(store, LATER)
    with pytest.raises(ValueError, match="unowned pending notification"):
        retention.prune(store, LATER, **args)
    assert stored(store) == before
    assert store.list_prices(key) == summary


def test_pending_evaluation_with_orphaned_run_blocks_preview_and_prune(ready):
    store, key, _ = ready
    args = approve(store)
    with sqlite3.connect(store.path) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO pending_evaluations(run_id) VALUES (?)", ("missing-run",)
        )
    before = stored(store)
    summary = store.list_prices(key)

    with pytest.raises(ValueError, match="unowned pending evaluation"):
        retention.preview(store, LATER)
    with pytest.raises(ValueError, match="unowned pending evaluation"):
        retention.prune(store, LATER, **args)
    assert stored(store) == before
    assert store.list_prices(key) == summary


def test_pending_evaluation_for_real_run_protects_catalog_and_invalidates_token(ready):
    store, key, run = ready
    args = approve(store)
    with store.write() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        conn.execute(pending_evaluations.insert().values(run_id=run))
    before = stored(store)
    summary = store.list_prices(key)

    fresh = retention.preview(store, LATER)
    assert fresh["eligible_catalogs"] == 0
    assert fresh["not_eligible_catalogs"] == 1
    with pytest.raises(Conflict):
        retention.prune(store, LATER, **args)
    assert stored(store) == before
    assert store.list_prices(key) == summary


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


def test_dedicated_truncated_cutoff_rejects_wrong_source_summary(dedicated):
    store, _, run = dedicated
    candidates = [offer(100, ticketing_minutes=minute) for minute in range(1, 501)]
    owner = store.record_price(
        run, DAY, "Ct", NOW, "price", 100, complete=False, offers=candidates[:3],
        catalog=catalog(*candidates, truncated=True),
    )
    store.finish(run, "partial", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET offers=? WHERE id=?",
            (
                json.dumps(
                    [dict(item, source="EzTravel") for item in candidates[:3]],
                    separators=(",", ":"),
                ).encode(),
                owner["id"],
            ),
        )

    with pytest.raises(ValueError, match="damaged"):
        retention.preview(store, LATER)


def test_equal_byte_valid_payload_replacement_invalidates_batch_token(dedicated):
    store, _, run = dedicated
    items = [offer(100 + n, ticketing_minutes=1) for n in range(4)]
    owner = store.record_price(
        run, DAY, "Ct", NOW, "price", 100, offers=items[:3], catalog=catalog(*items)
    )
    store.finish(run, "partial", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    args = approve(store)

    with store.write() as conn:
        raw = conn.exec_driver_sql(
            "SELECT payload FROM fare_catalog_entries WHERE observation_id=? AND ordinal=3",
            (owner["id"],),
        ).scalar_one()
        replacement = raw.replace(b'"ticketing_minutes":1', b'"ticketing_minutes":2')
        assert replacement != raw and len(replacement) == len(raw)
        conn.exec_driver_sql(
            "UPDATE fare_catalog_entries SET payload=? WHERE observation_id=? AND ordinal=3",
            (replacement, owner["id"]),
        )
    before = stored(store)
    with pytest.raises(Conflict):
        retention.prune(store, LATER, **args)
    assert stored(store) == before
    fresh = approve(store)
    assert fresh["batch_token"] != args["batch_token"]
    assert retention.prune(store, LATER, **fresh)["pruned_catalogs"] == 1


def test_dedicated_truncated_cutoff_rejects_corrupt_summary_itinerary(dedicated):
    from backend.catalog import _json

    store, _, run = dedicated
    candidates = [
        offer(100, ticketing_minutes=minute, itinerary=classify(via()))
        for minute in range(100, 600)
    ]
    # Keep summary offer sorting strictly after the 500th catalog entry so
    # _check_ranking's cutoff bypass would skip identity matching.
    summary_offer = offer(
        100,
        ticketing_minutes=999,
        itinerary=classify(via()),
    )
    assert _json(summary_offer) > _json(candidates[-1])
    owner = store.record_price(
        run,
        DAY,
        "Ct",
        NOW,
        "price",
        100,
        complete=False,
        offers=[summary_offer],
        catalog=catalog(*candidates, truncated=True),
    )
    store.finish(run, "partial", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    corrupt = dict(summary_offer)
    corrupt["itinerary"] = dict(
        kind="connecting",
        legs=[
            dict(leg, departure_city="KUL", departure_airport="KUL")
            if idx == 0
            else leg
            for idx, leg in enumerate(summary_offer["itinerary"]["legs"])
        ],
    )
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET offers=? WHERE id=?",
            (json.dumps([corrupt], separators=(",", ":")).encode(), owner["id"]),
        )
    before = stored(store)
    with pytest.raises(retention.RetentionBlocked) as exc_info:
        retention.preview(store, LATER)
    assert exc_info.value.reason == "damaged_catalog_batch"
    assert exc_info.value.observation_id == owner["id"]
    assert stored(store) == before


@pytest.mark.parametrize("tamper", ["complete", "scope_gap_with_reason", "corrupt_diagnostic_blob", "null_diagnostic_json"])
def test_paginated_coverage_blocks_tampered_complete_or_scope_gap(active, tamper):
    store, _, run = active
    direct = others(383400)["all"]["offers"][1]
    price = direct["price_minor"]
    candidates = [dict(direct, ticketing_minutes=minute) for minute in range(1, 501)]
    coverage = {
        "all": dict(
            routes=500, offers=500, affected_routes=0, affected_offers=0,
            issues={"truncated": 1},
        ),
        "direct": dict(
            routes=500, offers=500, affected_routes=0, affected_offers=0,
            issues={"truncated": 1},
        ),
        "connecting": dict(
            routes=0, offers=0, affected_routes=0, affected_offers=0,
            issues={"truncated": 1},
        ),
    }
    siblings = {
        "all": dict(status="price", complete=False, price_minor=price, offers=candidates[:3]),
        "connecting": dict(status="error", complete=False),
    }
    owner = store.record_price(
        run,
        DAY,
        "Ct",
        NOW,
        "price",
        price,
        complete=False,
        offers=candidates[:3],
        diagnostic=dict(cached=False, reason="invalid_response", coverage=coverage),
        other_scopes=siblings,
        catalog=catalog(*candidates, truncated=True),
    )
    store.finish(run, "partial", NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    args = approve(store)
    with store.write() as conn:
        if tamper == "complete":
            conn.exec_driver_sql(
                "UPDATE price_observations SET complete=1 WHERE id=?",
                (owner["id"],),
            )
        elif tamper == "corrupt_diagnostic_blob":
            conn.exec_driver_sql(
                "UPDATE price_observations SET complete=1, diagnostic=x'ff' WHERE id=?",
                (owner["id"],),
            )
        elif tamper == "null_diagnostic_json":
            conn.exec_driver_sql(
                "UPDATE price_observations SET complete=1, diagnostic='null' WHERE id=?",
                (owner["id"],),
            )
        else:
            conn.exec_driver_sql(
                "UPDATE price_observations SET status='scope_gap', price_minor=NULL, "
                "offers=NULL, flight=NULL WHERE id=?",
                (owner["id"],),
            )
    before = stored(store)
    for fn in (
        lambda: retention.preview(store, LATER),
        lambda: retention.prune(store, LATER, **args),
    ):
        with pytest.raises(retention.RetentionBlocked) as exc_info:
            fn()
        assert exc_info.value.reason == "damaged_catalog_batch"
        assert exc_info.value.observation_id == owner["id"]
    assert stored(store) == before


@pytest.mark.parametrize("target", ["run_snapshot", "obs_source"])
def test_invalid_utf8_in_retention_maps_to_blocked(ready, target):
    store, _, run = ready
    args = approve(store)
    with store.write() as conn:
        if target == "run_snapshot":
            conn.exec_driver_sql(
                "UPDATE runs SET snapshot=CAST(x'ff' AS TEXT) WHERE id=?", (run,)
            )
        else:
            conn.exec_driver_sql(
                "UPDATE price_observations SET source=CAST(x'ff' AS TEXT) WHERE selected=1"
            )
    before = stored(store)
    for fn in (
        lambda: retention.preview(store, LATER),
        lambda: retention.prune(store, LATER, **args),
    ):
        with pytest.raises(retention.RetentionBlocked) as exc_info:
            fn()
        assert exc_info.value.reason in ("damaged_catalog_batch", "unreadable_catalog_row")
    assert stored(store) == before
