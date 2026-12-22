import json
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config

from backend import maintenance
from backend.contracts import TaskSpec
from backend.database import Database, MIGRATIONS, migrate
from backend.store import Store


def downgrade(path):
    config = Config()
    config.set_main_option('script_location', str(MIGRATIONS).replace('%', '%%'))
    with Database(path).engine.begin() as conn:
        config.attributes['connection'] = conn
        command.downgrade(config, '0016')


def test_upgrade_preserves_normal_schedule_and_downgrades(tmp_path):
    path = tmp_path / 'db'
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    store.create_task(TaskSpec(name='trip', origin='TPE', destination='KIX', rolling_days=2), now)
    # Start from a real 0016 database containing an existing task.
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


@pytest.mark.parametrize('field', ['promotion', 'normal_due_at', 'schedule_retired', 'promotion_normal_due_at', 'promotion_schedule_version', 'snapshot'])
def test_downgrade_guards_promotion(tmp_path, field):
    path = tmp_path / 'db'
    migrate(path)
    store = Store(path)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    task = store.create_task(TaskSpec(name='trip', origin='TPE', destination='KIX', rolling_days=2), now)
    store.enqueue(task['id'], now)
    with store.engine.begin() as conn:
        if field == 'promotion':
            spec = json.loads(conn.exec_driver_sql('SELECT spec FROM monitor_tasks').scalar_one())
            spec['promotion'] = {'start': '2027-01-01'}
            conn.exec_driver_sql('UPDATE monitor_tasks SET spec=?', (json.dumps(spec),))
        elif field == 'schedule_retired':
            conn.exec_driver_sql("UPDATE monitor_tasks SET schedule_retired=1")
        elif field == 'snapshot':
            conn.exec_driver_sql("UPDATE runs SET snapshot=json_set(snapshot, '$.promotion', json('{}'))")
        elif field == 'promotion_schedule_version':
            conn.exec_driver_sql('UPDATE runs SET promotion_schedule_version=1')
        elif field == 'promotion_normal_due_at':
            conn.exec_driver_sql("UPDATE runs SET promotion_normal_due_at='2027-01-01T01:00:00+00:00'")
        else:
            conn.exec_driver_sql("UPDATE monitor_tasks SET normal_due_at='2027-01-01T00:00:00+00:00'")
    with pytest.raises(RuntimeError, match='promotion'):
        downgrade(path)
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() == '0017'


def test_restore_stop_detail_then_upgrade_and_downgrade(tmp_path):
    source, backup, copy = (tmp_path / name for name in ('source', 'backup', 'copy'))
    migrate(source)
    store = Store(source)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    task = store.create_task(TaskSpec(name='trip', origin='TPE', destination='KIX', rolling_days=2), now)
    store.enqueue(task['id'], now)
    downgrade(source)
    with store.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE runs SET stop_detail='legacy-evidence'")
        original = conn.exec_driver_sql("SELECT snapshot, stop_detail FROM runs").one()
    maintenance.backup_database(source, backup)
    maintenance.restore_database(backup, copy)
    before = Store(copy)
    assert not before.schema_ready()
    assert before.get_task(task['id'])['next_run_at'] == task['next_run_at']
    assert len(before.list_runs()) == 1
    migrate(copy)
    upgraded = Store(copy)
    assert upgraded.schema_ready()
    with upgraded.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT snapshot, stop_detail FROM runs").one() == original
        assert conn.exec_driver_sql("SELECT schedule_retired, normal_due_at FROM monitor_tasks").one() == (0, None)
        assert conn.exec_driver_sql("SELECT promotion_normal_due_at, promotion_schedule_version FROM runs").one() == (None, None)
    downgrade(copy)
    with upgraded.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT snapshot, stop_detail FROM runs").one() == original
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == '0016'
