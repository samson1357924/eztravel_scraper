"""Preserve terminal reasons and a single manual recovery reservation."""

from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"


def upgrade():
    op.add_column("deliveries", sa.Column("failure_reason", sa.Text()))
    op.add_column("deliveries", sa.Column("recovered_at", sa.Text()))


def downgrade():
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM deliveries WHERE status IN ('pending', 'retry') "
                "OR recovered_at IS NOT NULL LIMIT 1"
            )
        )
        .first()
    ):
        raise RuntimeError(
            "cannot remove expiry and recipient binding safeguards with active or recovered deliveries"
        )
    op.drop_column("deliveries", "recovered_at")
    op.drop_column("deliveries", "failure_reason")
