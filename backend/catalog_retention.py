"""Explicit, preview-bound cleanup of immutable list details only."""

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from itertools import islice

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from .catalog_policy import read_policy
from .catalog import validate_observation_catalog
from .catalog_read import _observations, _source
from .contracts import (
    DetailDiagnostic,
    TaskSpec,
    checked_itineraries,
    validate_offers,
    validate_scope,
)
from .database import Conflict, utc, _get
from .enrichment_jobs import _queue
from .maintenance import _check_retention_schema
from .observations import ENRICHMENT_FIELDS
from .schema import fare_catalog_entries as entries, price_observations, runs

_BATCH = 10
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _safe_id(value):
    return value if isinstance(value, str) and _SAFE_ID.fullmatch(value) else None


class RetentionBlocked(ValueError):
    """Persistent corruption or unowned data prevents safe catalog cleanup."""

    def __init__(
        self,
        reason: str,
        message: str | None = None,
        *,
        observation_id: str | None = None,
    ):
        self.reason = reason
        self.observation_id = _safe_id(observation_id)
        detail = message or reason
        if self.observation_id:
            detail = f"{detail}: {self.observation_id}"
        super().__init__(detail)


def _verify_schema(conn):
    try:
        _check_retention_schema(conn)
    except ValueError as exc:
        msg = str(exc)
        if "foreign keys" in msg:
            reason = "foreign_keys_disabled"
        elif "trigger" in msg:
            reason = "unexpected_trigger"
        elif "dependent table" in msg:
            reason = "unexpected_dependency"
        elif "cascade" in msg:
            reason = "missing_cascade"
        else:
            reason = "schema_incompatible"
        raise RetentionBlocked(reason, msg) from exc


def _cutoff(now, days):
    utc(now)
    return utc(now.astimezone(UTC) - timedelta(days=days)) if days else None


@contextmanager
def _manual(store, now, *, lock_missing=False):
    with _queue(
        store.path.parent, now, readonly=True, lock_missing=lock_missing
    ) as jobs:
        yield {
            job["task_id"]
            for job in jobs.values()
            if job["status"] in ("queued", "running")
        }


def _protected(conn):
    # Both the old task and the run owner are protected on inconsistent events.
    waiting = conn.exec_driver_sql("""
        SELECT e.id AS event_id, event_task.id AS event_task_id,
               run_task.id AS run_task_id
        FROM deliveries d LEFT JOIN notification_events e ON e.id=d.event_id
        LEFT JOIN runs r ON r.id=e.run_id
        LEFT JOIN monitor_tasks event_task ON event_task.id=e.task_id
        LEFT JOIN monitor_tasks run_task ON run_task.id=r.task_id
        WHERE d.status IS NULL OR d.status NOT IN ('sent','failed')
    """).all()
    if any(row.event_id is None for row in waiting):
        raise RetentionBlocked("unmapped_pending_delivery", "unmapped pending delivery")
    if any(row.event_task_id is None and row.run_task_id is None for row in waiting):
        raise RetentionBlocked(
            "unowned_pending_notification", "unowned pending notification"
        )
    protected = {
        task_id
        for row in waiting
        for task_id in (row.event_task_id, row.run_task_id)
        if task_id is not None
    }
    protected.update(
        conn.exec_driver_sql(
            "SELECT t.id FROM runs r JOIN monitor_tasks t ON t.id=r.task_id "
            "WHERE r.status IN ('queued','running')"
        ).scalars()
    )
    evaluations = conn.exec_driver_sql("""
        SELECT t.id AS task_id
        FROM pending_evaluations p
        LEFT JOIN runs r ON r.id=p.run_id
        LEFT JOIN monitor_tasks t ON t.id=r.task_id
    """).scalars().all()
    if any(task_id is None for task_id in evaluations):
        raise RetentionBlocked("unowned_pending_evaluation", "unowned pending evaluation")
    protected.update(evaluations)
    return protected


def _original_offer(offer, candidates):
    # Enrichment can add conditions to a selected offer after ingestion.
    # Match the original list facts without requiring those additions there.
    if offer in candidates:
        return offer
    # Same additive fields as observations._enrich_offers.
    for candidate in candidates:
        if offer.keys() - candidate.keys() - ENRICHMENT_FIELDS:
            continue
        if all(offer.get(key) == value for key, value in candidate.items()):
            return candidate
    return offer


