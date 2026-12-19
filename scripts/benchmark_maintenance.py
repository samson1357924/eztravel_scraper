"""Benchmark private disposable SQLite stores without providers or delivery I/O."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from backend.alerts import evaluate_run
from backend.contracts import TaskSpec
from backend.database import migrate, utc
from backend.maintenance import _retention, backup_database, retention_status
from backend.schema import price_observations, runs
from backend.services import MonitorService

NOW = datetime(2020, 1, 1, tzinfo=UTC)
START = NOW.date() + timedelta(days=15)
END = START + timedelta(days=6)
ROUTES = ("KIX", "NRT", "ICN", "BKK")
PAIRS = [
    (START + timedelta(days=i), source)
    for i in range(7)
    for source in ("Ct", "EzTravel")
]


def seed(store, days):
    """Batch historical imports outside measured production writes."""
    keys = []
    for destination in ROUTES:
        spec = TaskSpec(
            name="Benchmark",
            origin="TPE",
            destination=destination,
            start_date=START,
            end_date=END,
            interval_minutes=720,
            history_low=True,
        )
        key = store.create_task(spec, NOW - timedelta(days=days))["id"]
        keys.append(key)
        snapshot = spec.model_dump(mode="json")
        with store.write() as conn:
            for index in range(2 * days):
                stamp = utc(NOW - timedelta(hours=(2 * days - index) * 12))
                rid = f"{key}-{index}"
                conn.execute(
                    runs.insert().values(
                        id=rid,
                        task_id=key,
                        task_version=1,
                        snapshot=snapshot,
                        trigger="scheduled",
                        created_at=stamp,
                        started_at=stamp,
                        finished_at=stamp,
                        status="succeeded",
                        planned=len(PAIRS),
                        completed=len(PAIRS),
                        requests=len(PAIRS),
                    )
                )
                conn.execute(
                    price_observations.insert(),
                    [
                        dict(
                            id=f"{rid}-{i}",
                            run_id=rid,
                            task_id=key,
                            origin="TPE",
                            destination=destination,
                            mode="detail",
                            source=source,
                            departure_date=day.isoformat(),
                            observed_at=stamp,
                            status="price",
                            complete=True,
                            verified=False,
                            price_minor=300000 + i * 100 + index % 31 * 1000,
                            currency="TWD",
                        )
                        for i, (day, source) in enumerate(PAIRS)
                    ],
                )
    return keys


def write_round(store, key):
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    for i, (day, source) in enumerate(PAIRS):
        store.record_price(rid, day, source, NOW, "price", 290000 if i == 0 else 350000)
        store.progress(rid, completed=i + 1, requests=i + 1)
    store.finish(rid, "succeeded", NOW, completed=len(PAIRS), requests=len(PAIRS))
    return rid


def timed(samples, label, operation, *args):
    start = perf_counter()
    result = operation(*args)
    samples.setdefault(label, []).append((perf_counter() - start) * 1000)
    return result


def benchmark(root, days):
    path = root / "monitor.sqlite3"
    migrate(path)
    store = MonitorService(root)
    samples = {}
    # Keep a connection open so WAL size reflects a running service.
    with store.engine.connect():
        keys = seed(store, days)
        before = {}
        for key in keys:
            rid = timed(samples, "write", write_round, store, key)
            events = timed(samples, "evaluate", evaluate_run, store, rid, NOW, ["line"])
            assert len(events) == 1 and "history_low" in events[0]["payload"]["reasons"]
            store.evaluation_complete(rid)
            rows = timed(samples, "calendar", store.calendar, key, START, END)
            page = timed(
                samples, "history", store.prices, key, START, START, None, 50, 0
            )
            assert len(rows) == len(PAIRS) and len(page) == 50
            before[key] = (
                rid,
                rows,
                page,
                store.list_events(key, include_deliveries=True),
            )

        initial = retention_status(store)
        snapshot = root / "snapshot.sqlite3"
        timed(samples, "backup", backup_database, path, snapshot)
        cutoff = utc(NOW - timedelta(days=30))

        def prune(preview):
            with store.write() as conn:
                return _retention(conn, cutoff, cutoff, dry_run=preview)

        preview = timed(samples, "preview", prune, True)
        applied = timed(samples, "apply", prune, False)
        assert applied == {**preview, "dry_run": False}
        assert applied["observations"] and applied["runs"]
        # Reopen all readers. Check durable lows, recent audit, event and delivery
        # identity, and the absence of duplicate alerts on replay.
        reopened = MonitorService(root)
        for key, (rid, rows, page, events) in before.items():
            assert (
                timed(samples, "calendar_after", reopened.calendar, key, START, END)
                == rows
            )
            assert (
                timed(
                    samples,
                    "history_after",
                    reopened.prices,
                    key,
                    START,
                    START,
                    None,
                    50,
                    0,
                )
                == page
            )
            assert not evaluate_run(reopened, rid, NOW, ["line"])
            assert reopened.list_events(key, include_deliveries=True) == events
        final = retention_status(reopened)
        for table, field in (("price_observations", "observations"), ("runs", "runs")):
            assert initial["rows"][table] - final["rows"][table] == applied[field]
        return dict(
            days=days,
            rows_before=initial["rows"],
            removed=applied,
            db_bytes=initial["database_bytes"],
            wal_bytes=initial["wal_bytes"],
            db_bytes_after=final["database_bytes"],
            wal_bytes_after=final["wal_bytes"],
            reusable_bytes_after=final["reusable_bytes"],
            snapshot_bytes=snapshot.stat().st_size,
            median_ms={k: round(median(v), 2) for k, v in samples.items()},
        )


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    for duration in (90, 365):
        with TemporaryDirectory() as temp:
            print(json.dumps(benchmark(Path(temp), duration)), flush=True)
