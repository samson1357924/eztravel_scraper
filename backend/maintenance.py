"""Offline SQLite maintenance primitives."""

from pathlib import Path
import os
import sqlite3
from contextlib import closing


def backup_database(source: Path, destination: Path) -> None:
    """Create a consistent SQLite backup without overwriting an existing file.

    SQLite's online backup API includes committed WAL pages. The destination is
    created exclusively with private permissions and removed on failure.
    """
    source, destination = Path(source).resolve(), Path(destination).absolute()
    if not source.is_file():
        raise FileNotFoundError(source)
    if destination.parent.stat().st_mode & 0o077:
        raise PermissionError("destination directory must be private (0700)")
    sidecars = [
        Path(str(destination) + suffix) for suffix in ("-wal", "-shm", "-journal")
    ]
    if any(p.exists() or p.is_symlink() for p in sidecars):
        raise FileExistsError("destination SQLite sidecar already exists")
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("backup integrity check failed")
    except BaseException:
        destination.unlink(missing_ok=True)
        for sidecar in sidecars:
            sidecar.unlink(missing_ok=True)
        raise


def restore_database(backup: Path, destination: Path) -> None:
    """Restore to a new path; stop all users before switching databases."""
    backup_database(backup, destination)


def import_legacy(
    store, path: Path, *, task_id: str, origin: str, destination: str, source: str, now
) -> int:
    """Import explicitly mapped legacy delivered prices, never observations."""
    from datetime import date
    from decimal import Decimal, InvalidOperation
    from sqlalchemy import select, func
    from backend.schema import legacy_baselines, monitor_tasks
    from backend.database import utc
    from state_util import _read_dict_strict

    data = _read_dict_strict(path)
    notified = data.get("notified")
    if not isinstance(notified, dict) or source not in ("Ct", "EzTravel"):
        raise ValueError("invalid legacy mapping or notified object")
    entries = []
    prefix = f"{origin}->{destination}|"
    for key, value in notified.items():
        if not key.startswith(prefix):
            raise ValueError("legacy route does not match explicit mapping")
        day = key[len(prefix) :]
        if date.fromisoformat(day).isoformat() != day or type(value) not in (
            int,
            float,
        ):
            raise ValueError("invalid legacy entry")
        try:
            amount = Decimal(str(value)) * 100
            if (
                not amount.is_finite()
                or amount <= 0
                or amount != amount.to_integral_value()
            ):
                raise ValueError("invalid legacy price")
            if amount > 2**63 - 1:
                raise ValueError("legacy price too large")
            price = int(amount)
        except (InvalidOperation, TypeError):
            raise ValueError("invalid legacy price") from None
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
                    "price_minor": func.min(
                        legacy_baselines.c.price_minor, stmt.excluded.price_minor
                    )
                },
            )
            conn.execute(stmt)
    return len(entries)


def retain_observations(store, before) -> int:
    """Keep the last result, latest complete price and low for each series.

    Retain the whole relative-drop window, even if the operator supplies a
    more recent cutoff. Active runs cannot replace a stable baseline.
    """
    from datetime import UTC, datetime, timedelta
    from sqlalchemy import text
    from backend.database import utc

    if before.utcoffset() is None:
        raise ValueError("expected timezone-aware cutoff")
    cutoff = utc(min(before, datetime.now(UTC) - timedelta(days=7)))
    with store.write() as conn:
        conn.execute(
            text("""
            WITH ranked AS (
                SELECT p.id, p.observed_at,
                    row_number() OVER (
                        series ORDER BY r.started_at DESC, r.created_at DESC, p.id DESC
                    ) AS latest,
                    row_number() OVER (
                        series ORDER BY (p.complete AND p.price_minor IS NOT NULL) DESC,
                            p.observed_at DESC, p.id DESC
                    ) AS recent_price,
                    row_number() OVER (
                        series ORDER BY (p.complete AND p.price_minor IS NOT NULL) DESC,
                            p.price_minor, p.observed_at DESC, p.id DESC
                    ) AS lowest
                FROM price_observations p JOIN runs r ON r.id = p.run_id
                WHERE r.status NOT IN ('queued', 'running')
                WINDOW series AS (PARTITION BY p.task_id, p.origin, p.destination,
                    p.source, p.mode, p.departure_date, p.currency)
            )
            DELETE FROM price_observations WHERE id IN (
                SELECT id FROM ranked WHERE observed_at < :cutoff
                  AND latest > 1 AND recent_price > 1 AND lowest > 1
            )
        """),
            {"cutoff": cutoff},
        )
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
