"""One checked winner per source and historical price."""

from backend.contracts import TaskSpec
from backend.expansion_jobs import CandidateOffer, QuoteOffer
from backend.schema import price_observations
from v3_tests import test_api
from v3_tests.test_api import API, NOW
from v3_tests.test_candidate_offers import seed
from v3_tests.test_offer_api import setup_run

data = test_api.data
client = test_api.client


def history(client, key, query=""):
    response = client.get(f"{API}/tasks/{key}/prices{query}")
    response.raise_for_status()
    return {row["source"]: row for row in response.json()}


def test_same_price_keeps_each_sources_first_conditions(client):
    amount = 2**54 + 1
    _, key = setup_run(client.app.state.monitor, amount=amount)
    rows = history(client, key)
    assert all("offers" not in row for row in rows.values())
    ct, ez = (rows[source]["summary_offer"] for source in ("Ct", "EzTravel"))
    assert ct["ticketing_minutes"] == 60 and ct["overseas"] is True
    assert ez["overseas"] is None and ez["change_fee_minor"] == str(amount)
    assert ct["price_minor"] == ez["price_minor"] == str(amount)


def test_legacy_and_changed_search(client):
    store = client.app.state.monitor
    _, key = setup_run(store, legacy=True)
    assert history(client, key)["Ct"]["summary_offer"] is None
    spec = TaskSpec.model_validate(store.get_task(key)["spec"] | {"sources": ["EzTravel"]})
    store.update_task(key, spec, 1, NOW)
    assert history(client, key)["EzTravel"]["summary_offer"] is None


def test_partial_scoped_winner_and_invalid_sibling(client):
    store = client.app.state.monitor
    key, rid, _ = seed(store)
    row = history(client, key, "?scope=connecting")["Ct"]
    assert not row["complete"] and row["summary_offer"]["price_minor"] == 424700
    p = price_observations
    with store.engine.begin() as conn:
        match = (p.c.run_id == rid) & (p.c.source == "Ct") & (p.c.scope == "all")
        offers = conn.scalar(p.select().with_only_columns(p.c.offers).where(match))
        offers[1]["itinerary"]["legs"][0].update(departure_city="KIX", departure_airport="KIX")
        conn.execute(p.update().where(match).values(offers=offers))
    rows = history(client, key, "?scope=all")
    assert rows["Ct"]["summary_offer"] is None
    assert rows["EzTravel"]["summary_offer"] is not None


def test_expansion_amounts_remain_integers_in_queue():
    amount = 2**54 + 1
    for model in (CandidateOffer, QuoteOffer):
        offer = model(source="Ct", price_minor=amount, change_currency="TWD", change_fee_minor=amount)
        for name in ("price_minor", "change_fee_minor"):
            assert offer.model_dump()[name] == amount
            assert offer.model_dump(mode="json")[name] == str(amount)


def test_malformed_offers_in_summary_offer_degrade_to_none(client):
    from datetime import timedelta
    import pytest
    from backend.contracts import TaskSpec
    from backend.services import _summary_offer

    spec = TaskSpec(
        name="malformed", origin="TPE", destination="KIX",
        start_date=NOW.date() + timedelta(days=30), end_date=NOW.date() + timedelta(days=30),
        mode="detail", sources=["Ct"],
    )
    base = {
        "status": "price",
        "departure_date": "2028-02-01",
        "observed_at": NOW.isoformat(),
        "source": "Ct",
        "price_minor": 100,
        "complete": True,
    }
    with pytest.raises(KeyError):
        _summary_offer({"status": "price", "offers": [{}]}, spec, "all")
    for bad_offers in ({"price_minor": 100}, [None], ["bad"], [{}]):
        assert _summary_offer(base | {"offers": bad_offers}, spec, "all") is None

    store = client.app.state.monitor
    key, rid, _ = seed(store)
    p = price_observations
    with store.engine.begin() as conn:
        match = (p.c.run_id == rid) & (p.c.source == "Ct") & (p.c.scope == "all")
        conn.execute(p.update().where(match).values(offers=[None]))
    rows = history(client, key, "?scope=all")
    assert rows["Ct"]["summary_offer"] is None
    assert rows["EzTravel"]["summary_offer"] is not None