def _validate_batch_item(conn, row):
    run = _get(conn, runs, row.run_id)
    spec = TaskSpec.model_validate(run["snapshot"])
    day = date.fromisoformat(row.departure_date)
    rows = _observations(conn, run, spec, day)
    content_digests = {}
    info = _source(conn, rows, spec, row.source, day.isoformat(), content_digests)
    owner = rows.get((row.source, spec.fare_scope))
    if (
        not owner
        or owner.id != row.observation_id
        or info["status"] not in ("full", "partial", "truncated")
    ):
        raise ValueError("invalid catalog owner")

    candidates = [
        json.loads(raw)
        for raw in conn.scalars(
            select(entries.c.payload)
            .where(entries.c.observation_id == owner.id)
            .order_by(entries.c.ordinal)
        )
    ]
    projections = {}
    coverage = None
    scopes = (
        ("all", "direct", "connecting")
        if spec.retain_connecting
        else (spec.fare_scope,)
    )
    for scope in scopes:
        summary = rows.get((row.source, scope))
        if not summary or summary.observed_at != owner.observed_at:
            raise ValueError("missing catalog summary")
        p = price_observations.c
        offers, flight, diagnostic, has_offers, has_flight, has_diagnostic = conn.execute(
            select(
                p.offers,
                p.flight,
                p.diagnostic,
                p.offers.is_not(None),
                p.flight.is_not(None),
                p.diagnostic.is_not(None),
            ).where(p.id == summary.id)
        ).one()
        if (
            (has_offers and not offers)
            or (has_flight and not flight)
            or (has_diagnostic and diagnostic is None)
        ):
            raise ValueError("damaged summary evidence")
        if offers:
            offers = validate_offers(offers, row.source, summary.price_minor)
            if not spec.retain_connecting:
                checked_itineraries(offers, row.source, spec, row.departure_date)
        if offers and (
            summary.status != "price" or offers[0]["price_minor"] != summary.price_minor
        ):
            raise ValueError("inconsistent summary price")
        if offers and offers[0].get("flight") != flight:
            raise ValueError("inconsistent summary flight")
        if scope == spec.fare_scope and diagnostic is not None:
            if not isinstance(diagnostic, dict):
                raise ValueError("damaged summary diagnostic")
            facts = DetailDiagnostic.model_validate(diagnostic)
            coverage = facts.model_dump(mode="json", exclude_none=True).get("coverage")
            if coverage is not None and not spec.retain_connecting:
                raise ValueError("unexpected scope evidence")
        matching = candidates
        # Dedicated all-flight summaries can omit catalog legs (see _check_ranking).
        if (
            offers
            and not spec.retain_connecting
            and scope == "all"
            and not any("itinerary" in offer for offer in offers)
        ):
            matching = [
                {k: v for k, v in item.items() if k != "itinerary"}
                for item in candidates
            ]
        projections[scope] = dict(
            status=summary.status,
            complete=summary.complete,
            price_minor=summary.price_minor,
            offers=[_original_offer(o, matching) for o in offers or []]
            if summary.selected and offers
            else offers,
            flight=flight,
        )
        if spec.retain_connecting:
            validate_scope(
                scope, projections[scope], row.source, spec, row.departure_date
            )
    validate_observation_catalog(
        dict(offers=candidates, truncated=owner.truncated),
        row.source,
        spec,
        row.departure_date,
        projections,
        coverage=coverage,
    )
    return content_digests[row.source]


def _candidates(conn, cutoff, manual):
    # Matching handles live only 15 minutes. Even the shortest policy is
    # one day, measured from BOTH the export and the end of collection.
    try:
        blocked = _protected(conn) | manual
        rows = conn.exec_driver_sql(
            """
            SELECT h.*, p.task_id, p.source, p.run_id, p.departure_date
            FROM fare_catalogs h JOIN price_observations p ON p.id=h.observation_id
            JOIN runs r ON r.id=p.run_id AND r.task_id=p.task_id
            JOIN monitor_tasks t ON t.id=p.task_id
            WHERE h.pruned=0 AND h.offer_count BETWEEN 1 AND 500
              AND h.detail_bytes BETWEEN 1 AND 4194304 AND h.truncated IN (0,1)
              AND p.selected=1 AND p.mode='detail'
              AND r.status IN ('succeeded','empty','scope_gap','partial','failed')
              AND r.cancel_requested=0
              AND p.observed_at=normalized_due(CAST(p.observed_at AS BLOB))
              AND r.finished_at=normalized_due(CAST(r.finished_at AS BLOB))
              AND p.observed_at<=r.finished_at AND r.finished_at<?
            ORDER BY h.observation_id
        """,
            (cutoff,),
        )
    except OperationalError as exc:
        raise RetentionBlocked("unreadable_catalog_row", "damaged catalog batch") from exc
    checked = 0
    cursor = iter(rows)
    while True:
        try:
            row = next(cursor)
        except StopIteration:
            break
        except OperationalError as exc:
            raise RetentionBlocked(
                "unreadable_catalog_row", "damaged catalog batch"
            ) from exc
        if row.task_id in blocked:
            continue
        # Estimates beyond this confirmation use immutable header accounting.
        digest = None
        if checked < _BATCH:
            try:
                digest = _validate_batch_item(conn, row)
            except (
                ValueError,
                TypeError,
                OverflowError,
                RecursionError,
                AttributeError,
                OperationalError,
            ) as exc:
                raise RetentionBlocked(
                    "damaged_catalog_batch",
                    "damaged catalog batch",
                    observation_id=row.observation_id,
                ) from exc
            checked += 1
        yield (
            row.observation_id,
            row.offer_count,
            row.detail_bytes,
            row.truncated,
            digest,
        )


