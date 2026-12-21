"""The three fare projections form one durable provider observation."""

from datetime import UTC, datetime

import pytest

from backend.contracts import TaskSpec
from backend.database import Conflict, migrate
from backend.store import Store
from v3_tests.test_itinerary import classify, nonstop, via

NOW = datetime(2030, 1, 1, tzinfo=UTC)
DAY = NOW.date()


@pytest.fixture
def active(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="Synthetic", origin="BKI", destination="TPE", start_date=DAY, end_date=DAY,
        direct_only=True, retain_connecting=True, enrich_conditions=True, sources=("Ct",),
    )
    key = store.create_task(spec, NOW)["id"]
    store.enqueue(key, NOW)
    return store, key, store.claim(NOW)["id"]


def projection(legs, amount):
    offer = dict(price_minor=amount, source="Ct", itinerary=classify(legs))
    return dict(status="price", price_minor=amount, complete=True, offers=[offer])


def others(amount):
    combined = projection(via(), amount)
    combined["offers"].extend(projection([nonstop()], 408200)["offers"])
    return {"all": combined, "connecting": projection(via(), amount)}


def record(active, **changes):
    store, _, run = active
    fields = dict(
        **projection([nonstop()], 408200),
        diagnostic={"cached": False, "duration_ms": 15},
        other_scopes=others(383400),
    )
    return store.record_price(run, DAY, "Ct", NOW, **(fields | changes))


def test_atomic_replay_and_selected_enrichment(active):
    store, key, run = active
    direct = record(active)
    assert direct["scope"] == "direct" and direct["selected"]
    assert direct == record(active)
    assert store.detail_cursor(key, 1) == 1
    with pytest.raises(Conflict):
        record(active, other_scopes=others(383300))
    store.enrich_offers(run, DAY, "Ct", [dict(direct["offers"][0], baggage_kg=20)])
    store.finish(run, "succeeded", NOW, completed=1, requests=1)
    selected, = store.list_prices(key)
    assert selected["offers"][0]["baggage_kg"] == 20
    assert selected["diagnostic"]["duration_ms"] == 15
    assert selected["price_minor"] == 408200
    for scope in ("all", "connecting"):
        row, = store.list_prices(key, scope=scope, audit=True)
        assert row["scope"] == scope and not row["selected"]
        assert row["comparison_eligible"] and row["price_minor"] == 383400
        assert "baggage_kg" not in row["offers"][0]
        assert row["diagnostic"] is None
    with pytest.raises(ValueError):
        store.list_prices(key, scope="other")


def test_missing_evidence_never_advances_cursor(active):
    store, key, _ = active
    for invalid in (None, {}, {"all": projection(via(), 100), "connecting": projection([nonstop()], 100)}):
        with pytest.raises(ValueError):
            record(active, other_scopes=invalid)
    for legs in (via(), [dict(nonstop(), goTime="2030-01-02 00:00", departureDate="2030-01-02")],
                 [dict(nonstop(), departureCityCode="KUL", departureAirportCode="KUL")]):
        with pytest.raises(ValueError):
            record(active, **projection(legs, 100))
    assert not store.list_prices(key)
    assert store.detail_cursor(key, 1) == 0


def test_transport_failure_shares_one_request_diagnostic_across_scopes(active):
    store, key, run = active
    store.record_price(run, DAY, "Ct", NOW, "error", complete=False,
                       diagnostic=dict(cached=False, reason="read_timeout"))
    selected, = store.list_prices(key)
    assert selected["diagnostic"]["reason"] == "read_timeout"
    for scope in ("all", "connecting"):
        row, = store.list_prices(key, scope=scope)
        assert row["status"] == "error" and not row["complete"]
        assert row["diagnostic"] == selected["diagnostic"] and row["price_minor"] is None


def test_reject_inconsistent_sibling_rankings(active):
    store, key, _ = active
    missing_direct = others(383400)
    missing_direct["all"]["offers"].pop()
    inconsistent = others(383400)
    inconsistent["connecting"]["complete"] = False
    wrong_winner = others(383400)
    wrong_winner["connecting"] = projection(via(), 390000)
    cheaper_omitted = others(383400)
    cheaper_omitted["all"]["offers"].pop()
    for amount in (405000, 410000):
        offer = projection(via(), amount)["offers"][0]
        cheaper_omitted["all"]["offers"].append(offer)
        cheaper_omitted["connecting"]["offers"].append(offer)
    for invalid in (missing_direct, inconsistent, wrong_winner, cheaper_omitted):
        with pytest.raises(ValueError):
            record(active, other_scopes=invalid)
    assert not store.list_prices(key)
    assert store.detail_cursor(key, 1) == 0


def test_tied_cutoff_and_stopovers_are_valid(active):
    projections = others(383400)
    combined = projections["all"]["offers"]
    combined.pop()
    for amount in (405000, 408200):
        stopover = projection([dict(nonstop(), stopList=[{}])], amount)
        combined.extend(stopover["offers"])
    assert record(active, other_scopes=projections)["price_minor"] == 408200
