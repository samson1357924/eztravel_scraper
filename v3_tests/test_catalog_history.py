from datetime import timedelta
import json

from sqlalchemy import event

from backend.schema import fare_catalogs, price_observations, runs
from backend.services import MonitorService
from backend.store import migrate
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
