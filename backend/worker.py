"""Single-process persistent worker. Network access is opt-in."""

import argparse
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from inspect import signature
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
import time
from zoneinfo import ZoneInfo

from sqlalchemy.exc import OperationalError, SQLAlchemyError

from .calendar import ExportCache, OfflineCalendar
from .channels import Channels, ConfigUnavailable
from .contracts import TaskSpec
from .observations import EVALUATION_RETRY_SECONDS
from .pending_fares import PendingFares
from .pending_expansions import DayExpansion, PendingExpansions
from .providers import CalendarProvider, Provider
from .store import Conflict, NotFound, Store


_STOP_REASONS = ("rate_limited", "config", "provider", "budget", "timeout")
_SCHEMA_ERROR = "schema not ready, run migrate first"
STORAGE_ERRORS = (OSError, sqlite3.OperationalError, OperationalError)
DATA_ERRORS = (
    Conflict,
    NotFound,
    ValueError,
    TypeError,
    LookupError,
    RecursionError,
    OverflowError,
)


def clock():
    return datetime.now(timezone.utc)


def _log(event, **fields):
    """Only pass generated IDs, counters and fixed codes, never payloads."""
    record = {"time": clock().isoformat(), "event": event, **fields}
    try:
        print(json.dumps(record), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A broken log stream must not interrupt a run.


class SchemaNotReady(RuntimeError):
    """The worker requires the current application schema."""


class Worker:
    def __init__(
        self, data_dir, *, provider_factory=None, channels=None, now=clock, timeout=300
    ):
        self.data_dir = Path(data_dir)
        if ".." in self.data_dir.parts:
            raise ValueError("data directory must not contain ..")
        self.store = Store(self.data_dir / "monitor.sqlite3")
        # worker_lock itself mutates interrupted runs and writes a heartbeat.
        if not self.store.schema_ready():
            raise SchemaNotReady(_SCHEMA_ERROR)
        self.live_enabled = os.environ.get("EZTRAVEL_ALLOW_LIVE") == "1"
        self.collect_catalog = os.environ.get("EZTRAVEL_FARE_CATALOG") == "1"
        threshold = os.environ.get("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", "0")
        if not (
            threshold.isascii() and threshold.isdecimal() and 0 <= int(threshold) <= 100
        ):
            raise ValueError("invalid partial warning threshold")
        self.partial_warning_threshold = int(threshold)
        self.now, self.timeout = now, timeout
        self.stop = threading.Event()
        self._deferred = {}
        self._future_evaluations = {}
        self._pending_result = {}
        self._interrupted = None
        self._fares = PendingFares()
        self._expansions = PendingExpansions()
        self._exports = ExportCache()
        self._next_report = 0
        self._manual_error = False
        if provider_factory is None:
            from .detail import DetailProvider

            provider_factory = DetailProvider
        if channels is None:
            channels = Channels(self.data_dir)
        self.provider_factory, self.channels = provider_factory, channels

    @contextmanager
    def _provider(
        self, spec, start, end, run_id, deadline, *, scheduled_at=None
    ) -> Iterator[Provider]:
        if spec.mode == "detail":
            from .detail import DetailProvider

            with self.provider_factory(
                self.data_dir,
                allow_live=self.live_enabled,
            ) as provider:
                if isinstance(provider, DetailProvider):
                    provider.collect_catalog = self.collect_catalog
                    provider.deadline = deadline
                    provider.scheduled_at = scheduled_at
                    provider.now = self.now
                    provider.retry_now = lambda: self._heartbeat("collecting")
                    provider.cancelled = lambda: (
                        self.stop.is_set() or self.store.get_run(run_id)["cancel_requested"]
                    )
                yield provider
            return

        next_check = time.monotonic() + 5

        def checkpoint(index):
            nonlocal next_check
            current = time.monotonic()
            if current >= deadline:
                raise TimeoutError()
            if self.stop.is_set():
                raise InterruptedError()
            if index % 64 == 0 or current >= next_check:
                next_check = current + 5
                self._heartbeat("collecting")
                if self.store.get_run(run_id)["cancel_requested"]:
                    raise InterruptedError()

        directory = self.data_dir / "calendar"
        directory.mkdir(mode=0o700, exist_ok=True)
        calendar = OfflineCalendar(directory, timedelta(days=7), exports=self._exports)
        provider = CalendarProvider(calendar, spec, start, end, self.now(), checkpoint)
        try:
            if provider.skipped:
                _log("calendar_exports_skipped", run_id=run_id, count=provider.skipped)
                if not provider.has_windows:
                    raise ValueError("no usable calendar exports")
            yield provider
        finally:
            _log(
                "calendar_import",
                run_id=run_id,
                files_read=calendar.counts.files_read,
                cache_hits=calendar.counts.cache_hits,
                **provider.metrics(),
            )

    def _pairs(self, run, spec, start, end):
        pairs = [
            (start + timedelta(days=offset), source)
            for offset in range((end - start).days + 1)
            for source in spec.sources
        ]
        if spec.mode == "detail":
            cursor = self.store.detail_cursor(run["task_id"], run["task_version"])
            if spec.start_date:
                # A fixed range can shrink as earlier departures expire.
                cursor -= (start - spec.start_date).days * len(spec.sources)
            if 0 < cursor < len(pairs):
                return pairs[cursor:] + pairs[:cursor]
        return pairs

    def _enrich_day(self, run_id, day, matching, rows, post, policy, expansion=None):
        # A missing price projection could change which offers make the top three.
        if not all(
            row["complete"] and (
                row["status"] == "sold_out"
                or (row["status"] == "price" and row.get("offers"))
            )
            for row in rows.values()
        ):
            matching.clear()
            return
        if policy != "always":
            self._fares.remember(run_id, day, matching, rows)
            return
        try:
            if expansion:
                if expansion.fresh(self.now()):
                    expansion.enrich(rows, post)
            else:
                matching.enrich(rows, post)
        except (ValueError, TypeError, LookupError, OverflowError):
            _log("conditions_invalid", run_id=run_id)
        finally:
            # Even a stop during penalties must retain trusted prices data.
            for source, row in rows.items():
                if row.get("offers"):
                    try:
                        self.store.enrich_offers(run_id, day, source, row["offers"])
                    except (*DATA_ERRORS, OSError, sqlite3.Error, SQLAlchemyError):
                        # A failed optional update must not mask the stop reason
                        # or prevent the other source from saving its results.
                        _log("conditions_save_failed", run_id=run_id, source=source)

    def run_one(self, run):
        from .detail import StopQuery

        run_id = run["id"]
        completed = requests = good = errors = prices = gaps = 0
        error = None
        deadline = time.monotonic() + self.timeout
        pending = {}

        def post(endpoint, data):
            nonlocal requests
            self._heartbeat("collecting")
            if self.stop.is_set() or self.store.get_run(run_id)["cancel_requested"]:
                raise InterruptedError()
            if time.monotonic() >= deadline or (expansion and not expansion.fresh(self.now())):
                raise StopQuery("timeout")
            before = provider.extra_requests
            try:
                result = getattr(provider, "post_matched", provider.post)(endpoint, data)
            finally:
                requests += provider.extra_requests - before
            # On a stop, finish() records the final counts with the stop reason.
            self.store.progress(run_id, completed=completed, requests=requests)
            return result

        try:
            spec = TaskSpec.model_validate(run["snapshot"])
            created_at = datetime.fromisoformat(run["created_at"])
            start, end = spec.run_dates(created_at, datetime.fromisoformat(run["started_at"]))
            if end < start:
                # The entire frozen window elapsed while waiting in the queue.
                _log("run_window_expired", run_id=run_id)
                return self.store.finish(
                    run_id,
                    "cancelled",
                    self.now(),
                    completed=0,
                    requests=0,
                )
            with self._provider(
                spec, start, end, run_id, deadline,
                scheduled_at=created_at if run["trigger"] == "scheduled" else None,
            ) as provider:
                # Offline providers without a matching hook can still collect.
                collect_matches = (spec.enrichment_policy != "never" or spec.notify_baggage) and any(
                    p.name == "matching" or p.kind == p.VAR_KEYWORD
                    for p in signature(provider.fetch).parameters.values()
                )
                capture = collect_matches and self.collect_catalog and (
                    "expansion" in signature(provider.fetch).parameters
                )
                for day, source in self._pairs(run, spec, start, end):
                    self._heartbeat("collecting")
                    if (
                        self.stop.is_set()
                        or self.store.get_run(run_id)["cancel_requested"]
                    ):
                        self._expansions.expire(self.now(), discard_run=run_id)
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
                    if spec.retry_timeouts:
                        provider.remaining_pairs = run["planned"] - completed - 1
                    if collect_matches:
                        from .fare_matching import FareMatching

                        # Rotation may split one date across the start and end.
                        if day not in pending:
                            pending[day] = (FareMatching(), {}, DayExpansion(spec) if capture else None)
                        matching, rows, expansion = pending[day]
                        if expansion:
                            value = provider.fetch(
                                spec, day, source, self.now(), matching=matching, expansion=expansion
                            )
                            expansion.observe(source, value["observed_at"], value)
                        else:
                            value = provider.fetch(spec, day, source, self.now(), matching=matching)
                    else:
                        value = provider.fetch(spec, day, source, self.now())
                    requests += value.pop("requests")
                    self.store.record_price(
                        run_id, day, source, value.pop("observed_at"), **value
                    )
                    # Only ranked summaries participate in condition matching.
                    value.pop("catalog", None)
                    if collect_matches:
                        rows[source] = value
                    completed += 1
                    if value["status"] == "price":
                        prices += 1
                        good += 1
                        errors += not value["complete"]
                    elif value["status"] == "sold_out" and value["complete"]:
                        good += 1
                    elif value["status"] == "scope_gap":
                        gaps += 1
                    else:
                        errors += 1
                    self.store.progress(run_id, completed=completed, requests=requests)
                    if collect_matches and len(rows) == len(spec.sources):
                        del pending[day]
                        # Legacy direct searches can prove a ranked offer without
                        # detailed legs. Choose one join for the entire day, never
                        # retry a failed or ambiguous expansion via legacy handles.
                        if expansion and not expansion.has_itinerary and expansion.fresh(self.now()):
                            expansion.clear()
                            expansion = None
                        if expansion:
                            matching.clear()
                            self._expansions.remember(
                                (run["task_id"], run_id, run["task_version"], day), expansion, self.now()
                            )
                        previous_guard = getattr(provider, "cancelled", None)
                        if expansion and previous_guard:
                            provider.cancelled = lambda: (
                                previous_guard() or not expansion.fresh(self.now())
                            )
                        try:
                            self._enrich_day(
                                run_id, day, matching, rows, post, spec.enrichment_policy, expansion
                            )
                        except StopQuery as exc:
                            if exc.reason == "cancelled":
                                raise StopQuery("cancelled") from None
                            # The callback counted this attempt. A supplementary
                            # stop cannot invalidate a complete base comparison.
                            reason = exc.reason if exc.reason in _STOP_REASONS else "provider"
                            _log("conditions_stopped", run_id=run_id, error=reason)
                            if completed < run["planned"]:
                                raise StopQuery(reason) from None
                            break
                        finally:
                            if expansion:
                                if previous_guard:
                                    provider.cancelled = previous_guard
                                self._expansions.expire(self.now())
        except StopQuery as exc:
            requests += exc.requests
            error = exc.reason if exc.reason in _STOP_REASONS else "provider"
            # StopQuery counts only this fetch. Two POSTs mean the retry
            # was sent but stopped before an observation could be recorded.
            if spec.retry_timeouts and exc.requests == 2:
                _log("detail_retry_stopped", run_id=run_id, retry_count=1,
                     error="cancelled" if exc.reason == "cancelled" else error)
            errors += 1
        except TimeoutError:
            error = "timeout"
            errors += 1
        except Exception:
            error = "internal"
            errors += 1
        finally:
            for matching, _, expansion in pending.values():
                matching.clear()
                if expansion:
                    expansion.clear()
        if self.stop.is_set() or self.store.get_run(run_id)["cancel_requested"]:
            self._expansions.expire(self.now(), discard_run=run_id)
            return self.store.finish(
                run_id, "cancelled", self.now(), completed=completed, requests=requests
            )
        if error is None and completed < run["planned"] and time.monotonic() >= deadline:
            error, errors = "timeout", errors + 1
        status = (
            ("partial" if good else "config_error" if error == "config" else "failed")
            if errors
            else ("scope_gap" if gaps else "succeeded" if prices else "empty")
        )
        finished = self.store.finish(
            run_id,
            status,
            self.now(),
            completed=completed,
            requests=requests,
            error=error,
        )
        if finished["status"] in ("succeeded", "partial", "scope_gap"):
            self._heartbeat("evaluating")
            self.evaluate(run_id)
        return finished

    def _finish_expansion(self, entry, task_id, run_id, day, version, requests):
        try:
            if entry and entry.revoked:
                from .expansion_jobs import invalidate_day

                try:
                    if entry.revoked_offers:
                        self.store.revoke_enrichment(run_id, day, entry.revoked_offers)
                finally:
                    invalidate_day(self.data_dir, task_id, run_id, day.isoformat(), version, self.now())
                entry.revoked_offers.clear()
                entry.revoked = False
        finally:
            if requests:
                self.store.count_supplements(run_id, requests)

    def expand(self, task_id, run_id, day, *, version, source, ordinal, page=0, guard=None):
        """Explicit, serialized expansion of one verified same-run catalog entry."""
        from .detail import StopQuery
        from .expansion_lookup import lookup_offer

        requests = 0
        deadline = time.monotonic() + min(20, self.timeout)
        try:
            if (not self.collect_catalog or not self.live_enabled or type(version) is not int
                    or type(page) is not int or not 0 <= page <= 166):
                return None, 0
            spec, offer, oldest = lookup_offer(
                self.store, task_id, run_id, day, version=version, source=source, ordinal=ordinal
            )
            entry = self._expansions.get((task_id, run_id, version, day), spec, oldest, self.now())
            if not entry or not entry.matches(source, ordinal, offer):
                return None, 0

            def cancelled():
                self.store.get_task(task_id, version=version)
                now = self.now()
                return (self.stop.is_set() or not entry.fresh(now)
                        or now.astimezone(ZoneInfo(spec.timezone)).date() > day
                        or self.store.get_run(run_id)["cancel_requested"]
                        or (guard is not None and not guard()))

            if cancelled() or time.monotonic() >= deadline:
                return None, 0
            with self._provider(spec, day, day, run_id, deadline) as provider:
                provider.prepare_conditions(spec)
                provider.cancelled = cancelled
                before = provider.extra_requests
                try:
                    result = entry.expand(offer, provider.post_matched, page=page)
                except StopQuery:
                    result = entry.expand(offer, provider.post_matched, page=page, penalties=False)
                finally:
                    requests = provider.extra_requests - before
                    self._finish_expansion(entry, task_id, run_id, day, version, requests)
            return (None if cancelled() else result), requests
        except Exception:
            _log("expansion_unavailable", run_id=run_id)
            return None, requests
        finally:
            self._expansions.expire(self.now())

    def supplement(self, task_id, run_id, day, *, version=None, guard=None):
        """Consume one volatile join after a manual claim or a delivery preflight."""
        from .fare_matching import FareMatching
        from .offers import comparison

        requests = 0
        preflight = True
        try:
            mode = "manual" if version is not None else "notify"
            if mode == "notify" and guard is None:
                return "unavailable", 0
            run = self.store.get_run(run_id)
            spec = TaskSpec.model_validate(run["snapshot"])
            if (run["task_id"] != task_id
                    or not (spec.notify_conditions if mode == "notify" else spec.enrichment_policy == "manual")
                    or run["status"] not in ("succeeded", "scope_gap")
                    or run["cancel_requested"]):
                return "unavailable", 0
            try:
                task = self.store.get_task(task_id, version=version)
            except (Conflict, NotFound):
                return "unavailable", 0
            current = TaskSpec.model_validate(task["spec"])
            if (task["version"] != run["task_version"]
                    or current.retain_connecting != spec.retain_connecting
                    or current.enrichment_policy != spec.enrichment_policy
                    or current.notify_baggage != spec.notify_baggage
                    or spec.fare_scope != current.fare_scope
                    or spec.origin != current.origin or spec.destination != current.destination
                    or set(spec.sources) != set(current.sources)):
                return "unavailable", 0
            now = self.now()
            finished = datetime.fromisoformat(run["finished_at"])
            if now < finished:
                return "unavailable", 0
            summary = comparison(self.store, task_id, run_id, day, fresh_at=now)
            if not summary["complete"] or not summary["offers"]:
                return "unavailable", 0
            if any(item.get("condition_status") for item in summary["offers"]):
                return "unavailable", 0
            rows = {row["source"]: row for row in self.store.list_prices(
                task_id, day, day, run_id=run_id, scope=spec.fare_scope,
            ) if row["selected"]}
            if rows.keys() != set(spec.sources):
                return "unavailable", 0
            # Delivery TTL from event creation cannot be earlier than TTL
            # from observation. Best-fare alerts also cover other dates.
            oldest = min(datetime.fromisoformat(row["observed_at"]) for row in rows.values())
            expansion = self._expansions.get(
                (task_id, run_id, task["version"], day), spec, oldest, now
            )
            if mode == "notify" and spec.best_fare:
                from .best_fare import samples

                sample = next(row for row in samples(self.store, task_id, spec, through=run_id)
                              if row["run_id"] == run_id)
                oldest = min(oldest, datetime.fromisoformat(sample["oldest_at"]))
            cutoff = min(
                oldest + timedelta(minutes=spec.alert_ttl_minutes),
                datetime.combine(day + timedelta(days=1), datetime.min.time(), ZoneInfo(spec.timezone)),
            )
            remaining = (cutoff - now).total_seconds()
            # Leave headroom for the original alert. A slow optional exchange
            # must not consume the entire delivery lifetime.
            deadline = time.monotonic() + min(self.timeout, 20, remaining - 10)

            def cancelled():
                if self.stop.is_set() or time.monotonic() >= deadline:
                    return True
                self.store.get_task(task_id, version=task["version"])
                stamp = self.now()
                return (stamp < now or (expansion and not expansion.fresh(stamp))
                        or stamp + timedelta(seconds=10) >= cutoff
                        or any(not spec.alert_fresh(row, stamp) for row in rows.values())
                        or (guard is not None and not guard()))

            if cancelled():
                return "unavailable", 0
            preflight = False
            matching = self._fares.take(run_id, day, rows)
            if matching is None:
                # A cache hit, eviction or restart never triggers a list refresh.
                FareMatching().enrich(rows, None)
            else:
                try:
                    with self._provider(spec, day, day, run_id, deadline) as provider:
                        if hasattr(provider, "prepare_conditions"):
                            provider.prepare_conditions(spec, notification=mode == "notify")
                            provider.cancelled = cancelled

                        def post(endpoint, data):
                            nonlocal requests
                            self._heartbeat("collecting")
                            if cancelled():
                                raise InterruptedError
                            before = provider.extra_requests
                            try:
                                return getattr(provider, "post_matched", provider.post)(endpoint, data)
                            finally:
                                requests += provider.extra_requests - before

                        (expansion or matching).enrich(
                            rows, post, penalties=spec.enrichment_policy != "never"
                        )
                except Exception:
                    # Preserve partial trustworthy evidence even on a stop.
                    _log("supplement_stopped", run_id=run_id)
                finally:
                    matching.clear()
                    self._finish_expansion(expansion, task_id, run_id, day, task["version"], requests)
                    self._expansions.expire(self.now())
            try:
                self.store.enrich_offers_batch(
                    run_id, day,
                    {source: row["offers"] for source, row in rows.items() if row.get("offers")},
                    deferred=mode,
                )
            except (Conflict, NotFound):
                return "unavailable", requests
            saved = comparison(self.store, task_id, run_id, day)["offers"]
            statuses = {item.get("condition_status") for item in saved}
            if statuses == {"matched"}:
                return "complete", requests
            if statuses & {"matched", "partial", "conflict"}:
                return "partial", requests
            return ("failed" if "failed" in statuses else "unavailable"), requests
        except Exception as exc:
            if version is not None and preflight and isinstance(exc, STORAGE_ERRORS):
                return "retry_unsent", 0
            # No exception text, upstream data or credentials in worker logs.
            _log("supplement_failed", run_id=run_id)
            return "failed", requests

    def _manual_job(self):
        from . import enrichment_jobs

        try:
            # Drain cheap jobs without delaying the next scheduling pass
            # indefinitely. Never interrupt an already claimed job.
            until = time.monotonic() + 5
            for _ in range(4):
                if self.stop.is_set() or time.monotonic() >= until:
                    break
                job = enrichment_jobs.claim(self.data_dir, self.now())
                if not job:
                    break
                status, requests = self.supplement(
                    job["task_id"], job["run_id"], date.fromisoformat(job["departure_date"]),
                    version=job["version"],
                )
                if status == "retry_unsent":
                    enrichment_jobs.release_unsent(self.data_dir, job, self.now())
                    break
                enrichment_jobs.finish(self.data_dir, job, status, requests, self.now())
        except STORAGE_ERRORS + DATA_ERRORS:
            if not self._manual_error:
                _log("manual_supplement_error")
            self._manual_error = True
        else:
            self._manual_error = False

        # Keep a separate slot even when manual supplements consume their budget.
        if not self.stop.is_set():
            self._expansion_job()

    def _expansion_job(self):
        from . import expansion_jobs as jobs

        try:
            job = jobs.claim(self.data_dir, self.now())
            if not job:
                return

            def current():
                return jobs.lookup(
                    self.data_dir, job["task_id"], job["run_id"], job["departure_date"],
                    job["version"], job["source"], job["ordinal"], job["page"], self.now(),
                ) == job

            result, requests = self.expand(
                job["task_id"], job["run_id"], date.fromisoformat(job["departure_date"]),
                version=job["version"], source=job["source"], ordinal=job["ordinal"],
                page=job["page"], guard=current,
            )
            status = "failed" if requests else "unavailable"
            if result:
                status = {"ok": "complete", "partial": "partial", "failed": "failed"}.get(
                    result["status"], "unavailable"
                )
            try:
                jobs.finish(self.data_dir, job, status, requests, self.now(), result)
            except jobs.QueueFull:
                jobs.finish(self.data_dir, job, "failed", requests, self.now())
        except STORAGE_ERRORS + DATA_ERRORS:
            # A published claim expires terminally. Never replay provider I/O.
            _log("expansion_job_error")

    def evaluate(self, run_id):
        try:
            run = self.store.get_run(run_id)
            # A freshly finished run may be outside the recovery batch.
            if self.store.unfinished_evaluations(task_id=run["task_id"]) != [run_id]:
                return
            self._evaluate(run)
        except (ConfigUnavailable, *STORAGE_ERRORS) as exc:
            _log(
                "evaluation_deferred",
                run_id=run_id,
                error="settings" if isinstance(exc, ConfigUnavailable) else "storage",
            )
        except DATA_ERRORS:
            # Do not erase a conflicting intent or try it every poll. Only this
            # task waits for repair; its successor must not overtake it.
            self._deferred[run_id] = time.monotonic() + EVALUATION_RETRY_SECONDS
            _log("evaluation_deferred", run_id=run_id, error="data")

    def _evaluate(self, run):
        from .alerts import evaluate_run, evaluation_intent

        run_id = run["id"]
        try:
            self.store.get_task(run["task_id"])
            try:
                channels = (
                    self.channels.enabled_revisions()
                    if isinstance(self.channels, Channels)
                    else self.channels.enabled()
                )
            except (OSError, ValueError, RecursionError):
                raise ConfigUnavailable from None
            now = self.now()
            if evaluation_intent(run, channels) is not None:
                finished_at = datetime.fromisoformat(run["finished_at"])
                if now < finished_at:
                    # Resume as soon as the wall clock recovers, even for short TTLs.
                    self._future_evaluations[run_id] = finished_at
                    _log("evaluation_deferred", run_id=run_id, error="clock")
                    return
            evaluate_run(self.store, run_id, now, channels)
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

    def _heartbeat(self, activity="idle"):
        now = self.now()
        try:
            self.store.heartbeat(
                now,
                live_enabled=self.live_enabled,
                activity=activity,
                partial_warning_threshold=self.partial_warning_threshold,
            )
        except (OSError, sqlite3.OperationalError, OperationalError):
            _log("heartbeat_error")
        return now

    def _warn(self, finished):
        try:
            if finished["status"] in ("failed", "config_error"):
                self._heartbeat("warning")
                self.channels.warn_failure(finished, self.now())
            elif finished["status"] == "partial" and self.partial_warning_threshold:
                warn = getattr(self.channels, "warn_partial", None)
                threshold = self.partial_warning_threshold
                if (
                    warn
                    and self.store.partial_streak(
                        finished["task_id"], finished["task_version"], threshold
                    )
                    >= threshold
                ):
                    task = self.store.get_task(
                        finished["task_id"], version=finished["task_version"]
                    )
                    spec = TaskSpec.model_validate(task["spec"])
                    if not spec.enabled or spec.expired(self.now()):
                        return
                    self._heartbeat("warning")
                    warn(finished, self.now(), threshold)
        except (Conflict, NotFound):
            # A newer version or deletion superseded the completed run.
            return
        except (ConfigUnavailable, *DATA_ERRORS, *STORAGE_ERRORS):
            _log("worker_warning_error")

    def tick(self):
        try:
            return self._tick()
        finally:
            self._heartbeat()

    def _tick(self):
        from .alerts import DeliveryDeferError, DeliveryReadError, deliver_due

        self._fares.expire()
        now = self._heartbeat()
        self._expansions.expire(now)
        try:
            current = time.monotonic()
            self._deferred = {
                rid: until for rid, until in self._deferred.items() if until > current
            }
            self._future_evaluations = {
                rid: stamp for rid, stamp in self._future_evaluations.items() if stamp > now
            }
            pending = self.store.unfinished_evaluations(
                deferred=[*self._deferred, *self._future_evaluations]
            )
        except STORAGE_ERRORS:
            _log("evaluation_read_error")
            pending = ()
        for run_id in pending:
            if self.stop.is_set():
                return None
            self._heartbeat("evaluating")
            self.evaluate(run_id)
        try:
            self.store.enqueue_due(self.now())
        except STORAGE_ERRORS:
            _log("schedule_error")
        try:
            self._heartbeat("testing")
            self.channels.send_tests()
        except (OSError, ValueError, RecursionError):
            _log("channel_test_error")
        if self.stop.is_set():
            return None
        run = None
        try:
            if self._interrupted:
                if self.store.get_run(self._interrupted)["status"] == "running":
                    self.store.finish(self._interrupted, "interrupted", self.now())
                self._interrupted = None
            run = self.store.claim(self._heartbeat())
        except STORAGE_ERRORS:
            _log("claim_error")
        finished = None
        if run:
            _log("run_started", run_id=run["id"])
            try:
                finished = self.run_one(run)
            except STORAGE_ERRORS:
                self._interrupted = run["id"]
                _log("run_storage_error", run_id=run["id"])
                return None
            _log(
                "run_finished",
                run_id=run["id"],
                status=finished["status"],
                error=finished["error"],
                completed=finished["completed"],
                requests=finished["requests"],
            )
        if not self.stop.is_set():
            if finished:
                self._warn(finished)
            sender = (
                self.channels
                if isinstance(self.channels, Channels)
                else self.channels.send
            )
            try:
                if self._pending_result:
                    # Retry the local commit, not the provider. Keep at most one
                    # in memory; a crash before commit can still duplicate a send.
                    try:
                        self.store.record_delivery(**self._pending_result)
                    except (Conflict, NotFound):
                        _log("delivery_conflict")
                    self._pending_result.clear()
                deliveries = deliver_due(
                    self.store,
                    self._heartbeat("delivering"),
                    sender,
                    limit=5,
                    clock=self.now,
                    heartbeat=lambda: self._heartbeat("delivering"),
                    pending_result=self._pending_result,
                    supplement=self.supplement,
                    on_invalid=lambda key: _log("alert_invalid_data", delivery_id=key),
                )
            except (DeliveryReadError, DeliveryDeferError) as exc:
                _log("delivery_read_error" if isinstance(exc, DeliveryReadError) else "delivery_defer_error")
                self._manual_job()
                return finished
            except STORAGE_ERRORS + DATA_ERRORS:
                _log(
                    "delivery_result_pending"
                    if self._pending_result
                    else "delivery_error"
                )
                # A known outcome is retried locally on the next tick. Manual
                # jobs still perform their own storage, stop and budget checks.
                if self._pending_result:
                    self._manual_job()
                return finished
            if deliveries:
                statuses = [row["status"] for row in deliveries]
                _log(
                    "deliveries",
                    sent=statuses.count("sent"),
                    retry=statuses.count("retry"),
                    failed=statuses.count("failed"),
                )
            if time.monotonic() >= self._next_report and not self.stop.is_set():
                from .reports import send_reports

                self._next_report = time.monotonic() + 60
                try:
                    count = send_reports(
                        self.store, self.channels, self.now(), clock=self.now,
                        heartbeat=lambda: self._heartbeat("delivering"),
                        on_invalid=lambda key: _log("report_history_error", task_id=key),
                    )
                    if count:
                        _log("reports", sent=count)
                except STORAGE_ERRORS + DATA_ERRORS + (ConfigUnavailable,):
                    _log("report_error")
        if not self.stop.is_set():
            self._manual_job()
        return finished

    def serve(self, once=False, poll=5):
        with self.store.worker_lock(
            self.now(),
            live_enabled=self.live_enabled,
            partial_warning_threshold=self.partial_warning_threshold,
        ):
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
    except SchemaNotReady:
        _log("worker_failed", error=_SCHEMA_ERROR)
        return 1
    except Exception as exc:
        locked = isinstance(exc, Conflict) and exc.args == ("worker already running",)
        category = (
            "storage"
            if isinstance(exc, STORAGE_ERRORS)
            else "data"
            if isinstance(exc, DATA_ERRORS)
            else "internal"
        )
        _log("worker_failed", error="worker already running" if locked else category)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
