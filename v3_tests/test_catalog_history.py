from datetime import timedelta
import json

from sqlalchemy import event, select

from backend.schema import fare_catalogs, monitor_tasks, price_observations, runs
from backend.services import MonitorService
from backend.store import migrate
from v3_tests.test_catalog_migration import history
from v3_tests.test_retention_integrity import DAY as HISTORY_DAY
from v3_tests.test_scope_record import DAY, NOW
from v3_tests.test_scoped_round import task_spec


def test_history_catalog_follows_selected_owner_across_scopes_and_dates(tmp_path):
    migrate(tmp_path / "monitor.sqlite3")
    store = MonitorService(tmp_path)
    key = store.create_task(
        task_spec(direct_only=True, retain_connecting=True, sources=("Ct",)), NOW
    )["id"]
    store.enqueue(key, NOW)
    run = store.claim(NOW)["id"]
    stamp = NOW.isoformat()
    with store.write() as conn:
        for n, (status, header) in enumerate(
            (
                ("price", False),
                ("price", True),
                ("price", True),
                ("error", True),
                ("error", False),
            )
        ):
            day = (DAY + timedelta(days=n)).isoformat()
            for scope, selected in (
                ("direct", True),
                ("all", False),
                ("connecting", False),
            ):
                ident = f"{n}-{scope}"
                conn.execute(
                    price_observations.insert().values(
                        id=ident,
                        run_id=run,
                        task_id=key,
                        origin="BKI",
                        destination="TPE",
                        source="Ct",
                        mode="detail",
                        departure_date=day,
                        observed_at=stamp,
                        status=status,
                        complete=status == "price",
                        verified=False,
                        price_minor=100 if status == "price" else None,
                        currency="TWD",
                        scope=scope,
                        selected=selected,
                    )
                )
                if selected and header:
                    conn.execute(
                        fare_catalogs.insert().values(
                            observation_id=ident,
                            offer_count=0,
                            truncated=False,
                            detail_bytes=0,
                            pruned=n == 2,
                        )
                    )
        # A misleading sibling header must never be treated as the owner.
        conn.execute(
            fare_catalogs.insert().values(
                observation_id="0-all",
                offer_count=0,
                truncated=False,
                detail_bytes=0,
                pruned=False,
            )
        )
    with store.write() as conn:
        conn.execute(
            runs.update()
            .where(runs.c.id == run)
            .values(status="partial", finished_at=stamp)
        )
    queries = []

    def count(conn, cursor, sql, *args):
        if "fare_catalogs" in sql:
            queries.append((sql, args[0]))

    event.listen(store.engine, "before_cursor_execute", count)
    try:
        for scope in ("direct", "all", "connecting"):
            rows = store.prices(key, None, None, None, 50, 0, scope=scope)
            by_day = {row["departure_date"]: row["catalog_status"] for row in rows}
            assert by_day == {
                (DAY + timedelta(days=n)).isoformat(): value
                for n, value in enumerate(
                    ("summary_only", "available", "pruned", "available", None)
                )
            }
        assert len(queries) == 3
        queries.clear()
        page = store.prices(key, None, None, None, 1, 0, scope="all")
        assert len(page) == 1 and len(queries) == 1
        params = queries[0][1]
        keys = next(
            json.loads(value)
            for value in params
            if isinstance(value, str) and value.startswith("[[")
        )
        assert keys == [
            [page[0]["run_id"], page[0]["source"], page[0]["departure_date"]]
        ]
    finally:
        event.remove(store.engine, "before_cursor_execute", count)


def test_history_catalog_owner_time_is_bytes_safe_and_utc_normalized(tmp_path, monkeypatch):
    source = history(tmp_path / "monitor.sqlite3", count=2)
    with source.engine.connect() as conn:
        key = conn.exec_driver_sql(
            "SELECT task_id FROM price_observations ORDER BY departure_date LIMIT 1"
        ).scalar_one()
        owners = conn.exec_driver_sql(
            "SELECT id, run_id FROM price_observations ORDER BY rowid"
        ).all()
        ids = [owner.id for owner in owners]
        run_ids = [owner.run_id for owner in owners]
    with source.engine.begin() as conn:
        task_spec = conn.execute(
            select(monitor_tasks.c.spec).where(monitor_tasks.c.id == key)
        ).scalar_one()
        conn.execute(
            monitor_tasks.update().where(monitor_tasks.c.id == key).values(
                spec=dict(task_spec, end_date=(HISTORY_DAY + timedelta(days=1)).isoformat())
            )
        )
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=CAST(x'ff' AS TEXT) WHERE id=?",
            (ids[0],),
        )
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at='2020-01-01T03:00:00+02:00', "
            "departure_date=? WHERE id=?",
            ((HISTORY_DAY + timedelta(days=1)).isoformat(), ids[1]),
        )

    service = MonitorService(tmp_path)
    history_rows = [
        dict(run_id=run_ids[0], source="Ct", departure_date=HISTORY_DAY.isoformat(),
             observed_at="2020-01-01T00:00:00+00:00", status="price",
             price_minor=100, complete=True, offers=None),
        dict(run_id=run_ids[1], source="Ct", departure_date=(HISTORY_DAY + timedelta(days=1)).isoformat(),
             observed_at="2020-01-01T01:00:00+00:00", status="price",
             price_minor=100, complete=True, offers=None),
        dict(run_id=run_ids[1], source="Ct", departure_date=(HISTORY_DAY + timedelta(days=2)).isoformat(),
             observed_at="2020-01-01T01:00:00+00:00", status="missing",
             price_minor=None, complete=False, offers=None),
    ]
    with source.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO price_observations "
            "(id, run_id, task_id, origin, destination, source, mode, departure_date, "
            " observed_at, status, complete, verified, price_minor, currency, scope, selected) "
            "SELECT 'usd-owner', run_id, task_id, origin, destination, source, mode, ?, "
            " '2020-01-01T01:00:00+00:00', 'price', 1, 0, 100, 'USD', scope, 1 "
            "FROM price_observations WHERE id=?",
            ((HISTORY_DAY + timedelta(days=2)).isoformat(), ids[1]),
        )
    # The selected-owner lookup is tested with a valid sibling history row even
    # though an invalid UTF-8 owner cannot itself be displayed by history_query.
    monkeypatch.setattr(service, "list_prices", lambda *args, **kwargs: history_rows)
    rows = service.prices(key, None, None, None, 50, 0)
    by_day = {row["departure_date"]: row for row in rows}
    days = sorted(by_day)
    assert by_day[days[0]]["catalog_status"] is None
    assert by_day[days[1]]["catalog_status"] == "available"
    assert by_day[days[2]]["catalog_status"] is None
    # Non-TWD owner rows are ignored even when status is not 'missing'.
    history_rows[2]["status"] = "price"
    history_rows[2]["price_minor"] = 100
    history_rows[2]["complete"] = True
    rows = service.prices(key, None, None, None, 50, 0)
    assert {r["departure_date"]: r["catalog_status"] for r in rows}[days[2]] is None
