from datetime import date, timedelta

import pytest

from backend.database import Database, migrate
from backend.history import calendar_rows
from backend.schema import monitor_tasks, price_observations, runs


def test_calendar_uses_latest_run_and_only_complete_lows(tmp_path):
    path = tmp_path / "test.db"
    migrate(path)
    db = Database(path)
    start = date(2027, 3, 1)
    spec = dict(
        origin="TPE", destination="KIX", mode="detail", sources=["Ct", "EzTravel"]
    )
    with db.write() as conn:
        conn.execute(
            monitor_tasks.insert().values(
                id="a", spec=spec, version=1, created_at="2026", updated_at="2026"
            )
        )
        for i, (source, amount, complete) in enumerate(
            [
                ("Ct", 10000, True),
                ("Ct", 500, False),
                ("Ct", None, False),
                ("EzTravel", 8000, True),
                ("EzTravel", 9000, True),
            ]
        ):
            stamp = f"2026-01-0{i + 1}T00:00:00+00:00"
            conn.execute(
                runs.insert().values(
                    id=str(i),
                    task_id="a",
                    task_version=1,
                    snapshot=spec,
                    status="partial",
                    created_at=stamp,
                    started_at=stamp,
                    finished_at=stamp,
                    trigger="manual",
                )
            )
            conn.execute(
                price_observations.insert().values(
                    id=str(i),
                    task_id="a",
                    run_id=str(i),
                    source=source,
                    origin="TPE",
                    destination="KIX",
                    mode="detail",
                    currency="TWD",
                    departure_date=start.isoformat(),
                    price_minor=amount,
                    status="price" if amount else "error",
                    observed_at=stamp,
                    complete=complete,
                    verified=False,
                )
            )
    ct, ez = calendar_rows(db, "a", start, start)
    assert (ct["status"], ct["price_minor"], ct["low_minor"]) == ("error", None, 10000)
    assert (ez["price_minor"], ez["low_minor"]) == (9000, 8000)
    with db.write() as conn:
        conn.execute(monitor_tasks.update().values(spec={**spec, "sources": ["Ct"]}))
    assert calendar_rows(db, "a", start, start) == [ct]
    with db.write() as conn:
        conn.execute(monitor_tasks.update().values(spec={**spec, "destination": "NRT"}))
    assert not calendar_rows(db, "a", start, start)
    with pytest.raises(ValueError):
        calendar_rows(db, "a", start, start + timedelta(days=366))
