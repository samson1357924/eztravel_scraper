"""Mark unverified legacy mappings and close unscheduled retries."""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"


def upgrade():
    # A missing retry time gives no evidence that resending is safe.
    op.execute(
        "UPDATE deliveries SET status = 'failed' "
        "WHERE status = 'retry' AND next_attempt_at IS NULL"
    )
    op.add_column(
        "legacy_baselines",
        sa.Column(
            "source_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade():
    op.drop_column("legacy_baselines", "source_confirmed")
