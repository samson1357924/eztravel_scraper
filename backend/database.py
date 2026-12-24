"""Private local SQLite files, short serialized writes and explicit migrations."""

from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cache
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Iterator, get_args

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from pydantic import AwareDatetime, TypeAdapter
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import LargeBinary, Connection, case, create_engine, event, null, select
from sqlalchemy.pool import NullPool

from .contracts import StopDetail, StopOrigin, TaskSpec
from .schema import metadata, monitor_tasks as tasks, runs

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


@cache
def _head(directory: Path):
    return ScriptDirectory(str(directory)).get_current_head()


def utc(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("expected timezone-aware datetime")
    return value.astimezone(UTC).isoformat()


@cache
def _revisions(directory: Path):
    return {item.revision for item in ScriptDirectory(str(directory)).walk_revisions()}


def _private_file(path: Path):
    if not path.is_file() or path.is_symlink():
        raise ValueError("expected migrated local SQLite file")
    for item in (path, path.parent):
        info = item.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("database and its parent must be private")


class Database:
    def __init__(self, path: Path, *, _initializing=False):
        self.path = Path(path).absolute()
        _private_file(self.path)
        self.engine = create_engine(
            "sqlite://",
            poolclass=NullPool,
            creator=lambda: sqlite3.connect(
                self.path.as_uri() + "?mode=rw", uri=True, timeout=3
            ),
            hide_parameters=True,
        )
        event.listen(self.engine, "connect", _foreign_keys)
        if not _initializing:
            with self.engine.connect() as conn:
                names = set(
                    conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).scalars()
                )
                if (
                    not {
                        "alembic_version",
                        "monitor_tasks",
                        "runs",
                        "price_observations",
                    }
                    <= names
                ):
                    raise ValueError("expected migrated application database")
                versions = (
                    conn.exec_driver_sql(
                        "SELECT version_num FROM alembic_version LIMIT 2"
                    )
                    .scalars()
                    .all()
                )
                if len(versions) != 1 or versions[0] not in _revisions(MIGRATIONS):
                    raise ValueError("unsupported application revision")
                if versions[0] < "0018":
                    self.engine.update_execution_options(legacy_initial=True)
                if versions[0] < "0017":
                    self.engine.update_execution_options(legacy_schedule=True)
                if versions[0] < "0016":
                    self.engine.update_execution_options(legacy_runs=True)

    def schema_ready(self) -> bool:
        if not MIGRATIONS.is_dir():
            return False
        try:
            _private_file(self.path)
            with self.engine.connect() as conn:
                if conn.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one() != _head(MIGRATIONS):
                    return False
                # Compile against the live schema without fetching application data.
                for table in metadata.tables.values():
                    conn.execute(select(table).limit(0)).close()
            return True
        except (SQLAlchemyError, CommandError, OSError, ValueError):
            return False

    @contextmanager
    def write(self) -> Iterator[Connection]:
        with self.engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            yield conn


def _paired_outbound(raw):
    # SQLite json_extract reads the first duplicate key. Match _decode_config
    # (last key wins), and only validate tasks that could reference a leg.
    if not isinstance(raw, bytes):
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and data.get("pair_with") is not None:
            return TaskSpec.model_validate(data).pair_with
    except (ValueError, TypeError, RecursionError, OverflowError):
        pass
    return None


_AUDIT_TIME = TypeAdapter(AwareDatetime)


def _audit_timestamp(raw):
    """Preserve legacy API-readable instants without making them alert baselines."""
    try:
        return utc(_AUDIT_TIME.validate_python(raw.decode("utf-8")))
    except (ValueError, OverflowError, AttributeError):
        return None


def _foreign_keys(connection, _record):
    connection.create_function("paired_outbound", 1, _paired_outbound)
    connection.create_function("normalized_due", 1, normalized_due, deterministic=True)
    connection.create_function("audit_timestamp", 1, _audit_timestamp, deterministic=True)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA synchronous=FULL")


