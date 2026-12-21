"""Revocation restores only the exact previously enriched selected offer."""

from datetime import timedelta

from v3_tests.test_worker_conditions import DAY, NOW, setup


def test_revocation_requires_exact_enriched_projection(tmp_path, monkeypatch):
    worker, _, _ = setup(tmp_path, monkeypatch)
    store = worker.store
    task = store.list_tasks()[0]["id"]
    store.enqueue(task, NOW)
    run = store.claim(NOW)["id"]
    original = {"source": "Ct", "price_minor": 10000}
    other = dict(original, refundable=False)
    enriched = dict(original, baggage_kg=15)
    store.record_price(run, DAY, "Ct", NOW, "price", 10000, offers=[original, other])
    store.enrich_offers(run, DAY, "Ct", [enriched, other])
    store.revoke_enrichment(run, DAY + timedelta(days=1), [(original, enriched)])
    assert store.list_prices(task)[0]["offers"] == [enriched, other]
    store.revoke_enrichment(run, DAY, [(original, dict(enriched, refundable=False))])
    assert store.list_prices(task)[0]["offers"] == [enriched, other]
    store.revoke_enrichment(run, DAY, [(original, enriched)])
    assert store.list_prices(task)[0]["offers"] == [original, other]


def test_revocation_accepts_summary_and_preserves_original_fields(tmp_path, monkeypatch):
    worker, _, _ = setup(tmp_path, monkeypatch)
    store = worker.store
    task = store.list_tasks()[0]["id"]
    store.enqueue(task, NOW)
    run = store.claim(NOW)["id"]
    original = {"source": "Ct", "price_minor": 10000, "refundable": False}
    enriched = dict(original, baggage_kg=15)
    store.record_price(run, DAY, "Ct", NOW, "price", 10000, offers=[original])
    store.enrich_offers(run, DAY, "Ct", [enriched])
    store.revoke_enrichment(run, DAY, [(dict(original, itinerary={}), dict(enriched, itinerary={}))])
    assert store.list_prices(task)[0]["offers"] == [original]
