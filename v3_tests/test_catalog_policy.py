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
    assert update_policy(store, version=2, days=30) == {"version": 2, "days": 30}
    with pytest.raises(Conflict):
        update_policy(store, version=1, days=30)


def test_noop_default_policy_save_does_not_block_downgrade(tmp_path):
    path = tmp_path / "db"
    migrate(path)
    store = Database(path)
    assert update_policy(store, version=1, days=None) == {"version": 1, "days": None}
    with pytest.raises(Conflict):
        update_policy(store, version=2, days=None)
    downgrade(store)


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


def test_capacity_uses_utc_order_for_offset_timestamps(tmp_path):
    store = history(tmp_path / "db", count=2)
    with store.engine.begin() as conn:
        ids = conn.execute(
            text("SELECT id FROM price_observations ORDER BY departure_date")
        ).scalars().all()
        # The first local string sorts after the second, but is one hour earlier
        # once both timestamps are normalized to UTC.
        conn.execute(
            text("UPDATE price_observations SET observed_at=:stamp WHERE id=:id"),
            [
                {"id": ids[0], "stamp": "2019-12-01T01:00:00+02:00"},
                {"id": ids[1], "stamp": "2019-12-01T00:00:00+00:00"},
            ],
        )

    now = datetime(2020, 1, 1, tzinfo=UTC)
    report = capacity(store, now)
    expected_days = (now - datetime(2019, 11, 30, 23, tzinfo=UTC)).total_seconds() / 86400
    assert report["growth_basis_days"] == expected_days


@pytest.mark.parametrize("stamp_sql", ["'not a timestamp'", "CAST(x'ff' AS TEXT)"])
def test_capacity_ignores_invalid_and_undecodable_timestamps(tmp_path, stamp_sql):
    store = history(tmp_path / "db", count=2)
    with store.engine.connect() as conn:
        ids = conn.exec_driver_sql(
            "SELECT id FROM price_observations ORDER BY departure_date"
        ).scalars().all()
    with store.engine.begin() as conn:
        for ident in ids:
            conn.exec_driver_sql(
                f"UPDATE price_observations SET observed_at={stamp_sql} WHERE id=?",
                (ident,),
            )

    report = capacity(store, datetime(2020, 1, 1, tzinfo=UTC))
    assert report["growth_basis_days"] is None
    assert report["growth_bytes_per_day"] == 0
    assert report["forecast_30d_bytes"] == report["active_bytes"]


def test_empty_old_catalog_does_not_set_growth_start(tmp_path):
    store = history(tmp_path / "db", count=2)
    with store.engine.connect() as conn:
        ids = conn.exec_driver_sql(
            "SELECT id FROM price_observations ORDER BY departure_date"
        ).scalars().all()
    with store.engine.begin() as conn:
        conn.exec_driver_sql(
            "DELETE FROM fare_catalog_entries WHERE observation_id=?", (ids[0],)
        )
        conn.exec_driver_sql(
            "UPDATE fare_catalogs SET offer_count=0, detail_bytes=0 WHERE observation_id=?",
            (ids[0],),
        )
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at='2010-01-01T00:00:00+00:00' WHERE id=?",
            (ids[0],),
        )
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at='2019-12-01T00:00:00+00:00' WHERE id=?",
            (ids[1],),
        )

    report = capacity(store, datetime(2020, 1, 1, tzinfo=UTC))
    assert report["active_catalogs"] == 2
    assert report["active_bytes"] > 0
    assert report["growth_basis_days"] == 31
