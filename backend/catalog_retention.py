"""Explicit, preview-bound cleanup of immutable list details only."""

import hashlib
import json
import re
import sqlite3
from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime, timedelta
from itertools import islice, product

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from .catalog_policy import InvalidPolicy, read_policy
from .catalog import MAX_CATALOG_OFFERS, validate_observation_catalog
from .catalog_read import _observations, _source
from .contracts import (
    TaskSpec,
    checked_itineraries,
    validate_offers,
    validate_projections,
)
from .database import Conflict, utc, _get
from .enrichment_jobs import _queue
from .maintenance import _check_retention_schema
from .observations import ENRICHMENT_FIELDS, LEGACY_PROOF_PREFIX, summary_proof
from .schema import fare_catalog_entries as entries, fare_catalogs, price_observations, runs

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


class RetentionBusy(ValueError):
    """Storage is temporarily unavailable. Re-read state before retrying."""


class RetentionStorageError(ValueError):
    """Check disk space, permissions and committed changes before proceeding."""


@contextmanager
def database_errors():
    """Cover connection setup, schema and policy reads, validation and commits."""
    try:
        yield
    except InvalidPolicy as exc:
        raise RetentionBlocked("invalid_catalog_policy") from exc
    except DBAPIError as exc:
        # Extended SQLite result codes retain the primary code in the low byte.
        # Python's malformed UTF-8 errors have no SQLite code.
        code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise RetentionBusy(
                "catalog_retention_busy: check storage and preview again later"
            ) from exc
        if code in (
            sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM,
        ):
            raise RetentionStorageError(
                "catalog_retention_storage: check disk space, access and committed changes"
            ) from exc
        raise RetentionBlocked("unreadable_catalog_row", "damaged catalog batch") from exc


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
    # Only translate failures opening the mailbox, never failures from the
    # transaction inside the lock.
    with ExitStack() as stack:
        try:
            jobs = stack.enter_context(
                _queue(store.path.parent, now, readonly=True, lock_missing=lock_missing)
            )
        except (ValueError, OSError, OverflowError) as exc:
            raise RetentionBlocked("unreadable_manual_queue") from exc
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


def _original_offers(proof, offers):
    # The list may already include conditions. Remove only keys absent at
    # ingestion, then verify every original value and its supplier rank.
    if not isinstance(proof, str) or len(proof) > 2048:
        raise ValueError("invalid summary proof")
    _, fields = json.loads(proof)
    original = [
        {k: v for k, v in item.items() if k not in ENRICHMENT_FIELDS or k in keys}
        for item, keys in zip(offers or (), fields, strict=True)
    ] or None
    if summary_proof(original) != proof:
        raise ValueError("inconsistent summary proof")
    return original


def _sibling_ranks(spec, projections, offers):
    # The combined top three contain a prefix of each kind in supplier
    # order. Stopovers have no separate ranking.
    scope = spec.fare_scope
    if not spec.retain_connecting:
        return [None] * len(offers)
    if scope != "all":
        visible = (
            item for item in projections["all"]["offers"] or ()
            if item.get("itinerary", {}).get("kind") == scope
        )
        return [next(visible, None) for _ in offers]
    ranks = {
        kind: iter(projections[kind]["offers"] or ())
        for kind in ("direct", "connecting")
    }
    return [
        next(ranks[kind], None) if kind in ranks else None
        for kind in (item.get("itinerary", {}).get("kind") for item in offers)
    ]


def _compatible(offer, candidate):
    # 0014 enrichment could only add fields, never change original values.
    return not (offer.keys() - candidate.keys() - ENRICHMENT_FIELDS) and all(
        offer.get(key) == value for key, value in candidate.items()
    )


def _unproven_ties(offer):
    # A displaced original may now match a retained quote, even a pinned
    # sibling rank. Only for checking scope consistency on a held catalog,
    # allow possible pre-enrichment states. Three distinct options suffice
    # since at most two other ranks can be occupied. Fees are inseparable.
    fields = offer.keys() & ENRICHMENT_FIELDS
    yield offer
    yield {key: value for key, value in offer.items() if key not in fields}
    single = fields - {"change_currency", "change_fee_minor"}
    if len(fields) > 1 and single:
        key = min(single)
        yield {k: v for k, v in offer.items() if k != key}


