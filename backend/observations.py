"""Observation history and the durable notification outbox. No provider I/O."""

from datetime import date, datetime
from hashlib import sha256
import hmac
import json
import re
from uuid import uuid4

from sqlalchemy import LargeBinary, select
from sqlalchemy.dialects.sqlite import insert

from .alert_payload import parse_alert_payload, validate_delivery
from .contracts import TaskSpec
from .database import Conflict, Database, NotFound, _get, _page, utc
from .history import history_query
from .schema import (
    deliveries,
    detail_progress,
    notification_events as events,
    price_observations as prices,
    runs,
    monitor_tasks as tasks,
)

PRICE_STATES = {
    "price",
    "sold_out",
    "blank",
    "not_loaded",
    "missing",
    "error",
    "stale",
    "unknown",
}
RULES = {
    "target",
    "history_low",
    "relative_drop",
    "rearm",
    "first",
    "range_lowest",
    "summary",
}
CHANNELS = {"line", "telegram", "email"}


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _day(value):
    if type(value) is not date:
        raise ValueError("expected departure date")
    return value.isoformat()


def _bound(value):
    return (
        isinstance(value, str) and re.fullmatch(r"v1:[0-9a-f]{64}", value) is not None
    )


_PUBLIC_DELIVERY = [col for col in deliveries.c if col.name != "channel_revision"]


