"""Store one bounded fare catalog per list observation, without backfilling summaries."""

from alembic import op
import sqlalchemy as sa

revision = "0014"
down_revision = "0013"


def upgrade():
    op.create_table(
        "fare_catalogs",
        sa.Column(
            "observation_id",
            sa.Text(),
            sa.ForeignKey("price_observations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("offer_count", sa.Integer(), nullable=False),
        sa.Column("truncated", sa.Boolean(), nullable=False),
        sa.Column("detail_bytes", sa.Integer(), nullable=False),
        sa.Column("pruned", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint(
            "typeof(offer_count) = 'integer' AND offer_count BETWEEN 0 AND 500"
        ),
        sa.CheckConstraint("truncated IN (0,1)"),
        sa.CheckConstraint(
            "typeof(detail_bytes) = 'integer' AND detail_bytes BETWEEN 0 AND 4194304"
        ),
        sa.CheckConstraint("pruned IN (0,1)"),
    )
    op.create_table(
        "fare_catalog_entries",
        sa.Column(
            "observation_id",
            sa.Text(),
            sa.ForeignKey("fare_catalogs.observation_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("price_minor", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("typeof(ordinal) = 'integer' AND ordinal BETWEEN 0 AND 499"),
        sa.CheckConstraint("typeof(price_minor) = 'integer' AND price_minor > 0"),
        sa.CheckConstraint("kind IN ('direct','connecting','stopover','unknown')"),
        sa.CheckConstraint(
            "typeof(payload) = 'blob' AND length(payload) BETWEEN 1 AND 8192"
        ),
    )
    op.create_index(
        "catalog_price",
        "fare_catalog_entries",
        ["observation_id", "price_minor", "ordinal"],
    )
    op.create_index(
        "catalog_kind_price",
        "fare_catalog_entries",
        ["observation_id", "kind", "price_minor", "ordinal"],
    )


def downgrade():
    conn = op.get_bind()
    # Start a writer transaction before checking either table, even under
    # sqlite3 legacy transaction control. Pruned headers are history too.
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    for table in ("fare_catalogs", "fare_catalog_entries"):
        if conn.exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1").first():
            raise RuntimeError("cannot downgrade while fare catalogs exist")
    op.drop_table("fare_catalog_entries")
    op.drop_table("fare_catalogs")
