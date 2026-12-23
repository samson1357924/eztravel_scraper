"""Offline SQLite and report maintenance primitives."""

from pathlib import Path
import os
import sqlite3
import time
from contextlib import closing


_SCHEMA_SQL = "SELECT type, name, tbl_name, sql FROM sqlite_master"


def _reference_schema(revision: str) -> set[tuple]:
    """Replay only known migrations in memory, never on the candidate file."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from .database import MIGRATIONS, _revisions

    if revision not in _revisions(MIGRATIONS):
        raise ValueError("unsupported application revision")
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with create_engine("sqlite://", poolclass=NullPool).begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, revision)
        return {tuple(row) for row in conn.exec_driver_sql(_SCHEMA_SQL)}


def _validate_snapshot(db: sqlite3.Connection) -> None:
    from .schema import metadata

    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise ValueError("backup integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("backup foreign key check failed")

    tables = {
        name
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "alembic_version" not in tables:
        raise ValueError("missing application revision")
    versions = db.execute("SELECT version_num FROM alembic_version LIMIT 2").fetchall()
    if len(versions) != 1:
        raise ValueError("expected one application revision")
    revision = versions[0][0]
    # Compare the actual migration DDL, including inline keys, implicit
    # unique indexes and partial index predicates. Extra user tables are OK.
    expected = _reference_schema(revision)
    required = {name for kind, name, _, _ in expected if kind == "table"}
    if tables.intersection(metadata.tables) != required - {"alembic_version"}:
        raise ValueError("application tables do not match revision")
    # A trigger or extra unique index can change application writes. Reject
    # executable extensions even on user tables, and allow independent data.
    actual = {
        row
        for row in db.execute(_SCHEMA_SQL)
        if row[2] in required or row[0] in ("trigger", "view")
    }
    if actual != expected:
        raise ValueError("application schema does not match revision")
    if "catalog_policy" in required and db.execute(
        "SELECT COUNT(*) FROM catalog_policy WHERE id = 1"
    ).fetchone() != (1,):
        raise ValueError("missing catalog policy")


def _check_destination(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(str(path) + suffix)
        if candidate.exists() or candidate.is_symlink():
            raise FileExistsError(candidate)


class BackupPublishedDurabilityUnknown(OSError):
    """The validated backup exists, but directory durability is unconfirmed."""


_BACKUP_STALL_SECONDS = 5.0
_BACKUP_MAX_RESTARTS = 3


def _copy_pages(src: sqlite3.Connection, dst: sqlite3.Connection) -> None:
    """Abort persistent lock retries and endless restarts without bounding DB size."""
    previous_remaining = None
    restarts = 0
    last_progress = time.monotonic()

    def progress(status, remaining, total):
        nonlocal previous_remaining, restarts, last_progress
        now = time.monotonic()
        # BUSY/LOCKED reports may have zero remaining despite no pages copied.
        if status == sqlite3.SQLITE_OK:
            if previous_remaining is None or remaining < previous_remaining:
                last_progress = now
            elif remaining > previous_remaining:
                restarts += 1
                if restarts > _BACKUP_MAX_RESTARTS:
                    raise TimeoutError("backup stalled; too many restarts")
                last_progress = now
            previous_remaining = remaining
        if status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if now - last_progress >= _BACKUP_STALL_SECONDS:
                raise TimeoutError("backup stalled; check database locks and writers")

    src.backup(dst, pages=256, progress=progress, sleep=0.05)


def _check_revocations(source: Path) -> None:
    # A database-only copy cannot carry the pending withdrawal overlay.
    from .expansion_jobs import _REVOCATIONS_FILE, list_revocations
    from .revocations import guard_pending

    if guard_pending(source.parent):
        raise ValueError("pending revocation; retry backup after worker cleanup")

    try:
        (source.parent / _REVOCATIONS_FILE).lstat()
    except FileNotFoundError:
        return
    if any(row["db_pending"] for row in list_revocations(source.parent)):
        raise ValueError("pending revocation; retry backup after worker cleanup")


def backup_database(source: Path, destination: Path) -> None:
    """Publish a validated SQLite snapshot including committed WAL pages."""
    from tempfile import TemporaryDirectory

    source, destination = Path(source).resolve(), Path(destination).absolute()
    if not source.is_file():
        raise FileNotFoundError(source)
    parent = destination.parent.stat()
    if parent.st_mode & 0o077 or (os.name == "posix" and parent.st_uid != os.getuid()):
        raise PermissionError("destination directory must be private (0700)")
    resolved_destination = destination.parent.resolve() / destination.name
    if resolved_destination in {
        Path(str(source) + suffix) for suffix in ("", "-wal", "-shm", "-journal")
    }:
        raise FileExistsError(resolved_destination)
    _check_destination(destination)
    _check_revocations(source)
    with TemporaryDirectory(dir=destination.parent, prefix=".backup-") as staging:
        snapshot = Path(staging) / "snapshot"
        snapshot.touch(mode=0o600, exist_ok=False)
        # SQLite backup retries BUSY indefinitely even with a connection timeout.
        with closing(
            sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=0)
        ) as src:
            with closing(sqlite3.connect(snapshot)) as dst:
                _copy_pages(src, dst)
                _validate_snapshot(dst)
        with snapshot.open("rb") as stream:
            os.fsync(stream.fileno())
        _check_destination(destination)
        _check_revocations(source)
        # link atomically fails if another publisher won the race.
        os.link(snapshot, destination)
        if os.name != "posix":
            return
        try:
            directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            raise BackupPublishedDurabilityUnknown(
                f"backup published at {destination}; directory durability unconfirmed"
            ) from exc


def restore_database(backup: Path, destination: Path) -> None:
    """Restore to a new path; stop all users before switching databases."""
    backup_database(backup, destination)


def legacy_price_minor(value, maximum: int) -> int:
    from decimal import Decimal

    if type(value) not in (int, float, Decimal):
        raise ValueError("invalid legacy price")
    amount = Decimal(str(value))
    if not amount.is_finite() or not Decimal("0.01") <= amount <= maximum:
        raise ValueError("invalid legacy price")
    numerator, denominator = amount.as_integer_ratio()
    price, remainder = divmod(numerator * 100, denominator)
    if remainder or price > maximum:
        raise ValueError("invalid legacy price")
    return price


def import_legacy(
    store,
    path: Path,
    *,
    task_id: str,
    origin: str,
    destination: str,
    source: str,
    now,
    confirm_single_source: bool = False,
) -> int:
    """Import explicitly mapped legacy delivered prices, never observations."""
    from datetime import date
    from sqlalchemy import select, or_
    from backend.schema import legacy_baselines, monitor_tasks
    from backend.database import utc
    from state_util import _read_dict_strict

    if confirm_single_source is not True:
        raise ValueError("independent confirmation of a single legacy source required")
    data = _read_dict_strict(path, exact_decimal=True, max_bytes=8_000_000)
    notified = data.get("notified")
    if not isinstance(notified, dict) or source not in ("Ct", "EzTravel"):
        raise ValueError("invalid legacy mapping or notified object")
    if len(notified) > 10000:
        raise ValueError("too many legacy entries")
    entries = []
    prefix = f"{origin}->{destination}|"
    for key, value in notified.items():
        if not key.startswith(prefix):
            raise ValueError("legacy route does not match explicit mapping")
        day = key[len(prefix) :]
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("invalid legacy entry")
        price = legacy_price_minor(value, 2**63 - 1)
        entries.append((day, price))
    with store.write() as conn:
        task = (
            conn.execute(select(monitor_tasks).where(monitor_tasks.c.id == task_id))
            .mappings()
            .first()
        )
        if not task or task["deleted"]:
            raise ValueError("task not found")
        spec = task["spec"]
        if (
            spec["origin"] != origin
            or spec["destination"] != destination
            or source not in spec["sources"]
            or spec["mode"] != "detail"
            or spec.get("direct_only", False)
            or spec.get("retain_connecting", False)
            or spec.get("connecting_only", False)
            or spec.get("best_fare", False)
        ):
            raise ValueError("task does not match legacy mapping")
        from sqlalchemy.dialects.sqlite import insert

        for day, price in entries:
            stmt = insert(legacy_baselines).values(
                task_id=task_id,
                origin=origin,
                destination=destination,
                source=source,
                departure_date=day,
                price_minor=price,
                imported_at=utc(now),
                source_confirmed=True,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    "task_id",
                    "origin",
                    "destination",
                    "source",
                    "departure_date",
                ],
                set_={
                    "price_minor": stmt.excluded.price_minor,
                    "source_confirmed": True,
                    "imported_at": stmt.excluded.imported_at,
                },
                where=or_(
                    legacy_baselines.c.source_confirmed.is_(False),
                    stmt.excluded.price_minor < legacy_baselines.c.price_minor,
                ),
            )
            conn.execute(stmt)
    return len(entries)


def _cutoff(before):
    from datetime import UTC, datetime, timedelta

    from backend.database import utc

    if before.utcoffset() is None:
        raise ValueError("expected timezone-aware cutoff")
    return utc(min(before.astimezone(UTC), datetime.now(UTC) - timedelta(days=7)))


def _check_retention_schema(conn):
    # SQLite changes() omits side effects of triggers and cascading foreign keys.
    # Refuse schemas where a preview cannot account for all writes.
    if conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 1:
        raise ValueError("retention requires foreign keys")
    trigger = conn.exec_driver_sql(
        "SELECT name FROM (SELECT * FROM sqlite_master UNION ALL SELECT * FROM sqlite_temp_master) "
        "WHERE type='trigger' AND lower(tbl_name) IN "
        "('runs','price_observations','fare_catalogs','fare_catalog_entries') LIMIT 1"
    ).first()
    if trigger:
        raise ValueError(f"unexpected retention trigger: {trigger[0]}")
    expected = {
        ("fare_catalogs", "observation_id", "price_observations", "id", "CASCADE"),
        ("fare_catalog_entries", "observation_id", "fare_catalogs", "observation_id", "CASCADE"),
    }
    for edge in conn.exec_driver_sql(
        "SELECT t.name, fk.[from], fk.[table], fk.[to], fk.on_delete "
        "FROM sqlite_master AS t, pragma_foreign_key_list(t.name) AS fk "
        "WHERE t.type='table' AND ("
        "lower(fk.[table]) IN ('fare_catalogs','fare_catalog_entries') OR "
        "lower(t.name) IN ('fare_catalogs','fare_catalog_entries') OR "
        "(lower(fk.[table]) IN ('runs','price_observations') "
        "AND fk.on_delete NOT IN ('NO ACTION','RESTRICT')))"
    ):
        if tuple(edge) not in expected:
            raise ValueError(f"dependent table prevents retention: {edge[0]}")
        expected.remove(tuple(edge))
    if expected:
        raise ValueError("missing fare catalog cascade")


def _protected_tasks(conn):
    import json

    from sqlalchemy import LargeBinary, select

    from backend.observations import decode_event, event_query
    from backend.schema import monitor_tasks

    # A cross-source low requires all companion quotes and their watermarks.
    # Protect paused tasks too, because their schedules can be resumed.
    protected = set()
    t = monitor_tasks.c
    for key, raw in conn.execute(
        select(t.id.cast(LargeBinary), t.spec.cast(LargeBinary)).where(~t.deleted)
    ):
        try:
            if not json.loads(raw).get("best_fare", False):
                continue
        except (ValueError, TypeError, AttributeError, RecursionError, OverflowError):
            pass  # Never assume damaged settings use per-source comparisons.
        protected.add(key)


    # An alert can still affect rearming when its redundant task id or
    # payload is damaged. Keep history for both possible owners in that case.
    for raw in conn.execute(event_query()).mappings():
        event, _ = decode_event(raw)
        if event["payload"] is None:
            protected.update((raw["stored_task_id"], raw["run_task_id"]))
    protected.discard(None)
    return protected


def _utc_stamp(column):
    from backend.history import utc_stamp

    return utc_stamp(column)


def _alert_observed_at(raw):
    # Stored alerts accept timestamps (e.g. lowercase z) that the observation
    # parser rejects. Use the event decoder's UTC value for rearm comparisons.
    from backend.alert_payload import parse_alert_payload

    if raw is None:
        return None
    return parse_alert_payload(raw)["observed_at"]


def _expired_observations(cutoff, uncertain):
    """Keep calendar results and the observations needed by future alerts."""
    from sqlalchemy import LargeBinary, case, func, literal_column, select

    from backend.history import RUN_SEQUENCE, stable_observation
    from backend.schema import (
        notification_events,
        pending_evaluations,
        price_observations,
        runs,
    )

    p, r, e = price_observations.c, runs.c, notification_events.c
    dimensions = (
        "origin",
        "destination",
        "source",
        "mode",
        "departure_date",
        "currency",
    )
    keys = (p.task_id, p.scope, *(p[name] for name in dimensions))
    order = RUN_SEQUENCE
    joined = price_observations.join(runs, r.id == p.run_id)
    # Pending runs need the history as of their own start, including any
    # older peaks and lows since superseded by newer collections.
    pending_tasks = (
        select(r.task_id)
        .join(pending_evaluations, pending_evaluations.c.run_id == r.id)
        .union(select(r.task_id).where(r.status.in_(("queued", "running"))))
    )
    eligible = p.task_id.not_in(pending_tasks)
    if uncertain:
        eligible &= p.task_id.cast(LargeBinary).not_in(uncertain)
    candidates = (
        select(
            p.id,
            p.observed_at,
            p.run_id,
            func.row_number()
            .over(partition_by=keys, order_by=RUN_SEQUENCE.desc())
            .label("latest"),
        )
        .select_from(joined)
        .where(eligible)
        .cte()
    )
    # SQLite JSON extraction raises on malformed input, even in a subquery.
    payload = case((func.json_valid(e.payload), e.payload))
    # Each alert belongs to the scope selected at collection, including
    # legacy events whose payload does not contain a scope.
    selected = price_observations.alias()
    last_alert = (
        select(func.alert_observed_at(e.payload.cast(LargeBinary)))
        .where(
            e.task_id == p.task_id,
            e.rule != "summary",
            select(1).where(
                selected.c.run_id == e.run_id,
                selected.c.selected,
                selected.c.scope == p.scope,
            ).correlate(notification_events, price_observations).exists(),
            *(payload[name].as_string() == p[name] for name in dimensions),
        )
        .order_by(literal_column("notification_events.rowid").desc())
        .limit(1)
        .correlate(price_observations)
        .scalar_subquery()
    )
    # Match alert history even when repaired timestamps use other offsets.
    # _history accepts only strictly advancing export times in collection
    # order. Keep the blocker before any repeated or out-of-order export
    # so a surviving stale row cannot start contributing after cleanup.
    observed = _utc_stamp(p.observed_at)
    valid = (
        select(
            *keys,
            p.id,
            observed.label("observed_at"),
            p.price_minor,
            func.max(observed)
            .over(partition_by=keys, order_by=order, rows=(None, -1))
            .label("previous"),
            func.lead(observed)
            .over(partition_by=keys, order_by=order)
            .label("following"),
            (observed > last_alert).label("after_alert"),
        )
        .select_from(joined)
        .where(stable_observation(), eligible)
        .cte()
    )
    v = valid.c
    series = [v.task_id, v.scope, *(v[name] for name in dimensions)]
    advances = v.previous.is_(None) | (v.observed_at > v.previous)
    # A later sold-out result must not displace the last price used for drops.
    last_price_time = case((advances & v.price_minor.is_not(None), v.observed_at))
    price = case((advances, v.price_minor))
    peak = case((advances & v.after_alert, v.price_minor))

    def winner(value, descending=False):
        order = value.desc() if descending else value.asc()
        return value.is_not(None) & (
            func.row_number().over(
                partition_by=series, order_by=(order.nulls_last(), v.id)
            )
            == 1
        )

    protected = select(
        v.id,
        (
            (advances & (v.following <= v.observed_at))
            | winner(v.price_minor)
            | winner(price)
            | winner(peak, descending=True)
            | winner(last_price_time, descending=True)
            | winner(case((advances, v.observed_at)), descending=True)
        ).label("keep"),
    ).cte()
    c = candidates.c
    disposable = select(c.id).where(
        _utc_stamp(c.observed_at) < cutoff,
        c.latest > 1,
        # Damaged event history uses the linked run's observations as evidence.
        c.run_id.not_in(select(e.run_id)),
        c.id.not_in(select(protected.c.id).where(protected.c.keep)),
    ).cte()
    # Keep all siblings of any retained result to preserve comparisons
    # and the single selected row used for request diagnostics.
    grouped = select(
        p.id,
        func.min(p.id.in_(select(disposable.c.id))).over(
            partition_by=(p.run_id, p.source, p.departure_date)
        ).label("expired"),
    ).subquery()
    return select(grouped.c.id).where(grouped.c.expired)


def _expired_runs(cutoff, expired=None):
    """Only discard fully covered results with no surviving dependents."""
    from sqlalchemy import func, select

    from backend.history import RUN_SEQUENCE
    from backend.schema import (
        notification_events,
        pending_evaluations,
        price_observations,
        runs,
    )
    from backend.store import RUN_ORDER

    r, p = runs.c, price_observations.c
    version = (r.task_id, r.task_version)
    done = (
        select(
            r.id,
            r.task_id,
            r.status,
            _utc_stamp(r.created_at).label("created_at"),
            _utc_stamp(r.finished_at).label("finished_at"),
            r.completed,
            r.planned,
            # Preserve worker warning streaks and current-version coverage even
            # when the clock moved backwards or the user edited the task.
            func.row_number()
            .over(partition_by=version, order_by=RUN_SEQUENCE.desc())
            .label("recent"),
            func.row_number()
            .over(partition_by=version, order_by=RUN_ORDER)
            .label("latest"),
            # Preserve the calendar's latest usable result by wall clock,
            # even after a long subsequent streak of failures.
            func.row_number()
            .over(partition_by=(*version, r.status), order_by=RUN_ORDER)
            .label("latest_by_status"),
            func.rank()
            .over(
                partition_by=(*version, r.status),
                order_by=_utc_stamp(r.created_at).desc(),
            )
            .label("latest_utc"),
        )
        .where(r.status.not_in(("queued", "running")))
        .subquery()
    )
    c = done.c
    successful = ("succeeded", "empty")
    pending = select(r.task_id).where(
        r.status.in_(("queued", "running"))
        | r.id.in_(select(pending_evaluations.c.run_id))
    )
    surviving = select(p.run_id)
    if expired is not None:
        surviving = surviving.where(p.id.not_in(expired))
    last_success = select(func.max(_utc_stamp(r.finished_at))).where(
        r.status.in_(successful)
    )
    return select(c.id).where(
        c.status.in_(successful),
        c.created_at < cutoff,
        c.finished_at < cutoff,
        c.finished_at < last_success.scalar_subquery(),
        func.typeof(c.completed) == "integer",
        func.typeof(c.planned) == "integer",
        c.completed == c.planned,
        c.planned > 0,
        c.recent > 100,
        c.latest > 1,
        c.task_id.not_in(pending),
        c.latest_by_status > 1,
        c.latest_utc > 1,
        c.id.not_in(select(notification_events.c.run_id)),
        c.id.not_in(surviving),
    )


def _retention(conn, cutoff, runs_cutoff=None, *, dry_run=False):
    from sqlalchemy import func, select

    from backend.schema import fare_catalog_entries, fare_catalogs, price_observations, runs

    _check_retention_schema(conn)
    conn.connection.driver_connection.create_function(
        "alert_observed_at", 1, _alert_observed_at, deterministic=True
    )
    expired = _expired_observations(cutoff, _protected_tasks(conn))

    def prune(table, ids):
        if dry_run:
            return conn.scalar(select(func.count()).select_from(ids.subquery()))
        conn.execute(table.delete().where(table.c.id.in_(ids)))
        return conn.exec_driver_sql("SELECT changes()").scalar_one()

    # Count actual children, including pruned headers with no remaining entries.
    # Avoid a second expiration query for databases without catalog history.
    catalogs = entries = 0
    owner = fare_catalogs.c.observation_id
    if conn.scalar(select(owner).limit(1)) is not None:
        children = (
            select(func.count())
            .where(fare_catalog_entries.c.observation_id == owner)
            .scalar_subquery()
        )
        catalogs, entries = conn.execute(
            select(func.count(), func.coalesce(func.sum(children), 0))
            .select_from(fare_catalogs)
            .where(owner.in_(expired))
        ).one()
    db = conn.connection.driver_connection
    initial_changes = db.total_changes
    observations = prune(price_observations, expired)
    if not dry_run and db.total_changes - initial_changes != observations + catalogs + entries:
        raise ValueError("unexpected observation retention changes")
    removed_runs = 0
    if runs_cutoff:
        # After deleting observations, protect every remaining price. A
        # second pass of the retention policy might select different rows.
        removed_runs = prune(
            runs, _expired_runs(runs_cutoff, expired if dry_run else None)
        )
    return dict(
        observations=observations,
        fare_catalogs=catalogs,
        fare_catalog_entries=entries,
        runs=removed_runs,
        before=cutoff,
        runs_before=runs_cutoff,
        dry_run=dry_run,
    )


def retain_observations(store, before) -> int:
    with store.write() as conn:
        return _retention(conn, _cutoff(before))["observations"]


def retention_status(store):
    from sqlalchemy import func, select

    from backend.schema import deliveries, metadata, monitor_tasks

    with store.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")

        def count(table, condition=True):
            return conn.scalar(select(func.count()).select_from(table).where(condition))

        try:
            wal = Path(str(store.path) + "-wal").stat().st_size
        except FileNotFoundError:
            wal = 0
        return dict(
            database_bytes=store.path.stat().st_size,
            wal_bytes=wal,
            reusable_bytes=conn.exec_driver_sql("PRAGMA freelist_count").scalar_one()
            * conn.exec_driver_sql("PRAGMA page_size").scalar_one(),
            rows={name: count(table) for name, table in metadata.tables.items()},
            terminal_deliveries=count(
                deliveries, deliveries.c.status.in_(("failed", "sent"))
            ),
            deleted_tasks=count(monitor_tasks, monitor_tasks.c.deleted),
            minimum_days=7,
            protected_recent_runs_per_version=100,
            runs_opt_in=True,
            preserve_audit=True,
        )


def _catalog_command(args):
    from datetime import datetime, timezone

    from backend.catalog_policy import capacity
    from backend.catalog_retention import preview, prune
    from backend.database import Database

    store = Database(args.database)
    try:
        if not store.schema_ready():
            raise ValueError("cannot verify current schema; check availability and migrations")
        now = datetime.now(timezone.utc)
        if args.command == "catalog-prune":
            return prune(
                store, now, version=args.version, cutoff=args.cutoff,
                batch_token=args.batch_token,
            )
        with store.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            result = preview(store, now, conn=conn)
            cap = capacity(store, now, conn=conn)
        return {
            "policy": {"version": result["version"], "days": result["days"]},
            "capacity": cap,
            "preview": result,
        }
    finally:
        store.engine.dispose()


def main(argv=None):
    """Offline maintenance CLI; no operation contacts a travel provider."""
    import argparse
    import json
    from datetime import datetime

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("backup", "restore"):
        command = sub.add_parser(name)
        command.add_argument("source", type=Path)
        command.add_argument("destination", type=Path)
    migration = sub.add_parser("migrate")
    migration.add_argument("database", type=Path)
    legacy = sub.add_parser("import-legacy")
    legacy.add_argument(
        "--confirm-single-source",
        action="store_true",
        required=True,
        help="Confirm independent evidence that only --source produced these prices. "
        "Legacy state omits sources and mixed prices can suppress valid alerts.",
    )
    legacy.add_argument("database", type=Path)
    legacy.add_argument("json_file", type=Path)
    for flag in ("task-id", "origin", "destination", "source"):
        legacy.add_argument("--" + flag, required=True)
    sub.add_parser("status").add_argument("database", type=Path)
    sub.add_parser("catalog-preview", allow_abbrev=False).add_argument("database", type=Path)
    catalog_prune = sub.add_parser("catalog-prune", allow_abbrev=False)
    catalog_prune.add_argument("database", type=Path)
    catalog_prune.add_argument("--version", type=int, required=True)
    catalog_prune.add_argument("--cutoff", required=True)
    catalog_prune.add_argument("--batch-token", required=True)
    catalog_prune.add_argument("--confirm", action="store_true", required=True)
    reports = sub.add_parser("compact-reports", allow_abbrev=False)
    reports.add_argument("directory", type=Path)
    report_mode = reports.add_mutually_exclusive_group()
    report_mode.add_argument("--dry-run", action="store_true")
    report_mode.add_argument("--apply", action="store_true", help="back up and enable v2")
    retention = sub.add_parser("retain", allow_abbrev=False)
    retention.add_argument("--runs-before", help="optional timezone-aware run cutoff")
    mode = retention.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument(
        "--backup", type=Path, help="create a new verified snapshot before deletion"
    )
    retention.add_argument("database", type=Path)
    retention.add_argument(
        "--before", required=True, help="timezone-aware ISO timestamp"
    )
    args = parser.parse_args(argv)
    if args.command == "compact-reports":
        from backend.report_maintenance import compact_reports

        try:
            result = compact_reports(args.directory, apply=args.apply)
        except BlockingIOError:
            parser.error("report maintenance busy; stop worker and senders")
        except (OSError, ValueError, RecursionError, OverflowError):
            parser.error("report maintenance failed; check private directory, storage, "
                         "report state, mirror, marker and backups before restarting")
        print(json.dumps(result))
        return
    if args.command in ("backup", "restore"):
        backup_database(args.source, args.destination)
        return
    if args.command == "migrate":
        from backend.database import migrate

        migrate(args.database)
        return
    from backend.database import Database

    if not args.database.is_file():
        parser.error("database does not exist")
    if args.command in ("catalog-preview", "catalog-prune"):
        from backend.catalog_retention import RetentionBlocked, database_errors
        from backend.database import Conflict

        try:
            with database_errors():
                result = _catalog_command(args)
        except RetentionBlocked as exc:
            suffix = f" ({exc.observation_id})" if exc.observation_id else ""
            parser.error(f"{exc.reason}{suffix}")
        except (Conflict, ValueError) as exc:
            parser.error(str(exc))
        except OSError:
            parser.error("cannot access storage; check permissions and available space")
        print(json.dumps(result))
        return
    store = Database(args.database)
    try:
        if args.command in ("status", "retain") and not store.schema_ready():
            parser.error(
                "maintenance requires the current schema; back up and migrate first"
            )
        if args.command == "import-legacy":
            from datetime import timezone

            count = import_legacy(
                store,
                args.json_file,
                task_id=args.task_id,
                origin=args.origin,
                destination=args.destination,
                source=args.source,
                confirm_single_source=args.confirm_single_source,
                now=datetime.now(timezone.utc),
            )
        elif args.command == "status":
            print(json.dumps(retention_status(store)))
            return
        else:
            if args.runs_before is not None and not (args.dry_run or args.backup):
                parser.error("--runs-before requires --dry-run or --backup")
            try:
                cutoff = _cutoff(datetime.fromisoformat(args.before))
                runs_cutoff = (
                    _cutoff(datetime.fromisoformat(args.runs_before))
                    if args.runs_before is not None
                    else None
                )
            except (ValueError, OverflowError):
                parser.error("cutoffs must be timezone-aware ISO timestamps")
            if args.dry_run:
                with store.engine.connect() as conn:
                    conn.exec_driver_sql("BEGIN")
                    result = _retention(conn, cutoff, runs_cutoff, dry_run=True)
            else:
                with store.write() as conn:
                    if args.backup:
                        # Exclude concurrent writers between snapshot and cleanup.
                        backup_database(store.path, args.backup)
                    result = _retention(conn, cutoff, runs_cutoff)
            if args.dry_run or args.backup:
                print(json.dumps(result))
                return
            count = result["observations"]
        print(count)
    finally:
        store.engine.dispose()


if __name__ == "__main__":
    main()