class Observations(Database):
    def detail_cursor(self, task_id, version):
        with self.engine.connect() as conn:
            value = conn.scalar(
                select(detail_progress.c.next_pair).where(
                    detail_progress.c.task_id == task_id,
                    detail_progress.c.task_version == version,
                )
            )
            return value if type(value) is int and value > 0 else 0

    def record_price(
        self,
        run_id,
        departure_date: date,
        source,
        observed_at: datetime,
        status,
        price_minor=None,
        *,
        currency="TWD",
        complete=True,
        verified=False,
    ):
        if status not in PRICE_STATES or currency != "TWD":
            raise ValueError("invalid price status or currency")
        if (
            status == "price"
            and not _positive(price_minor)
            or status != "price"
            and price_minor is not None
        ):
            raise ValueError("only prices have a positive integer amount")
        if type(complete) is not bool or type(verified) is not bool:
            raise ValueError("expected boolean flags")
        day = _day(departure_date)
        with self.write() as conn:
            run = _get(conn, runs, run_id)
            if run["status"] != "running":
                raise Conflict("run is not active")
            spec = TaskSpec.model_validate(run["snapshot"])
            start, end = spec.run_dates(
                datetime.fromisoformat(run["created_at"]),
                datetime.fromisoformat(run["started_at"]),
            )
            if source not in spec.sources or not start <= departure_date <= end:
                raise ValueError("observation outside run snapshot")
            values = dict(
                run_id=run_id,
                task_id=run["task_id"],
                origin=spec.origin,
                destination=spec.destination,
                source=source,
                mode=spec.mode,
                departure_date=day,
                observed_at=utc(observed_at),
                status=status,
                price_minor=price_minor,
                currency=currency,
                complete=complete,
                verified=verified,
            )
            old = (
                conn.execute(
                    select(prices).where(
                        prices.c.run_id == run_id,
                        prices.c.source == source,
                        prices.c.departure_date == day,
                    )
                )
                .mappings()
                .first()
            )
            if old:
                if any(old[k] != v for k, v in values.items()):
                    raise Conflict("observation already recorded")
                return dict(old)
            row = dict(id=uuid4().hex, **values)
            conn.execute(prices.insert().values(row))
            if spec.mode == "detail":
                # Persist progress atomically with the observation, before the
                # separate run counters. Rolling windows rotate by relative day
                # so even one completed pair per day advances both sources.
                offset = (departure_date - (spec.start_date or start)).days
                progress = dict(
                    task_version=run["task_version"],
                    next_pair=offset * len(spec.sources)
                    + spec.sources.index(source)
                    + 1,
                )
                conn.execute(
                    insert(detail_progress)
                    .values(task_id=run["task_id"], **progress)
                    .on_conflict_do_update(index_elements=["task_id"], set_=progress)
                )
            return row

    def list_prices(
        self,
        task_id,
        start=None,
        end=None,
        *,
        source=None,
        allowed_sources=None,
        mode=None,
        currency=None,
        run_id=None,
        origin=None,
        destination=None,
        audit=False,
        observed_since=None,
        trend=False,
        limit=50,
        offset=0,
    ):
        p = prices.c
        query = (
            select(prices)
            .where(p.task_id == task_id)
            .order_by(p.observed_at.desc(), p.id)
        )
        if allowed_sources is not None:
            query = query.where(p.source.in_(allowed_sources))
        if start is not None:
            query = query.where(p.departure_date >= _day(start))
        if end is not None:
            query = query.where(p.departure_date <= _day(end))
        if start is not None and end is not None and start > end:
            raise ValueError("invalid date range")
        for column, value in (
            (p.source, source),
            (p.mode, mode),
            (p.currency, currency),
            (p.run_id, run_id),
            (p.origin, origin),
            (p.destination, destination),
        ):
            if value is not None:
                query = query.where(column == value)
        if audit or trend or observed_since is not None:
            if run_id is not None or (
                trend
                and (
                    start is None
                    or start != end
                    or origin is None
                    or destination is None
                    or mode is None
                )
            ):
                raise ValueError("history requires complete series")
            query = history_query(query, observed_since=observed_since, trend=trend)
        with self.engine.connect() as conn:
            return _page(conn, query, limit, offset)

    def queue_event(
        self,
        observation_id,
        rules,
        channels,
        now,
        *,
        baseline_minor=None,
        generation=0,
        summary_date=None,
        summary_count=None,
    ):
        """One event per price and re-arm generation, with one row per channel."""
        revisions = channels if isinstance(channels, dict) else {}
        rules, channels = set(rules), set(channels)
        if not rules or not rules <= RULES or not channels or not channels <= CHANNELS:
            raise ValueError("invalid rules or channels")
        if baseline_minor is not None and not _positive(baseline_minor):
            raise ValueError("invalid comparison price")
        if type(generation) is not int or generation < 0:
            raise ValueError("invalid rearm generation")
        summary = {}
        if summary_date is not None or summary_count is not None:
            if "summary" not in rules or not _positive(summary_count):
                raise ValueError("invalid summary")
            summary = dict(summary_date=_day(summary_date), summary_count=summary_count)
        stamp = utc(now)
        with self.write() as conn:
            row = _get(conn, prices, observation_id)
            if row["status"] != "price" or not row["complete"]:
                raise Conflict("expected complete price")
            run = _get(conn, runs, row["run_id"])
            if (
                run["cancel_requested"]
                or run["status"] not in ("succeeded", "partial")
                or not run["finished_at"]
                or row["observed_at"] > min(stamp, run["finished_at"])
            ):
                raise Conflict("run not eligible for notification")
            dimensions = {
                k: row[k]
                for k in (
                    "task_id",
                    "origin",
                    "destination",
                    "departure_date",
                    "mode",
                    "source",
                    "currency",
                    "price_minor",
                )
            }
            dimensions.update(generation=generation, version=1)
            identity = dimensions
            if rules == {"summary"} and summary:
                identity = dict(
                    task_id=row["task_id"],
                    source=row["source"],
                    summary_date=summary["summary_date"],
                )
            key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            old = (
                conn.execute(select(events).where(events.c.dedupe_key == key))
                .mappings()
                .first()
            )
            payload = dict(
                **dimensions,
                **summary,
                reasons=sorted(rules),
                observed_at=row["observed_at"],
                verified=row["verified"],
                baseline_minor=baseline_minor,
                task_version=run["task_version"],
            )
            if old:
                existing_channels = dict(
                    conn.execute(
                        select(
                            deliveries.c.channel, deliveries.c.channel_revision
                        ).where(deliveries.c.event_id == old["id"])
                    ).all()
                )
                if old["payload"] != payload or existing_channels != {
                    ch: revisions.get(ch) for ch in channels
                }:
                    raise Conflict("event intent differs from existing event")
                return dict(old)
            _get(conn, tasks, row["task_id"])
            event = dict(
                id=uuid4().hex,
                task_id=row["task_id"],
                run_id=row["run_id"],
                rule=",".join(sorted(rules)),
                dedupe_key=key,
                created_at=stamp,
                payload=payload,
            )
            conn.execute(events.insert().values(event))
            conn.execute(
                deliveries.insert(),
                [
                    dict(
                        id=uuid4().hex,
                        event_id=event["id"],
                        channel=ch,
                        channel_revision=revisions.get(ch),
                        status="pending",
                        updated_at=stamp,
                        next_attempt_at=stamp,
                    )
                    for ch in sorted(channels)
                ],
            )
            return event

    def list_events(
        self, task_id=None, limit=50, offset=0, *, include_deliveries=False
    ):
        # Read untrusted TEXT as bytes so one invalid UTF-8 value cannot
        # abort SQLite's fetch or displace other records in this page.
        query = select(
            events.c.id,
            events.c.task_id,
            events.c.run_id,
            events.c.rule,
            events.c.dedupe_key,
            events.c.created_at.cast(LargeBinary).label("created_at"),
            events.c.payload.cast(LargeBinary).label("payload"),
            runs.c.task_id.label("run_task_id"),
            runs.c.task_version,
            runs.c.snapshot.cast(LargeBinary).label("snapshot"),
        ).outerjoin(runs, runs.c.id == events.c.run_id).order_by(
            events.c.created_at.desc(), events.c.id
        )
        if task_id is not None:
            query = query.where(events.c.task_id == task_id)
        with self.engine.connect() as conn:
            if include_deliveries:
                conn.exec_driver_sql("BEGIN")
            page = _page(conn, query, limit, offset)
            for event in page:
                run = {
                    "task_id": event.pop("run_task_id"),
                    "task_version": event.pop("task_version"),
                    "snapshot": event.pop("snapshot"),
                }
                try:
                    event["created_at"] = utc(
                        datetime.fromisoformat(event["created_at"].decode("utf-8"))
                    )
                except (ValueError, OverflowError):
                    event["created_at"] = None
                try:
                    payload = parse_alert_payload(event["payload"])
                    if payload["task_id"] != event["task_id"]:
                        raise ValueError("event task mismatch")
                    validate_delivery(payload, run)
                    event["payload"] = payload
                except (ValueError, RecursionError):
                    event["payload"] = None
            if page and include_deliveries:
                # Paginate events first, then read their deliveries in one snapshot.
                grouped = {event["id"]: [] for event in page}
                rows = (
                    select(*_PUBLIC_DELIVERY)
                    .where(deliveries.c.event_id.in_(list(grouped)))
                    .order_by(deliveries.c.channel)
                )
                for row in conn.execute(rows).mappings():
                    grouped[row["event_id"]].append(dict(row))
                for event in page:
                    event["deliveries"] = grouped[event["id"]]
            return page

    def list_deliveries(self, event_id):
        query = (
            select(*_PUBLIC_DELIVERY)
            .where(deliveries.c.event_id == event_id)
            .order_by(deliveries.c.channel)
        )
        with self.engine.connect() as conn:
            return [dict(row) for row in conn.execute(query).mappings()]

    def defer_delivery(self, delivery_id, now, retry_at):
        """Back off before any provider attempt, preserving the original status."""
        stamp, retry = utc(now), utc(retry_at)
        if retry <= stamp:
            raise ValueError("retry must be in the future")
        with self.write() as conn:
            d = deliveries.c
            conn.execute(
                deliveries.update()
                .where(
                    d.id == delivery_id,
                    d.status.in_(("pending", "retry")),
                    d.next_attempt_at <= stamp,
                )
                .values(next_attempt_at=retry, updated_at=stamp)
            )

    def recover_delivery(self, delivery_id, now, revisions):
        """Reserve a single extra attempt. The worker rechecks binding before I/O."""
        stamp = utc(now)
        with self.write() as conn:
            row = _get(conn, deliveries, delivery_id)
            event = (
                conn.execute(
                    select(
                        events.c.id,
                        events.c.task_id,
                        events.c.run_id,
                        events.c.created_at.cast(LargeBinary).label("created_at"),
                        events.c.payload.cast(LargeBinary).label("payload"),
                    ).where(events.c.id == row["event_id"])
                )
                .mappings()
                .first()
            )
            if not event:
                raise NotFound("resource not found")
            if not conn.execute(
                select(tasks.c.id).where(
                    tasks.c.id == event["task_id"], ~tasks.c.deleted
                )
            ).first():
                raise NotFound("resource not found")
            run = (
                conn.execute(
                    select(
                        runs.c.id,
                        runs.c.task_id,
                        runs.c.task_version,
                        runs.c.snapshot.cast(LargeBinary).label("snapshot"),
                    ).where(runs.c.id == event["run_id"])
                )
                .mappings()
                .first()
            )
            if not run:
                raise NotFound("resource not found")
            current = (
                revisions.get(row["channel"]) if isinstance(revisions, dict) else None
            )
            if (
                not isinstance(revisions, dict)
                or row["status"] != "failed"
                or row["failure_reason"] != "exhausted"
                or row["recovered_at"] is not None
                or not _bound(row["channel_revision"])
                or not _bound(current)
                or not hmac.compare_digest(current, row["channel_revision"])
            ):
                raise Conflict("delivery cannot be recovered")
            try:
                payload = parse_alert_payload(event["payload"])
                if payload["task_id"] != event["task_id"]:
                    raise ValueError("event task mismatch")
                spec = validate_delivery(payload, run)
                fresh = spec.alert_fresh(
                    payload, now, created_at=event["created_at"].decode("utf-8")
                )
            except (ValueError, TypeError, KeyError, RecursionError):
                raise Conflict("delivery cannot be recovered") from None
            if not fresh:
                raise Conflict("alert expired")
            conn.execute(
                deliveries.update()
                .where(deliveries.c.id == delivery_id)
                .values(
                    status="retry",
                    next_attempt_at=stamp,
                    updated_at=stamp,
                    recovered_at=stamp,
                    failure_reason=None,
                )
            )
            result = _get(conn, deliveries, delivery_id)
            result.pop("channel_revision")
            return result

    def record_delivery(
        self, delivery_id, status, now, *, retry_at=None, failure_reason=None
    ):
        if failure_reason is not None and (
            status != "failed"
            or failure_reason not in ("expired", "recipient_changed", "exhausted")
        ):
            raise ValueError("invalid failure reason")
        if status not in ("sent", "failed", "retry") or (status == "retry") != (
            retry_at is not None
        ):
            raise ValueError("invalid delivery result")
        stamp = utc(now)
        if retry_at is not None and not isinstance(retry_at, datetime):
            raise ValueError("expected timezone-aware datetime")
        retry = utc(retry_at) if retry_at is not None else None
        if retry and retry <= stamp:
            raise ValueError("retry must be in the future")
        with self.write() as conn:
            row = _get(conn, deliveries, delivery_id)
            if (
                row["status"] not in ("pending", "retry")
                or row["next_attempt_at"] is None
                or row["next_attempt_at"] > stamp
            ):
                raise Conflict("delivery is not due")
            conn.execute(
                deliveries.update()
                .where(deliveries.c.id == delivery_id)
                .values(
                    status=status,
                    failure_reason=failure_reason,
                    attempts=row["attempts"]
                    + int(status != "failed" or failure_reason == "exhausted"),
                    updated_at=stamp,
                    next_attempt_at=retry,
                )
            )
            result = dict(_get(conn, deliveries, delivery_id))
            result.pop("channel_revision")
            return result
