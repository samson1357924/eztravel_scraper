"""Run with python -m scripts.benchmark_report_precheck (offline, temporary DBs).

Each case has N observations total. Times include tracemalloc overhead. Scan
covers samples iteration (fetch, decoding and validation), format includes the
daily latest-run lookups. SQL execute time overlaps both and excludes fetching.
Peak is Python allocations during the poll, excluding fixture construction.
"""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import tracemalloc
from unittest.mock import patch

from sqlalchemy import event

from backend import reports
from backend.contracts import TaskSpec
from backend.database import utc
from backend.schema import price_observations, runs
from backend.store import Store, migrate

NOW = datetime(2027, 1, 1, 12, 1, tzinfo=UTC)


class FakeChannel:
    def __init__(self, enabled):
        self.enabled = enabled

    def enabled_revisions(self, *, warnings=False, only=None):
        return {"telegram": "fixture"} if self.enabled else {}

    def send_bound(self, *args, **kwargs):
        raise AssertionError("Unexpected delivery")


def seed(store, count, *, pair_with=None, **options):
    day = date(2027, 2, 5 if pair_with else 1)
    spec = TaskSpec(
        name="benchmark",
        start_date=day,
        end_date=day,
        origin="KIX" if pair_with else "TPE",
        destination="TPE" if pair_with else "KIX",
        sources=("EzTravel",),
        best_fare=True,
        direct_only=True,
        history_low=True,
        notify_first=True,
        pair_with=pair_with,
        **options,
    )
    start = NOW - timedelta(seconds=count)
    key = store.create_task(spec, start)["id"]
    snapshot = spec.model_dump(mode="json")
    with store.write() as conn:
        for base in range(0, count, 1000):
            rounds, prices = [], []
            for i in range(base, min(count, base + 1000)):
                stamp = utc(start + timedelta(seconds=i))
                rid = f"{key}-{i}"
                rounds.append(
                    dict(
                        id=rid,
                        task_id=key,
                        task_version=1,
                        snapshot=snapshot,
                        trigger="scheduled",
                        created_at=stamp,
                        started_at=stamp,
                        finished_at=stamp,
                        status="succeeded",
                        planned=1,
                        completed=1,
                    )
                )
                prices.append(
                    dict(
                        id=rid,
                        run_id=rid,
                        task_id=key,
                        source="EzTravel",
                        origin=spec.origin,
                        destination=spec.destination,
                        mode="detail",
                        departure_date=day.isoformat(),
                        observed_at=stamp,
                        status="price",
                        verified=True,
                        complete=True,
                        price_minor=100000 + i,
                        currency="TWD",
                        scope=spec.fare_scope,
                    )
                )
            conn.execute(runs.insert(), rounds)
            conn.execute(price_observations.insert(), prices)
    return key


def measure(store, case, count):
    stats = Counter()
    original = reports.samples

    @event.listens_for(store.engine, "before_cursor_execute")
    def before(conn, cursor, statement, parameters, context, many):
        stats["sql"] += 1
        context.benchmark_start = perf_counter()

    @event.listens_for(store.engine, "after_cursor_execute")
    def after(conn, cursor, statement, parameters, context, many):
        stats["execute"] += perf_counter() - context.benchmark_start

    def scan(*args, **kwargs):
        stats["calls"] += 1
        prior_sql = stats["sql"]
        start = perf_counter()
        for row in original(*args, **kwargs):
            stats["rows"] += 1
            yield row
        stats["scan"] += perf_counter() - start
        stats["history_sql"] += stats["sql"] - prior_sql

    def timed(formatter):
        def wrapper(*args, **kwargs):
            start = perf_counter()
            text = formatter(*args, **kwargs)
            stats["format"] += perf_counter() - start
            return text

        return wrapper

    invalid = []
    with (
        patch.object(reports, "samples", scan),
        patch.object(reports, "_daily", timed(reports._daily)),
        patch.object(reports, "_summary", timed(reports._summary)),
    ):
        tracemalloc.start()
        start = perf_counter()
        sent = reports.send_reports(
            store, FakeChannel(case == "future"), NOW, on_invalid=invalid.append
        )
        elapsed = perf_counter() - start
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    if sent or invalid or (stats["calls"] and stats["rows"] != count):
        raise AssertionError((sent, invalid, stats))
    print(
        case,
        count,
        stats["calls"],
        stats["rows"],
        stats["history_sql"],
        stats["sql"],
        *(f"{stats[k] * 1000:.3f}" for k in ("execute", "scan", "format")),
        f"{elapsed * 1000:.3f}",
        f"{peak / 2**20:.3f}",
        flush=True,
    )


def main():
    print(
        "case N calls rows history_sql sql execute_ms scan_ms format_ms wall_ms peak_MiB"
    )
    for count in (1000, 10000, 100000):
        for case in ("future", "disabled"):
            with TemporaryDirectory() as temp:
                db = Path(temp) / "monitor.sqlite3"
                migrate(db)
                store = Store(db)
                try:
                    if case == "future":
                        seed(
                            store,
                            count,
                            observe=True,
                            observe_until=NOW + timedelta(days=2),
                        )
                    else:
                        outbound = seed(store, count // 2)
                        seed(store, count // 2, pair_with=outbound)
                    measure(store, case, count)
                finally:
                    store.engine.dispose()


if __name__ == "__main__":
    main()
