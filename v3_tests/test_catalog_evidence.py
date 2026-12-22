"""Only temporary, synthetic catalogs and summaries are used here."""

import json

from alembic import command
from alembic.config import Config
import pytest

from backend import catalog_retention as retention
from backend.catalog import _json
from backend.catalog_policy import update_policy
from backend.database import MIGRATIONS, migrate
from backend.maintenance import backup_database, restore_database
from backend.store import Store
from v3_tests import test_catalog_store
from v3_tests.test_catalog_retention import LATER, approve
from v3_tests.test_catalog_store import catalog, offer, stored
from v3_tests.test_itinerary import classify, nonstop
from v3_tests.test_scope_record import DAY, NOW

active = test_catalog_store.active
dedicated = test_catalog_store.dedicated


def tied_quotes():
    route = classify([nonstop()])
    return sorted(
        (offer(100, itinerary=route, ticketing_minutes=i) for i in range(1, 502)),
        key=_json,
    )


def finish(store, run, status="succeeded"):
    store.finish(run, status, NOW, completed=1, requests=1)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)


def record_shared(active, *, damaged_quote=False, capped=False):
    store, _, run = active
    quotes = tied_quotes() if capped else tied_quotes()[:3]
    summary = [quotes[-1], *quotes[:2]]
    bad = int(damaged_quote)
    counts = dict(
        routes=1,
        offers=len(quotes) + bad,
        affected_routes=bad,
        affected_offers=bad,
        issues={"price": 1} if bad else {},
    )
    coverage = dict(
        all=counts,
        direct=counts,
        connecting=dict(
            routes=0,
            offers=0,
            affected_routes=0,
            affected_offers=0,
            issues={"scope_gap": 1},
        ),
    )
    projection = dict(status="price", price_minor=100, complete=not bad, offers=summary)
    store.record_price(
        run,
        DAY,
        "Ct",
        NOW,
        **projection,
        diagnostic=dict(cached=False, coverage=coverage),
        other_scopes={
            "all": projection,
            "connecting": dict(status="scope_gap", complete=False),
        },
        catalog=catalog(*quotes[:500], truncated=capped),
    )
    return summary


@pytest.mark.parametrize("legacy", [False, True])
def test_enriched_tie_outside_cap_does_not_block_pruning(active, legacy):
    store, key, run = active
    summary = record_shared(active, capped=True)
    first = summary[0]
    assert first["ticketing_minutes"] == 9
    enriched = [dict(first, baggage_kg=20), *summary[1:]]
    cutoff = stored(store)[1][-1]["payload"].decode()
    assert _json(enriched[0]) < cutoff < _json(first)
    store.enrich_offers(run, DAY, "Ct", enriched)
    finish(store, run)
    if legacy:
        # An already enriched 0014 row retains its original sibling ranking.
        with store.write() as conn:
            conn.exec_driver_sql("UPDATE fare_catalogs SET summary_proof=NULL")
    before = store.list_prices(key)
    assert before[0]["offers"] == enriched
    assert retention.prune(store, LATER, **approve(store))["pruned_offers"] == 500
    assert not stored(store)[1]
    assert store.list_prices(key) == before


@pytest.mark.parametrize("damage", ["complete", "sibling_coverage", "ranking"])
def test_damaged_shared_evidence_blocks_preview_and_prune(active, damage):
    store, _, run = active
    summary = record_shared(active, damaged_quote=True)
    finish(store, run, "partial")
    args = approve(store)
    with store.write() as conn:
        if damage == "complete":
            conn.exec_driver_sql(
                "UPDATE price_observations SET complete=1 WHERE selected=1"
            )
        elif damage == "sibling_coverage":
            conn.exec_driver_sql(
                "UPDATE price_observations SET diagnostic=NULL WHERE scope='all'"
            )
        else:
            conn.exec_driver_sql(
                "UPDATE price_observations SET offers=? WHERE scope='all'",
                (json.dumps(summary[::-1]).encode(),),
            )
    before = stored(store)
    query = "SELECT * FROM price_observations ORDER BY id"
    with store.engine.connect() as conn:
        damaged = conn.exec_driver_sql(query).all()
    with pytest.raises(retention.RetentionBlocked):
        retention.preview(store, LATER)
    with pytest.raises(retention.RetentionBlocked):
        retention.prune(store, LATER, **args)
    assert stored(store) == before
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql(query).all() == damaged


