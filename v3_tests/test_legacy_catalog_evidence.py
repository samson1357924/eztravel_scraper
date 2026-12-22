"""Synthetic 0014 rankings after legal enrichment, before summary proofs existed."""

import json

import pytest

from backend import catalog_retention as retention
from backend.catalog_policy import update_policy
from backend.database import migrate
from backend.observations import LEGACY_PROOF_PREFIX
from v3_tests import test_catalog_store
from v3_tests.test_catalog_evidence import downgrade_0014, tied_quotes
from v3_tests.test_catalog_retention import LATER
from v3_tests.test_catalog_store import catalog, offer, stored
from v3_tests.test_itinerary import classify, nonstop, via
from v3_tests.test_scope_record import DAY, NOW, others, record
from v3_tests.test_scoped_round import task_spec

active = test_catalog_store.active
dedicated = test_catalog_store.dedicated


def migrate_legacy(store):
    # Simulate the 0014 writer, which saved the same offers but no proof.
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE fare_catalogs SET summary_proof=NULL")
    downgrade_0014(store)
    migrate(store.path)


def prune(store, count):
    update_policy(store, version=1, days=30)
    plan = retention.preview(store, LATER)
    assert plan["batch_catalogs"] == count
    return retention.prune(store, LATER, **{
        key: plan[key] for key in ("version", "cutoff", "batch_token")
    })["pruned_offers"]


@pytest.mark.parametrize("bind_after_upgrade", [False, True])
def test_0014_enrichment_matches_fourth_quote_but_sibling_proves_rank(active, bind_after_upgrade):
    store, key, run = active
    original = [
        offer(100, itinerary=classify([nonstop()]), ticketing_minutes=n)
        for n in (100, 101, 102)
    ]
    fourth = dict(original[0], baggage_kg=20)
    projection = dict(status="price", price_minor=100, complete=True, offers=original)
    store.record_price(
        run, DAY, "Ct", NOW, **projection,
        other_scopes={
            "all": projection,
            "connecting": dict(status="scope_gap", complete=False),
        },
        catalog=catalog(*original, fourth),
    )
    enriched = [fourth, *original[1:]]
    store.enrich_offers(run, DAY, "Ct", enriched)
    if bind_after_upgrade:
        migrate_legacy(store)
        enriched = [dict(fourth, refundable=True), *original[1:]]
        store.enrich_offers(run, DAY, "Ct", enriched)
        assert stored(store)[0][0]["summary_proof"].startswith(LEGACY_PROOF_PREFIX)
    store.finish(run, "succeeded", NOW, completed=1)
    store.evaluation_complete(run)

    store.enqueue(key, NOW)
    other = store.claim(NOW)["id"]
    record((store, key, other), catalog=catalog(*others(383400)["all"]["offers"]))
    store.finish(other, "succeeded", NOW, completed=1)
    store.evaluation_complete(other)
    if not bind_after_upgrade:
        migrate_legacy(store)
    query = "SELECT * FROM price_observations ORDER BY id"
    with store.engine.connect() as conn:
        before = conn.exec_driver_sql(query).all()
    assert prune(store, 2) == 6
    assert not stored(store)[1]
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql(query).all() == before
        rows = conn.exec_driver_sql(
            "SELECT scope, offers FROM price_observations WHERE run_id=?", (run,)
        ).all()
    saved = {scope: json.loads(raw) for scope, raw in rows if raw}
    assert saved == {"direct": enriched, "all": original}


@pytest.mark.parametrize("scope", ["connecting", "all"])
def test_legacy_rank_is_relative_to_each_kind_and_preserves_existing_terms(scope):
    spec = task_spec(retain_connecting=True, connecting_only=scope == "connecting",
                     enrichment="always")
    direct = offer(100, itinerary=classify([nonstop()]))
    first = offer(100, itinerary=classify(via()), refundable=False)
    second = dict(first, ticketing_minutes=101)
    fourth = dict(second, baggage_kg=20)
    projections = {
        "direct": dict(complete=True, offers=[direct]),
        "all": dict(complete=True, offers=[first, direct, second]),
        "connecting": dict(complete=True, offers=[first, second]),
    }
    original = projections[scope]["offers"].copy()
    projections[scope]["offers"][-1] = fourth
    candidates = [first, direct, second, fourth]
    assert retention._legacy_offers(spec, projections, candidates, False) == (original, False)
    projections[scope]["offers"][-1] = dict(fourth, refundable=True)
    with pytest.raises(ValueError, match="original scope ranking"):
        retention._legacy_offers(spec, projections, candidates, False)


@pytest.mark.parametrize("case", ["distinct", "ambiguous", "capped"])
def test_unbound_ranks_need_one_distinct_assignment(dedicated, case):
    store, key, run = dedicated
    if case == "capped":
        quotes = tied_quotes()
        first = quotes[-1]
        enriched = dict(first, baggage_kg=20)
        # The true original falls outside the cap, yet a different quote
        # exactly matches the subsequently enriched summary.
        summary = [first, *quotes[:2]]
        value = catalog(enriched, *quotes[:499], truncated=True)
    else:
        first = offer(100)
        enriched = dict(first, baggage_kg=20)
        second = dict(first, refundable=True)
        summary = [first, second] if case == "distinct" else [first]
        value = catalog(first, second if case == "distinct" else enriched)
    owner = store.record_price(
        run, DAY, "Ct", NOW, "price", 100, offers=summary, catalog=value
    )
    other = dict(offer(120), source="EzTravel")
    store.record_price(
        run, DAY, "EzTravel", NOW, "price", 120, offers=[other], catalog=catalog(other)
    )
    store.finish(run, "succeeded", NOW, completed=2)
    store.evaluation_complete(run)
    updated = [enriched, *summary[1:]]
    store.enrich_offers(run, DAY, "Ct", updated, deferred="manual")
    migrate_legacy(store)
    if case == "distinct":
        assert prune(store, 2) == 3
        assert not stored(store)[1]
    else:
        assert prune(store, 1) == 1
        headers, entries = stored(store)
        assert [h["observation_id"] for h in headers if not h["pruned"]] == [owner["id"]]
        assert len(entries) == len(value["offers"])
    assert store.list_prices(key, source="Ct")[0]["offers"] == updated


def test_displaced_tie_can_enrich_into_the_pinned_first_rank(active):
    store, key, run = active
    displaced = offer(100, itinerary=classify([nonstop()]))
    pinned = dict(displaced, baggage_kg=20)
    connecting = [
        offer(100, itinerary=classify(via()), ticketing_minutes=n)
        for n in range(1, 500)
    ]
    price = dict(status="price", price_minor=100, complete=True)
    store.record_price(
        run, DAY, "Ct", NOW, **price, offers=[pinned, displaced],
        other_scopes={
            "all": dict(price, offers=[pinned, *connecting[:2]]),
            "connecting": dict(price, offers=connecting[:3]),
        },
        catalog=catalog(pinned, *connecting, truncated=True),
    )
    enriched = [dict(pinned, refundable=True), pinned]
    store.enrich_offers(run, DAY, "Ct", enriched)
    store.finish(run, "succeeded", NOW, completed=1)
    store.evaluation_complete(run)
    migrate_legacy(store)
    update_policy(store, version=1, days=30)
    plan = retention.preview(store, LATER)
    assert plan["batch_catalogs"] == 0 and plan["not_eligible_catalogs"] == 1
    assert store.list_prices(key)[0]["offers"] == enriched
