"""Single-process persistent worker. Network access is opt-in."""

import argparse
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

from .calendar import Criteria, ExportCache, OfflineCalendar
from .contracts import TaskSpec
from .store import Conflict, NotFound, Store


def clock():
    return datetime.now(timezone.utc)


def _log(event, **fields):
    """Only pass generated IDs, counters and fixed codes, never payloads."""
    record = {"time": clock().isoformat(), "event": event, **fields}
    try:
        print(json.dumps(record), file=sys.stderr, flush=True)
    except OSError:
        pass  # A broken log stream must not interrupt a run.


class Worker:
    def __init__(
        self, data_dir, *, provider_factory=None, channels=None, now=clock, timeout=300
    ):
        self.data_dir = Path(data_dir)
        self.store = Store(self.data_dir / "monitor.sqlite3")
        self.now, self.timeout = now, timeout
        self.stop = threading.Event()
        self._exports = ExportCache()
        if provider_factory is None:
            from .detail import DetailProvider

            provider_factory = DetailProvider
        if channels is None:
            from .channels import Channels

            channels = Channels(self.data_dir)
        self.provider_factory, self.channels = provider_factory, channels

    def run_one(self, run):
        from .detail import StopQuery

        run_id = run["id"]
        completed = requests = good = errors = prices = 0
        error = None
        deadline = time.monotonic() + self.timeout
        try:
            spec = TaskSpec.model_validate(run["snapshot"])
            start, end = spec.run_dates(
                datetime.fromisoformat(run["created_at"]),
                datetime.fromisoformat(run["started_at"]),
            )
            if end < start:
                return self.store.finish(
                    run_id,
                    "config_error",
                    self.now(),
                    completed=0,
                    requests=0,
                    error="config",
                )
            calendar = None
            if spec.mode == "calendar":
                directory = self.data_dir / "calendar"
                directory.mkdir(mode=0o700, exist_ok=True)
                calendar = OfflineCalendar(
                    directory, timedelta(days=7), exports=self._exports
                )
                for index, path in enumerate(sorted(directory.glob("*.json"))):
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    if index % 64 == 0:
                        self.store.heartbeat(self.now())
                        if (
                            self.stop.is_set()
                            or self.store.get_run(run_id)["cancel_requested"]
                        ):
                            return self.store.finish(
                                run_id, "cancelled", self.now(), completed=0, requests=0
                            )
                    # Keep the same sorted prefix warm even when a scan exceeds capacity.
                    calendar.import_file(
                        path.name, self.now(), cache=index < self._exports.capacity
                    )
                criteria = Criteria(origin=spec.origin, destination=spec.destination)
                days = {
                    r.date: r for r in calendar.query(criteria, start, end, self.now())
                }
            context = (
                nullcontext(None)
                if calendar
                else self.provider_factory(
                    self.data_dir,
                    allow_live=os.environ.get("EZTRAVEL_ALLOW_LIVE") == "1",
                )
            )
            with context as provider:
                day = start
                while day <= end:
                    for source in spec.sources:
                        self.store.heartbeat(self.now())
                        if (
                            self.stop.is_set()
                            or self.store.get_run(run_id)["cancel_requested"]
                        ):
                            return self.store.finish(
                                run_id,
                                "cancelled",
                                self.now(),
                                completed=completed,
                                requests=requests,
                            )
                        if time.monotonic() >= deadline:
                            error = "timeout"
                            raise TimeoutError()
                        if calendar:
                            result = days[day]
                            value = dict(
                                status=result.status,
                                price_minor=result.price_minor,
                                complete=result.status in ("price", "sold_out"),
                                verified=bool(result.verified),
                                observed_at=result.observed_at or self.now(),
                                requests=0,
                            )
                        else:
                            value = provider.fetch(spec, day, source, self.now())
                        requests += value.pop("requests")
                        self.store.record_price(
                            run_id, day, source, value.pop("observed_at"), **value
                        )
                        completed += 1
                        if value["status"] == "price":
                            prices += 1
                            good += 1
                            errors += not value["complete"]
                        elif value["status"] == "sold_out" and value["complete"]:
                            good += 1
                        else:
                            errors += 1
                        self.store.progress(
                            run_id, completed=completed, requests=requests
                        )
                    if day == end:
                        break
                    day += timedelta(days=1)
        except StopQuery as exc:
            requests += exc.requests
            error = (
                exc.reason
                if exc.reason in ("rate_limited", "config", "provider", "budget")
                else "provider"
            )
            errors += 1
        except TimeoutError:
            error = "timeout"
            errors += 1
        except Exception:
            error = "internal"
            errors += 1
        if self.stop.is_set() or self.store.get_run(run_id)["cancel_requested"]:
            return self.store.finish(
                run_id, "cancelled", self.now(), completed=completed, requests=requests
            )
        if time.monotonic() >= deadline:
            error, errors = "timeout", errors + 1
        status = (
            ("partial" if good else "config_error" if error == "config" else "failed")
            if errors
            else ("succeeded" if prices else "empty")
        )
        finished = self.store.finish(
            run_id,
            status,
            self.now(),
            completed=completed,
            requests=requests,
            error=error,
        )
        if finished["status"] in ("succeeded", "partial"):
            self.evaluate(run_id)
        return finished

    def evaluate(self, run_id):
        from .alerts import evaluate_run

        run = self.store.get_run(run_id)
        try:
            self.store.get_task(run["task_id"])
            evaluate_run(self.store, run_id, self.now(), self.channels.enabled())
        except (NotFound, Conflict):
            # Deletion can race evaluation, including event insertion. Only discard
            # the evaluation if the task is actually gone; preserve other errors.
            try:
                self.store.get_task(run["task_id"])
            except NotFound:
                pass
            else:
                raise
        self.store.evaluation_complete(run_id)

    def tick(self):
        from .alerts import deliver_due

        self.store.heartbeat(self.now())
        for run_id in self.store.unfinished_evaluations():
            if self.stop.is_set():
                return None
            self.evaluate(run_id)
        self.store.enqueue_due(self.now())
        self.channels.send_tests()
        if self.stop.is_set():
            return None
        run = self.store.claim(self.now())
        finished = None
        if run:
            _log("run_started", run_id=run["id"])
            finished = self.run_one(run)
            _log(
                "run_finished",
                run_id=run["id"],
                status=finished["status"],
                error=finished["error"],
                completed=finished["completed"],
                requests=finished["requests"],
            )
        if not self.stop.is_set():
            if finished and finished["status"] in ("failed", "config_error"):
                self.channels.warn_failure(finished, self.now())
            deliveries = deliver_due(
                self.store, self.now(), self.channels.send, limit=5
            )
            if deliveries:
                statuses = [row["status"] for row in deliveries]
                _log(
                    "deliveries",
                    sent=statuses.count("sent"),
                    retry=statuses.count("retry"),
                    failed=statuses.count("failed"),
                )
        return finished

    def serve(self, once=False, poll=5):
        with self.store.worker_lock(self.now()):
            _log("worker_started")
            while not self.stop.is_set():
                self.tick()
                if once:
                    break
                self.stop.wait(poll)
        _log("worker_stopped")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    try:
        worker = Worker(args.data_dir)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: worker.stop.set())
        worker.serve(args.once)
    except Exception as exc:
        locked = isinstance(exc, Conflict) and exc.args == ("worker already running",)
        _log("worker_failed", error="worker already running" if locked else "internal")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
