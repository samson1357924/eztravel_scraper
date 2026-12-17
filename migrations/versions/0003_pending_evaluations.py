"""Recover rule evaluation independently of collecting prices."""

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"


def upgrade():
    op.create_table(
        "pending_evaluations",
        sa.Column("run_id", sa.Text(), sa.ForeignKey("runs.id"), primary_key=True),
    )


def downgrade():
    op.drop_table("pending_evaluations")