def _token(policy, cutoff, batch):
    raw = json.dumps([policy["version"], cutoff, batch], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _preview(conn, now, manual):
    _verify_schema(conn)
    policy = read_policy(conn)
    cutoff = _cutoff(now, policy["days"])
    total = conn.exec_driver_sql(
        "SELECT count(*) FROM fare_catalogs WHERE pruned=0"
    ).scalar_one()
    batch = []
    catalogs = offers = size = 0
    if cutoff:
        for item in _candidates(conn, cutoff, manual):
            if len(batch) < _BATCH:
                batch.append(item)
            catalogs += 1
            offers += item[1]
            size += item[2]
    return dict(
        **policy,
        cutoff=cutoff,
        eligible_catalogs=catalogs,
        eligible_offers=offers,
        eligible_bytes=size,
        not_eligible_catalogs=total - catalogs,
        batch_token=_token(policy, cutoff, batch),
        batch_catalogs=len(batch),
        batch_offers=sum(x[1] for x in batch),
        batch_bytes=sum(x[2] for x in batch),
    )


def preview(store, now, *, conn=None):
    with _manual(store, now) as active:
        manual = active
    if conn is not None:
        return _preview(conn, now, manual)
    with store.engine.connect() as reader:
        reader.exec_driver_sql("BEGIN")
        try:
            return _preview(reader, now, manual)
        finally:
            reader.rollback()


def _generation(conn):
    return conn.exec_driver_sql("PRAGMA data_version").scalar_one()


def _delete(conn, item):
    key, count, size, truncated = item[:4]
    deleted = conn.exec_driver_sql(
        "DELETE FROM fare_catalog_entries WHERE observation_id=?", (key,)
    )
    marked = conn.exec_driver_sql(
        """
        UPDATE fare_catalogs SET pruned=1 WHERE observation_id=? AND pruned=0
        AND offer_count=? AND detail_bytes=? AND truncated=?
    """,
        (key, count, size, truncated),
    )
    if deleted.rowcount != count or marked.rowcount != 1:
        raise Conflict("catalog changed during cleanup")


def prune(store, now, *, version, cutoff, batch_token, limit=_BATCH):
    if type(version) is not int or type(limit) is not int or not 1 <= limit <= _BATCH:
        raise ValueError("invalid retention arguments")
    with _manual(store, now) as active:
        manual = active
    with store.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        generation = _generation(conn)
        _verify_schema(conn)
        policy = read_policy(conn)
        latest = _cutoff(now, policy["days"])
        if latest is None or version != policy["version"]:
            raise Conflict("disabled or changed retention policy")
        if (
            not isinstance(cutoff, str)
            or utc(datetime.fromisoformat(cutoff)) != cutoff
            or cutoff > latest
        ):
            raise ValueError("invalid preview cutoff")
        batch = list(islice(_candidates(conn, cutoff, manual), _BATCH))
        if _token(policy, cutoff, batch) != batch_token:
            raise Conflict("stale cleanup preview")
        conn.rollback()

        # SQLite data_version changes on commits by OTHER connections only.
        # Compare on this same connection under the write lock to revalidate
        # the complete read snapshot without rescanning dependencies as writer.
        catalogs = offers = size = 0
        for item in batch[:limit]:
            # Lock the mailbox before SQLite, including the first enqueue.
            # Keep both checks valid through commit, without persisting expiry.
            with _manual(store, now, lock_missing=True) as current:
                if current != manual:
                    if catalogs:
                        break
                    raise Conflict("manual queue changed")
                with conn.begin():
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                    if _generation(conn) != generation or read_policy(conn) != policy:
                        if catalogs:
                            break
                        raise Conflict("database changed since preview")
                    _delete(conn, item)
            catalogs += 1
            offers += item[1]
            size += item[2]
        return dict(pruned_catalogs=catalogs, pruned_offers=offers, pruned_bytes=size)
