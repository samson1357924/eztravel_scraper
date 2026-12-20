"""Store bounded diagnostics with each detail observation."""

from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"


def upgrade():
    op.add_column("price_observations", sa.Column("diagnostic", sa.LargeBinary()))


def downgrade():
    bind = op.get_bind()
    if bind.scalar(sa.text(
        "SELECT 1 FROM price_observations WHERE diagnostic IS NOT NULL LIMIT 1"
    )):
        raise RuntimeError("cannot downgrade while detail diagnostics exist")
    # A task or queued snapshot may opt in before any diagnostics exist.
    for table, column in (("monitor_tasks", "spec"), ("runs", "snapshot")):
        if bind.scalar(sa.text(
            f"SELECT 1 FROM {table}, "
            f"json_each(CASE WHEN json_valid({column}) THEN {column} END) j "
            "WHERE j.key = 'retry_timeouts' LIMIT 1"
        )):
            raise RuntimeError("cannot downgrade while tasks or runs use retry_timeouts")
    # Ensure even a later downgrade guard rolls back this DDL on sqlite3.
    bind.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    op.drop_column("price_observations", "diagnostic")
