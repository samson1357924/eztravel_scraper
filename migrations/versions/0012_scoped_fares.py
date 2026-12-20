"""Preserve the original observation and add separately ranked fare scopes."""

from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"

# Frozen 0011 layout. Recreate the optional blobs via ADD COLUMN even on
# downgrade so sqlite_master matches the backup validator's exact fingerprint.
_TABLE = "price_observations"
_KEY = ("run_id", "source", "departure_date")
_COLUMNS = (
    "id", "run_id", "task_id", "origin", "destination", "source", "mode",
    "departure_date", "observed_at", "status", "complete", "verified",
    "price_minor", "currency", "flight", "offers", "diagnostic",
)


def _rebuild(scoped):
    conn = op.get_bind()
    # sqlite3 may not start a transaction until the first DML statement.
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    expected = set(_COLUMNS)
    indexes = {"price_history", "latest_prices", "sqlite_autoindex_price_observations_1",
               "sqlite_autoindex_price_observations_2"}
    if not scoped:
        expected.update(("scope", "selected"))
        indexes.add("selected_price")
    if (
        {row.name for row in conn.exec_driver_sql("PRAGMA table_xinfo(price_observations)")} != expected
        or {row.name for row in conn.exec_driver_sql("PRAGMA index_list(price_observations)")} != indexes
        or conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view') "
            "AND lower(sql) LIKE '%price_observations%' LIMIT 1"
        ).first()
    ):
        raise RuntimeError("unexpected price observation schema")
    if conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master t, pragma_foreign_key_list(t.name) fk "
        "WHERE t.type='table' AND lower(fk.[table])='price_observations' LIMIT 1"
    ).first():
        raise RuntimeError("unexpected dependency on price observations")
    op.rename_table(_TABLE, "_previous_prices")
    fields = []
    if scoped:
        fields.extend((
            sa.Column("scope", sa.Text(), nullable=False, server_default="all"),
            sa.Column("selected", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.CheckConstraint("scope IN ('all','direct','connecting','unknown')"),
            sa.CheckConstraint("selected IN (0,1)"),
        ))
    op.create_table(
        _TABLE,
        *(sa.Column(name, sa.Text(), nullable=False) for name in _COLUMNS[:10]),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("price_minor", sa.Integer()),
        sa.Column("currency", sa.Text(), nullable=False),
        *fields,
        sa.CheckConstraint(
            "(status = 'price' AND typeof(price_minor) = 'integer' AND price_minor > 0) OR (status <> 'price' AND price_minor IS NULL)"
        ),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.ForeignKeyConstraint(["task_id"], ["monitor_tasks.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(*((*_KEY, "scope") if scoped else _KEY)),
    )
    for column in _COLUMNS[-3:]:
        op.add_column(_TABLE, sa.Column(column, sa.LargeBinary()))

    columns = ", ".join(("rowid", *_COLUMNS))
    values = ", ".join("p." + name for name in ("rowid", *_COLUMNS))
    if scoped:
        columns += ", scope"
        # Older snapshots predate direct_only. Never infer from today's task.
        values += """, CASE
            WHEN typeof(r.snapshot) != 'text' OR NOT json_valid(r.snapshot) THEN 'unknown'
            WHEN json_type(r.snapshot) != 'object' OR json_extract(r.snapshot,'$.mode') IS NOT p.mode THEN 'unknown'
            -- Python and SQLite disagree on which duplicate key wins.
            WHEN EXISTS (
                SELECT 1 FROM json_each(r.snapshot)
                WHERE key IN ('mode','direct_only') GROUP BY key HAVING count(*) > 1
            ) THEN 'unknown'
            WHEN json_type(r.snapshot,'$.direct_only') = 'true' THEN 'direct'
            WHEN json_type(r.snapshot,'$.direct_only') IS NULL
              OR json_type(r.snapshot,'$.direct_only') = 'false' THEN 'all'
            ELSE 'unknown' END"""
    conn.exec_driver_sql(
        f"INSERT INTO price_observations ({columns}) SELECT {values} "
        "FROM _previous_prices p LEFT JOIN runs r ON r.id=p.run_id AND r.task_id=p.task_id"
    )
    op.drop_table("_previous_prices")
    op.create_index("latest_prices", _TABLE, ["task_id", "observed_at"])
    op.create_index("price_history", _TABLE, ["task_id", "departure_date", "observed_at"])
    if scoped:
        op.create_index("selected_price", _TABLE, list(_KEY), unique=True,
                        sqlite_where=sa.text("selected = 1"))


def upgrade():
    _rebuild(True)
    op.add_column("monitor_tasks", sa.Column("scope_changed_at", sa.Text()))
    op.add_column("monitor_tasks", sa.Column("initial_scope", sa.Text()))


def downgrade():
    conn = op.get_bind()
    if conn.exec_driver_sql(
        "SELECT 1 FROM price_observations WHERE selected=0 OR scope='connecting' LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while scoped fares exist")
    for table, column in (("monitor_tasks", "spec"), ("runs", "snapshot")):
        if conn.exec_driver_sql(
            f"SELECT 1 FROM {table}, json_each(CASE WHEN json_valid({column}) THEN {column} END) j "
            "WHERE j.key IN ('retain_connecting','connecting_only') LIMIT 1"
        ).first():
            raise RuntimeError("cannot downgrade while tasks or runs use scoped fares")
    _rebuild(False)
    op.drop_column("monitor_tasks", "initial_scope")
    op.drop_column("monitor_tasks", "scope_changed_at")
