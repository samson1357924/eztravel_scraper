"""Bind new deliveries to a specific notification configuration."""

from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"


def upgrade():
    op.add_column("deliveries", sa.Column("channel_revision", sa.Text()))


def downgrade():
    op.drop_column("deliveries", "channel_revision")
