"""Persist the opt-in catalog retention policy."""

from alembic import op
import sqlalchemy as sa

revision = "0015"
down_revision = "0014"


def upgrade():
    # Keep 0014 catalogs untouched. Their summaries may already be enriched.
    op.add_column("fare_catalogs", sa.Column("summary_proof", sa.Text()))
    op.create_table(
        "catalog_policy",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("days", sa.Integer),
        sa.CheckConstraint("id = 1"),
        sa.CheckConstraint(
            "typeof(version) = 'integer' AND version BETWEEN 1 AND 9007199254740991"
        ),
        sa.CheckConstraint(
            "days IS NULL OR (typeof(days) = 'integer' AND days BETWEEN 1 AND 3650)"
        ),
    )
    op.execute("INSERT INTO catalog_policy (id, version, days) VALUES (1, 1, NULL)")


def downgrade():
    conn = op.get_bind()
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    if conn.exec_driver_sql(
        "SELECT id, version, days FROM catalog_policy LIMIT 2"
    ).all() != [(1, 1, None)]:
        raise RuntimeError("cannot downgrade with customized or invalid catalog policy")
    if conn.exec_driver_sql(
        "SELECT 1 FROM fare_catalogs WHERE summary_proof IS NOT NULL LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while fare catalogs have summary evidence")
    op.drop_column("fare_catalogs", "summary_proof")
    op.drop_table("catalog_policy")
