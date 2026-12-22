import json
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config

from backend.contracts import TaskSpec
from backend.database import Database, MIGRATIONS, migrate
from backend.store import Store


def downgrade(path):
    config = Config()
    config.set_main_option('script_location', str(MIGRATIONS).replace('%', '%%'))
    with Database(path).engine.begin() as conn:
        config.attributes['connection'] = conn
        command.downgrade(config, '0015')


def test_upgrade_preserves_normal_schedule_and_downgrades(tmp_path):
    path = tmp_path / 'db'
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    store.create_task(TaskSpec(name='trip', origin='TPE', destination='KIX', rolling_days=2), now)
    # Start from a real 0015 database containing an existing task.
    downgrade(path)
    with store.engine.connect() as conn:
        before = conn.exec_driver_sql('SELECT spec, next_run_at FROM monitor_tasks').one()
    migrate(path)
    with store.engine.connect() as conn:
        row = conn.exec_driver_sql('SELECT spec, next_run_at, normal_due_at FROM monitor_tasks').one()
    assert row[:2] == before and row[2] is None
    downgrade(path)
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT spec, next_run_at FROM monitor_tasks').one() == before


@pytest.mark.parametrize('field', ['promotion', 'normal_due_at'])
def test_downgrade_guards_promotion(tmp_path, field):
    path = tmp_path / 'db'
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    store.create_task(TaskSpec(name='trip', origin='TPE', destination='KIX', rolling_days=2), now)
    with store.engine.begin() as conn:
        if field == 'promotion':
            spec = json.loads(conn.exec_driver_sql('SELECT spec FROM monitor_tasks').scalar_one())
            spec['promotion'] = {'start': '2027-01-01'}
            conn.exec_driver_sql('UPDATE monitor_tasks SET spec=?', (json.dumps(spec),))
        else:
            conn.exec_driver_sql("UPDATE monitor_tasks SET normal_due_at='2027-01-01T00:00:00+00:00'")
    with pytest.raises(RuntimeError, match='promotion'):
        downgrade(path)
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() == '0016'
