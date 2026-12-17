"""Bind new deliveries to a specific notification configuration."""

from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"


def upgrade():
    op.add_column("deliveries", sa.Column("channel_revision", sa.Text()))


def downgrade():
    pending = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM deliveries WHERE status IN ('pending', 'retry') LIMIT 1"
            )
        )
        .first()
    )
    if pending:
        raise RuntimeError("cannot remove recipient binding with pending deliveries")
    op.drop_column("deliveries", "channel_revision")
