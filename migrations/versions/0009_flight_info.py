"""Store display details of the route that supplied the selected fare."""

from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"


def upgrade():
    op.add_column("price_observations", sa.Column("flight", sa.LargeBinary()))


def downgrade():
    bind = op.get_bind()
    if bind.execute(
        sa.text("SELECT 1 FROM price_observations WHERE flight IS NOT NULL LIMIT 1")
    ).first():
        raise RuntimeError("cannot downgrade without losing flight information")
    fields = (("monitor_tasks", "spec"), ("runs", "snapshot"))
    # Older clients reject even default-valued extra keys. Check both tables
    # before rewriting anything so active options can never be lost.
    for table, column in fields:
        unsupported = bind.execute(
            sa.text(
                f"SELECT j.key FROM {table}, "
                f"json_each(CASE WHEN json_valid({column}) THEN {column} END) j "
                "WHERE (j.key IN ('direct_only', 'best_fare', 'observe') "
                "AND j.type != 'false') OR (j.key IN ('observe_until', 'pair_with') "
                "AND j.type != 'null') ORDER BY j.key = 'direct_only' DESC LIMIT 1"
            )
        ).scalar()
        if unsupported == "direct_only":
            raise RuntimeError("cannot downgrade while direct-only tasks or runs exist")
        if unsupported:
            raise RuntimeError(f"cannot downgrade while tasks or runs use {unsupported}")
    for table, column in fields:
        bind.execute(
            sa.text(
                f"UPDATE {table} SET {column}=json_remove({column}, '$.direct_only', "
                "'$.best_fare', '$.observe', '$.observe_until', '$.pair_with') "
                f"WHERE json_valid({column})"
            )
        )
    op.drop_column("price_observations", "flight")
