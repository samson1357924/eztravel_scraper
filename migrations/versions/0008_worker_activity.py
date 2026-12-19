"""Worker-reported live configuration, activity and indexed per-version runs."""

from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"


def upgrade():
    op.add_column("worker_state", sa.Column("live_enabled", sa.Boolean()))
    op.add_column("worker_state", sa.Column("activity", sa.Text()))
    op.add_column("worker_state", sa.Column("partial_warning_threshold", sa.Integer()))
    op.create_index("task_version_runs", "runs", ["task_id", "task_version"])


def downgrade():
    op.drop_index("task_version_runs", table_name="runs")
    for name in ("partial_warning_threshold", "activity", "live_enabled"):
        op.drop_column("worker_state", name)
