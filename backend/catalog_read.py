"""Read immutable list candidates without using or changing alert rankings."""

from datetime import UTC, date, datetime
import json
import hashlib

from sqlalchemy import Text, and_, case, func, literal, select, union_all
from sqlalchemy.exc import OperationalError

from .catalog import MAX_CATALOG_OFFERS, MAX_OFFER_BYTES, catalog_rows, validate_catalog
from .contracts import iso_date
from .database import NotFound, normalized_due
from .history import utc_stamp
from .schema import fare_catalog_entries as entries, fare_catalogs as headers, price_observations as prices


def _observations(conn, run, spec, day, *, owners_only=False, with_proof=False):
    """The selected projection owns the list, even when another scope has the only fares."""
    if (
        run["status"] not in ("succeeded", "empty", "partial", "scope_gap", "failed")
        or run["cancel_requested"]
    ):
        return {}
    if not all(isinstance(run[key], str) for key in ("created_at", "started_at", "finished_at")):
        raise ValueError("invalid run timestamp")
    stamps = {key: normalized_due(run[key].encode("utf-8"))
              for key in ("created_at", "started_at", "finished_at")}
    if any(value is None for value in stamps.values()):
        raise ValueError("invalid run timestamp")
    start, end = spec.run_dates(
        datetime.fromisoformat(run["created_at"]), datetime.fromisoformat(run["started_at"])
    )
    if not start <= day <= end:
        return {}
    p, h = prices.c, headers.c
    query = (
        select(p.id, p.source, p.scope, p.selected, utc_stamp(p.observed_at).label("observed_at"),
               p.status, p.complete,
               p.price_minor, h.offer_count, h.truncated, h.pruned, h.detail_bytes)
        .select_from(prices.outerjoin(headers, h.observation_id == p.id))
        .where(
            p.task_id == run["task_id"], p.run_id == run["id"], p.mode == "detail",
            p.origin == spec.origin, p.destination == spec.destination, p.currency == "TWD",
            p.departure_date == day.isoformat(), p.source.in_(spec.sources),
        )
    )
    if with_proof:
        query = query.add_columns(h.summary_proof)
    if owners_only:
        query = query.add_columns(p.diagnostic).where(p.scope == spec.fare_scope, p.selected)
    result = {}
    for row in conn.execute(query):
        if row.observed_at is None:
            raise ValueError("invalid observation timestamp")
        if row.observed_at > stamps["finished_at"]:
            continue
        if not isinstance(row.id, str) or not isinstance(row.status, str):
            raise ValueError("invalid observation metadata")
        result[(row.source, row.scope)] = row
    return result


def catalog_flags(store, run, spec, day):
    """Describe all source owners for comparison without scanning catalog entries."""
    try:
        with store.engine.connect() as conn:
            owners = _observations(conn, run, spec, day, owners_only=True).values()
    except (ValueError, TypeError, OverflowError, RecursionError, OperationalError):
        # Damaged catalog metadata must not block an otherwise valid summary.
        return {}
    cached = [row.diagnostic.get("cached") if isinstance(row.diagnostic, dict) else None for row in owners]
    cache_hit = None
    if any(value is True for value in cached):
        cache_hit = True
    elif len(cached) == len(spec.sources) and all(value is False for value in cached):
        cache_hit = False
    return dict(
        catalog_available=any(row.offer_count is not None and not row.pruned for row in owners),
        catalog_summary_only=any(
            row.offer_count is None and row.status in ("price", "sold_out", "scope_gap") for row in owners
        ),
        catalog_cached=cache_hit,
    )


def _index_matches(source):
    """Check every key before a filter or page boundary could hide a damaged row."""
    e = entries.c
    payload = e.payload.cast(Text)
    # Only an absent itinerary defaults to unknown. Null or missing kind on
    # an existing itinerary is invalid. Check type before SQLite coercion.
    kind = case(
        (func.json_type(payload, "$.itinerary").is_(None), "unknown"),
        else_=func.json_extract(payload, "$.itinerary.kind"),
    )
    matches = and_(
        func.json_extract(payload, "$.source") == source,
        func.json_type(payload, "$.price_minor") == "integer",
        func.json_extract(payload, "$.price_minor") == e.price_minor,
        kind == e.kind,
    )
    # SQLite evaluates CASE lazily. Never pass malformed data to json_extract.
    return case((func.json_valid(payload) == 0, 0), (matches, 1), else_=0)


