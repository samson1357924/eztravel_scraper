"""Measure report-state I/O with synthetic data in disposable directories only.

Run with ``python -m scripts.benchmark_report_retention``. Times and peak Python
allocations are per operation, not whole-process RSS. No service or channel runs.
"""

from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import tracemalloc
from uuid import UUID

from backend import report_files, report_retention

SCOPES = ("direct", "all", "connecting")
START = date(2020, 1, 1)
DAYS = 1461


def seed(target):
    """Build v1 slots with deliberate gaps and non-daily safety evidence."""
    slots = {}
    task_number = 0
    while len(slots) < target:
        task_number += 1
        task = UUID(int=task_number).hex
        deadline = "2024-01-01T00:00:00+00:00"
        for scope in SCOPES:
            end = f"end:{task}:{deadline}:{scope}"
            slots[end] = "closed"
            slots[f"auto:{task}:{scope}"] = end
        slots[f"daily:{task}:2019-12-01"] = "closed"  # legacy scope
        slots[f"end:{task}:2019-12-02T00:00:00+00:00"] = "closed"
        slots[f"daily:{task}:2024-01-02:direct"] = {
            "revision": "a" * 32, "attempt": 1,
            "retry": "2024-01-02T20:05:00+00:00",
        }
        slots[f"daily:{task}:2024-01-02:all"] = {
            "status": "unsent", "revision": "a" * 32,
        }
        for offset in range(DAYS):
            # Gaps prohibit treating the latest day as complete coverage.
            if offset % 17 == 0:
                continue
            day = (START + timedelta(days=offset)).isoformat()
            for scope in SCOPES:
                if len(slots) >= target:
                    break
                slots[f"daily:{task}:{day}:{scope}"] = "closed"
            if len(slots) >= target:
                break
    return {"version": 1, "slots": slots}


def measure(operation):
    tracemalloc.start()
    started = perf_counter()
    try:
        result = operation()
        elapsed_ms = (perf_counter() - started) * 1000
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return result, {"ms": round(elapsed_ms, 2), "peak_python_bytes": peak}


def benchmark(root, target):
    path = root / "reports.json"
    original = seed(target)
    _, before_write = measure(lambda: report_files.publish(path, original))
    before, before_read = measure(lambda: report_files.read(path))
    before_bytes = path.stat().st_size
    compacted, compact_time = measure(lambda: report_retention.compact(before))
    _, after_write = measure(lambda: report_files.publish(path, compacted))
    after, after_read = measure(lambda: report_files.read(path))
    # Check every physical entry, including retry and legacy, plus all missing
    # dates in each task/scope's complete synthetic time window.
    for key, value in original["slots"].items():
        assert before["slots"].get(key) == after["slots"].get(key) == value
    tasks = {key.split(":")[1] for key in original["slots"]}
    for task in tasks:
        for offset in range(DAYS):
            day = (START + timedelta(days=offset)).isoformat()
            for scope in SCOPES:
                key = f"daily:{task}:{day}:{scope}"
                assert before["slots"].get(key) == after["slots"].get(key)
    primary = path.stat().st_size
    mirror = report_files.mirror_path(path).stat().st_size
    marker = report_files.marker_path(path).stat().st_size
    return {"input_slots": target,
            "before": {"bytes_primary": before_bytes, "bytes_mirror": 0, "bytes_marker": 0,
                       "bytes_total": before_bytes, "stats": report_retention.stats(before),
                       "read": before_read, "publish": before_write},
            "compact": compact_time,
            "after": {"bytes_primary": primary, "bytes_mirror": mirror, "bytes_marker": marker,
                      "bytes_total": primary + mirror + marker, "stats": report_retention.stats(after),
                      "read": after_read, "publish": after_write}}


def main():
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    for size in (1_000, 10_000, 100_000):
        with TemporaryDirectory(prefix="report-retention-benchmark-") as temp:
            print(json.dumps(benchmark(Path(temp), size)), flush=True)


if __name__ == "__main__":
    main()
