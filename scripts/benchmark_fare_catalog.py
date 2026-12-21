"""Disposable, synthetic-only SQLite fare catalog capacity benchmark."""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import text

from backend.contracts import FareOffer, TaskSpec
from backend.database import migrate
from backend.services import MonitorService

NOW = datetime(2020, 1, 1, tzinfo=UTC)
DAY = NOW.date() + timedelta(days=15)
COUNT = 100
PAGE = 20


def size(path):
    return sum(p.stat().st_size for p in (path, Path(str(path) + '-wal')) if p.exists())


def offers(count):
    result = []
    for i in range(count):
        item = dict(price_minor=300000 + i * 100, source='Ct', itinerary=dict(
            kind='direct', legs=[dict(departure_city='TPE', departure_airport='TPE',
                arrival_city='NRT', arrival_airport='NRT', departure=f'{DAY}T08:00:00',
                arrival=f'{DAY}T12:00:00', stop_count=0)]))
        result.append(FareOffer.model_validate(item).model_dump(exclude_none=True))
    return result


def run(root, count):
    path = root / 'monitor.sqlite3'
    migrate(path)
    store = MonitorService(root)
    spec = TaskSpec(name='Synthetic', origin='TPE', destination='NRT', start_date=DAY,
                    end_date=DAY, interval_minutes=720, sources=['Ct'])
    task = store.create_task(spec, NOW)['id']
    all_offers = offers(max(count, 3))
    catalog = {'offers': all_offers, 'truncated': False}
    with store.engine.connect() as hold:
        before = size(path)
        start = perf_counter()
        for _ in range(COUNT):
            rid = store.enqueue(task, NOW)['id']
            claimed = store.claim(NOW)
            if claimed is None or claimed['id'] != rid:
                raise RuntimeError('failed to claim the queued run')
            kw = {'catalog': catalog} if count else {}
            kw['offers'] = all_offers[:3]
            store.record_price(rid, DAY, 'Ct', NOW, 'price', 300000, **kw)
            store.finish(rid, 'succeeded', NOW, completed=1, requests=1)
        elapsed = perf_counter() - start
        total = size(path)
        times = {}
        if count:
            for label, offset in [('first', 0), ('late', count - PAGE)]:
                start = perf_counter()
                query = text('''
                    SELECT ordinal, price_minor, kind, payload
                    FROM fare_catalog_entries
                    WHERE observation_id = (
                        SELECT observation_id FROM fare_catalogs
                        ORDER BY observation_id LIMIT 1
                    )
                    ORDER BY ordinal LIMIT :limit OFFSET :offset
                ''')
                rows = hold.execute(
                    query, {'limit': PAGE, 'offset': offset}
                ).all()
                times[label] = (perf_counter() - start) * 1000
                if len(rows) != PAGE or rows[0][0] != offset:
                    raise RuntimeError(f'invalid {label} catalog page')
        if hold.exec_driver_sql('PRAGMA integrity_check').scalar() != 'ok':
            raise RuntimeError('SQLite integrity check failed')
        if hold.exec_driver_sql('PRAGMA foreign_key_check').all():
            raise RuntimeError('SQLite foreign key check failed')
        wal = Path(str(path) + '-wal')
        wal_bytes = wal.stat().st_size if wal.exists() else 0
        hold.commit()
        checkpoint = hold.exec_driver_sql('PRAGMA wal_checkpoint(TRUNCATE)').one()
        if checkpoint[0] != 0:
            raise RuntimeError('SQLite WAL checkpoint was busy')
        checkpointed = path.stat().st_size
    store.engine.dispose()
    return {'total_main_and_wal_bytes': total, 'growth_bytes': total - before,
            'wal_bytes_before_checkpoint': wal_bytes, 'checkpointed_main_bytes': checkpointed,
            'write_seconds': elapsed, 'page_ms': times}


def main():
    with TemporaryDirectory(prefix='fare-catalog-benchmark-') as tmp:
        root = Path(tmp)
        results = {}
        for count in (0, 100, 500):
            directory = root / str(count)
            directory.mkdir(mode=0o700)
            results[str(count)] = run(directory, count)
        baseline = results['0']['checkpointed_main_bytes']
        for count in (100, 500):
            result = results[str(count)]
            delta = (result['checkpointed_main_bytes'] - baseline) / COUNT
            result['incremental_bytes_per_observation'] = delta
            result['projected_incremental_bytes_per_day_at_576'] = delta * 576
            result['projection_bytes_per_30_days'] = delta * 576 * 30
        print(json.dumps({'observations': COUNT, 'results': results}, indent=2))


if __name__ == '__main__':
    main()