def validate_stored_entries(payloads, owner_id, truncated, source, spec, spec_day):
    """Validate canonical payloads and their ordering without silently deduplicating."""
    catalog = validate_catalog(
        {"offers": [json.loads(row["payload"]) for row in payloads], "truncated": bool(truncated)},
        source, spec, spec_day,
    )
    _, expected = catalog_rows(owner_id, catalog)
    if len(expected) != len(payloads) or any(
        any(row[key] != encoded[key] for key in ("ordinal", "price_minor", "kind", "payload"))
        for row, encoded in zip(payloads, expected)
    ):
        raise ValueError("inconsistent catalog sequence")
    return catalog


def _source(conn, rows, spec, source, spec_day, content_digests=None, *, catalogs=None):
    owner = rows.get((source, spec.fare_scope))
    info = dict(source=source, status="missing", observed_at=None, offer_count=None, truncated=False)
    if not owner or not owner.selected:
        return info
    stamp = datetime.fromisoformat(owner.observed_at)
    if stamp.utcoffset() is None:
        raise ValueError("invalid catalog time")
    info["observed_at"] = stamp
    if owner.offer_count is None:
        if owner.status in ("price", "sold_out", "scope_gap"):
            info["status"] = "summary_only"
        return info

    if not 0 <= owner.offer_count <= MAX_CATALOG_OFFERS:
        raise ValueError("invalid catalog count")
    info.update(offer_count=owner.offer_count, truncated=owner.truncated)
    if owner.pruned:
        info["status"] = "pruned"
        return info

    # For a shared request the selected ranking may be complete while the
    # combined list has damaged quotes, or empty while another scope has fares.
    overall = rows.get((source, "all")) if spec.retain_connecting else owner
    if not overall or datetime.fromisoformat(overall.observed_at) != stamp:
        raise ValueError("missing catalog projection")
    e = entries.c
    size = func.length(e.payload)
    count, first, last, largest, total, cheapest, valid = conn.execute(
        select(
            func.count(), func.min(e.ordinal), func.max(e.ordinal), func.max(size),
            func.sum(size), func.min(e.price_minor), func.min(_index_matches(source)),
        ).where(e.observation_id == owner.id)
    ).one()
    if (
        count != owner.offer_count or (total or 0) != owner.detail_bytes
        or (count and (not valid or first != 0 or last != count - 1 or largest > MAX_OFFER_BYTES))
        or (overall.status == "price" and cheapest != overall.price_minor)
        or (overall.status in ("sold_out", "scope_gap") and count)
    ):
        raise ValueError("inconsistent catalog")
    # Validate the whole stored sequence, including payloads outside this page.
    payloads = conn.execute(select(entries).where(e.observation_id == owner.id).order_by(e.ordinal)).mappings().all()
    catalog = validate_stored_entries(payloads, owner.id, owner.truncated, source, spec, spec_day)
    if catalogs is not None:
        catalogs[source] = catalog
    if content_digests is not None:
        digest = hashlib.sha256()
        for row in payloads:
            payload = row["payload"]
            digest.update(len(payload).to_bytes(4, "big"))
            digest.update(payload)
        content_digests[source] = digest.hexdigest()
    has_unknown = any(row["kind"] == "unknown" for row in payloads)
    if owner.truncated:
        info["status"] = "truncated"
    elif not has_unknown and ((overall.complete and overall.status in ("price", "sold_out")) or (
        overall.status == "scope_gap" and not count and not owner.truncated
    )):
        info["status"] = "full"
    else:
        info["status"] = "partial"
    return info


