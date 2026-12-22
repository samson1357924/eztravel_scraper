"""Telegram rankings use only verified local list facts."""

import json

import pytest

from backend import offers as offers_module
from backend.alerts import _offer_line
from backend.contracts import TaskSpec
from backend.expansion_jobs import record_revocation
from backend.offers import comparison
from backend.schema import fare_catalog_entries as entries, fare_catalogs as headers, price_observations
from backend.store import Store, migrate
from v3_tests import test_catalog_parser, test_catalog_store
from v3_tests.test_catalog_store import catalog, offer
from v3_tests.test_itinerary import classify, leg, nonstop, via
from v3_tests.test_scope_record import DAY, NOW, others, record

dedicated = test_catalog_store.dedicated
active = test_catalog_store.active
post = test_catalog_parser.post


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


@pytest.mark.parametrize("damage", [None, "missing", "pruned", "index", "ambiguous", "absent_itinerary"])
def test_merge_and_fallback(dedicated, damage):
    store, _, run = dedicated
    route = classify([nonstop()])
    items = [offer(i, itinerary=route) for i in (100, 200, 300, 400, 500)]
    if damage == "ambiguous":
        items[2] = offer(300, itinerary=route, refundable=True)
        items.insert(3, offer(300, itinerary=route))
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=items[:3], catalog=catalog(*items))
    other = [
        dict(source="EzTravel", price_minor=i, **({} if damage == "absent_itinerary" else {"itinerary": route}))
        for i in (320, 340, 360, 380)
    ]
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
    expected = (
        [100, 200, 300, 320, 340, 360, 380, 400]
        if damage is None
        else [100, 200, 300]
    )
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


def test_legacy_summary_retains_verified_itinerary_on_tail_ranks(dedicated):
    store, _, run = dedicated
    route = classify(via())
    rows = [offer(41000, itinerary=route, ticketing_minutes=i) for i in range(1, 6)]
    summary = [{k: v for k, v in item.items() if k != "itinerary"} for item in rows[:3]]
    store.record_price(run, DAY, "Ct", NOW, "price", 41000, offers=summary, catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=6)
    assert result["complete"]
    assert len(result["offers"]) == 5
    for rank in (4, 5):
        item = result["offers"][rank - 1]
        assert item["itinerary"] == route
        rendered = _offer_line(rank, item)
        assert "KUL" in rendered and "BKI" in rendered and "TPE" in rendered
        assert "航段與機場未知" not in rendered


def test_cross_page_legacy_ambiguity_beyond_13_rows_falls_back(dedicated):
    store, _, run = dedicated
    via_kul = classify(via())
    via_hkg = classify([
        leg("BKI", "HKG", "2030-01-01 21:00", "2030-01-01 23:00"),
        leg("HKG", "TPE", "2030-01-02 01:30", "2030-01-02 06:00", 150),
    ])
    rows = [offer(41000, itinerary=via_kul, ticketing_minutes=i) for i in range(1, 15)]
    # Place the colliding legacy label past the old limit + 3 = 13 cutoff.
    rows.append(offer(41000, itinerary=via_hkg, ticketing_minutes=1))
    summary = [{k: v for k, v in item.items() if k != "itinerary"} for item in rows[:3]]
    store.record_price(run, DAY, "Ct", NOW, "price", 41000, offers=summary, catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=10)
    assert result["complete"]
    assert len(result["offers"]) == 3


