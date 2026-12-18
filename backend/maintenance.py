"""Offline SQLite maintenance primitives."""

from pathlib import Path
import os
import sqlite3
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


def _check_destination(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(str(path) + suffix)
        if candidate.exists() or candidate.is_symlink():
            raise FileExistsError(candidate)


class BackupPublishedDurabilityUnknown(OSError):
    """The validated backup exists, but directory durability is unconfirmed."""


def backup_database(source: Path, destination: Path) -> None:
    """Publish a validated SQLite snapshot including committed WAL pages."""
    from tempfile import TemporaryDirectory

    source, destination = Path(source).resolve(), Path(destination).absolute()
    if not source.is_file():
        raise FileNotFoundError(source)
    if destination.parent.stat().st_mode & 0o077:
        raise PermissionError("destination directory must be private (0700)")
    _check_destination(destination)
    with TemporaryDirectory(dir=destination.parent, prefix=".backup-") as staging:
        snapshot = Path(staging) / "snapshot"
        snapshot.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(snapshot)) as dst:
                src.backup(dst)
                _validate_snapshot(dst)
        with snapshot.open("rb") as stream:
            os.fsync(stream.fileno())
        _check_destination(destination)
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


def retain_observations(store, before) -> int:
    """Keep calendar results and the observations needed by future alerts."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import case, func, literal_column, select

    from backend.database import utc
    from backend.history import RUN_SEQUENCE, stable_observation
    from backend.schema import (
        notification_events,
        pending_evaluations,
        price_observations,
        runs,
    )

    if before.utcoffset() is None:
        raise ValueError("expected timezone-aware cutoff")
    cutoff = utc(min(before, datetime.now(UTC) - timedelta(days=7)))
    p, r, e = price_observations.c, runs.c, notification_events.c
    dimensions = (
        "origin",
        "destination",
        "source",
        "mode",
        "departure_date",
        "currency",
    )
    keys = (p.task_id, *(p[name] for name in dimensions))
    order = RUN_SEQUENCE
    joined = price_observations.join(runs, r.id == p.run_id)
    # Pending runs need the history as of their own start, including any
    # older peaks and lows since superseded by newer collections.
    pending_tasks = (
        select(r.task_id)
        .join(pending_evaluations, pending_evaluations.c.run_id == r.id)
        .union(select(r.task_id).where(r.status.in_(("queued", "running"))))
    )
    candidates = (
        select(
            p.id,
            p.observed_at,
            func.row_number()
            .over(partition_by=keys, order_by=RUN_SEQUENCE.desc())
            .label("latest"),
        )
        .select_from(joined)
        .where(p.task_id.not_in(pending_tasks))
        .cte()
    )
    last_alert = (
        select(e.payload["observed_at"].as_string())
        .where(
            e.task_id == p.task_id,
            e.rule != "summary",
            *(e.payload[name].as_string() == p[name] for name in dimensions),
        )
        .order_by(literal_column("notification_events.rowid").desc())
        .limit(1)
        .correlate(price_observations)
        .scalar_subquery()
    )
    # _history accepts only strictly advancing export times in collection
    # order. Keep the blocker before any repeated or out-of-order export
    # so a surviving stale row cannot start contributing after cleanup.
    valid = (
        select(
            *keys,
            p.id,
            p.observed_at,
            p.price_minor,
            func.max(p.observed_at)
            .over(partition_by=keys, order_by=order, rows=(None, -1))
            .label("previous"),
            func.lead(p.observed_at)
            .over(partition_by=keys, order_by=order)
            .label("following"),
            (p.observed_at > last_alert).label("after_alert"),
        )
        .select_from(joined)
        .where(stable_observation(), p.task_id.not_in(pending_tasks))
        .cte()
    )
    v = valid.c
    series = [v.task_id, *(v[name] for name in dimensions)]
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
    expired = select(c.id).where(
        c.observed_at < cutoff,
        c.latest > 1,
        c.id.not_in(select(protected.c.id).where(protected.c.keep)),
    )
    with store.write() as conn:
        conn.execute(price_observations.delete().where(p.id.in_(expired)))
        return conn.exec_driver_sql("SELECT changes()").scalar_one()


def main(argv=None):
    """Offline maintenance CLI; no operation contacts a travel provider."""
    import argparse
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
    retention = sub.add_parser("retain")
    retention.add_argument("database", type=Path)
    retention.add_argument(
        "--before", required=True, help="timezone-aware ISO timestamp"
    )
    args = parser.parse_args(argv)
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
    store = Database(args.database)
    try:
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
        else:
            before = datetime.fromisoformat(args.before)
            if before.tzinfo is None or before.utcoffset() is None:
                parser.error("--before requires a timezone")
            count = retain_observations(store, before)
        print(count)
    finally:
        store.engine.dispose()


if __name__ == "__main__":
    main()