def downgrade_0014(store):
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0014")


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM catalog_policy",
        "INSERT INTO catalog_policy VALUES (2,1,NULL)",
        "UPDATE catalog_policy SET version=2",
    ],
)
def test_downgrade_requires_intact_default_policy(active, damage):
    store, _, _ = active
    with store.write() as conn:
        conn.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
        conn.exec_driver_sql(damage)
    with pytest.raises(RuntimeError, match="catalog policy"):
        downgrade_0014(store)
    assert store.schema_ready()


def test_dedicated_tie_after_migration_and_manual_enrichment(dedicated, tmp_path):
    store, key, run = dedicated
    quotes = tied_quotes()
    summary = [quotes[-1], *quotes[:2]]
    store.record_price(
        run,
        DAY,
        "Ct",
        NOW,
        "price",
        100,
        offers=summary,
        catalog=catalog(*quotes[:500], truncated=True),
    )
    store.record_price(run, DAY, "EzTravel", NOW, "price", 100)
    store.finish(run, "succeeded", NOW, completed=2, requests=2)
    store.evaluation_complete(run)
    with pytest.raises(RuntimeError, match="summary evidence"):
        downgrade_0014(store)
    # Simulate the exact pre-proof schema with a populated catalog.
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE fare_catalogs SET summary_proof=NULL")
    downgrade_0014(store)
    backup_database(store.path, tmp_path / "backup")
    copy = tmp_path / "copy"
    restore_database(tmp_path / "backup", copy)
    migrate(copy)
    restored = Store(copy)
    assert restored.schema_ready()
    assert stored(restored)[0][0]["summary_proof"] is None
    assert retention.preview(restored, LATER)["days"] is None
    enriched = [dict(summary[0], baggage_kg=20), *summary[1:]]
    restored.enrich_offers(run, DAY, "Ct", enriched, deferred="manual")
    assert stored(restored)[0][0]["summary_proof"]
    update_policy(restored, version=1, days=30)
    assert retention.prune(restored, LATER, **approve(restored))["pruned_offers"] == 500
    assert restored.list_prices(key, source="Ct")[0]["offers"] == enriched


def test_original_conditions_are_not_discarded_as_enrichment(dedicated):
    store, _, run = dedicated
    original = offer(100, refundable=True)
    store.record_price(
        run,
        DAY,
        "Ct",
        NOW,
        "price",
        100,
        offers=[original],
        catalog=catalog(original, dict(original, refundable=False)),
    )
    finish(store, run, "partial")
    args = approve(store)
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET offers=? WHERE selected=1",
            (json.dumps([dict(original, refundable=False)]).encode(),),
        )
    before = stored(store)
    with pytest.raises(retention.RetentionBlocked):
        retention.prune(store, LATER, **args)
    assert stored(store) == before


def test_legacy_tie_without_immutable_evidence_does_not_block_other_catalogs(dedicated):
    store, key, run = dedicated
    quotes = tied_quotes()
    summary = [quotes[-1], *quotes[:2]]
    owner = store.record_price(
        run,
        DAY,
        "Ct",
        NOW,
        "price",
        100,
        offers=summary,
        catalog=catalog(*quotes[:500], truncated=True),
    )
    other = dict(offer(120), source="EzTravel")
    store.record_price(
        run, DAY, "EzTravel", NOW, "price", 120, offers=[other], catalog=catalog(other)
    )
    store.finish(run, "succeeded", NOW, completed=2, requests=2)
    store.evaluation_complete(run)
    update_policy(store, version=1, days=30)
    enriched = [dict(summary[0], baggage_kg=20), *summary[1:]]
    store.enrich_offers(run, DAY, "Ct", enriched, deferred="manual")
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE fare_catalogs SET summary_proof=NULL WHERE observation_id=?",
            (owner["id"],),
        )
    plan = retention.preview(store, LATER)
    assert plan["not_eligible_catalogs"] == plan["batch_catalogs"] == 1
    assert retention.prune(store, LATER, **approve(store))["pruned_offers"] == 1
    headers, entries = stored(store)
    assert [h["observation_id"] for h in headers if not h["pruned"]] == [owner["id"]]
    assert len(entries) == 500
    assert store.list_prices(key, source="Ct")[0]["offers"] == enriched
