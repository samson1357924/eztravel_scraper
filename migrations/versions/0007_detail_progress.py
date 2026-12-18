"""Remember the next detail pair per task across worker restarts."""

from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"


def upgrade():
    op.create_table(
        "detail_progress",
        sa.Column(
            "task_id", sa.Text(), sa.ForeignKey("monitor_tasks.id"), primary_key=True
        ),
        sa.Column("task_version", sa.Integer(), nullable=False),
        sa.Column("next_pair", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "typeof(task_version) = 'integer' AND task_version > 0 AND typeof(next_pair) = 'integer' AND next_pair >= 0",
            name="ck_detail_progress_bounds",
        ),
    )


def downgrade():
    op.drop_table("detail_progress")
