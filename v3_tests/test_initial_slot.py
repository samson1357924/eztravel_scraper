"""The first pending slot belongs to the schedule, not to the last edit."""
import pytest

from backend.store import Store, migrate, utc
from v3_tests.test_schedule_jitter import SPEC, at


@pytest.mark.parametrize("origin", ["create", "enable", "repair"])
def test_first_slot_survives_edits_and_restart(tmp_path, origin):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = SPEC.model_copy(update={"interval_minutes": 5})
    task = store.create_task(spec.model_copy(update={"enabled": origin != "enable"}), at(0))
    key = task["id"]
    if origin == "repair":
        with store.write() as conn:
            conn.exec_driver_sql("UPDATE monitor_tasks SET spec='bad'")
    if origin != "create":
        task = store.update_task(key, spec, task["version"], at(1))
    for tick in (2, 3):
        task = store.update_task(key, spec.model_copy(update={"name": str(tick)}), task["version"], at(tick))
    first = 0 if origin == "create" else 1
    assert task["updated_at"] == utc(at(3))
    assert task["next_run_at"] == utc(at(first))
    store = Store(path)
    (run,) = store.enqueue_due(at(first + 8))
    assert run["task_id"] == key
    assert task["initial_due_at"] == utc(at(first))
    assert store.list_tasks()[0]["initial_due_at"] is None
    assert store.get_task(key)["next_run_at"] == utc(at(first + 300))


def test_edit_at_ordinary_due_does_not_restore_initial_slot(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    task = store.create_task(SPEC, at(0))
    (run,) = store.enqueue_due(at(0))
    store.cancel(run["id"], at(0))
    store.update_task(task["id"], SPEC.model_copy(update={"name": "edit"}), 1, at(1800))
    assert Store(path).enqueue_due(at(1850)) == []


def test_saturated_batch_preserves_unconsumed_initial_slot(tmp_path):
    from backend.schema import monitor_tasks

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    with store.write() as conn:
        conn.execute(monitor_tasks.insert(), [
            dict(id=f"{i:03}", version=1, created_at=utc(at(0)), updated_at=utc(at(0)),
                 next_run_at=utc(at(0)), initial_due_at=utc(at(0)),
                 spec=SPEC.model_copy(update={"schedule_jitter_enabled": i == 100}).model_dump(mode="json"))
            for i in range(101)
        ])
    assert len(store.enqueue_due(at(0))) == 100
    (last,) = Store(path).enqueue_due(at(60))
    assert store.get_task(last["task_id"])["initial_due_at"] is None


def downgrade(store):
    from alembic import command
    from alembic.config import Config
    from backend.database import MIGRATIONS

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0017")


def test_backup_upgrade_and_guarded_downgrade(tmp_path):
    from backend import maintenance

    plain = SPEC.model_copy(update={"schedule_jitter_enabled": False})
    old, backup, copy = (tmp_path / name for name in ("old", "backup", "copy"))
    migrate(old, "0017")
    task = Store(old).create_task(plain, at(0))
    maintenance.backup_database(old, backup)
    maintenance.restore_database(backup, copy)
    migrate(copy)
    store = Store(copy)
    key = task["id"]
    assert store.get_task(key)["initial_due_at"] == utc(at(0))
    store.update_task(key, plain.model_copy(update={"name": "edited"}), 1, at(1))
    with pytest.raises(RuntimeError, match="initial slot"):
        downgrade(store)
    assert store.schema_ready()
    (first,) = store.enqueue_due(at(46))
    assert first["task_id"] == key
    downgrade(store)
    assert Store(copy).get_task(key)["next_run_at"] == utc(at(1846))
    migrate(copy)
    assert Store(copy).get_task(key)["initial_due_at"] is None


def test_promotion_edit_and_restored_normal_are_not_initial(tmp_path):
    from backend.contracts import PromotionWindow

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    key = store.create_task(SPEC, at(0))["id"]
    (run,) = store.enqueue_due(at(0))
    store.cancel(run["id"], at(0))
    window = PromotionWindow(start_at=at(500), end_at=at(1200), timezone="UTC", interval_minutes=5)
    promoted = SPEC.model_copy(update={"promotion": window})
    for version, tick in enumerate((600, 1800), 1):
        task = store.update_task(key, promoted.model_copy(update={"name": str(tick)}), version, at(tick))
        assert task["next_run_at"] == utc(at(tick))
        assert task["initial_due_at"] is None
    assert store.enqueue_due(at(1851)) == []


def test_migrate_first_slot_after_legacy_rename(tmp_path):
    path = tmp_path / "db"
    migrate(path, "0017")
    store = Store(path)
    plain = SPEC.model_copy(update={"schedule_jitter_enabled": False})
    key = store.create_task(plain, at(0))["id"]
    store.update_task(key, plain.model_copy(update={"name": "edited"}), 1, at(1))
    migrate(path)
    store = Store(path)
    task = store.update_task(key, SPEC, 2, at(2))
    assert task["initial_due_at"] == utc(at(0))
    assert len(store.enqueue_due(at(51))) == 1


def test_mixed_due_pages_do_not_leave_a_false_backlog(tmp_path):
    from backend.schema import monitor_tasks

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    with store.write() as conn:
        conn.execute(monitor_tasks.insert(), [
            dict(id=str(i), version=1, created_at=utc(at(0)), updated_at=utc(at(0)),
                 next_run_at=utc(at(0)), initial_due_at=utc(at(0)),
                 spec=SPEC.model_copy(update={"schedule_jitter_enabled": i < 60}).model_dump(mode="json"))
            for i in range(120)
        ])
    assert len(store.enqueue_due(at(0))) == 100
    assert store.schedule_jitter.backlog is None
    assert len(store.enqueue_due(at(51))) == 20


@pytest.mark.parametrize("field,value", [
    ("schedule_jitter_enabled", True),
    ("schedule_jitter_ratio", 0.1),
    ("schedule_jitter_max_seconds", 15),
    ("request_jitter_enabled", True),
    ("request_delay_min_seconds", 1.1),
    ("request_delay_max_seconds", 10),
])
@pytest.mark.parametrize("location", ["task", "deleted", "queued", "finished"])
def test_downgrade_preserves_incompatible_settings(tmp_path, field, value, location):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    plain = SPEC.model_copy(update={"schedule_jitter_enabled": False})
    task = store.create_task(plain.model_copy(update={field: value}), at(0))
    key = task["id"]
    if location == "deleted":
        store.delete_task(key, 1)
    elif location in ("queued", "finished"):
        (run,) = store.enqueue_due(at(0))
        if location == "finished":
            assert store.claim(at(1))["id"] == run["id"]
            store.finish(run["id"], "failed", at(2))
        # Isolate the snapshot guard even when every current task is compatible.
        store.update_task(key, plain.model_copy(update={field: getattr(plain, field)}), 1, at(3))
        with store.engine.connect() as conn:
            assert field not in conn.exec_driver_sql("SELECT spec FROM monitor_tasks").scalar_one()

    def state():
        with store.engine.connect() as conn:
            return (
                conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(),
                conn.exec_driver_sql("SELECT spec, initial_due_at, next_run_at FROM monitor_tasks").one(),
                conn.exec_driver_sql("SELECT snapshot, status FROM runs").all(),
            )

    before = state()
    assert before[0] == "0018"
    with pytest.raises(RuntimeError, match="jitter"):
        downgrade(store)
    assert state() == before
