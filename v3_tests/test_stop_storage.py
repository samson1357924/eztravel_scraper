"""Run diagnostics at the offline migration and damaged-data boundaries."""

from datetime import UTC, datetime
import json

from alembic import command
from alembic.config import Config
import pytest

from backend import cli, maintenance
from backend.contracts import TaskSpec
from backend.database import Conflict, MIGRATIONS, migrate
from backend.dto import Run
from backend.store import Store

NOW = datetime(2027, 1, 1, tzinfo=UTC)
TRIP = TaskSpec(name="trip", origin="TPE", destination="BKI", rolling_days=1)
STOP = dict(stop_detail="http_403", stop_origin="response", stop_source="Ct")
UNKNOWN = dict.fromkeys(STOP)


def _begin(store, key):
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    return rid


def _facts(row):
    Run.model_validate(row)
    return {k: row[k] for k in STOP}


@pytest.mark.parametrize("revision", ["0014", "0015"])
def test_offline_status_before_migration(tmp_path, capsys, revision):
    path = tmp_path / "monitor.sqlite3"
    migrate(path, revision)
    store = Store(path)

    def status():
        assert cli.main(["--data-dir", str(tmp_path), "status"]) == 0
        return json.loads(capsys.readouterr().out)["runs"]

    assert status() == store.list_runs() == []
    key = store.create_task(TRIP, NOW)["id"]
    first = _begin(store, key)
    store.finish(first, "failed", NOW, error="rate_limited")
    second = _begin(store, key)
    with pytest.raises(Conflict, match="migrate"):
        store.finish(second, "failed", NOW, error="rate_limited", requests=1, **STOP)
    assert status() == store.list_runs() == [store.get_run(second), store.get_run(first)]
    assert store.list_runs(key, limit=1, offset=1) == [store.get_run(first)]
    assert all(_facts(row) == UNKNOWN for row in status())

    migrate(path)
    store = Store(path)
    store.finish(second, "failed", NOW, error="rate_limited", requests=1, **STOP)
    assert [_facts(row) for row in status()] == [STOP, UNKNOWN]


def test_bad_optional_stop_facts_do_not_hide_runs(tmp_path):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    key = store.create_task(TRIP, NOW)["id"]
    old = _begin(store, key)
    store.finish(old, "failed", NOW, error="rate_limited")
    rid = _begin(store, key)
    store.finish(rid, "failed", NOW, error="rate_limited", requests=1, **STOP)
    for assignment, expected in (
        ("stop_detail='future'", UNKNOWN),
        ("stop_detail=CAST(x'ff' AS TEXT)", UNKNOWN),
        ("stop_source=CAST(x'ff' AS TEXT)", dict(STOP, stop_source=None)),
        ("stop_origin=x'ff'", dict(STOP, stop_origin=None, stop_source=None)),
        ("stop_origin='local_guard'", dict(STOP, stop_origin="local_guard", stop_source=None)),
        ("stop_detail='blocked'", dict(UNKNOWN, stop_detail="blocked")),
        ("error='timeout'", UNKNOWN),
    ):
        with store.write() as conn:
            conn.exec_driver_sql(
                "UPDATE runs SET stop_detail='http_403', stop_source='Ct', stop_origin='response' "
                "WHERE id=?", (rid,),
            )
            conn.exec_driver_sql(f"UPDATE runs SET {assignment} WHERE id=?", (rid,))
        assert _facts(store.get_run(rid)) == expected
        assert [_facts(row) for row in store.list_runs()] == [expected, UNKNOWN]
        assert store.list_runs(key, limit=1, offset=1) == [store.get_run(old)]


def _downgrade(store):
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0015")


def test_parse_issue_without_stop_blocks_downgrade_after_restore(tmp_path):
    db, backup, restored = (tmp_path / name for name in ("db", "backup", "restored"))
    migrate(db)
    store = Store(db)
    key = store.create_task(TRIP, NOW)["id"]
    rid = _begin(store, key)
    legacy = dict(cached=False, reason="invalid_response", http_status=200, duration_ms=25)
    facts = dict(legacy, parse_issue="routings")
    store.record_price(rid, NOW.date(), "Ct", NOW, "error", complete=False, diagnostic=facts)
    store.finish(rid, "failed", NOW, completed=1, requests=1)
    maintenance.backup_database(db, backup)
    maintenance.restore_database(backup, restored)
    copy = Store(restored)
    assert _facts(copy.get_run(rid)) == UNKNOWN
    with pytest.raises(RuntimeError, match="parse_issue"):
        _downgrade(copy)
    assert copy.schema_ready()
    assert copy.list_prices(key)[0]["diagnostic"] == facts

    for raw in (b"{", b"\xff", b"[]", b" " * 2048 + b"{}", '{"parse_issue":null}'):
        with copy.write() as conn:
            conn.exec_driver_sql("UPDATE price_observations SET diagnostic=?", (raw,))
        with pytest.raises(RuntimeError, match="price diagnostics"):
            _downgrade(copy)
        assert copy.schema_ready()
        with copy.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT diagnostic FROM price_observations").scalar() == raw

    with copy.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET diagnostic=?", (json.dumps(legacy).encode(),))
        conn.exec_driver_sql("UPDATE runs SET stop_origin='local_guard'")
    with pytest.raises(RuntimeError, match="stop diagnostics"):
        _downgrade(copy)
    with copy.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET stop_origin=NULL")
    _downgrade(copy)
    assert not Store(restored).schema_ready()
    migrate(restored)
    assert Store(restored).list_prices(key)[0]["diagnostic"] == legacy
