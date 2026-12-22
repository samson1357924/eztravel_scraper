"""Keep a fallback normal slot while a promotion advances the next run."""

from alembic import op
import sqlalchemy as sa

revision = "0016"
down_revision = "0015"


def upgrade():
    op.add_column("monitor_tasks", sa.Column("normal_due_at", sa.Text))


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
        "SELECT 1 FROM monitor_tasks WHERE normal_due_at IS NOT NULL LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while promotion schedules are pending")
    op.drop_column("monitor_tasks", "normal_due_at")