def _page(conn, sources, kind, limit, offset, scope_kind=None):
    """Merge narrow index keys first and fetch the requested page."""
    e = entries.c
    queries = []
    total = 0
    for name, owner in sources.items():
        query = select(e.observation_id, e.price_minor, literal(name).label("source"), e.ordinal).where(
            e.observation_id == owner.id
        )
        if kind is None and scope_kind is None:
            total += owner.offer_count
        else:
            if kind is not None:
                query = query.where(e.kind == kind)
            if scope_kind is not None:
                query = query.where(e.kind == scope_kind)
            total += conn.scalar(select(func.count()).select_from(query.subquery()))
        queries.append(query)
    if offset >= total:
        return total, []
    if len(queries) == 1:
        keys = queries[0].order_by(e.price_minor, e.ordinal)
    else:
        keys = union_all(*queries).order_by("price_minor", "source", "ordinal")
    page = keys.limit(limit).offset(offset).subquery()
    k = page.c
    query = (
        select(entries, k.source)
        .join(page, (k.observation_id == e.observation_id) & (k.ordinal == e.ordinal))
        .order_by(k.price_minor, k.source, k.ordinal)
    )
    return total, conn.execute(query).mappings().all()


def _offer(row, spec, day, stamp):
    # Reuse ingestion validation for strict types, route/date checks and
    # canonical encoding. Fail the page rather than silently skipping a row.
    value = dict(offers=[json.loads(row["payload"])], truncated=False)
    catalog = validate_catalog(value, row["source"], spec, day.isoformat())
    _, (encoded,) = catalog_rows(row["observation_id"], catalog)
    if any(row[key] != encoded[key] for key in ("price_minor", "kind", "payload")):
        raise ValueError("inconsistent catalog entry")
    return dict(catalog["offers"][0], ordinal=row["ordinal"], kind=row["kind"], observed_at=stamp)


class StaleCatalog(Exception):
    """The requested catalog snapshot no longer exists."""


def catalog_page(store, run, spec, departure_date, *, source, kind, limit, offset, snapshot=None, scope=None):
    if spec.mode != "detail":
        raise NotFound("no detail search")
    if scope is not None and scope not in ("all", "direct", "connecting"):
        raise ValueError("invalid catalog scope")
    day = iso_date(departure_date)
    if isinstance(day, str):
        day = date.fromisoformat(day)
    if not 1 <= limit <= 100 or not 0 <= offset < 2**63:
        raise ValueError("invalid catalog page")
    if offset > 0 and snapshot is None:
        raise StaleCatalog("catalog snapshot required")
    try:
        with store.engine.connect() as conn:
            # SQLite's legacy transaction mode does not begin on SELECT.
            # Pin counts, owners and payloads to one snapshot during cleanup.
            conn.exec_driver_sql("BEGIN")
            rows = _observations(conn, run, spec, day)
            content_digests = {}
            sources = [
                _source(
                    conn, rows, spec, name, day.isoformat(),
                    content_digests if source is None or source == name else None,
                )
                for name in spec.sources
            ]
            owners = {
                item["source"]: rows[item["source"], spec.fare_scope]
                for item in sources
                if item["status"] in ("full", "partial", "truncated")
                and source in (None, item["source"])
            }
            # The response exposes metadata for every configured source, but a
            # filtered snapshot identifies only the source contributing entries.
            identity_sources = (item for item in sources if source is None or item["source"] == source)
            identity = [
                (
                    item["source"],
                    item["status"],
                    item["offer_count"],
                    item["observed_at"].astimezone(UTC).isoformat()
                    if item["observed_at"] is not None
                    else None,
                    rows[(item["source"], spec.fare_scope)].id
                    if (item["source"], spec.fare_scope) in rows
                    else None,
                    content_digests.get(item["source"]),
                )
                for item in identity_sources
            ]
            snapshot_key = [identity, source, kind] if scope is None else [identity, source, kind, scope]
            token = hashlib.sha256(json.dumps(snapshot_key, separators=(",", ":")).encode()).hexdigest()
            if snapshot is not None and snapshot != token:
                raise StaleCatalog("catalog snapshot changed")
            scope_kind = scope if (scope in ("direct", "connecting") and spec.retain_connecting) else None
            total, page = _page(conn, owners, kind, limit, offset, scope_kind=scope_kind)
        offers = [_offer(row, spec, day, owners[row["source"]].observed_at) for row in page]
    except (ValueError, TypeError, OverflowError, RecursionError, OperationalError) as exc:
        raise OSError("invalid stored fare catalog") from exc
    return dict(
        task_id=run["task_id"], run_id=run["id"], departure_date=day,
        sources=sources, total=total, limit=limit, offset=offset, offers=offers, snapshot=token,
    )
