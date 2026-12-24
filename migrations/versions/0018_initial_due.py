"""Keep an unconsumed first slot independent of subsequent edits."""
from alembic import op
import sqlalchemy as sa

revision = "0018"
down_revision = "0017"


def upgrade():
    conn = op.get_bind()
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    op.add_column("monitor_tasks", sa.Column("initial_due_at", sa.Text()))
    # Creation survives edits. Legacy reactivation has only its last edit timestamp.
    conn.exec_driver_sql(
        "UPDATE monitor_tasks SET initial_due_at=next_run_at "
        "WHERE (next_run_at=created_at OR next_run_at=updated_at) AND normal_due_at IS NULL AND deleted=0"
    )


def downgrade():
    conn = op.get_bind()
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    if conn.exec_driver_sql(
        "SELECT 1 FROM monitor_tasks WHERE deleted=0 AND next_run_at IS NOT NULL AND ("
        "(initial_due_at IS NOT NULL AND initial_due_at IS NOT updated_at) OR "
        "(initial_due_at IS NULL AND normal_due_at IS NULL AND next_run_at IN (created_at, updated_at))) LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade without changing initial slot identity")
    op.drop_column("monitor_tasks", "initial_due_at")
