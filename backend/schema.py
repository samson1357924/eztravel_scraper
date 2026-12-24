"""SQLAlchemy Core tables for the single-host monitor."""

import json

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    TypeDecorator,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    text,
)

from .contracts import DetailDiagnostic, FlightInfo, validate_offers


class _DiagnosticData(TypeDecorator):
    """Corrupt optional diagnostics must not hide a valid observation."""

    impl = LargeBinary
    cache_ok = True

    # A response can carry three bounded scope summaries. Legacy request
    # facts retain the smaller limit even on reads from untrusted backups.
    def process_bind_param(self, value, dialect):
        if value is not None:
            facts = DetailDiagnostic.model_validate(value)
            encoded = facts.model_dump_json(exclude_none=True).encode()
            if len(encoded) > (2048 if facts.coverage else 512):
                raise ValueError("diagnostic too large")
            return encoded

    def process_result_value(self, value, dialect):
        if not isinstance(value, bytes) or len(value) > 2048:
            return None
        try:
            facts = DetailDiagnostic.model_validate_json(value)
            if len(value) > 512 and not facts.coverage:
                return None
            return facts.model_dump(mode="json", exclude_none=True)
        except (ValueError, TypeError, OverflowError):
            return None


class _FlightData(TypeDecorator):
    """Bad optional labels should never block an otherwise valid fare."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None:
            return (
                FlightInfo.model_validate(value)
                .model_dump_json(exclude_none=True)
                .encode()
            )

    def process_result_value(self, value, dialect):
        if value is not None:
            try:
                return FlightInfo.model_validate_json(value).model_dump(
                    exclude_none=True
                ) or None
            except (ValueError, TypeError):
                return None


_MAX_OFFER_BYTES = 32768


class _OfferData(TypeDecorator):
    """Keep malformed optional comparisons from hiding the observation itself."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None:
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
            if len(raw) > _MAX_OFFER_BYTES:
                raise ValueError("oversized offer data")
            return raw

    def process_result_value(self, value, dialect):
        if not isinstance(value, bytes) or len(value) > _MAX_OFFER_BYTES:
            return None
        try:
            rows = json.loads(value)
            return validate_offers(rows, rows[0]["source"], rows[0]["price_minor"])
        except (ValueError, TypeError, IndexError, KeyError, RecursionError):
            return None


metadata = MetaData()

monitor_tasks = Table(
    "monitor_tasks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("spec", JSON, nullable=False),
    Column("next_run_at", Text, index=True),
    Column("normal_due_at", Text),
    Column("initial_due_at", Text),
    Column("schedule_retired", Boolean, nullable=False, server_default="0"),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("scope_changed_at", Text),
    Column("initial_scope", Text),
    Column("deleted", Boolean, nullable=False, default=False),
)

