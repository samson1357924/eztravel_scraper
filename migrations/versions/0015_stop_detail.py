"""Persist bounded stop diagnostics without reinterpreting old runs."""

from alembic import op
import sqlalchemy as sa

revision = "0015"
down_revision = "0014"


def upgrade():
    op.add_column("runs", sa.Column("stop_detail", sa.Text()))
    op.add_column("runs", sa.Column("stop_source", sa.Text()))


def downgrade():
    # Start a SQLite write transaction before DDL so a later rejected
    # downgrade also rolls back the column drops.
    conn = op.get_bind()
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    if conn.exec_driver_sql(
        "SELECT 1 FROM runs WHERE stop_detail IS NOT NULL OR stop_source IS NOT NULL LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while runs contain stop diagnostics")
    op.drop_column("runs", "stop_source")
    op.drop_column("runs", "stop_detail")
