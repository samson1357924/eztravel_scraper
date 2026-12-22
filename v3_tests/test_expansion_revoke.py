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


def test_ambiguous_rollback_keeps_retry_record_and_hides_terms(tmp_path, monkeypatch):
    from backend import expansion_jobs as jobs

    worker, _, _ = setup(tmp_path, monkeypatch)
    store = worker.store
    task = store.list_tasks()[0]["id"]
    store.enqueue(task, NOW)
    run = store.claim(NOW)["id"]
    original = dict(source="Ct", price_minor=10000)
    other = dict(original, refundable=False)
    enriched = dict(other, baggage_kg=15)
    store.record_price(run, DAY, "Ct", NOW, "price", 10000, offers=[original, other])
    store.enrich_offers(run, DAY, "Ct", [enriched, other])
    # Restoring the second offer into first place would duplicate the quote.
    # Adding another plausible original still doesn't prove which one is right.
    for candidate in (other, original):
        jobs.record_revocation(tmp_path, task, run, DAY.isoformat(), 1, [(candidate, enriched)])
        worker._flush_revocations()
        entry, = jobs.list_revocations(tmp_path)
        assert entry["db_pending"] and not entry["mailbox_pending"]
        assert store.list_prices(task)[0]["offers"] == [original]


def test_unreadable_or_unwritten_revocation_masks_delivery_reads(tmp_path, monkeypatch):
    import sqlite3
    import subprocess
    import sys
    from unittest.mock import Mock

    import pytest
    from backend import expansion_jobs as jobs, maintenance

    worker, _, _ = setup(tmp_path, monkeypatch)
    store = worker.store
    task = store.list_tasks()[0]["id"]
    store.enqueue(task, NOW)
    run = store.claim(NOW)["id"]
    original = dict(source="Ct", price_minor=10000)
    enriched = dict(original, refundable=False, baggage_kg=15)
    store.record_price(run, DAY, "Ct", NOW, "price", 10000, offers=[original])
    store.enrich_offers(run, DAY, "Ct", [enriched])
    with monkeypatch.context() as patch:
        patch.setattr(store, "revoke_enrichment", Mock(side_effect=sqlite3.OperationalError("locked")))
        patch.setattr(jobs, "record_revocation", Mock(side_effect=OSError("full")))
        worker._finish_expansion(Mock(revoked=True, revoked_offers=[(original, enriched)]),
                                 task, run, DAY, 1, 0)
        assert store.list_prices(task)[0]["offers"] == [original]
        assert type(store)(store.path).list_prices(task)[0]["offers"] == [original]
        script = (
            "import json,sys; from backend.store import Store; "
            "print(json.dumps(Store(sys.argv[1]).list_prices(sys.argv[2])[0]['offers']))"
        )
        import json
        output = subprocess.check_output([sys.executable, "-c", script, str(store.path), task], text=True)
        assert json.loads(output) == [original]
        with pytest.raises(ValueError, match="pending revocation"):
            maintenance.backup_database(store.path, tmp_path / "blocked-backup")
    worker._flush_revocations()
    assert not worker._mem_revocations
    # No in-memory state on a second reader. A damaged journal must still fail closed.
    path = tmp_path / ".pending-revocations.json"
    path.write_text("{")
    path.chmod(0o600)
    assert type(store)(store.path).list_prices(task)[0]["offers"] == [original]
    path.unlink()
    assert type(store)(store.path).list_prices(task)[0]["offers"] == [original]


def test_database_only_backup_cannot_resurrect_pending_conditions(tmp_path, monkeypatch):
    import pytest
    from backend import expansion_jobs, maintenance

    worker, _, _ = setup(tmp_path, monkeypatch)
    store = worker.store
    task = store.list_tasks()[0]["id"]
    store.enqueue(task, NOW)
    run = store.claim(NOW)["id"]
    original = {"source": "Ct", "price_minor": 10000}
    enriched = dict(original, baggage_kg=15)
    store.record_price(run, DAY, "Ct", NOW, "price", 10000, offers=[original])
    store.enrich_offers(run, DAY, "Ct", [enriched])
    backup = tmp_path / "snapshot"
    copy_pages = maintenance._copy_pages

    def revoke_during_copy(src, dst):
        copy_pages(src, dst)
        expansion_jobs.record_revocation(store.path.parent, task, run, DAY.isoformat(), 1, [(original, enriched)])

    monkeypatch.setattr(maintenance, "_copy_pages", revoke_during_copy)
    with pytest.raises(ValueError, match="pending revocation"):
        maintenance.backup_database(store.path, backup)
    assert not backup.exists()
    monkeypatch.setattr(maintenance, "_copy_pages", copy_pages)
    with pytest.raises(ValueError, match="pending revocation"):
        maintenance.backup_database(store.path, backup)
    worker._flush_revocations()
    maintenance.backup_database(store.path, backup)
    target = tmp_path / "fresh"
    target.mkdir(mode=0o700)
    maintenance.restore_database(backup, target / "restored")
    assert type(store)(target / "restored").list_prices(task)[0]["offers"] == [original]