runs = Table(
    "runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("task_id", ForeignKey("monitor_tasks.id"), nullable=False),
    Column("task_version", Integer, nullable=False),
    Column("snapshot", JSON, nullable=False),
    Column("status", Text, nullable=False),
    Column("trigger", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("started_at", Text),
    Column("finished_at", Text),
    Column("cancel_requested", Boolean, nullable=False, default=False),
    Column("completed", Integer, nullable=False, default=0),
    Column("planned", Integer, nullable=False, default=0),
    Column("requests", Integer, nullable=False, default=0),
    Column("error", Text),
    Column("stop_detail", Text),
    Column("promotion_normal_due_at", Text),
    Column("promotion_schedule_version", Integer),
    Column("stop_source", Text),
    Column("stop_origin", Text),
    CheckConstraint("0 <= completed AND completed <= planned AND requests >= 0"),
    Index("task_runs", "task_id", "created_at"),
    Index("task_version_runs", "task_id", "task_version"),
    Index("queue", "status", "created_at"),
    Index(
        "active_task",
        "task_id",
        unique=True,
        sqlite_where=text("status IN ('queued', 'running')"),
    ),
    Index(
        "single_worker", "status", unique=True, sqlite_where=text("status = 'running'")
    ),
)

price_observations = Table(
    "price_observations",
    metadata,
    Column("id", Text, primary_key=True),
    Column("run_id", ForeignKey("runs.id"), nullable=False),
    Column("task_id", ForeignKey("monitor_tasks.id"), nullable=False),
    Column("origin", Text, nullable=False),
    Column("destination", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("mode", Text, nullable=False),
    Column("departure_date", Text, nullable=False),
    Column("observed_at", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("complete", Boolean, nullable=False),
    Column("verified", Boolean, nullable=False),
    Column("price_minor", Integer),
    Column("flight", _FlightData()),
    Column("offers", _OfferData()),
    Column("diagnostic", _DiagnosticData()),
    Column("currency", Text, nullable=False),
    CheckConstraint(
        "(status = 'price' AND typeof(price_minor) = 'integer' AND price_minor > 0) OR "
        "(status <> 'price' AND price_minor IS NULL)"
    ),
    Column("scope", Text, nullable=False, server_default="all"),
    Column("selected", Boolean, nullable=False, server_default=text("1")),
    CheckConstraint("scope IN ('all','direct','connecting','unknown')"),
    CheckConstraint("selected IN (0,1)"),
    UniqueConstraint("run_id", "source", "departure_date", "scope"),
    Index("selected_price", "run_id", "source", "departure_date",
          unique=True, sqlite_where=text("selected = 1")),
    Index("price_history", "task_id", "departure_date", "observed_at"),
    Index("latest_prices", "task_id", "observed_at"),
)

fare_catalogs = Table(
    "fare_catalogs",
    metadata,
    Column(
        "observation_id", Text,
        ForeignKey("price_observations.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("offer_count", Integer, nullable=False),
    Column("truncated", Boolean, nullable=False),
    Column("detail_bytes", Integer, nullable=False),
    Column("pruned", Boolean, nullable=False, server_default=text("0")),
    Column("summary_proof", Text),
    CheckConstraint("typeof(offer_count) = 'integer' AND offer_count BETWEEN 0 AND 500"),
    CheckConstraint("truncated IN (0,1)"),
    CheckConstraint("typeof(detail_bytes) = 'integer' AND detail_bytes BETWEEN 0 AND 4194304"),
    CheckConstraint("pruned IN (0,1)"),
)

fare_catalog_entries = Table(
    "fare_catalog_entries",
    metadata,
    Column(
        "observation_id", Text,
        ForeignKey("fare_catalogs.observation_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("ordinal", Integer, primary_key=True),
    Column("price_minor", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("payload", LargeBinary, nullable=False),
    CheckConstraint("typeof(ordinal) = 'integer' AND ordinal BETWEEN 0 AND 499"),
    CheckConstraint("typeof(price_minor) = 'integer' AND price_minor > 0"),
    CheckConstraint("kind IN ('direct','connecting','stopover','unknown')"),
    CheckConstraint("typeof(payload) = 'blob' AND length(payload) BETWEEN 1 AND 8192"),
    Index("catalog_price", "observation_id", "price_minor", "ordinal"),
    Index("catalog_kind_price", "observation_id", "kind", "price_minor", "ordinal"),
)

worker_state = Table(
    "worker_state",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("heartbeat_at", Text, nullable=False),
    Column("live_enabled", Boolean),
    Column("activity", Text),
    Column("partial_warning_threshold", Integer),
)

notification_events = Table(
    "notification_events",
    metadata,
    Column("id", Text, primary_key=True),
    Column("task_id", ForeignKey("monitor_tasks.id"), nullable=False),
    Column("run_id", ForeignKey("runs.id"), nullable=False),
    Column("rule", Text, nullable=False),
    Column("dedupe_key", Text, unique=True, nullable=False),
    Column("payload", JSON, nullable=False),
    Column("created_at", Text, nullable=False),
    Index("task_events", "task_id", "created_at"),
)

deliveries = Table(
    "deliveries",
    metadata,
    Column("id", Text, primary_key=True),
    Column("event_id", ForeignKey("notification_events.id"), nullable=False),
    Column("channel", Text, nullable=False),
    Column("channel_revision", Text),
    Column("failure_reason", Text),
    Column("recovered_at", Text),
    Column("status", Text, nullable=False),
    Column("attempts", Integer, nullable=False, default=0),
    Column("next_attempt_at", Text),
    Column("updated_at", Text, nullable=False),
    UniqueConstraint("event_id", "channel"),
    Index("pending_deliveries", "status", "next_attempt_at"),
)

legacy_baselines = Table(
    "legacy_baselines",
    metadata,
    Column("task_id", ForeignKey("monitor_tasks.id"), primary_key=True),
    Column("origin", Text, primary_key=True),
    Column("destination", Text, primary_key=True),
    Column("source", Text, primary_key=True),
    Column("departure_date", Text, primary_key=True),
    Column("price_minor", Integer, nullable=False),
    Column("imported_at", Text, nullable=False),
    Column("source_confirmed", Boolean, nullable=False, server_default=text("0")),
    CheckConstraint("typeof(price_minor) = 'integer' AND price_minor > 0"),
)

pending_evaluations = Table(
    "pending_evaluations",
    metadata,
    Column("run_id", ForeignKey("runs.id"), primary_key=True),
)

detail_progress = Table(
    "detail_progress",
    metadata,
    Column("task_id", ForeignKey("monitor_tasks.id"), primary_key=True),
    Column("task_version", Integer, nullable=False),
    Column("next_pair", Integer, nullable=False),
    CheckConstraint(
        "typeof(task_version) = 'integer' AND task_version > 0 AND typeof(next_pair) = 'integer' AND next_pair >= 0",
        name="ck_detail_progress_bounds",
    ),
)

catalog_policy = Table(
    'catalog_policy', metadata,
    Column('id', Integer, primary_key=True),
    Column('version', Integer, nullable=False),
    Column('days', Integer),
    CheckConstraint('id = 1'),
    CheckConstraint("typeof(version) = 'integer' AND version BETWEEN 1 AND 9007199254740991"),
    CheckConstraint("days IS NULL OR (typeof(days) = 'integer' AND days BETWEEN 1 AND 3650)"),
)
