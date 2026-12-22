"""Synthetic list catalogs share the selected observation's transaction."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.catalog import validate_observation_catalog
from backend.database import Conflict, migrate
from backend.observations import summary_proof
from backend.schema import fare_catalog_entries as entries, fare_catalogs as catalogs
from backend.store import Store
from v3_tests import test_scope_record
from v3_tests.test_coverage_contract import evidence
from v3_tests.test_itinerary import classify, nonstop, via
from v3_tests.test_scope_record import DAY, NOW, others, projection, record
from v3_tests.test_scoped_round import task_spec

active = test_scope_record.active


@pytest.fixture
def dedicated(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    key = store.create_task(task_spec(enrichment="manual"), NOW)["id"]
    store.enqueue(key, NOW)
    return store, key, store.claim(NOW)["id"]


def stored(store):
    with store.engine.connect() as conn:
        headers = conn.execute(select(catalogs)).mappings().all()
        rows = conn.execute(select(entries).order_by(entries.c.ordinal)).mappings().all()
        return headers, rows


def catalog(*offers, truncated=False):
    return dict(offers=list(offers), truncated=truncated)


def offer(amount, **terms):
    return dict(price_minor=amount, source="Ct", **terms)


def test_one_catalog_for_three_scopes_and_exact_replay(active):
    store, key, _ = active
    transfer, direct = others(383400)["all"]["offers"]
    stop = offer(420000, itinerary=classify([dict(nonstop(), stopList=[{}])]))
    value = catalog(direct, transfer, stop, transfer)
    selected = record(active, catalog=value)
    assert selected == record(active, catalog=catalog(stop, transfer, direct))
    assert "catalog" not in selected
    header, rows = stored(store)
    assert header == [dict(
        observation_id=selected["id"], offer_count=3, truncated=False, pruned=False,
        summary_proof=summary_proof(selected["offers"]),
        detail_bytes=sum(len(row["payload"]) for row in rows),
    )]
    assert [row["ordinal"] for row in rows] == [0, 1, 2]
    assert [row["kind"] for row in rows] == ["connecting", "direct", "stopover"]
    assert [row["price_minor"] for row in rows] == [383400, 408200, 420000]
    assert all(row["observation_id"] == selected["id"] for row in rows)
    assert [json.loads(row["payload"]) for row in rows] == [transfer, direct, stop]
    assert store.detail_cursor(key, 1) == 1

    for other in (None, catalog(direct, transfer, dict(stop, refundable=False))):
        with pytest.raises(Conflict):
            record(active, catalog=other)
    with store.write() as conn:
        conn.execute(entries.delete().where(entries.c.ordinal == 1))
    with pytest.raises(Conflict):
        record(active, catalog=value)


def test_legacy_replay_cannot_backfill_history(active):
    row = record(active)
    assert row == record(active)
    with pytest.raises(Conflict):
        record(active, catalog=catalog(*others(383400)["all"]["offers"]))
    assert stored(active[0]) == ([], [])


def test_rollback_mid_batch_preserves_all_scopes_and_progress(active):
    store, key, _ = active
    with store.write() as conn:
        conn.exec_driver_sql("""
            CREATE TRIGGER reject_entry BEFORE INSERT ON fare_catalog_entries
            WHEN NEW.ordinal = 1 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """)
    with pytest.raises(IntegrityError, match="synthetic failure"):
        record(active, catalog=catalog(*others(383400)["all"]["offers"]))
    assert stored(store) == ([], [])
    assert not any(store.list_prices(key, scope=s) for s in ("all", "direct", "connecting"))
    assert store.detail_cursor(key, 1) == 0


def test_scope_gap_and_independent_partial_coverage(active):
    store, key, _ = active
    partial = others(383400)
    for row in partial.values():
        row["complete"] = False
    facts = dict(cached=False, coverage=evidence())
    value = catalog(*partial["all"]["offers"])
    with pytest.raises(ValueError):
        record(active, diagnostic=facts, other_scopes=partial,
               catalog=catalog(*value["offers"], dict(value["offers"][1], refundable=True)))
    record(active, diagnostic=facts, other_scopes=partial, catalog=value)
    assert store.list_prices(key)[0]["complete"]
    assert not store.list_prices(key, scope="all")[0]["complete"]
    assert len(stored(store)[1]) == 2


@pytest.mark.parametrize("has_stopover", [True, False])
def test_duplicate_direct_quotes_cannot_hide_wrong_stopover_count(active, has_stopover):
    store, key, _ = active
    # Five direct quotes collapse into four distinct public offers.
    coverage = {
        scope: dict(routes=routes, offers=count, affected_routes=0, affected_offers=0, issues={})
        for scope, routes, count in (
            ("direct", 1, 5), ("connecting", 1, 1), ("all", 2 + has_stopover, 6 + has_stopover),
        )
    }
    siblings = others(383400)
    transfer, direct = siblings["all"]["offers"]
    direct_quotes = [dict(direct, price_minor=408200 + i) for i in range(4)]
    siblings["all"]["offers"] = [transfer, *direct_quotes[:2]]
    fields = dict(other_scopes=siblings, offers=direct_quotes[:3], diagnostic=dict(cached=False, coverage=coverage))
    plain = catalog(transfer, *direct_quotes)
    stopover = offer(420000, itinerary=classify([dict(nonstop(), stopList=[{}])]))
    mixed = catalog(*plain["offers"], stopover)
    good, bad = (mixed, plain) if has_stopover else (plain, mixed)
    with pytest.raises(ValueError, match="stopover"):
        record(active, **fields, catalog=bad)
    assert not store.list_prices(key) and store.detail_cursor(key, 1) == 0
    original = record(active, **fields, catalog=good)
    assert original == record(active, **fields, catalog=good)
    with pytest.raises(ValueError, match="stopover"):
        record(active, **fields, catalog=bad)


def test_gap_owns_other_scopes_candidates(active):
    store, _, run = active
    other = projection(via(), 123)
    row = store.record_price(
        run, DAY, "Ct", NOW, "scope_gap", complete=False,
        other_scopes={"all": other, "connecting": other}, catalog=catalog(*other["offers"]),
    )
    header, rows = stored(store)
    assert header[0]["observation_id"] == row["id"] and rows[0]["kind"] == "connecting"


@pytest.mark.parametrize("paginated", [False, True])
def test_global_cap_can_displace_every_selected_candidate(active, paginated):
    store, _, _ = active
    route = classify(via())
    value = catalog(*(offer(i, itinerary=route) for i in range(1, 501)), truncated=True)
    projection = dict(status="price", price_minor=1, complete=not paginated, offers=value["offers"][:3])
    # Both the sole direct flight and the sole stopover are above the cutoff.
    coverage = {
        scope: dict(routes=routes, offers=count, affected_routes=0, affected_offers=0,
                    issues={"truncated": 1} if paginated else {})
        for scope, routes, count in (("all", 3, 502), ("direct", 1, 1), ("connecting", 1, 500))
    }
    row = record(active, catalog=value, complete=not paginated, diagnostic=dict(cached=False, coverage=coverage),
                 other_scopes={"all": projection, "connecting": projection})
    assert row["complete"] is not paginated and row["price_minor"] == 408200
    header, rows = stored(store)
    assert header[0]["truncated"] and len(rows) == 500


def test_pagination_blocks_complete_projection_even_with_storage_cutoff():
    route = classify(via())
    value = catalog(*(offer(i, itinerary=route) for i in range(1, 501)), truncated=True)
    coverage = {
        scope: dict(routes=routes, offers=count, affected_routes=0, affected_offers=0,
                    issues={"truncated": 1})
        for scope, routes, count in (("all", 3, 502), ("direct", 1, 1), ("connecting", 1, 500))
    }
    with pytest.raises(ValueError, match="truncated catalog cannot prove coverage"):
        validate_observation_catalog(
            value, "Ct", task_spec(retain_connecting=True), DAY.isoformat(),
            {"direct": projection([nonstop()], 408200)}, coverage=coverage,
        )


def test_pagination_blocks_scope_gap_even_with_storage_cutoff():
    route = classify(via())
    value = catalog(*(offer(i, itinerary=route) for i in range(1, 501)), truncated=True)
    coverage = {
        "all": dict(routes=3, offers=501, affected_routes=0, affected_offers=0,
                    issues={"truncated": 1}),
        "direct": dict(routes=1, offers=0, affected_routes=0, affected_offers=0,
                        issues={"truncated": 1, "scope_gap": 1}),
        "connecting": dict(routes=1, offers=500, affected_routes=0, affected_offers=0,
                           issues={"truncated": 1}),
    }
    with pytest.raises(ValueError, match="truncated catalog cannot prove coverage"):
        validate_observation_catalog(
            value, "Ct", task_spec(retain_connecting=True), DAY.isoformat(),
            {"direct": dict(status="scope_gap", price_minor=None, complete=False)}, coverage=coverage,
        )


def test_storage_cap_preserves_scope_gap_for_scope_with_no_offers(active):
    store, _, run = active
    route = classify(via())
    quotes = [offer(i, itinerary=route) for i in range(1, 502)]
    retained = quotes[:500]
    combined = dict(status="price", price_minor=1, complete=True, offers=quotes[:3])
    coverage = {
        "all": dict(routes=1, offers=501, affected_routes=0, affected_offers=0, issues={}),
        "direct": dict(routes=0, offers=0, affected_routes=0, affected_offers=0,
                        issues={"scope_gap": 1}),
        "connecting": dict(routes=1, offers=501, affected_routes=0, affected_offers=0, issues={}),
    }

    selected = store.record_price(
        run, DAY, "Ct", NOW, "scope_gap", complete=False,
        other_scopes={"all": combined, "connecting": combined},
        diagnostic=dict(cached=False, coverage=coverage),
        catalog=catalog(*retained, truncated=True),
    )

    assert selected["status"] == "scope_gap" and not selected["complete"]
    header, rows = stored(store)
    assert header[0]["truncated"] and header[0]["offer_count"] == len(rows) == 500


def test_exact_capacity_is_not_evidence_of_overflow(active):
    route = classify([nonstop()])
    value = catalog(*(offer(408200 + i, itinerary=route) for i in range(500)))
    direct = dict(status="price", price_minor=408200, complete=True, offers=value["offers"][:3])
    coverage = {
        scope: dict(routes=int(bool(count)), offers=count, affected_routes=0, affected_offers=0,
                    issues={} if count else {"scope_gap": 1})
        for scope, count in (("all", 500), ("direct", 500), ("connecting", 0))
    }
    gap = dict(status="scope_gap", complete=False)
    fields = dict(direct, diagnostic=dict(cached=False, coverage=coverage),
                  other_scopes={"all": direct, "connecting": gap})
    with pytest.raises(ValueError, match="inconsistent catalog coverage"):
        record(active, **fields, catalog=dict(value, truncated=True))
    assert record(active, **fields, catalog=value)["complete"]


def test_displaced_scope_tie_must_follow_last_catalog_key(active):
    route = classify(via())
    value = catalog(*(offer(i, itinerary=route) for i in range(1, 500)),
                    offer(408200, itinerary=route), truncated=True)
    projection = dict(status="price", price_minor=1, complete=True, offers=value["offers"][:3])
    fields = dict(catalog=value, other_scopes={"all": projection, "connecting": projection})
    # A baggage_code would place the tied direct quote before the last
    # connecting candidate in canonical catalog order.
    with pytest.raises(ValueError, match="missing catalog offer"):
        record(active, **fields, offers=[offer(408200, itinerary=classify([nonstop()]), baggage_code=1)])
    assert record(active, **fields)["complete"]


def test_dedicated_ties_keep_summary_order_and_deferred_updates_separate(dedicated):
    store, key, run = dedicated
    a, b = offer(100, refundable=False), offer(100, refundable=True)
    c, d = offer(110), offer(120)
    summary = [b, a, c]
    route = classify(via())
    value = catalog(d, b, dict(c, itinerary=route), a, dict(c, itinerary=classify([nonstop()])))
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=summary, catalog=value)
    other = offer(100) | {"source": "EzTravel"}
    store.record_price(run, DAY, "EzTravel", NOW, "price", 100, catalog=catalog(other))
    store.finish(run, "succeeded", NOW, completed=2, requests=2)
    before = stored(store)
    headers, rows = before
    assert sorted(row["offer_count"] for row in headers) == [1, 5]
    unknown = [json.loads(row["payload"]) for row in rows if row["kind"] == "unknown"]
    assert [item for item in unknown if item["source"] == "Ct"] == [a, b, d]
    assert other in unknown
    assert store.list_prices(key, source="Ct")[0]["offers"] == summary
    enriched = [dict(b, condition_status="matched"), a, c]
    store.enrich_offers_batch(run, DAY, {"Ct": enriched}, deferred="manual")
    assert store.list_prices(key, source="Ct")[0]["offers"] == enriched
    assert stored(store) == before


@pytest.mark.parametrize("value", [
    catalog(), catalog(offer(100), truncated=True), catalog(offer(99), offer(100)),
    catalog(offer(100, refundable=False)), catalog(offer(100, routeSearchToken="private")),
])
def test_invalid_catalog_never_advances_progress(dedicated, value):
    store, key, run = dedicated
    with pytest.raises(ValueError):
        store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[offer(100)], catalog=value)
    assert not store.list_prices(key) and store.detail_cursor(key, 1) == 0
    assert stored(store) == ([], [])


@pytest.mark.parametrize("status,complete,value", [
    ("sold_out", True, catalog()),
    ("error", False, catalog(truncated=True)),
    ("error", False, catalog(offer(200), truncated=True)),
    ("price", False, catalog(offer(200), truncated=True)),
])
def test_failed_or_partial_observations_do_not_promote_candidates(dedicated, status, complete, value):
    store, key, run = dedicated
    amount = 200 if status == "price" else None
    store.record_price(run, DAY, "Ct", NOW, status, amount, complete=complete, catalog=value)
    header, rows = stored(store)
    assert header[0]["truncated"] == value["truncated"]
    assert len(rows) == len(value["offers"])
    row, = store.list_prices(key)
    assert row["status"] == status and row["price_minor"] == amount
    assert row["complete"] == complete and row["offers"] is None


def test_structured_ranking_drops_only_the_unverified_duplicate():
    exact = offer(100, itinerary=classify([nonstop()]))
    alias = offer(100)
    different = offer(100, refundable=True)
    other = offer(200)
    value = catalog(alias, exact, different, other)
    spec = task_spec(sources=("Ct",), direct_only=False, retain_connecting=False)

    def validate(*summary):
        row = dict(status="price", complete=True, price_minor=100, offers=list(summary))
        return validate_observation_catalog(value, "Ct", spec, DAY.isoformat(), {"all": row})

    assert len(validate(exact, different, other)["offers"]) == 4
    with pytest.raises(ValueError):
        validate(exact, alias, different)
    with pytest.raises(ValueError):
        validate(exact, other)
