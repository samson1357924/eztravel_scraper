"""Opt-in, versioned catalog retention policy."""

from sqlalchemy import select, update
from .database import Conflict
from .schema import catalog_policy


class InvalidPolicy(ValueError):
    """A missing or malformed singleton must never enable retention."""


def _valid_days(days):
    return days is None or (type(days) is int and 1 <= days <= 3650)


def read_policy(conn):
    rows = conn.execute(select(catalog_policy).limit(2)).all()
    if len(rows) != 1:
        raise InvalidPolicy("invalid catalog policy")
    row = rows[0]
    if (
        row.id != 1
        or type(row.version) is not int
        or not 1 <= row.version <= 9007199254740991
        or not _valid_days(row.days)
    ):
        raise InvalidPolicy("invalid catalog policy")
    return {"version": row.version, "days": row.days}


def update_policy(store, *, version, days):
    if type(version) is not int or not 1 <= version < 9007199254740991:
        raise ValueError("invalid policy version")
    if not _valid_days(days):
        raise ValueError("invalid retention days")
    with store.write() as conn:
        current = read_policy(conn)
        if current["version"] != version:
            raise Conflict("catalog policy version mismatch")
        if current["days"] == days:
            return current
        result = conn.execute(
            update(catalog_policy)
            .where(catalog_policy.c.id == 1, catalog_policy.c.version == version)
            .values(version=version + 1, days=days)
        )
        if result.rowcount != 1:
            raise Conflict("catalog policy version mismatch")
        return read_policy(conn)


def _capacity_rows(conn):
    from sqlalchemy import text

    row = conn.execute(
        text("""SELECT
        COUNT(CASE WHEN c.pruned = 0 THEN 1 END),
        COALESCE(SUM(CASE WHEN c.pruned = 0 THEN c.offer_count ELSE 0 END), 0),
        COALESCE(SUM(CASE WHEN c.pruned = 0 THEN c.detail_bytes ELSE 0 END), 0),
        COUNT(CASE WHEN c.pruned = 1 THEN 1 END),
        MIN(CASE WHEN c.pruned = 0 AND c.detail_bytes > 0
            THEN normalized_due(CAST(o.observed_at AS BLOB)) END)
        FROM fare_catalogs c JOIN price_observations o ON o.id = c.observation_id""")
    ).one()
    summary_only = conn.execute(
        text("""SELECT COUNT(*) FROM price_observations o
        WHERE o.selected = 1 AND o.mode = 'detail' AND o.status IN ('price', 'sold_out', 'scope_gap')
        AND NOT EXISTS (SELECT 1 FROM fare_catalogs c WHERE c.observation_id = o.id)""")
    ).scalar_one()
    return row, summary_only


def capacity(store, now, *, conn=None):
    """Return logical detail usage and physical disk usage without reading payloads.

    Growth is current active logical bytes divided by elapsed days since the
    oldest active positive-detail catalog with a valid timestamp, with a
    one-day minimum. With no such timestamp growth is zero. The 30-day forecast
    extrapolates this average; pruning and future workloads can make actual
    growth differ substantially.
    """
    from datetime import UTC, datetime
    from pathlib import Path
    import shutil

    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    if conn is not None:
        row, summary_only = _capacity_rows(conn)
    else:
        with store.engine.connect() as reader:
            reader.exec_driver_sql("BEGIN")
            row, summary_only = _capacity_rows(reader)
    earliest = row[4]
    age_days = None
    if earliest is not None:
        try:
            first = datetime.fromisoformat(earliest.replace("Z", "+00:00"))
            if first.utcoffset() is not None:
                age_days = max(
                    1.0,
                    (now.astimezone(UTC) - first.astimezone(UTC)).total_seconds()
                    / 86400,
                )
        except (ValueError, TypeError):
            pass
    growth = row[2] / age_days if age_days is not None else 0.0
    path = Path(store.path)

    def file_size(p):
        try:
            return p.stat().st_size
        except FileNotFoundError:
            return 0

    return {
        "active_catalogs": row[0],
        "active_offers": row[1],
        "active_bytes": row[2],
        "pruned_catalogs": row[3],
        "summary_only_observations": summary_only,
        "growth_bytes_per_day": growth,
        "forecast_30d_bytes": round(row[2] + growth * 30),
        "growth_basis_days": age_days,
        "db_bytes": file_size(path),
        "wal_bytes": file_size(Path(str(path) + "-wal")),
        "free_bytes": shutil.disk_usage(path.parent).free,
    }
