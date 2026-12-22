import json
from unittest.mock import Mock

import state_util
from backend import stops
from backend.channels import Channels
from backend.worker import Worker


def test_orphan_alert_requires_unheld_round_lock(tmp_path, monkeypatch):
    state = tmp_path / stops.STATE
    state.write_text(json.dumps({'request_blocked': 'detail_in_flight'}))
    worker = object.__new__(Worker)
    worker.data_dir = tmp_path
    worker.channels = object.__new__(Channels)
    warn = Mock(return_value=(True, None))
    monkeypatch.setattr(worker.channels, 'reserve_operational', warn, raising=False)
    status = stops.current(tmp_path)
    fd = state_util.try_acquire_lock(state)
    try:
        worker._notify_orphan(status)
        warn.assert_not_called()
    finally:
        import os
        os.close(fd)
    worker._notify_orphan(status)
    warn.assert_called_once()
    assert json.loads(state.read_text())['request_blocked'] == 'detail_in_flight'


def test_orphan_rechecks_state_under_round_lock(tmp_path, monkeypatch):
    worker = object.__new__(Worker)
    worker.data_dir = tmp_path
    worker.channels = object.__new__(Channels)
    warn = Mock(return_value=(True, None))
    monkeypatch.setattr(worker.channels, 'reserve_operational', warn, raising=False)
    worker._notify_orphan(stops.Status(kind='in_flight'))
    warn.assert_not_called()


def test_orphan_tick_restart_pauses_due_detail_and_notifies_once(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from backend.contracts import TaskSpec
    from backend.store import Store, migrate

    migrate(tmp_path / 'monitor.sqlite3')
    now = datetime.now(UTC)
    store = Store(tmp_path / 'monitor.sqlite3')
    store.create_task(TaskSpec(name='detail', origin='TPE', destination='BKI',
                               rolling_days=1, mode='detail', sources=('EzTravel',)), now)
    state = tmp_path / stops.STATE
    state_util.atomic_write_json(state, {'request_blocked': 'detail_in_flight'})
    observations = []
    write = state_util.atomic_write_json

    def observe_lock(stage):
        import os
        fd = state_util.try_acquire_lock(state)
        observations.append((stage, fd is None))
        if fd is not None:
            os.close(fd)

    def reserve(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if path.name == '.stop-telegram.json.orphan':
            observe_lock('reserved')

    def deliver(*args):
        observe_lock('sending')
        return True

    monkeypatch.setattr('backend.channels.atomic_write_json', reserve)
    send = Mock(side_effect=deliver)
    fetch = Mock(side_effect=AssertionError('unexpected provider request'))
    monkeypatch.setattr(Channels, 'enabled_revisions', lambda self, **kw: {'telegram': 'fake'})
    monkeypatch.setattr(Channels, '_send_once', send)
    monkeypatch.setattr(Worker, 'run_one', fetch)
    for _ in range(2):
        worker = Worker(tmp_path, now=lambda: now)
        assert worker.tick() is None
        assert worker.tick() is None
    assert observations == [('reserved', True), ('sending', False)]
    send.assert_called_once()
    assert send.call_args.args[0] == 'telegram'
    fetch.assert_not_called()
    assert store.list_runs() == []
    assert json.loads(state.read_text())['request_blocked'] == 'detail_in_flight'
