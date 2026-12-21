from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from backend.catalog_policy import capacity, read_policy, update_policy
from backend.database import Conflict, Database, migrate
from v3_tests.test_catalog_migration import downgrade, history
from v3_tests.test_retention_integrity import START


def test_policy_and_capacity(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    store = Database(path)
    with store.engine.connect() as conn:
        assert read_policy(conn) == {"version": 1, "days": None}
    assert update_policy(store, version=1, days=30) == {"version": 2, "days": 30}
    with pytest.raises(Conflict):
        update_policy(store, version=1, days=None)
    for value in (0, 3651, True, 1.5, "1"):
        with pytest.raises(ValueError):
            update_policy(store, version=2, days=value)
    report = capacity(store, datetime(2026, 1, 1, tzinfo=UTC))
    assert (
        report["active_catalogs"]
        == report["active_offers"]
        == report["active_bytes"]
        == 0
    )
    assert report["forecast_30d_bytes"] == 0
    assert report["db_bytes"] > 0 and report["free_bytes"] > 0
    with pytest.raises(RuntimeError):
        downgrade(store)
    with store.engine.connect() as conn:
        assert read_policy(conn) == {"version": 2, "days": 30}


def test_schema_enforces_singleton_and_valid_values(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    store = Database(path)
    with pytest.raises(Exception):
        with store.engine.begin() as conn:
            conn.execute(text("UPDATE catalog_policy SET days=0"))
    with pytest.raises(Exception):
        with store.engine.begin() as conn:
            conn.execute(text("INSERT INTO catalog_policy VALUES (2,1,NULL)"))


def test_capacity_counts_active_and_summary_only(tmp_path):
    store = history(tmp_path / "db", count=2)
    with store.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE fare_catalogs SET pruned=1 WHERE observation_id=(SELECT observation_id FROM fare_catalogs LIMIT 1)"
            )
        )
    report = capacity(store, START.replace(tzinfo=UTC))
    assert report["active_catalogs"] == 1
    assert report["pruned_catalogs"] == 1
    assert report["active_offers"] == 4
    assert report["active_bytes"] > 0
    assert report["growth_basis_days"] == 1
    assert report["forecast_30d_bytes"] == 31 * report["active_bytes"]


def test_summary_only_excludes_companion_scope_and_calendar(tmp_path):
    store = history(tmp_path / "db", catalog=False)
    with store.engine.begin() as conn:
        conn.execute(
            text("""INSERT INTO price_observations
            (id, run_id, task_id, origin, destination, source, mode, departure_date,
             observed_at, status, complete, verified, price_minor, currency, scope, selected)
            SELECT 'companion', run_id, task_id, origin, destination, source, mode,
             departure_date, observed_at, status, complete, verified, price_minor,
             currency, 'direct', 0 FROM price_observations LIMIT 1""")
        )
        conn.execute(
            text("""INSERT INTO price_observations
            (id, run_id, task_id, origin, destination, source, mode, departure_date,
             observed_at, status, complete, verified, price_minor, currency, scope, selected)
            SELECT 'calendar', run_id, task_id, origin, destination, source, 'calendar',
             '2026-12-31', observed_at, status, complete, verified, price_minor,
             currency, 'all', 1 FROM price_observations LIMIT 1""")
        )
    assert capacity(store, START)["summary_only_observations"] == 1