def migrate(path: Path, revision: str = "head") -> None:
    """Single deployment step, never called on API or worker startup."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_mode & 0o077:
        raise PermissionError("database parent must be private")
    new = not path.exists()
    if new:
        path.touch(mode=0o600, exist_ok=False)
    db = Database(path, _initializing=new)
    with db.engine.connect() as conn:
        if conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() != "wal":
            raise RuntimeError("local WAL support required")
    config = Config()
    config.set_main_option(
        "script_location",
        str(MIGRATIONS).replace("%", "%%"),
    )
    with db.write() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, revision)


class Conflict(Exception):
    """Stale version, invalid state transition or another active worker."""


class NotFound(Exception):
    """No matching resource."""


def _page(conn, query, limit, offset):
    if (
        type(limit) is not int
        or type(offset) is not int
        or not (1 <= limit <= 500 and offset >= 0)
    ):
        raise ValueError("expected limit 1..500 and nonnegative offset")
    return [
        dict(row) for row in conn.execute(query.limit(limit).offset(offset)).mappings()
    ]


_UNSET = object()


def initial_due(conn):
    if conn.get_execution_options().get("legacy_initial"):
        return case((tasks.c.next_run_at == tasks.c.updated_at, tasks.c.next_run_at))
    return tasks.c.initial_due_at


def task_query(conn):
    # Cast before SQLite attempts UTF-8 decoding of a damaged TEXT slot.
    return select(
        initial_due(conn).cast(LargeBinary).label("initial_due_at"),
        *(
            column.cast(LargeBinary).label("next_run_at")
            if column is tasks.c.next_run_at
            else column
            for column in tasks.c
            # Internal report and scheduling metadata may be absent before migration.
            if column.name not in ("scope_changed_at", "initial_scope", "initial_due_at", "normal_due_at", "schedule_retired")
        )
    )


def normalized_due(raw):
    if raw is None:
        return None
    try:
        parsed = datetime.fromisoformat(raw.decode("utf-8"))
        return utc(parsed.astimezone(UTC)) if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


STOP_FIELDS = {
    "stop_detail": get_args(StopDetail),
    "stop_source": ("Ct", "EzTravel"),
    "stop_origin": get_args(StopOrigin),
}


def run_query(conn):
    # Offline upgrade checks may inspect runs before the migration. For newer
    # stores, filter damaged TEXT in SQLite before the driver decodes UTF-8.
    legacy = conn.get_execution_options().get("legacy_runs")
    return select(
        *(c for c in runs.c if c.name not in STOP_FIELDS
          and c.name not in ("promotion_normal_due_at", "promotion_schedule_version")),
        *(
            (null() if legacy else case((runs.c[k].in_(allowed), runs.c[k]))).label(k)
            for k, allowed in STOP_FIELDS.items()
        ),
    )


def normalize_stop(row):
    """Keep only consistent optional diagnostics, without guessing an origin."""
    for key, allowed in STOP_FIELDS.items():
        if row[key] not in allowed:
            row[key] = None
    detail = row["stop_detail"]
    if not detail or row["status"] not in ("failed", "partial") or row["error"] != "rate_limited":
        row.update(stop_detail=None, stop_origin=None, stop_source=None)
    elif row["stop_origin"] == "local_guard":
        row["stop_source"] = None
    elif (not detail.startswith("http_") and detail != "access_page") or not row["requests"]:
        row["stop_source"] = None
        row["stop_origin"] = None
    elif row["stop_origin"] != "response":
        row["stop_source"] = None
    return row


def _get(conn, table, key, version=_UNSET):
    query = select(table).where(table.c.id == key)
    if table is tasks:
        query = task_query(conn).where(tasks.c.id == key, ~tasks.c.deleted)
    elif table is runs:
        query = run_query(conn).where(runs.c.id == key)
    row = conn.execute(query).mappings().first()
    if not row:
        raise NotFound("resource not found")
    if version is not _UNSET and (
        type(version) is not int or version != row["version"]
    ):
        raise Conflict("stale task version")
    result = dict(row)
    if table is tasks:
        result["initial_due_at"] = normalized_due(result["initial_due_at"])
        result["next_run_at"] = normalized_due(result["next_run_at"])
    elif table is runs:
        normalize_stop(result)
    return result