def test_two_source_expansion_scans_each_catalog_once(dedicated, monkeypatch):
    store, _, run = dedicated
    route = classify([nonstop()])
    ct_rows = [offer(i, itinerary=route) for i in (100, 200, 300, 400, 500)]
    ez_rows = [dict(source="EzTravel", price_minor=i, itinerary=route) for i in (150, 250, 350, 450, 550)]
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=ct_rows[:3], catalog=catalog(*ct_rows))
    store.record_price(run, DAY, "EzTravel", NOW, "price", 150, offers=ez_rows[:3], catalog=catalog(*ez_rows))
    store.finish(run, "succeeded", NOW, completed=2)

    obs_calls = []
    source_calls = []
    orig_obs = offers_module._observations
    orig_source = offers_module._source

    def wrapped_obs(*args, **kwargs):
        obs_calls.append(1)
        return orig_obs(*args, **kwargs)

    def wrapped_source(*args, **kwargs):
        source_calls.append(args[3])
        return orig_source(*args, **kwargs)

    monkeypatch.setattr(offers_module, "_observations", wrapped_obs)
    monkeypatch.setattr(offers_module, "_source", wrapped_source)
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=8)
    assert len(result["offers"]) == 8
    assert len(obs_calls) == 1
    assert source_calls == ["Ct", "EzTravel"]


@pytest.mark.parametrize("scope", ["direct", "connecting"])
def test_dedicated_direct_and_connecting_scope_tail(tmp_path, scope):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="scoped", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        retain_connecting=True, direct_only=scope == "direct", connecting_only=scope == "connecting",
        sources=("Ct",),
    )
    key = store.create_task(spec, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    direct_rows = [offer(408200 + i, itinerary=classify([nonstop()])) for i in range(5)]
    connecting_rows = [offer(383400 + i, itinerary=classify(via())) for i in range(5)]
    selected_rows = direct_rows if scope == "direct" else connecting_rows
    other_scope = "connecting" if scope == "direct" else "direct"
    other_rows = connecting_rows if scope == "direct" else direct_rows
    combined = sorted([*direct_rows[:3], *connecting_rows[:3]], key=lambda item: item["price_minor"])[:3]
    store.record_price(
        run, DAY, "Ct", NOW, "price", selected_rows[0]["price_minor"], offers=selected_rows[:3],
        other_scopes={
            "all": dict(status="price", price_minor=combined[0]["price_minor"], complete=True, offers=combined),
            other_scope: dict(status="price", price_minor=other_rows[0]["price_minor"], complete=True,
                              offers=other_rows[:3]),
        },
        catalog=catalog(*direct_rows, *connecting_rows),
    )
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    result = comparison(store, key, run, DAY, fresh_at=NOW, telegram_limit=5)
    assert result["complete"]
    assert len(result["offers"]) == 5
    assert all(item["itinerary"]["kind"] == scope for item in result["offers"])
    assert [item["price_minor"] for item in result["offers"]] == [item["price_minor"] for item in selected_rows]


@pytest.mark.parametrize("retain_connecting", [False, True])
def test_other_source_sold_out_respects_retain_connecting(tmp_path, retain_connecting):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="soldout", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        retain_connecting=retain_connecting, sources=("Ct", "EzTravel"),
    )
    key = store.create_task(spec, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    if retain_connecting:
        rows = [offer(383400 + i, itinerary=classify(via())) for i in range(5)]
        store.record_price(
            run, DAY, "Ct", NOW, "price", rows[0]["price_minor"], offers=rows[:3],
            other_scopes={
                "direct": dict(status="scope_gap", complete=False),
                "connecting": dict(status="price", price_minor=rows[0]["price_minor"], complete=True, offers=rows[:3]),
            },
            catalog=catalog(*rows),
        )
        store.record_price(run, DAY, "EzTravel", NOW, "error", complete=False)
        with store.write() as conn:
            conn.execute(
                price_observations.update()
                .where(price_observations.c.run_id == run, price_observations.c.source == "EzTravel")
                .values(status="sold_out", complete=True)
            )
    else:
        rows = [offer(100 + i, itinerary=classify([nonstop()])) for i in range(5)]
        store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=rows[:3], catalog=catalog(*rows))
        store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    result = comparison(store, key, run, DAY, fresh_at=NOW, telegram_limit=5)
    assert result["complete"] is (not retain_connecting)
    expected = [item["price_minor"] for item in (rows[:3] if retain_connecting else rows)]
    assert [item["price_minor"] for item in result["offers"]] == expected


