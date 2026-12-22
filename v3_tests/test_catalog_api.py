"""Read-only, bounded list pages over temporary synthetic monitor histories."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone

import pytest
from sqlalchemy import event, select

from backend import catalog_read
from backend.schema import fare_catalog_entries as entries, fare_catalogs as headers
from v3_tests import test_api
from v3_tests.test_api import API, browser, error
from v3_tests.test_catalog_store import catalog, offer
from v3_tests.test_coverage_contract import evidence
from v3_tests.test_fare_scope_api import read
from v3_tests.test_itinerary import classify, nonstop
from v3_tests.test_scope_record import DAY, NOW, others, record
from v3_tests.test_scoped_round import task_spec

data = test_api.data
client = test_api.client


def start(client, **options):
    store = client.app.state.monitor
    key = store.create_task(task_spec(**options), NOW)["id"]
    store.enqueue(key, NOW)
    run = store.claim(NOW)["id"]
    return store, key, run


def path(key):
    return f"{API}/tasks/{key}/fare-catalog"


def params(run, **kwargs):
    return dict(run_id=run, departure_date=DAY, version=1, **kwargs)


def test_indexed_pages_preserve_large_ties_money_and_source_identity(client, monkeypatch):
    store, key, run = start(client, sources=("EzTravel", "Ct"))
    amount = 2**54 + 1
    for i, name in enumerate(("Ct", "EzTravel")):
        items = [
            dict(source=name, price_minor=amount, ticketing_minutes=n,
                 change_currency="TWD", change_fee_minor=amount)
            for n in range(1, 500)
        ] + [dict(source=name, price_minor=amount + 1)]
        store.record_price(
            run, DAY, name, NOW - timedelta(seconds=i), "price", amount, offers=items[:3],
            catalog=catalog(*reversed(items)),
        )
    store.finish(run, "succeeded", NOW, completed=2)
    calls = []
    validate = catalog_read.validate_catalog

    def checked(*args):
        calls.extend(args[0]["offers"])
        return validate(*args)

    monkeypatch.setattr(catalog_read, "validate_catalog", checked)
    args = params(run, limit=100)
    first = read(client, path(key), **args)
    assert len(calls) == 1100
    assert first["total"] == 1000 and first["offset"] == 0 and first["limit"] == 100
    assert [item["status"] for item in first["sources"]] == ["partial", "partial"]
    assert first["offers"][0]["price_minor"] == first["offers"][0]["change_fee_minor"] == str(amount)
    assert read(client, path(key), offset=1000, snapshot=first["snapshot"], **args)["offers"] == []
    assert len(calls) == 2100
    assert read(
        client, path(key), offset=498, snapshot=first["snapshot"], **args
    )["offers"][1]["observed_at"] == "2029-12-31T23:59:59Z"
    with ThreadPoolExecutor(max_workers=4) as pool:
        pages = list(pool.map(
            lambda n: read(client, path(key), **args, offset=n, **({"snapshot": first["snapshot"]} if n else {})),
            range(0, 1000, 100),
        ))
    assert pages[0] == first
    result = [(item["source"], item["ordinal"]) for page in pages for item in page["offers"]]
    assert result == [(name, n) for name in ("Ct", "EzTravel") for n in range(499)] + [
        ("Ct", 499), ("EzTravel", 499),
    ]
    filtered_first = read(client, path(key), **args, source="EzTravel", kind="unknown")
    filtered = read(
        client, path(key), **args, source="EzTravel", kind="unknown", offset=499,
        snapshot=filtered_first["snapshot"],
    )
    assert filtered["total"] == 500 and filtered["sources"] == first["sources"]
    last, = filtered["offers"]
    assert last["kind"] == "unknown" and last["checked_baggage"] is None
    assert last["price_minor"] == str(amount + 1) and last["ordinal"] == 499
    assert len(read(client, path(key).replace("fare-catalog", "offers"), **params(run))["offers"]) == 3


def test_auth_search_version_and_validated_parameters(client, data):
    store, key, run = start(client)
    store.finish(run, "failed", NOW)
    _, other, _ = start(client)
    args = params(run)
    with browser(data) as anon:
        error(anon.get(path(key), params=args), 401)
    error(client.get(path(other), params=args), 404)
    error(client.get(path(key), params=args | {"version": 2}), 409)
    for bad in (
        dict(source="unknown"), dict(kind="all"), dict(limit=0), dict(limit=101),
        dict(offset=-1), dict(offset=2**63), dict(departure_date="123"), dict(run_id=""),
    ):
        error(client.get(path(key), params=args | bad), 422)
    store.update_task(key, task_spec(sources=("Ct",)), 1, NOW)
    error(client.get(path(key), params=args | {"version": 2}), 404)


def test_partial_overall_despite_full_selected_summary_and_no_writes(client):
    store, key, run = start(client, direct_only=True, retain_connecting=True, sources=("Ct",))
    siblings = others(383400)
    for item in siblings.values():
        item["complete"] = False
    record(
        (store, key, run), other_scopes=siblings, diagnostic=dict(cached=True, coverage=evidence()),
        catalog=catalog(*siblings["all"]["offers"]),
    )
    store.finish(run, "succeeded", NOW, completed=1)

    def guard(conn, cursor, sql, *args):
        assert sql.split()[0].upper() in {"BEGIN", "SELECT", "WITH", "PRAGMA"}

    event.listen(store.engine, "before_cursor_execute", guard)
    try:
        args = params(run)
        result = read(client, path(key), **args)
        assert result["total"] == 2 and "complete" not in result
        assert result["sources"] == [dict(source="Ct", status="partial", observed_at="2030-01-01T00:00:00Z",
                                         offer_count=2, truncated=False)]
        for kind, ordinal in (("direct", 1), ("connecting", 0)):
            filtered = read(client, path(key), kind=kind, **args)
            assert filtered["total"] == 1 and filtered["sources"] == result["sources"]
            item, = filtered["offers"]
            assert item["kind"] == kind and item["ordinal"] == ordinal
            assert len(item["itinerary"]["legs"]) == (1 if kind == "direct" else 2)
        assert read(client, path(key), kind="stopover", **args)["total"] == 0
        summary = read(client, path(key).replace("fare-catalog", "offers"), **args)
        assert summary["complete"] and summary["offers"][0]["price_minor"] == 408200
    finally:
        event.remove(store.engine, "before_cursor_execute", guard)


def test_legacy_unavailable_and_outside_window_do_not_infer_full_lists(client):
    store, key, run = start(client)
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[offer(100)])
    store.record_price(run, DAY, "EzTravel", NOW, "error", complete=False)
    store.finish(run, "partial", NOW, completed=2)
    args = params(run)
    result = read(client, path(key), **args)
    assert result["offers"] == [] and result["total"] == 0
    assert [s["status"] for s in result["sources"]] == ["summary_only", "missing"]
    assert all(s["offer_count"] is None for s in result["sources"])
    # A source can be observed without returning any catalog or summary.
    assert result["sources"][1]["observed_at"] == "2030-01-01T00:00:00Z"
    outside = read(client, path(key), **(args | {"departure_date": DAY + timedelta(days=1)}))
    assert all(s["status"] == "missing" for s in outside["sources"])


def test_comparison_catalog_flags_cover_all_sources_without_reading_entries(client):
    store, key, run = start(client)
    item = offer(100)
    owner = store.record_price(
        run, DAY, "Ct", NOW, "price", 100, offers=[item], catalog=catalog(item),
        diagnostic={"cached": False},
    )
    store.record_price(
        run, DAY, "EzTravel", NOW, "price", 200,
        offers=[dict(source="EzTravel", price_minor=200)], diagnostic={"cached": True},
    )
    store.finish(run, "succeeded", NOW, completed=2)
    comparison = path(key).replace("fare-catalog", "offers")

    def guard(conn, cursor, sql, *args):
        assert "fare_catalog_entries" not in sql

    event.listen(store.engine, "before_cursor_execute", guard)
    try:
        result = read(client, comparison, **params(run))
        assert result["catalog_available"] and result["catalog_summary_only"]
        assert result["catalog_cached"] and result["catalog_current_version"]
        absent = read(client, comparison, **(params(run) | {"departure_date": DAY + timedelta(days=1)}))
        assert not absent["catalog_available"] and not absent["catalog_summary_only"]
        assert absent["catalog_cached"] is None
    finally:
        event.remove(store.engine, "before_cursor_execute", guard)
    with store.write() as conn:
        conn.execute(entries.delete().where(entries.c.observation_id == owner["id"]))
        conn.execute(headers.update().where(headers.c.observation_id == owner["id"]).values(pruned=True))
    pruned = read(client, comparison, **params(run))
    assert not pruned["catalog_available"] and pruned["catalog_summary_only"]


def test_damaged_catalog_owner_does_not_hide_valid_sibling_comparison(client):
    store, key, run = start(client, direct_only=True, retain_connecting=True, sources=("Ct",))
    owner = record((store, key, run), catalog=catalog(*others(383400)["all"]["offers"]))
    store.finish(run, "succeeded", NOW, completed=1)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET observed_at = 'invalid' WHERE id = ?", (owner["id"],))
    args = params(run, scope="connecting")
    result = read(client, path(key).replace("fare-catalog", "offers"), **args)
    assert result["complete"] and result["offers"][0]["price_minor"] == 383400
    assert result["catalog_available"] is None and result["catalog_cached"] is None
    error(client.get(path(key), params=args), 503)


def test_truncated_candidates_and_pruned_counts_never_fall_back_to_summary(client):
    store, key, run = start(client)
    stop = offer(120, itinerary=classify([dict(nonstop(), stopList=[{}])]))
    row = store.record_price(run, DAY, "Ct", NOW, "error", complete=False, catalog=catalog(stop, truncated=True))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out", catalog=catalog())
    store.finish(run, "partial", NOW, completed=2)
    args = params(run, kind="stopover")
    result = read(client, path(key), **args)
    assert [s["status"] for s in result["sources"]] == ["truncated", "full"]
    assert result["total"] == 1 and result["offers"][0]["kind"] == "stopover"
    with store.write() as conn:
        conn.execute(entries.delete().where(entries.c.observation_id == row["id"]))
        conn.execute(headers.update().where(headers.c.observation_id == row["id"]).values(pruned=True))
    result = read(client, path(key), **args)
    item = result["sources"][0]
    assert item["status"] == "pruned" and item["truncated"] and item["offer_count"] == 1
    assert result["total"] == 0 and result["offers"] == []


@pytest.mark.parametrize("damage", [
    "missing", "kind", "price", "route", "private", "malformed", "real", "source", "itinerary", "duplicate",
])
def test_damage_cannot_expose_invalid_payload_or_claim_clean_page(client, damage):
    store, key, run = start(client, sources=("Ct",))
    items = [offer(100), offer(200, itinerary=classify([nonstop()])), offer(300)]
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=items, catalog=catalog(*items))
    store.finish(run, "succeeded", NOW, completed=1)
    with store.write() as conn:
        if damage == "missing":
            conn.execute(entries.delete().where(entries.c.ordinal == 1))
        elif damage == "duplicate":
            first = conn.execute(select(entries).where(entries.c.ordinal == 0)).mappings().one()
            conn.execute(entries.update().where(entries.c.ordinal == 1).values(
                payload=first["payload"], price_minor=first["price_minor"], kind=first["kind"]))
            size = sum(len(row) for row in conn.scalars(select(entries.c.payload)))
            conn.execute(headers.update().values(detail_bytes=size))
        elif damage in ("kind", "price"):
            changes = dict(kind="connecting") if damage == "kind" else dict(price_minor=401)
            conn.execute(entries.update().where(entries.c.ordinal == 1).values(**changes))
        else:
            old, new = {
                "route": (b"BKI", b"KUL"),
                "private": (b"arrival_airport", b"private_secret_"),
                "malformed": (b'"source":', b'"source"!'),
                "real": (b'"price_minor":200', b'"price_minor":2e2'),
                "source": (b'"Ct"', b'"XX"'),
                "itinerary": (b'"kind"', b'"type"'),
            }[damage]
            payload = conn.scalar(select(entries.c.payload).where(entries.c.ordinal == 1))
            assert old in payload and len(old) == len(new)
            conn.execute(entries.update().where(entries.c.ordinal == 1).values(payload=payload.replace(old, new)))
    if damage == "kind":
        # The sole direct offer would otherwise disappear from this filter.
        error(client.get(path(key), params=params(run, kind="direct")), 503)
    if damage == "price":
        # Raising the second price moves the damaged row onto the next page.
        error(client.get(path(key), params=params(run, limit=1, offset=1, snapshot="0" * 64)), 503)
    if damage in ("malformed", "real", "source", "itinerary", "route", "duplicate"):
        error(client.get(path(key), params=params(run, limit=1)), 503)
    response = client.get(path(key), params=params(run))
    error(response, 503)
    assert "private" not in response.text


def test_selected_gap_keeps_other_routes_without_manufacturing_direct_offers(client):
    store, key, run = start(client, direct_only=True, retain_connecting=True, sources=("Ct",))
    other = others(383400)["connecting"]
    store.record_price(
        run, DAY, "Ct", NOW, "scope_gap", complete=False,
        other_scopes={"all": other, "connecting": other}, catalog=catalog(*other["offers"]),
    )
    args = params(run)
    assert read(client, path(key), **args)["total"] == 0
    store.finish(run, "scope_gap", NOW, completed=1)
    # Equal instants with different offsets must identify the same projection.
    from backend.schema import price_observations
    with store.write() as conn:
        conn.execute(price_observations.update().where(
            price_observations.c.run_id == run, price_observations.c.scope == "all"
        ).values(observed_at=NOW.astimezone(timezone(timedelta(hours=8))).isoformat()))
    result = read(client, path(key), **args)
    assert result["sources"][0]["status"] == "full"
    assert result["total"] == 1 and result["offers"][0]["kind"] == "connecting"
    assert read(client, path(key), **args, kind="direct")["total"] == 0
    assert not read(client, path(key).replace("fare-catalog", "offers"), **args)["offers"]


def test_snapshot_rejects_cleanup_between_pages(client):
    store, key, run = start(client, sources=("Ct", "EzTravel"))
    row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[offer(100)], catalog=catalog(offer(100)))
    item = dict(source="EzTravel", price_minor=200)
    store.record_price(run, DAY, "EzTravel", NOW, "price", 200, offers=[item], catalog=catalog(item))
    store.finish(run, "succeeded", NOW, completed=2)
    first = read(client, path(key), **params(run, limit=1))
    with store.write() as conn:
        conn.execute(entries.delete().where(entries.c.observation_id == row["id"]))
        conn.execute(headers.update().where(headers.c.observation_id == row["id"]).values(pruned=True))
    error(client.get(path(key), params=params(run, limit=1, offset=1, snapshot=first["snapshot"])), 409)


def test_snapshot_rejects_same_owner_content_replacement_between_pages(client):
    store, key, run = start(client, sources=("Ct",))
    original = offer(100, ticketing_minutes=1)
    row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[original], catalog=catalog(original))
    store.finish(run, "succeeded", NOW, completed=1)
    first = read(client, path(key), **params(run, limit=1))

    with store.write() as conn:
        payload = conn.scalar(select(entries.c.payload).where(entries.c.observation_id == row["id"]))
        replacement = payload.replace(b'"ticketing_minutes":1', b'"ticketing_minutes":2')
        assert replacement != payload and len(replacement) == len(payload)
        conn.execute(entries.update().where(entries.c.observation_id == row["id"]).values(payload=replacement))

    current = read(client, path(key), **params(run, limit=1))
    assert current["sources"] == first["sources"] and current["total"] == first["total"]
    error(
        client.get(path(key), params=params(run, limit=1, offset=1, snapshot=first["snapshot"])),
        409,
    )


def test_snapshot_rejects_owner_observation_time_change_between_pages(client):
    from backend.schema import price_observations

    store, key, run = start(client, sources=("Ct",))
    items = [offer(100), offer(200)]
    row = store.record_price(
        run, DAY, "Ct", NOW, "price", 100, offers=items, catalog=catalog(*items),
    )
    store.finish(run, "succeeded", NOW, completed=1)
    args = params(run, limit=1)
    first = read(client, path(key), **args)
    assert first["sources"][0]["observed_at"] == first["offers"][0]["observed_at"]

    with store.write() as conn:
        conn.execute(
            price_observations.update().where(price_observations.c.id == row["id"]).values(
                observed_at=(NOW - timedelta(seconds=1)).isoformat(),
            )
        )

    current = read(client, path(key), **args)
    assert current["sources"][0]["status"] == first["sources"][0]["status"]
    assert current["sources"][0]["offer_count"] == first["sources"][0]["offer_count"]
    assert current["sources"][0]["observed_at"] != first["sources"][0]["observed_at"]
    assert current["offers"][0]["observed_at"] != first["offers"][0]["observed_at"]

    error(
        client.get(
            path(key),
            params=args | {"offset": 1, "snapshot": first["snapshot"]},
        ),
        409,
    )


def test_source_filtered_snapshot_ignores_unrelated_content_replacement(client):
    store, key, run = start(client, sources=("Ct", "EzTravel"))
    ct = offer(100, ticketing_minutes=1)
    ez = dict(source="EzTravel", price_minor=200, ticketing_minutes=1)
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[ct], catalog=catalog(ct))
    row = store.record_price(run, DAY, "EzTravel", NOW, "price", 200, offers=[ez], catalog=catalog(ez))
    store.finish(run, "succeeded", NOW, completed=2)
    first = read(client, path(key), **params(run, source="Ct", limit=1))

    with store.write() as conn:
        payload = conn.scalar(select(entries.c.payload).where(entries.c.observation_id == row["id"]))
        replacement = payload.replace(b'"ticketing_minutes":1', b'"ticketing_minutes":2')
        assert replacement != payload and len(replacement) == len(payload)
        conn.execute(entries.update().where(entries.c.observation_id == row["id"]).values(payload=replacement))

    second = read(
        client, path(key),
        **params(run, source="Ct", limit=1, offset=1, snapshot=first["snapshot"]),
    )
    assert second["snapshot"] == first["snapshot"] and second["total"] == 1 and not second["offers"]


def test_source_filtered_snapshot_ignores_unrelated_status_change(client):
    import json

    store, key, run = start(client, sources=("Ct", "EzTravel"))
    ct = offer(100, itinerary=classify([nonstop()]))
    ez = dict(source="EzTravel", price_minor=200, itinerary=classify([nonstop()]))
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[ct], catalog=catalog(ct))
    ez_row = store.record_price(run, DAY, "EzTravel", NOW, "price", 200, offers=[ez], catalog=catalog(ez))
    store.finish(run, "succeeded", NOW, completed=2)
    args = params(run, limit=1)
    first_filtered = read(client, path(key), **args, source="Ct")
    first_unfiltered = read(client, path(key), **args)
    assert [item["status"] for item in first_filtered["sources"]] == ["full", "full"]

    # Removing valid itinerary evidence keeps the EzTravel entry valid but
    # changes its derived status from full to partial (unknown catalog kind).
    replacement = json.dumps(
        dict(source="EzTravel", price_minor=200), sort_keys=True, separators=(",", ":")
    ).encode()
    with store.write() as conn:
        conn.execute(
            entries.update().where(entries.c.observation_id == ez_row["id"]).values(
                payload=replacement, kind="unknown",
            )
        )
        conn.execute(
            headers.update().where(headers.c.observation_id == ez_row["id"]).values(
                detail_bytes=len(replacement),
            )
        )

    latest_filtered = read(client, path(key), **args, source="Ct")
    assert [item["status"] for item in latest_filtered["sources"]] == ["full", "partial"]
    assert latest_filtered["total"] == first_filtered["total"] == 1
    assert latest_filtered["offers"] == first_filtered["offers"]
    still_filtered = read(
        client, path(key), **args, source="Ct", snapshot=first_filtered["snapshot"],
    )
    assert still_filtered["snapshot"] == first_filtered["snapshot"]
    assert still_filtered["total"] == first_filtered["total"] == 1
    assert still_filtered["offers"] == first_filtered["offers"]
    assert [item["source"] for item in still_filtered["sources"]] == ["Ct", "EzTravel"]
    assert [item["status"] for item in still_filtered["sources"]] == ["full", "partial"]

    # An unfiltered token still includes every participating source.
    error(
        client.get(path(key), params=args | {"snapshot": first_unfiltered["snapshot"]}), 409,
    )


def test_source_filtered_snapshot_rejects_requested_source_content_replacement(client):
    store, key, run = start(client, sources=("Ct", "EzTravel"))
    ct = offer(100, ticketing_minutes=1)
    ez = dict(source="EzTravel", price_minor=200, ticketing_minutes=1)
    row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[ct], catalog=catalog(ct))
    store.record_price(run, DAY, "EzTravel", NOW, "price", 200, offers=[ez], catalog=catalog(ez))
    store.finish(run, "succeeded", NOW, completed=2)
    args = params(run, source="Ct", limit=1)
    first = read(client, path(key), **args)

    with store.write() as conn:
        payload = conn.scalar(select(entries.c.payload).where(entries.c.observation_id == row["id"]))
        replacement = payload.replace(b'"ticketing_minutes":1', b'"ticketing_minutes":2')
        assert replacement != payload and len(replacement) == len(payload)
        conn.execute(entries.update().where(entries.c.observation_id == row["id"]).values(payload=replacement))

    current = read(client, path(key), **args)
    assert current["sources"] == first["sources"] and current["total"] == first["total"]
    error(
        client.get(path(key), params=args | {"offset": 1, "snapshot": first["snapshot"]}), 409,
    )


def test_unfiltered_snapshot_rejects_observation_completion_change(client):
    from backend.schema import price_observations

    store, key, run = start(client, sources=("Ct", "EzTravel"))
    ct = offer(100, itinerary=classify([nonstop()]))
    ez = dict(source="EzTravel", price_minor=200, itinerary=classify([nonstop()]))
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[ct], catalog=catalog(ct))
    ez_row = store.record_price(run, DAY, "EzTravel", NOW, "price", 200, offers=[ez], catalog=catalog(ez))
    store.finish(run, "succeeded", NOW, completed=2)
    args = params(run, limit=1)
    first = read(client, path(key), **args)
    assert [item["status"] for item in first["sources"]] == ["full", "full"]

    with store.write() as conn:
        payloads = conn.scalars(
            select(entries.c.payload).where(entries.c.observation_id == ez_row["id"])
        ).all()
        conn.execute(
            price_observations.update().where(price_observations.c.id == ez_row["id"]).values(
                complete=False,
            )
        )
        assert conn.scalars(
            select(entries.c.payload).where(entries.c.observation_id == ez_row["id"])
        ).all() == payloads

    current = read(client, path(key), **args)
    assert [item["status"] for item in current["sources"]] == ["full", "partial"]
    assert current["total"] == first["total"] and current["offers"] == first["offers"]
    error(
        client.get(path(key), params=args | {"snapshot": first["snapshot"]}), 409,
    )


@pytest.mark.parametrize("compact", [False, True])
def test_catalog_observation_uses_utc_instants(client, compact):
    from backend.schema import price_observations
    store, key, run = start(client, sources=("Ct",))
    row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[offer(100)], catalog=catalog(offer(100)))
    store.finish(run, "succeeded", NOW, completed=1)
    local = NOW.astimezone(timezone(timedelta(hours=8)))
    with store.write() as conn:
        conn.execute(price_observations.update().where(price_observations.c.id == row["id"]).values(
            observed_at=local.strftime("%Y%m%dT%H%M%S%z") if compact else local.isoformat()))
    page = read(client, path(key), **params(run))
    assert page["total"] == 1
    assert page["sources"][0]["observed_at"] == page["offers"][0]["observed_at"] == "2030-01-01T00:00:00Z"
    with store.write() as conn:
        conn.execute(price_observations.update().where(price_observations.c.id == row["id"]).values(
            observed_at=(NOW + timedelta(seconds=1)).isoformat()))
    assert read(client, path(key), **params(run))["total"] == 0


def test_nonzero_catalog_offset_requires_the_first_page_snapshot(client):
    store, key, run = start(client, sources=("Ct",))
    items = [offer(100), offer(200)]
    store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=items, catalog=catalog(*items))
    store.finish(run, "succeeded", NOW, completed=1)
    args = params(run, limit=1)
    first = read(client, path(key), **args)
    assert [row["price_minor"] for row in first["offers"]] == [100]
    missing = client.get(path(key), params=args | {"offset": 1})
    error(missing, 409)
    assert missing.json()["error"]["code"] == "catalog_snapshot_changed"
    stale = client.get(path(key), params=args | {"snapshot": "0" * 64})
    error(stale, 409)
    assert stale.json()["error"]["code"] == "catalog_snapshot_changed"
    error(client.get(path(key), params=args | {"snapshot": "not-hex"}), 422)
    wrong_source = client.get(path(key), params=args | {"source": "Ct", "snapshot": first["snapshot"]})
    error(wrong_source, 409)
    assert wrong_source.json()["error"]["code"] == "catalog_snapshot_changed"
    wrong_kind = client.get(path(key), params=args | {"kind": "unknown", "snapshot": first["snapshot"]})
    error(wrong_kind, 409)
    assert wrong_kind.json()["error"]["code"] == "catalog_snapshot_changed"
    second = read(client, path(key), **args, offset=1, snapshot=first["snapshot"])
    assert [row["price_minor"] for row in second["offers"]] == [200]
    assert second["snapshot"] == first["snapshot"]


def test_snapshot_binds_normalized_utc_observed_at(client):
    from backend.schema import price_observations

    store, key, run = start(client, sources=("Ct", "EzTravel"))
    ct = offer(100)
    ez = dict(source="EzTravel", price_minor=200)
    ct_row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[ct], catalog=catalog(ct))
    store.record_price(run, DAY, "EzTravel", NOW, "price", 200, offers=[ez], catalog=catalog(ez))
    store.finish(run, "succeeded", NOW, completed=2)
    args = params(run, limit=1)
    first = read(client, path(key), **args)
    filtered = read(client, path(key), **args, source="EzTravel")

    local = NOW.astimezone(timezone(timedelta(hours=8)))
    for value in (local.isoformat(), local.strftime("%Y%m%dT%H%M%S%z")):
        with store.write() as conn:
            conn.execute(price_observations.update().where(price_observations.c.id == ct_row["id"]).values(
                observed_at=value,
            ))
        same = read(client, path(key), **args, offset=1, snapshot=first["snapshot"])
        assert same["snapshot"] == first["snapshot"]

    with store.write() as conn:
        conn.execute(price_observations.update().where(price_observations.c.id == ct_row["id"]).values(
            observed_at=(NOW - timedelta(seconds=1)).isoformat(),
        ))
    changed = client.get(path(key), params=args | {"offset": 1, "snapshot": first["snapshot"]})
    error(changed, 409)
    assert changed.json()["error"]["code"] == "catalog_snapshot_changed"
    unrelated = read(client, path(key), **args, source="EzTravel", snapshot=filtered["snapshot"])
    assert unrelated["snapshot"] == filtered["snapshot"]


@pytest.mark.parametrize("target", ["run_finished_at", "obs_status", "obs_id", "obs_status_blob"])
def test_invalid_utf8_in_run_or_observation_returns_503(client, target):
    store, key, run = start(client, sources=("Ct",))
    if target in ("obs_status", "obs_status_blob"):
        row = store.record_price(run, DAY, "Ct", NOW, "sold_out", catalog=catalog())
    elif target == "obs_id":
        # Omit catalog rows so the primary key update does not trip foreign keys.
        row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[offer(100)])
    else:
        row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[offer(100)], catalog=catalog(offer(100)))
    store.finish(run, "succeeded" if target not in ("obs_status", "obs_status_blob") else "empty", NOW, completed=1)
    with store.write() as conn:
        if target == "run_finished_at":
            conn.exec_driver_sql("UPDATE runs SET finished_at = CAST(X'ff' AS TEXT) WHERE id = ?", (run,))
        elif target == "obs_status":
            conn.exec_driver_sql(
                "UPDATE price_observations SET status = CAST(X'ff' AS TEXT) WHERE id = ?", (row["id"],)
            )
        elif target == "obs_status_blob":
            conn.exec_driver_sql(
                "UPDATE price_observations SET status = X'ff' WHERE id = ?", (row["id"],)
            )
        else:
            conn.exec_driver_sql(
                "UPDATE price_observations SET id = CAST(X'ff' AS TEXT) WHERE id = ?", (row["id"],)
            )
    response = client.get(path(key), params=params(run))
    error(response, 503)
    assert response.json()["error"]["code"] == "catalog_unavailable"


def test_optional_scope_supports_compatible_legacy_direct_run_and_filters_retained_catalog(client):
    store, key, retained_run = start(client, direct_only=True, retain_connecting=True, sources=("Ct",))
    siblings = others(383400)
    record(
        (store, key, retained_run),
        other_scopes=siblings,
        catalog=catalog(*siblings["all"]["offers"]),
    )
    store.finish(retained_run, "succeeded", NOW, completed=1)
    store.evaluation_complete(retained_run)

    # Switch off retain_connecting and collect a legacy-shaped direct-only run.
    store.update_task(key, task_spec(direct_only=True, retain_connecting=False, sources=("Ct",)), 1, NOW)
    legacy_run = store.enqueue(key, NOW + timedelta(minutes=1))["id"]
    assert store.claim(NOW + timedelta(minutes=1))["id"] == legacy_run
    direct_only = offer(410000, itinerary=classify([nonstop()]))
    legacy_unknown = offer(420000)
    store.record_price(
        legacy_run, DAY, "Ct", NOW + timedelta(minutes=1), "price", 410000,
        offers=[direct_only, legacy_unknown], catalog=catalog(direct_only, legacy_unknown),
    )
    store.finish(legacy_run, "succeeded", NOW + timedelta(minutes=1), completed=1)
    store.evaluation_complete(legacy_run)

    # Switch task back to all + retain_connecting.
    store.update_task(key, task_spec(direct_only=False, retain_connecting=True, sources=("Ct",)), 2, NOW)

    # Legacy direct-only run is readable under scope=direct, rejected under omitted or incompatible scope.
    legacy_args = dict(run_id=legacy_run, departure_date=DAY, version=3)
    comparison = path(key).replace("fare-catalog", "offers")
    legacy_flags = read(client, comparison, **legacy_args, scope="direct")
    assert legacy_flags["catalog_available"] and not legacy_flags["catalog_current_version"]
    assert legacy_flags["catalog_cached"] is None
    legacy_page = read(client, path(key), **legacy_args, scope="direct")
    assert legacy_page["total"] == 2
    assert [item["kind"] for item in legacy_page["offers"]] == ["direct", "unknown"]
    error(client.get(path(key), params=legacy_args), 404)
    error(client.get(path(key), params=legacy_args | {"scope": "all"}), 404)
    error(client.get(path(key), params=legacy_args | {"scope": "connecting"}), 404)
    error(client.get(path(key), params=legacy_args | {"scope": "invalid"}), 422)

    # Expansion eligibility remains strictly tied to matching task version and spec.
    expansion_resp = client.post(
        f"{API}/tasks/{key}/fare-expansion",
        json=dict(
            version=3, run_id=legacy_run, departure_date=DAY.isoformat(),
            source="Ct", ordinal=0, page=0,
        ),
    )
    error(expansion_resp, 409)

    # Retained multi-scope run filters cleanly when scope is requested and pins snapshot to scope.
    retained_args = dict(run_id=retained_run, departure_date=DAY, version=3)
    # The sibling has no diagnostic or header. Both must come from the selected direct owner.
    shared = read(client, comparison, **retained_args, scope="connecting")
    assert shared["catalog_available"] and not shared["catalog_summary_only"]
    assert shared["catalog_cached"] is False
    all_page = read(client, path(key), **retained_args, scope="all")
    assert all_page["total"] == 2
    direct_page = read(client, path(key), **retained_args, scope="direct")
    assert direct_page["total"] == 1 and direct_page["offers"][0]["kind"] == "direct"
    connecting_page = read(client, path(key), **retained_args, scope="connecting")
    assert connecting_page["total"] == 1 and connecting_page["offers"][0]["kind"] == "connecting"
    assert read(client, path(key), **retained_args, scope="direct", kind="connecting")["total"] == 0
    for other_params in (retained_args | {"scope": "connecting"}, retained_args):
        stale = client.get(path(key), params=other_params | {"snapshot": direct_page["snapshot"]})
        error(stale, 409)
        assert stale.json()["error"]["code"] == "catalog_snapshot_changed"


@pytest.mark.parametrize("target,value", [
    ("finished_at", "invalid"),
    ("finished_at", ""),
    ("finished_at", None),
    ("started_at", ""),
    ("started_at", None),
    ("finished_at", "2030-01-01T00:00:00"),
    ("created_at", "invalid"),
    ("started_at", "invalid"),
    ("observed_at", "invalid"),
    ("observed_at", "2030-01-01T00:00:00"),
    ("observed_at", "invalid_utf8"),
])
def test_invalid_readable_timestamp_cannot_masquerade_as_missing(client, target, value):
    store, key, run = start(client, sources=("Ct",))
    row = store.record_price(run, DAY, "Ct", NOW, "price", 100, offers=[offer(100)], catalog=catalog(offer(100)))
    store.finish(run, "succeeded", NOW, completed=1)
    with store.write() as conn:
        if target == "observed_at":
            if value == "invalid_utf8":
                conn.exec_driver_sql("UPDATE price_observations SET observed_at = CAST(X'ff' AS TEXT) WHERE id = ?", (row["id"],))
            else:
                from backend.schema import price_observations
                conn.execute(price_observations.update().where(price_observations.c.id == row["id"]).values(observed_at=value))
        else:
            from backend.schema import runs
            conn.execute(runs.update().where(runs.c.id == run).values(**{target: value}))
    response = client.get(path(key), params=params(run))
    error(response, 503)
    assert response.json()["error"]["code"] == "catalog_unavailable"
