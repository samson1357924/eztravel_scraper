"""Observation history and the durable notification outbox. No provider I/O."""

from datetime import date, datetime
from hashlib import sha256
import hmac
import json
import re
from uuid import uuid4

from sqlalchemy import LargeBinary, func, literal_column, select
from sqlalchemy.dialects.sqlite import insert

from .alert_payload import parse_alert_payload, validate_delivery
from .catalog import catalog_rows, validate_observation_catalog
from .contracts import checked_itineraries, DetailDiagnostic, FlightInfo, TaskSpec, validate_offers, validate_projections
from .database import Conflict, Database, NotFound, _get, _page, normalized_due, utc
from .history import history_query
from .schema import (
    deliveries,
    detail_progress,
    fare_catalog_entries,
    fare_catalogs,
    notification_events as events,
    price_observations as prices,
    runs,
    monitor_tasks as tasks,
)

PRICE_STATES = {
    "price",
    "sold_out",
    "scope_gap",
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
ENRICHMENT_FIELDS = frozenset({
    "checked_baggage", "baggage_kg", "refundable", "change_fee_minor",
    "condition_status", "baggage_evidence", "penalties_status",
    "change_currency", "baggage", "penalties", "refund_tag", "change_tag",
})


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


# Never let SQLite decode untrusted TEXT while fetching an entire batch.
_DELIVERY_ROWID = literal_column("deliveries.rowid")
DELIVERY_COLUMNS = (
    _DELIVERY_ROWID.label("delivery_rowid"),
    func.typeof(deliveries.c.id).label("id_type"),
    *(column.cast(LargeBinary).label(column.name) for column in deliveries.c),
)


# Cast before fetching. SQLite can contain malformed UTF-8 even in TEXT
# columns. Keep the rowid private for matching summaries to damaged events.
_EVENT_ROWID = literal_column("notification_events.rowid")
_EVENT_FIELDS = ("id", "task_id", "run_id", "rule", "dedupe_key")
EVENT_COLUMNS = (
    _EVENT_ROWID.label("event_rowid"),
    *(col.cast(LargeBinary).label("stored_" + col.name) for col in events.c),
    literal_column("runs.rowid").label("run_rowid"),
    runs.c.task_id.cast(LargeBinary).label("run_task_id"),
    runs.c.task_version.cast(LargeBinary).label("task_version"),
    runs.c.snapshot.cast(LargeBinary).label("snapshot"),
)


def scope_current(conn, task_id, spec):
    """An old snapshot cannot deliver after its task switches fare scopes."""
    raw = conn.scalar(select(tasks.c.spec.cast(LargeBinary)).where(tasks.c.id == task_id))
    try:
        return TaskSpec.model_validate_json(raw).fare_scope == spec.fare_scope
    except (TypeError, ValueError, RecursionError, OverflowError):
        # Legacy immutable filters can still deliver from their valid snapshot.
        from .store import retained_history

        return not spec.retain_connecting and not retained_history(conn, task_id)


def event_query():
    return select(*EVENT_COLUMNS).select_from(
        events.outerjoin(runs, runs.c.id == events.c.run_id)
    )


def delivery_query():
    """Read the same delivery, event and run fields for dispatch and recheck."""
    return (
        select(*DELIVERY_COLUMNS, *EVENT_COLUMNS)
        .select_from(deliveries)
        .outerjoin(events, deliveries.c.event_id == events.c.id)
        .outerjoin(runs, runs.c.id == events.c.run_id)
    )


def decode_event(raw):
    """Return public history fields and the validated snapshot, if available."""
    event = {}
    for name in _EVENT_FIELDS:
        value = raw["stored_" + name]
        try:
            event[name] = value.decode("utf-8") if value else ""
        except UnicodeDecodeError:
            event[name] = ""
    # An unreadable or unrecognized rule cannot exclude a merged summary.
    if not set(event["rule"].split(",")) <= RULES:
        event["rule"] = ""
    event["created_at"] = normalized_due(raw["stored_created_at"])
    try:
        if not all(event[name] for name in _EVENT_FIELDS):
            raise ValueError("invalid event metadata")
        payload = parse_alert_payload(raw["stored_payload"])
        if event["rule"] != ",".join(sorted(payload["reasons"])):
            event["rule"] = ""
            raise ValueError("event rule mismatch")
        if payload["task_id"] != event["task_id"]:
            raise ValueError("event task mismatch")
        spec = validate_delivery(
            payload,
            {
                "task_id": raw["run_task_id"].decode("utf-8"),
                "task_version": int(raw["task_version"]),
                "snapshot": raw["snapshot"],
            },
        )
        event["payload"] = payload
        return event, spec
    except (ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        event["id"] = event["id"] or f"invalid-{raw['event_rowid']}"
        event["payload"] = None
        return event, None


def delivery_due_time():
    # Normalize before LIMIT, preserving microseconds across legacy offsets.
    # An unreadable slot sorts first so it can be retired without provider I/O.
    slot = deliveries.c.next_attempt_at.cast(LargeBinary)
    return func.coalesce(func.normalized_due(slot), "")


def _identifier(raw):
    return raw.decode("ascii") if raw and re.fullmatch(rb"[0-9a-f]{32}", raw) else None


def _attempts(raw):
    return int(raw) if raw and re.fullmatch(rb"[0-9]{1,18}", raw) else None


def decode_delivery(raw):
    row = {
        col.name: raw[col.name].decode("utf-8") if raw[col.name] is not None else None
        for col in deliveries.c
    }
    row["attempts"] = _attempts(raw["attempts"])
    if (
        row["attempts"] is None
        or raw["id_type"] != "text"
        or not _identifier(raw["id"])
        or not _identifier(raw["event_id"])
        or row["channel"] not in CHANNELS
        or row["status"] not in ("pending", "retry", "sent", "failed")
        or row["failure_reason"]
        not in (None, "expired", "recipient_changed", "exhausted")
    ):
        raise ValueError("invalid delivery")
    for field in ("updated_at", "next_attempt_at", "recovered_at"):
        if row[field] is not None:
            utc(datetime.fromisoformat(row[field]))
    if row["status"] in ("pending", "retry") and row["next_attempt_at"] is None:
        raise ValueError("missing retry time")
    return row


def _public_delivery(raw):
    try:
        row = decode_delivery(raw)
    except (ValueError, OverflowError):
        # A damaged ID cannot be used for recovery or interpolated into logs.
        status = raw["status"]
        return dict(
            id=_identifier(raw["id"]) or f"invalid-{raw['delivery_rowid']}",
            event_id=_identifier(raw["event_id"]) or "invalid",
            channel=None,
            status=status.decode()
            if status in (b"sent", b"pending", b"retry")
            else "failed",
            attempts=_attempts(raw["attempts"]) or 0,
            failure_reason=None,
            recovered_at=None,
            next_attempt_at=None,
            updated_at=None,
        )
    row.pop("channel_revision")
    return row


def _delivery_row(conn, condition):
    raw = conn.execute(select(*DELIVERY_COLUMNS).where(condition)).mappings().first()
    if not raw:
        raise NotFound("resource not found")
    return raw


EVALUATION_RETRY_SECONDS = 300


class UnreadableIntent(Conflict):
    """A damaged prior notification still reserves its deduplication key."""


LEGACY_PROOF_PREFIX = "0014:"


def summary_proof(offers):
    """Bind rank and original conditions without duplicating the summary."""
    encoded = json.dumps(offers, sort_keys=True, separators=(",", ":")).encode()
    fields = [sorted(o.keys() & ENRICHMENT_FIELDS) for o in offers or ()]
    return json.dumps([sha256(encoded).hexdigest(), fields], separators=(",", ":"))


def _same_catalog(conn, observation_id, catalog, offers):
    header = conn.execute(select(fare_catalogs).where(
        fare_catalogs.c.observation_id == observation_id
    )).mappings().first()
    if catalog is None:
        return header is None
    expected, entries = catalog_rows(observation_id, catalog)
    if header is None:
        return False
    expected["summary_proof"] = (
        summary_proof(offers) if header["summary_proof"] is not None else None
    )
    if header != expected:
        return False
    stored = conn.execute(select(fare_catalog_entries).where(
        fare_catalog_entries.c.observation_id == observation_id
    ).order_by(fare_catalog_entries.c.ordinal)).mappings()
    return list(stored) == entries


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
        flight=None,
        offers=None,
        diagnostic=None,
        other_scopes=None,
        catalog=None,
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
        if flight is not None:
            if status != "price":
                raise ValueError("only priced observations can have flight details")
            flight = (
                FlightInfo.model_validate(flight).model_dump(exclude_none=True) or None
            )
        day = _day(departure_date)
        with self.write() as conn:
            run = _get(conn, runs, run_id)
            if run["status"] != "running":
                raise Conflict("run is not active")
            spec = TaskSpec.model_validate(run["snapshot"])
            if status == "scope_gap" and (complete or not spec.retain_connecting):
                raise ValueError("unexpected or complete scope gap")
            start, end = spec.run_dates(
                datetime.fromisoformat(run["created_at"]),
                datetime.fromisoformat(run["started_at"]),
            )
            coverage = None
            if diagnostic is not None:
                if spec.mode != "detail":
                    raise ValueError("only detail observations can carry diagnostics")
                facts = DetailDiagnostic.model_validate(diagnostic)
                diagnostic = facts.for_observation(status, complete).model_dump(
                    mode="json", exclude_none=True
                )
                coverage = diagnostic.get("coverage")
                if coverage is not None and (not spec.retain_connecting or other_scopes is None):
                    raise ValueError("unexpected scope evidence")
            if offers is not None:
                if status != "price" or spec.mode != "detail":
                    raise ValueError("only detail prices can carry offers")
                offers = validate_offers(offers, source, price_minor)
                if not spec.retain_connecting:
                    checked_itineraries(offers, source, spec, day)
                if offers[0].get("flight") != flight:
                    raise ValueError("inconsistent winning flight")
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
                flight=flight,
                offers=offers,
                diagnostic=diagnostic,
            )
            scope = spec.fare_scope
            values.update(scope=scope, selected=True)
            records = [values]
            if spec.retain_connecting:
                inactive = {"all", "direct", "connecting"} - {scope}
                # A failure before projection belongs to the single shared request.
                shared_failure = other_scopes is None and status == "error"
                if shared_failure:
                    other_scopes = {key: dict(status="error", complete=False) for key in inactive}
                if not isinstance(other_scopes, dict) or other_scopes.keys() != inactive:
                    raise ValueError("incomplete scope set")
                primary = dict(
                    status=status, price_minor=price_minor, complete=complete,
                    flight=flight, offers=offers,
                )
                checked = validate_projections(
                    other_scopes | {scope: primary}, source, spec, day, coverage=coverage
                )
                for key in other_scopes:
                    sibling = diagnostic if shared_failure else None
                    if coverage is not None:
                        sibling = dict(diagnostic)
                        sibling.pop("reason", None)
                        if facts.coverage[key].blocked:
                            sibling["reason"] = "invalid_response"
                    records.append(dict(
                        values, scope=key, selected=False, diagnostic=sibling, **checked[key]
                    ))
            elif other_scopes is not None:
                raise ValueError("unexpected scope data")
            if catalog is not None:
                catalog = validate_observation_catalog(
                    catalog, source, spec, day,
                    {item["scope"]: item for item in records}, coverage=coverage,
                )
            old = {
                record["scope"]: record for record in conn.execute(
                    select(prices).where(
                        prices.c.run_id == run_id,
                        prices.c.source == source,
                        prices.c.departure_date == day,
                    )
                ).mappings()
            }
            if old:
                if len(old) != len(records) or any(
                    item["scope"] not in old
                    or any(old[item["scope"]][k] != v for k, v in item.items())
                    for item in records
                ) or not _same_catalog(conn, old[scope]["id"], catalog, offers):
                    raise Conflict("observation already recorded")
                return dict(old[scope])
            rows = [dict(id=uuid4().hex, **item) for item in records]
            conn.execute(prices.insert(), rows)
            row = rows[0]
            if catalog is not None:
                # All projections share one list. Only the selected row owns it.
                header, entries = catalog_rows(row["id"], catalog)
                header["summary_proof"] = summary_proof(offers)
                conn.execute(fare_catalogs.insert(), header)
                if entries:
                    conn.execute(fare_catalog_entries.insert(), entries)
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

    def count_supplements(self, run_id, requests):
        """Account for optional POSTs independently of successful enrichment."""
        if type(requests) is not int or not 1 <= requests <= 6:
            raise ValueError("invalid request count")
        with self.write() as conn:
            conn.execute(runs.update().where(
                runs.c.id == run_id,
                runs.c.status.in_(("succeeded", "scope_gap")),
            ).values(requests=runs.c.requests + requests))

    def revoke_enrichment(self, run_id, day, pairs):
        """Restore original selected offers only when their enriched projection matches."""
        allowed = {
            "checked_baggage", "baggage_kg", "refundable", "change_fee_minor",
            "condition_status", "baggage_evidence", "penalties_status",
            "change_currency", "baggage", "penalties", "refund_tag", "change_tag",
        }
        if not isinstance(pairs, list):
            return
        with self.write() as conn:
            rows = conn.execute(select(prices.c.id, prices.c.source, prices.c.offers).where(
                prices.c.run_id == run_id, prices.c.departure_date == _day(day),
                prices.c.mode == "detail", prices.c.selected.is_(True),
                prices.c.status == "price", prices.c.complete.is_(True),
            )).all()
            for row in rows:
                if not isinstance(row.offers, list):
                    continue
                updated = []
                for offer in row.offers:
                    matches = []
                    for pair in pairs:
                        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                            continue
                        original, enriched = pair
                        if not isinstance(original, dict) or not isinstance(enriched, dict):
                            continue
                        if original.get("source") != row.source:
                            continue
                        original = {k: v for k, v in original.items()
                                    if k != "itinerary" or k in offer}
                        enriched = {k: v for k, v in enriched.items()
                                    if k != "itinerary" or k in offer}
                        if (enriched == offer and not (enriched.keys() - original.keys() - allowed)
                                and all(k in enriched and enriched[k] == v
                                        for k, v in original.items())):
                            matches.append(original)
                    updated.append(matches[0] if len(matches) == 1 else offer)
                if updated != row.offers and len({json.dumps(o, sort_keys=True) for o in updated}) == len(updated):
                    conn.execute(prices.update().where(prices.c.id == row.id).values(offers=updated))

    def enrich_offers(self, run_id, day, source, offers, *, deferred=None):
        """Only add conditions to eligible, selected offers without changing their rank."""
        with self.write() as conn:
            self._enrich_offers(conn, run_id, day, source, offers, deferred=deferred)

    def enrich_offers_batch(self, run_id, day, offers_by_source, *, deferred):
        """Apply all source updates in one transaction for a deferred day."""
        with self.write() as conn:
            for source, offers in offers_by_source.items():
                self._enrich_offers(conn, run_id, day, source, offers, deferred=deferred)

    def _enrich_offers(self, conn, run_id, day, source, offers, *, deferred):
        allowed = ENRICHMENT_FIELDS
        run = _get(conn, runs, run_id)
        spec = TaskSpec.model_validate(run["snapshot"])
        if deferred is None:
            if run["status"] != "running" or spec.enrichment_policy != "always":
                raise Conflict("not an active conditions run")
        elif (
            not ((deferred == "manual" and spec.enrichment_policy == "manual")
                 or (deferred == "notify" and spec.notify_conditions))
            or run["status"] not in ("succeeded", "scope_gap") or run["cancel_requested"]
        ):
            raise Conflict("not an eligible deferred run")
        else:
            # The task may change during the last provider call. Check under
            # the same write lock that protects the deferred offer updates.
            _get(conn, tasks, run["task_id"], version=run["task_version"])
        row = conn.execute(
            select(prices.c.id, prices.c.offers, prices.c.price_minor).where(
                prices.c.run_id == run_id,
                prices.c.departure_date == _day(day),
                prices.c.source == source,
                prices.c.mode == "detail",
                prices.c.selected.is_(True),
                prices.c.status == "price",
                prices.c.complete.is_(True),
            )
        ).first()
        if not row or not row.offers:
            return
        if not isinstance(offers, list) or len(offers) != len(row.offers):
            return
        updated = list(row.offers)
        for index, (old, candidate) in enumerate(zip(row.offers, offers)):
            try:
                new, = validate_offers([candidate], source, old["price_minor"])
            except (TypeError, ValueError):
                continue
            if new.keys() - old.keys() - allowed or any(
                new.get(key) != value for key, value in old.items()
            ):
                continue
            updated[index] = new

        # Revert only colliding projections. A reverted offer can collide
        # with another update, but each pass discards at least one change
        # and the original (at most three) offers were distinct.
        while any(updated.count(item) > 1 for item in updated):
            updated = [
                old if updated.count(new) > 1 else new
                for old, new in zip(row.offers, updated)
            ]
        if updated == row.offers:
            return
        # A pre-0015 summary could already include enrichment. Bind its
        # current ranking before the first new update, without claiming
        # that conditions added on 0014 were original list facts.
        conn.execute(
            fare_catalogs.update().where(
                fare_catalogs.c.observation_id == row.id,
                fare_catalogs.c.summary_proof.is_(None),
                fare_catalogs.c.pruned.is_(False),
            ).values(summary_proof=LEGACY_PROOF_PREFIX + summary_proof(row.offers))
        )
        conn.execute(prices.update().where(prices.c.id == row.id).values(offers=updated))

    def list_prices(
        self,
        task_id,
        start=None,
        end=None,
        *,
        source=None,
        allowed_sources=None,
        scope=None,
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
        if scope not in (None, "all", "direct", "connecting"):
            raise ValueError("invalid fare scope")
        query = query.where(p.selected.is_(True) if scope is None else p.scope == scope)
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
            try:
                observed = utc(datetime.fromisoformat(row["observed_at"]))
                finished = utc(datetime.fromisoformat(run["finished_at"]))
            except (TypeError, ValueError, OverflowError) as exc:
                raise Conflict("run not eligible for notification") from exc
            if (
                run["cancel_requested"]
                or run["status"] not in ("succeeded", "partial", "scope_gap")
                or observed > min(stamp, finished)
            ):
                raise Conflict("run not eligible for notification")
            spec = TaskSpec.model_validate(run["snapshot"])
            if run["status"] == "scope_gap" and spec.best_fare:
                raise Conflict("incomplete cross-source coverage")
            if (
                not row["selected"] or row["scope"] != spec.fare_scope
                or not scope_current(conn, row["task_id"], spec)
            ):
                raise Conflict("inactive notification scope")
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
            # Preserve every legacy key. A task can only switch scopes once
            # it has retained sibling prices, even after opting out again.
            from .store import retained_history

            if spec.retain_connecting or retained_history(conn, row["task_id"]):
                identity = dict(identity, scope=spec.fare_scope)
            key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            old = (
                conn.execute(event_query().where(events.c.dedupe_key == key))
                .mappings()
                .first()
            )
            payload = dict(
                **dimensions,
                **summary,
                reasons=sorted(rules),
                observed_at=observed,
                verified=row["verified"],
                baseline_minor=baseline_minor,
                task_version=run["task_version"],
            )
            if old:
                old, snapshot = decode_event(old)
                if snapshot is None or old["created_at"] is None:
                    raise UnreadableIntent("existing event cannot be verified")
                try:
                    existing_channels = {}
                    for raw in conn.execute(
                        select(*DELIVERY_COLUMNS).where(deliveries.c.event_id == old["id"])
                    ).mappings():
                        delivery = decode_delivery(raw)
                        existing_channels[delivery["channel"]] = delivery["channel_revision"]
                except (ValueError, OverflowError):
                    raise UnreadableIntent("existing delivery cannot be verified") from None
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
        query = event_query().order_by(events.c.created_at.desc(), events.c.id)
        if task_id is not None:
            query = query.where(events.c.task_id == task_id)
        with self.engine.connect() as conn:
            if include_deliveries:
                conn.exec_driver_sql("BEGIN")
            rows = _page(conn, query, limit, offset)
            page = [decode_event(raw)[0] for raw in rows]
            if page and include_deliveries:
                # Join by the stored key, even when it cannot round-trip through
                # Python as text. Both reads use the same SQLite snapshot.
                grouped = {raw["event_rowid"]: [] for raw in rows}
                summaries = (
                    select(*DELIVERY_COLUMNS, _EVENT_ROWID.label("event_rowid"))
                    .select_from(
                        deliveries.join(events, deliveries.c.event_id == events.c.id)
                    )
                    .where(_EVENT_ROWID.in_(list(grouped)))
                    .order_by(deliveries.c.channel)
                )
                for row in conn.execute(summaries).mappings():
                    grouped[row["event_rowid"]].append(_public_delivery(row))
                for raw, event in zip(rows, page):
                    event["deliveries"] = grouped[raw["event_rowid"]]
            return page

    def list_deliveries(self, event_id):
        query = (
            select(*DELIVERY_COLUMNS)
            .where(deliveries.c.event_id == event_id)
            .order_by(deliveries.c.channel)
        )
        with self.engine.connect() as conn:
            return [_public_delivery(row) for row in conn.execute(query).mappings()]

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
                    delivery_due_time() <= stamp,
                )
                .values(next_attempt_at=retry, updated_at=stamp)
            )

    def recover_delivery(self, delivery_id, now, revisions):
        """Reserve a single extra attempt. The worker rechecks binding before I/O."""
        stamp = utc(now)
        with self.write() as conn:
            raw = _delivery_row(conn, deliveries.c.id == delivery_id)
            try:
                row = decode_delivery(raw)
            except (ValueError, OverflowError):
                raise Conflict("delivery cannot be recovered") from None
            stored = conn.execute(
                event_query().where(events.c.id == row["event_id"])
            ).mappings().first()
            if not stored:
                raise NotFound("resource not found")
            event, spec = decode_event(stored)
            if not event["task_id"] or not event["run_id"]:
                raise Conflict("delivery cannot be recovered")
            if stored["run_rowid"] is None or not conn.execute(
                select(tasks.c.id).where(
                    tasks.c.id == event["task_id"], ~tasks.c.deleted
                )
            ).first():
                raise NotFound("resource not found")
            if spec is None or event["created_at"] is None:
                raise Conflict("delivery cannot be recovered")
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
                fresh = scope_current(conn, event["task_id"], spec) and spec.alert_fresh(
                    event["payload"], now, created_at=event["created_at"]
                )
                if fresh and spec.best_fare:
                    from .best_fare import coverage_fresh

                    fresh = coverage_fresh(
                        self, event["task_id"], event["run_id"], spec, now, conn=conn
                    )
            except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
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
            return _public_delivery(_delivery_row(conn, deliveries.c.id == delivery_id))

    def fail_invalid_delivery(self, raw, now):
        """Retire only the corrupt row we read, even when its ID is not UTF-8."""
        condition = _DELIVERY_ROWID == raw["delivery_rowid"]
        with self.write() as conn:
            current = (
                conn.execute(delivery_query().where(condition))
                .mappings()
                .first()
            )
            if (
                not current
                or current["status"] not in (b"pending", b"retry")
                or any(current[key] != raw[key] for key in current)
            ):
                return None  # Deleted or changed since the batch was read.
            conn.execute(
                deliveries.update()
                .where(condition)
                .values(
                    status="failed",
                    failure_reason=None,
                    next_attempt_at=None,
                    updated_at=utc(now),
                )
            )
            return _public_delivery(_delivery_row(conn, condition))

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
            row = _delivery_row(conn, deliveries.c.id == delivery_id)
            attempts = _attempts(row["attempts"])
            due = normalized_due(row["next_attempt_at"])
            if (
                attempts is None
                or row["status"] not in (b"pending", b"retry")
                or due is None
                or due > stamp
            ):
                raise Conflict("delivery is not due")
            conn.execute(
                deliveries.update()
                .where(deliveries.c.id == delivery_id)
                .values(
                    status=status,
                    failure_reason=failure_reason,
                    attempts=attempts
                    + int(status != "failed" or failure_reason == "exhausted"),
                    updated_at=stamp,
                    next_attempt_at=retry,
                )
            )
            return _public_delivery(_delivery_row(conn, deliveries.c.id == delivery_id))