def test_truncated_catalog_falls_back_to_three(dedicated):
    store, _, run = dedicated
    rows = [offer(100 + i, itinerary=classify([nonstop()])) for i in range(5)]
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=rows[:3], catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    with store.write() as conn:
        conn.execute(headers.update().values(truncated=True))
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=5)
    assert result["complete"]
    assert [item["price_minor"] for item in result["offers"]] == [100, 101, 102]


def test_explicit_unknown_itinerary_falls_back_to_three(dedicated):
    store, _, run = dedicated
    rows = [offer(100 + i, itinerary=classify([nonstop()])) for i in range(5)]
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=rows[:3], catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    bad = offer(103, itinerary={"kind": "unknown", "legs": []})
    payload = json.dumps(bad, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with store.write() as conn:
        old_bytes = conn.execute(
            entries.select().where(entries.c.ordinal == 3)
        ).mappings().one()["payload"]
        conn.execute(entries.update().where(entries.c.ordinal == 3).values(payload=payload, kind="unknown"))
        header = conn.execute(headers.select()).mappings().one()
        conn.execute(headers.update().values(detail_bytes=header["detail_bytes"] - len(old_bytes) + len(payload)))
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=5)
    assert result["complete"]
    assert [item["price_minor"] for item in result["offers"]] == [100, 101, 102]


@pytest.mark.parametrize("damage", ["rank_swap", "proof", "supplement"])
def test_unproven_supplier_order_or_catalog_conditions_fall_back(dedicated, damage):
    store, _, run = dedicated
    rows = [offer(41000, itinerary=classify([nonstop()]), ticketing_minutes=i) for i in range(1, 6)]
    if damage == "supplement":
        # Only the mutable summary can carry results from a conditions request.
        rows[3].update(condition_status="matched", baggage_evidence="detail", baggage_kg=23)
    store.record_price(run, DAY, "Ct", NOW, "price", 41000, offers=rows[:3], catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    with store.write() as conn:
        if damage == "rank_swap":
            conn.execute(price_observations.update().where(price_observations.c.source == "Ct")
                         .values(offers=[rows[0], rows[2], rows[1]]))
        elif damage == "proof":
            conn.execute(headers.update().values(summary_proof="damaged"))
    assert comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=5) == comparison(*dedicated, DAY, fresh_at=NOW)


def test_pending_revocation_preserves_only_list_conditions(dedicated):
    store, task, run = dedicated
    rows = [offer(100 + i, itinerary=classify([nonstop()]), refundable=False) for i in range(5)]
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=rows[:3], catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    enriched = dict(rows[0], condition_status="matched", baggage_kg=20)
    store.enrich_offers(run, DAY, "Ct", [enriched, *rows[1:3]], deferred="manual")
    assert comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=5)["offers"][0]["baggage_kg"] == 20
    record_revocation(store.path.parent, task, run, DAY.isoformat(), 1, [(rows[0], enriched)])
    result = comparison(*dedicated, DAY, fresh_at=NOW, telegram_limit=5)
    assert [{k: v for k, v in item.items() if k != "observed_at"} for item in result["offers"]] == rows


@pytest.mark.parametrize("direct_only", [False, True])
def test_dedicated_listing_expands_to_ten_without_extra_requests(tmp_path, post, direct_only):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="dedicated", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        direct_only=direct_only, sources=("Ct",),
    )
    key = store.create_task(spec, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    route = test_catalog_parser.direct()
    route["prices"] = [dict(price=i, refundable=False) for i in range(100, 110)]
    fares = test_catalog_parser.query(post, [route], direct_only=direct_only)
    store.record_price(run, DAY, "Ct", NOW, "price", 10000, flight=fares.flight,
                       offers=fares.offers, catalog=fares.catalog)
    store.finish(run, "succeeded", NOW, completed=1)
    result = comparison(store, key, run, DAY, fresh_at=NOW, telegram_limit=10)
    assert [o["price_minor"] for o in result["offers"]] == list(range(10000, 11000, 100))
    assert all(o["refundable"] is False for o in result["offers"])
    assert post.call_count == 1
