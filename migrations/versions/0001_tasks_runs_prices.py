"""Tasks runs prices."""

from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None


def upgrade():
    op.create_table(
        "monitor_tasks",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("next_run_at", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_monitor_tasks_next_run_at"),
        "monitor_tasks",
        ["next_run_at"],
        unique=False,
    )
    op.create_table(
        "worker_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("heartbeat_at", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "runs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("task_version", sa.Integer(), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("started_at", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.Text(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("completed", sa.Integer(), nullable=False),
        sa.Column("planned", sa.Integer(), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint("0 <= completed AND completed <= planned AND requests >= 0"),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["monitor_tasks.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "active_task",
        "runs",
        ["task_id"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index("queue", "runs", ["status", "created_at"], unique=False)
    op.create_index(
        "single_worker",
        "runs",
        ["status"],
        unique=True,
        sqlite_where=sa.text("status = 'running'"),
    )
    op.create_index("task_runs", "runs", ["task_id", "created_at"], unique=False)
    op.create_table(
        "price_observations",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("destination", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("departure_date", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("price_minor", sa.Integer(), nullable=True),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "(status = 'price' AND typeof(price_minor) = 'integer' AND price_minor > 0) OR (status <> 'price' AND price_minor IS NULL)"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["monitor_tasks.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "source", "departure_date"),
    )
    op.create_index(
        "latest_prices", "price_observations", ["task_id", "observed_at"], unique=False
    )
    op.create_index(
        "price_history",
        "price_observations",
        ["task_id", "departure_date", "observed_at"],
        unique=False,
    )


def downgrade():
    op.drop_index("price_history", table_name="price_observations")
    op.drop_index("latest_prices", table_name="price_observations")
    op.drop_table("price_observations")
    op.drop_index("task_runs", table_name="runs")
    op.drop_index(
        "single_worker", table_name="runs", sqlite_where=sa.text("status = 'running'")
    )
    op.drop_index("queue", table_name="runs")
    op.drop_index(
        "active_task",
        table_name="runs",
        sqlite_where=sa.text("status IN ('queued', 'running')"),
    )
    op.drop_table("runs")
    op.drop_table("worker_state")
    op.drop_index(op.f("ix_monitor_tasks_next_run_at"), table_name="monitor_tasks")
    op.drop_table("monitor_tasks")
