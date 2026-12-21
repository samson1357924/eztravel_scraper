"""Telegram rankings use only verified local list facts."""

import pytest

from backend.offers import comparison
from backend.schema import fare_catalog_entries as entries, fare_catalogs as headers
from v3_tests import test_catalog_store
from v3_tests.test_catalog_store import catalog, offer
from v3_tests.test_scope_record import DAY, NOW, others, record

dedicated = test_catalog_store.dedicated
active = test_catalog_store.active


def test_selected_scope_enrichment_and_limits(active):
    store, _, run = active
    transfer, direct = others(383400)["all"]["offers"]
    rows = [dict(direct, ticketing_minutes=i) for i in (5, 4, 3, 2, 1)]
    projections = others(383400)
    projections["all"]["offers"] = [transfer, *rows[:2]]
    record(active, offers=rows[:3], other_scopes=projections, catalog=catalog(transfer, *rows))
    store.enrich_offers(run, DAY, "Ct", [dict(rows[0], baggage_kg=20), *rows[1:3]])
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    original = comparison(*active, DAY, fresh_at=NOW)
    assert len(comparison(*active, DAY, telegram_limit=5)["offers"]) == 3
    for limit in (1, 2, 3, 4, 5, 10):
        result = comparison(*active, DAY, fresh_at=NOW, telegram_limit=limit)
        assert result | {"offers": original["offers"]} == original
        assert [item["ticketing_minutes"] for item in result["offers"]] == [5, 4, 3, 1, 2][:limit]
        assert result["offers"][0]["baggage_kg"] == 20


@pytest.mark.parametrize("damage", [None, "missing", "pruned", "index", "ambiguous"])
def test_merge_and_fallback(dedicated, damage):
    store, _, run = dedicated
    items = [offer(i) for i in (100, 200, 300, 400, 500)]
    if damage == "ambiguous":
        items[2] = offer(300, refundable=True)
        items.insert(3, offer(300))
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=items[:3], catalog=catalog(*items))
    other = [dict(source="EzTravel", price_minor=i) for i in (320, 340, 360, 380)]
    store.record_price(run, DAY, "EzTravel", NOW, "price", 320, offers=other[:3],
                       catalog=None if damage == "missing" else catalog(*other))
    store.finish(run, "succeeded", NOW, completed=2)
    with store.write() as conn:
        if damage == "index":
            conn.execute(entries.update().where(entries.c.ordinal == 3).values(price_minor=888))
        if damage == "pruned":
            conn.execute(headers.update().values(pruned=True))
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=8)
    assert result["complete"]
    assert set(result["source_winners"]) == {"Ct", "EzTravel"}
    expected = [100, 200, 300] if damage else [100, 200, 300, 320, 340, 360, 380, 400]
    assert [item["price_minor"] for item in result["offers"]] == expected


def test_partial_source_never_supplies_extra_ranks(dedicated):
    store, _, run = dedicated
    rows = [offer(i) for i in range(100, 105)]
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=rows[:3], catalog=catalog(*rows))
    cheap = dict(source="EzTravel", price_minor=10)
    store.record_price(run, DAY, "EzTravel", NOW, "price", 10, complete=False,
                       offers=[cheap], catalog=catalog(cheap))
    store.finish(run, "partial", NOW, completed=2)
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=10)
    assert result == comparison(*dedicated, DAY, fresh_at=NOW)
    assert not result["complete"]
    assert set(result["source_winners"]) == {"Ct"}