def _legacy_offers(spec, projections, candidates, truncated):
    selected = projections[spec.fare_scope]
    offers = selected["offers"]
    if not offers or not selected["complete"] or spec.enrichment_policy == "never":
        return offers, False
    capped = truncated and len(candidates) == MAX_CATALOG_OFFERS
    if not spec.retain_connecting and spec.fare_scope == "all" and not any(
        "itinerary" in o for o in offers
    ):
        # Dedicated all-flight summaries can omit legs (see _check_ranking).
        candidates = [
            {k: v for k, v in item.items() if k != "itinerary"}
            for item in candidates
        ]
    choices = []
    unproven = False
    for offer, ranked in zip(offers, _sibling_ranks(spec, projections, offers)):
        if ranked is not None:
            if not _compatible(offer, ranked):
                raise ValueError("inconsistent original scope ranking")
            choices.append([ranked])
            continue
        if (
            capped
            and offer["price_minor"] == candidates[-1]["price_minor"]
            and offer.keys() & ENRICHMENT_FIELDS
        ):
            choices.append(_unproven_ties(offer))
            unproven = True
            continue
        # An exact match can itself be the result of enrichment. At most
        # two other ranks can claim a candidate, so four distinct matches
        # already guarantee ambiguity if any assignment exists (<= 4**3).
        matches = []
        for candidate in candidates:
            if _compatible(offer, candidate) and candidate not in matches:
                matches.append(candidate)
                if len(matches) == 4:
                    break
        choices.append(matches or [offer])

    assignments = (
        list(items) for items in product(*choices)
        if all(items.count(item) == 1 for item in items)
    )
    original = next(assignments, None)
    if original is None:
        raise ValueError("inconsistent original summary")
    return original, unproven or next(assignments, None) is not None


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
    evidence = {}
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
            or (has_diagnostic and not isinstance(diagnostic, dict))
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
        # _DiagnosticData already validates every non-null value against
        # DetailDiagnostic and returns None on unreadable evidence.
        evidence[scope] = diagnostic.get("coverage") if has_diagnostic else None
        projections[scope] = dict(
            status=summary.status,
            complete=summary.complete,
            price_minor=summary.price_minor,
            offers=offers,
            flight=flight,
        )

    coverage = evidence[spec.fare_scope]
    if any(item != coverage for item in evidence.values()):
        raise ValueError("inconsistent sibling coverage")
    if coverage is not None and not spec.retain_connecting:
        raise ValueError("unexpected scope evidence")

    proof = conn.scalar(
        select(fare_catalogs.c.summary_proof)
        .where(fare_catalogs.c.observation_id == owner.id)
    )
    selected = projections[spec.fare_scope]
    legacy = proof is None or (
        isinstance(proof, str) and proof.startswith(LEGACY_PROOF_PREFIX)
    )
    if proof is not None:
        selected["offers"] = _original_offers(
            proof.removeprefix(LEGACY_PROOF_PREFIX), selected["offers"]
        )
    unproven_tie = False
    if legacy:
        selected["offers"], unproven_tie = _legacy_offers(
            spec, projections, candidates, owner.truncated
        )
    if spec.retain_connecting:
        validate_projections(
            projections, row.source, spec, row.departure_date, coverage=coverage
        )
    elif selected["offers"]:
        validate_offers(selected["offers"], row.source, owner.price_minor)
    if unproven_tie and owner.truncated and len(candidates) == MAX_CATALOG_OFFERS:
        return None
    validate_observation_catalog(
        dict(offers=candidates, truncated=owner.truncated),
        row.source,
        spec,
        row.departure_date,
        projections,
        coverage=coverage,
    )
    return None if unproven_tie else content_digests[row.source]


def _candidates(conn, cutoff, manual):
    # Matching handles live only 15 minutes. Even the shortest policy is
    # one day, measured from BOTH the export and the end of collection.
    blocked = _protected(conn) | manual
    rows = conn.exec_driver_sql(
        """
        SELECT h.observation_id, h.offer_count, h.truncated, h.detail_bytes, h.pruned,
               p.task_id, p.source, p.run_id, p.departure_date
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
    checked = 0
    for row in rows:
        if row.task_id in blocked:
            continue
        # Estimates beyond this confirmation use immutable header accounting.
        digest = None
        if checked < _BATCH:
            try:
                digest = _validate_batch_item(conn, row)
                if digest is None:
                    continue  # Keep unverifiable 0014 ties out of this batch.
            except (
                ValueError,
                TypeError,
                OverflowError,
                RecursionError,
                AttributeError,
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


@database_errors()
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


@database_errors()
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
