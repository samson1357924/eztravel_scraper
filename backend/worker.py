"""Single-process persistent worker. Network access is opt-in."""

import argparse
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import signal
import threading
import time

from .calendar import Criteria, OfflineCalendar
from .contracts import TaskSpec
from .store import Store


def clock():
    return datetime.now(timezone.utc)


class Worker:
    def __init__(
        self, data_dir, *, provider_factory=None, channels=None, now=clock, timeout=300
    ):
        self.data_dir = Path(data_dir)
        self.store = Store(self.data_dir / "monitor.sqlite3")
        self.now, self.timeout = now, timeout
        self.stop = threading.Event()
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
                calendar = OfflineCalendar(directory, timedelta(days=7))
                for path in sorted(directory.glob("*.json")):
                    calendar.import_file(path.name, self.now())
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

        evaluate_run(self.store, run_id, self.now(), self.channels.enabled())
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
        finished = self.run_one(run) if run else None
        if not self.stop.is_set():
            if finished and finished["status"] in ("failed", "config_error"):
                self.channels.warn_failure(finished, self.now())
            deliver_due(self.store, self.now(), self.channels.send, limit=5)
        return finished

    def serve(self, once=False, poll=5):
        with self.store.worker_lock(self.now()):
            while not self.stop.is_set():
                self.tick()
                if once:
                    break
                self.stop.wait(poll)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    worker = Worker(args.data_dir)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: worker.stop.set())
    worker.serve(args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
