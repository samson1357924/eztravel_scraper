"""Store display details of the route that supplied the selected fare."""

from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"


def upgrade():
    op.add_column("price_observations", sa.Column("flight", sa.LargeBinary()))


def downgrade():
    bind = op.get_bind()
    for table, column in (("monitor_tasks", "spec"), ("runs", "snapshot")):
        # Old versions cannot honour the filter. Never silently widen a task.
        if bind.execute(
            sa.text(
                f"SELECT 1 FROM {table} WHERE CASE WHEN json_valid({column}) "
                f"THEN json_extract({column}, '$.direct_only') END LIMIT 1"
            )
        ).first():
            raise RuntimeError("cannot downgrade while direct-only tasks or runs exist")
        bind.execute(
            sa.text(
                f"UPDATE {table} SET {column}=json_remove({column}, '$.direct_only') "
                f"WHERE CASE WHEN json_valid({column}) "
                f"THEN json_type({column}, '$.direct_only') END='false'"
            )
        )
    op.drop_column("price_observations", "flight")
