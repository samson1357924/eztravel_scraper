"""Version the task, run and stored fare JSON contracts."""

from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade():
    # Missing policy retains the historical enrich_conditions semantics.
    pass


def downgrade():
    conn = op.get_bind()
    # Acquire the SQLite writer lock before checking compatibility.
    conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num WHERE 0")
    for table, column in (("monitor_tasks", "spec"), ("runs", "snapshot")):
        if conn.exec_driver_sql(
            f"SELECT 1 FROM {table}, json_each(CASE WHEN json_valid({column}) THEN {column} END) j "
            "WHERE j.key='enrichment' LIMIT 1"
        ).first():
            raise RuntimeError("cannot downgrade while tasks or runs use enrichment")

    # Legacy tasks can also acquire new evidence. Offers are UTF-8 JSON blobs.
    if conn.exec_driver_sql(
        "SELECT 1 FROM price_observations, json_tree(CASE WHEN json_valid(CAST(offers AS TEXT)) "
        "THEN CAST(offers AS TEXT) END) j "
        "WHERE j.key IN ('condition_status','baggage_evidence','penalties_status') LIMIT 1"
    ).first():
        raise RuntimeError("cannot downgrade while offers contain enrichment evidence")
