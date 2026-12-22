"""Resolve an expansion request against a complete immutable catalog."""
from datetime import date, datetime

from sqlalchemy import select

from .catalog_read import _observations, _source, _offer
from .contracts import TaskSpec
from .database import Conflict, NotFound
from .schema import fare_catalog_entries as entries, price_observations as prices


def lookup_offer(store, task_id, run_id, day, *, version, source, ordinal):
    task = store.get_task(task_id, version=version)
    run = store.get_run(run_id)
    if run['task_id'] != task_id:
        raise NotFound('unknown run')
    spec = TaskSpec.model_validate(run['snapshot'])
    current = TaskSpec.model_validate(task['spec'])
    if (run['task_version'] != version or current != spec or spec.mode != 'detail'
            or spec.enrichment_policy == 'never' or run['status'] not in ('succeeded', 'scope_gap') or run['cancel_requested']
            or not run['finished_at'] or source not in spec.sources
            or type(ordinal) is not int or ordinal < 0 or type(day) is not date):
        raise Conflict('ineligible expansion')
    try:
        with store.engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            rows = _observations(conn, run, spec, day)
            states = [_source(conn, rows, spec, name, day.isoformat()) for name in spec.sources]
            if any(state['status'] != 'full' for state in states):
                raise Conflict('incomplete catalog')
            for name in spec.sources:
                owner_row = rows[name, spec.fare_scope]
                diagnostic = conn.scalar(select(prices.c.diagnostic).where(prices.c.id == owner_row.id))
                if not isinstance(diagnostic, dict) or diagnostic.get('cached') is not False:
                    raise Conflict('cached or unverifiable observation')
                if datetime.fromisoformat(owner_row.observed_at) < datetime.fromisoformat(run['started_at']):
                    raise Conflict('observation predates run')
            owner = rows[source, spec.fare_scope]
            row = conn.execute(select(entries).where(
                entries.c.observation_id == owner.id, entries.c.ordinal == ordinal
            )).mappings().one_or_none()
            if row is None:
                raise NotFound('unknown offer')
            offer = _offer(dict(row, source=source), spec, day, owner.observed_at)
            itinerary = offer.get('itinerary')
            if not isinstance(itinerary, dict) or itinerary.get('kind') not in (
                    'direct', 'connecting', 'stopover'):
                raise Conflict('missing or unknown itinerary')
            if spec.fare_scope != 'all' and itinerary['kind'] != spec.fare_scope:
                raise Conflict('offer outside fare scope')
            oldest = min(state['observed_at'] for state in states)
            for key in ('ordinal', 'kind', 'observed_at'):
                offer.pop(key, None)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise Conflict('invalid catalog') from exc
    store.get_task(task_id, version=version)
    return spec, offer, oldest
