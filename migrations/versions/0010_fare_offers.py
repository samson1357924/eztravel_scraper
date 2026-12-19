"""Keep up to three structured quotes alongside each detail observation."""

from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"


def upgrade():
    op.add_column("price_observations", sa.Column("offers", sa.LargeBinary()))


def downgrade():
    if op.get_bind().scalar(sa.text(
        "SELECT 1 FROM price_observations WHERE offers IS NOT NULL LIMIT 1"
    )):
        raise RuntimeError("cannot downgrade while fare offers exist")
    # Legacy sqlite3 transaction control does not BEGIN for DDL. Force a
    # transaction before dropping the column so a later 0009 guard rolls
    # back the whole downgrade, even on an ordinary engine.begin() connection.
    op.get_bind().exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    op.drop_column("price_observations", "offers")
