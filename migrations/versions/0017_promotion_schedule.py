"""Keep a fallback normal slot while a promotion advances the next run."""

from alembic import op
import sqlalchemy as sa

revision = "0017"
down_revision = "0016"


def upgrade():
    # Put all SQLite DDL in one transaction, including when upgrading from 0016.
    op.get_bind().exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    op.add_column("monitor_tasks", sa.Column("normal_due_at", sa.Text()))
    op.add_column("monitor_tasks", sa.Column("schedule_retired", sa.Boolean(), nullable=False, server_default="0"))
    op.add_column("runs", sa.Column("promotion_normal_due_at", sa.Text()))
    op.add_column("runs", sa.Column("promotion_schedule_version", sa.Integer()))


def downgrade():
    conn = op.get_bind()
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    for table, column in (("monitor_tasks", "spec"), ("runs", "snapshot")):
        if conn.exec_driver_sql(
            f"SELECT 1 FROM {table}, json_each(CASE WHEN json_valid({column}) THEN {column} END) j "
            "WHERE j.key='promotion' LIMIT 1"
        ).first():
            raise RuntimeError("cannot downgrade while tasks or runs use promotion")
    if conn.exec_driver_sql(
        "SELECT 1 FROM monitor_tasks WHERE normal_due_at IS NOT NULL OR schedule_retired != 0 LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while promotion schedules are pending")
    if conn.exec_driver_sql(
        "SELECT 1 FROM runs WHERE promotion_normal_due_at IS NOT NULL OR promotion_schedule_version IS NOT NULL LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while runs have promotion schedules")
    op.drop_column("runs", "promotion_schedule_version")
    op.drop_column("runs", "promotion_normal_due_at")
    op.drop_column("monitor_tasks", "schedule_retired")
    op.drop_column("monitor_tasks", "normal_due_at")
