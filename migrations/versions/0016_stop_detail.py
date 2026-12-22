"""Persist bounded stop diagnostics without reinterpreting old runs."""

import json

from alembic import op
import sqlalchemy as sa

revision = "0016"
down_revision = "0015"


def upgrade():
    op.add_column("runs", sa.Column("stop_detail", sa.Text()))
    op.add_column("runs", sa.Column("stop_source", sa.Text()))
    op.add_column("runs", sa.Column("stop_origin", sa.Text()))


def downgrade():
    # Start a SQLite write transaction before DDL so a later rejected
    # downgrade also rolls back the column drops.
    conn = op.get_bind()
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    if conn.exec_driver_sql(
        "SELECT 1 FROM runs WHERE stop_detail IS NOT NULL OR stop_source IS NOT NULL "
        "OR stop_origin IS NOT NULL LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while runs contain stop diagnostics")
    # The previous strict reader discards the entire diagnostic on an unknown
    # key. Read bounded bytes so corrupt text cannot escape the compatibility check.
    with conn.exec_driver_sql(
        "SELECT substr(CAST(diagnostic AS BLOB), 1, 2049) FROM price_observations "
        "WHERE diagnostic IS NOT NULL"
    ) as rows:
        for raw in rows.scalars():
            try:
                facts = json.loads(raw.decode("utf-8")) if len(raw) <= 2048 else None
            except (ValueError, RecursionError):
                facts = None
            if not isinstance(facts, dict) or "parse_issue" in facts:
                raise RuntimeError("cannot downgrade with parse_issue or invalid price diagnostics")
    op.drop_column("runs", "stop_origin")
    op.drop_column("runs", "stop_source")
    op.drop_column("runs", "stop_detail")
