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
    # A task can opt in before its first observation. Older clients reject
    # the new key even when no comparison has been saved yet.
    for table, column in (("monitor_tasks", "spec"), ("runs", "snapshot")):
        if op.get_bind().scalar(sa.text(
            f"SELECT 1 FROM {table}, "
            f"json_each(CASE WHEN json_valid({column}) THEN {column} END) j "
            "WHERE j.key = 'enrich_conditions' LIMIT 1"
        )):
            raise RuntimeError("cannot downgrade while tasks or runs use enrich_conditions")
    # Legacy sqlite3 transaction control does not BEGIN for DDL. Force a
    # transaction before dropping the column so a later 0009 guard rolls
    # back the whole downgrade, even on an ordinary engine.begin() connection.
    op.get_bind().exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    op.drop_column("price_observations", "offers")
