"""Offline eligibility checks for explicit catalog expansion."""
from datetime import timedelta

import pytest

from backend.database import Conflict, NotFound
from backend.expansion_lookup import lookup_offer
from backend.schema import price_observations
from v3_tests import test_scope_record
from v3_tests.test_catalog_store import catalog
from v3_tests.test_scope_record import DAY, NOW, others, record

active = test_scope_record.active


def setup(active, **kwargs):
    store, key, run = active
    from v3_tests.test_itinerary import classify, nonstop

    offers = others(383400)['all']['offers']
    offers.append(dict(
        source='Ct', price_minor=450000,
        itinerary=classify([dict(nonstop(), stopList=[{}])]),
    ))
    record(active, catalog=catalog(*offers), **kwargs)
    store.finish(run, 'succeeded', NOW, completed=1)
    return store, key, run


def lookup(args, ordinal=0, **kwargs):
    return lookup_offer(*args, DAY, version=1, source='Ct', ordinal=ordinal, **kwargs)


def test_lookup_valid_and_exact_ordinal(active):
    args = setup(active)
    spec, offer, stamp = lookup(args, ordinal=1)
    assert spec.origin == 'BKI'
    assert offer == others(383400)['all']['offers'][1]
    assert stamp == NOW
    with pytest.raises(NotFound):
        lookup_offer(*args, DAY, version=1, source='Ct', ordinal=999)


def test_direct_scope_rejects_connecting_offer(active):
    args = setup(active)
    with pytest.raises(Conflict):
        lookup(args, ordinal=0)


def test_direct_scope_rejects_stopover_offer(active):
    args = setup(active)
    with pytest.raises(Conflict):
        lookup(args, ordinal=2)


def test_all_scope_allows_stopover_offer(tmp_path):
    from backend.contracts import TaskSpec
    from backend.database import migrate
    from backend.store import Store
    from v3_tests.test_itinerary import classify, nonstop

    path = tmp_path / 'monitor.sqlite3'
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name='Synthetic', origin='BKI', destination='TPE', start_date=DAY, end_date=DAY,
        enrich_conditions=True, sources=('Ct',),
    )
    key = store.create_task(spec, NOW)['id']
    store.enqueue(key, NOW)
    run = store.claim(NOW)['id']
    offer = dict(
        source='Ct', price_minor=420000,
        itinerary=classify([dict(nonstop(), stopList=[{}])]),
    )
    store.record_price(
        run, DAY, 'Ct', NOW, 'price', 420000, complete=True, offers=[offer],
        diagnostic={'cached': False}, catalog=catalog(offer),
    )
    store.finish(run, 'succeeded', NOW, completed=1)
    _, expanded, _ = lookup((store, key, run), ordinal=0)
    assert expanded['itinerary']['kind'] == 'stopover'


@pytest.mark.parametrize("itinerary", [None, {"kind": "unknown", "legs": []}])
def test_lookup_rejects_missing_or_unknown_itinerary(active, monkeypatch, itinerary):
    args = setup(active)
    offer = {} if itinerary is None else {"itinerary": itinerary}
    monkeypatch.setattr("backend.expansion_lookup._offer", lambda *args, **kwargs: offer)
    with pytest.raises(Conflict):
        lookup(args, ordinal=1)


def test_cached_rejected(active):
    args = setup(active, diagnostic={'cached': True})
    with pytest.raises(Conflict):
        lookup(args)


def test_invalid_and_stale(active):
    args = setup(active)
    store, key, run = args
    with pytest.raises(Conflict):
        lookup_offer(*args, NOW, version=1, source='Ct', ordinal=0)
    with pytest.raises(Conflict):
        lookup_offer(*args, DAY, version=2, source='Ct', ordinal=0)
    with store.write() as conn:
        conn.execute(price_observations.update().where(price_observations.c.run_id == run).values(
            observed_at=(NOW - timedelta(seconds=1)).isoformat()))
    with pytest.raises(Conflict):
        lookup(args)


def test_malformed_payload_rejected(active):
    args = setup(active)
    with args[0].write() as conn:
        conn.exec_driver_sql("UPDATE fare_catalog_entries SET payload = ? WHERE ordinal = 0", (b'{',))
    with pytest.raises(Conflict):
        lookup(args)


def test_pruned_header_rejected(active):
    args = setup(active)
    with args[0].write() as conn:
        conn.exec_driver_sql('UPDATE fare_catalogs SET pruned = 1')
    with pytest.raises(Conflict):
        lookup(args)


def test_cached_other_source_rejected(tmp_path):
    from backend.database import migrate
    from backend.store import Store
    from v3_tests.test_itinerary import classify, nonstop
    from v3_tests.test_scoped_round import task_spec

    path = tmp_path / 'monitor.sqlite3'
    migrate(path)
    store = Store(path)
    key = store.create_task(task_spec(enrichment='manual', sources=('Ct', 'EzTravel')), NOW)['id']
    store.enqueue(key, NOW)
    run = store.claim(NOW)['id']
    item = dict(source='Ct', price_minor=408200, itinerary=classify([nonstop()]))
    store.record_price(run, DAY, 'Ct', NOW, 'price', 408200, offers=[item],
                       catalog=catalog(item), diagnostic={'cached': False})
    store.record_price(run, DAY, 'EzTravel', NOW, 'sold_out', complete=True,
                       catalog=catalog(), diagnostic={'cached': True})
    store.finish(run, 'succeeded', NOW, completed=2)
    with pytest.raises(Conflict, match='cached'):
        lookup((store, key, run))
