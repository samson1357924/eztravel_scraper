"""Wire models. Explicit output fields keep local settings off the wire."""

from datetime import UTC, date, timedelta
import re
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    SecretStr,
    field_validator,
    model_validator,
)

from .contracts import DetailDiagnostic, FareOffer, FareScope, FlightInfo, PromotionWindow, StopDetail, StopOrigin, TaskSpec, UpdateTaskSpec, iso_date

ChannelName = Literal["line", "telegram", "email"]
Source = Literal["Ct", "EzTravel"]
Mode = Literal["detail", "calendar"]


class ExpansionQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(gt=0, lt=2**63)
    run_id: str = Field(pattern="^[0-9a-f]{32}$")
    departure_date: date
    source: Source
    ordinal: int = Field(ge=0, lt=500)
    page: int = Field(ge=0, le=166)

    @field_validator("version", "ordinal", "page", mode="before")
    @classmethod
    def decimal_only(cls, value):
        if isinstance(value, str) and not (value.isascii() and value.isdecimal()):
            raise ValueError("expected decimal integer")
        return value

    @field_validator("departure_date", mode="before")
    @classmethod
    def parse_day(cls, value):
        return date.fromisoformat(iso_date(value)) if isinstance(value, str) else iso_date(value)


class ExpansionRequest(ExpansionQuery):
    model_config = ConfigDict(strict=True)


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(max_length=256)


class Session(BaseModel):
    csrf: str


class OK(BaseModel):
    ok: Literal[True]


class Error(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: Error


class CatalogPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1, le=2**53 - 1)
    days: int | None = Field(ge=1, le=3650)


class CatalogPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1, le=2**53 - 2)
    days: int | None = Field(ge=1, le=3650)


class CatalogCapacity(BaseModel):
    active_catalogs: int
    active_offers: int
    active_bytes: int
    pruned_catalogs: int
    summary_only_observations: int
    growth_bytes_per_day: float
    forecast_30d_bytes: int
    growth_basis_days: float | None
    db_bytes: int
    wal_bytes: int
    free_bytes: int


class CatalogRetention(BaseModel):
    policy: CatalogPolicy
    capacity: CatalogCapacity


class CatalogPreview(CatalogPolicy):
    cutoff: str | None
    eligible_catalogs: int
    eligible_offers: int
    eligible_bytes: int
    not_eligible_catalogs: int
    batch_token: str
    batch_catalogs: int
    batch_offers: int
    batch_bytes: int


class CatalogPrune(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1, le=2**53 - 1)
    cutoff: str = Field(max_length=32, pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?\+00:00$")
    batch_token: str = Field(pattern="^[a-f0-9]{64}$")
    confirm: Literal[True]

    @field_validator("confirm", mode="before")
    @classmethod
    def require_confirmation(cls, value):
        if value is not True:
            raise ValueError("explicit confirmation required")
        return value


class CatalogPruned(BaseModel):
    pruned_catalogs: int
    pruned_offers: int
    pruned_bytes: int


class BudgetPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0, le=2**53 - 1)
    daily_limit: int = Field(ge=1, le=100_000)
    warning_percent: int = Field(ge=1, le=100)
    reserve_percent: int = Field(ge=0, le=99)


class BudgetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0, le=2**53 - 1)
    daily_limit: int = Field(ge=1, le=100_000)
    warning_percent: int = Field(ge=1, le=100)
    reserve_percent: int = Field(ge=0, le=99)


class Health(BaseModel):
    heartbeat_at: AwareDatetime | None
    live_enabled: bool | None
    activity: (
        Literal["idle", "collecting", "evaluating", "testing", "warning", "delivering"]
        | None
    )
    heartbeat_timeout_seconds: int
    partial_warning_threshold: int | None
    running_id: str | None
    running_completed: int | None
    running_planned: int | None
    worker_status: Literal["offline", "idle", "busy"]
    pause_reasons: list[
        Literal[
            "ledger",
            "budget",
            "general_budget",
            "in_flight",
            "restriction",
            "cooldown",
            "state",
            "live_disabled",
        ]
    ]
    daily_remaining: int | None
    daily_demand: int | None
    daily_demand_at: AwareDatetime
    task_daily_demand: int | None
    demand_task_version: int | None
    daily_base_demand: int | None
    daily_retry_demand: int | None
    daily_always_demand: int | None
    daily_notify_demand: int | None
    daily_manual_demand: int | None
    max_partial_streak: int
    latest_completed: int
    latest_planned: int
    latest_cache_hits_estimate: int
    pending_deliveries: int
    pending_evaluations: int
    oldest_queued_at: AwareDatetime | None
    oldest_delivery_at: AwareDatetime | None
    oldest_evaluation_at: AwareDatetime | None
    queue_depth: int
    next_run_at: AwareDatetime | None
    last_success_at: AwareDatetime | None
    last_failure_at: AwareDatetime | None
    daily_used: int | None
    daily_limit: int | None
    general_limit: int | None
    daily_warning_percent: int | None
    reserve_percent: int | None
    general_remaining: int | None
    notification_remaining: int | None
    blocked: bool
    detail_in_flight: bool
    cooldown_until: AwareDatetime | None


class EnrichmentJob(BaseModel):
    task_id: str
    run_id: str
    departure_date: date
    version: int
    created_at: AwareDatetime
    updated_at: AwareDatetime
    status: Literal["queued", "running", "complete", "partial", "unavailable", "failed"]
    requests: int | None = Field(ge=0, le=6)


class NotificationSimulationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(strict=True, gt=0, lt=2**63)
    spec: TaskSpec
    start: AwareDatetime
    end: AwareDatetime

    @field_validator("start", "end", mode="before")
    @classmethod
    def iso_timestamp(cls, value):
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:[.][0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-5][0-9])", value
        ):
            raise ValueError("expected an ISO timestamp with UTC offset")
        return value

    @model_validator(mode="after")
    def check_interval(self):
        try:
            span = self.end.astimezone(UTC) - self.start.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("timestamp outside UTC range") from exc
        if not timedelta(0) < span <= timedelta(days=366):
            raise ValueError("simulation must cover more than zero and at most 366 days")
        return self


MAX_SAFE_INTEGER = 2**53 - 1


def _wire_amount(
    value: int,
) -> (
    Annotated[int, Field(gt=0, le=MAX_SAFE_INTEGER)]
    | Annotated[str, Field(pattern=r"^[1-9][0-9]{15,18}$")]
):
    """Keep SQLite integers exact when a browser decodes JSON."""
    return str(value) if value > MAX_SAFE_INTEGER else value


MoneyMinor = Annotated[
    int,
    Field(strict=True, gt=0, lt=2**63),
    PlainSerializer(_wire_amount, when_used="json"),
]


class NotificationSimulationRow(BaseModel):
    run_id: str
    finished_at: AwareDatetime
    source: Source | None
    departure_date: date | None
    price_minor: MoneyMinor | None
    baseline_minor: MoneyMinor | None
    comparison_minor: MoneyMinor | None = None
    hits: list[str]
    reasons: list[str]
    suppressed: list[str]


class NotificationSimulation(BaseModel):
    run_count: int = Field(ge=0, le=100)
    hit_count: int = Field(ge=0, le=500)
    truncated: bool
    rows: list[NotificationSimulationRow] = Field(max_length=500)


class PromotionPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: UpdateTaskSpec
    task_id: str | None = Field(default=None, min_length=1)
    version: int | None = Field(default=None, strict=True, gt=0)

    @model_validator(mode="after")
    def paired(self):
        if (self.task_id is None) != (self.version is None):
            raise ValueError("task_id and version must be supplied together")
        if self.task_id is None:
            TaskSpec.model_validate(self.spec)
        return self


class PromotionPreview(BaseModel):
    status: Literal["none", "manual", "disabled", "expired", "scheduled", "active", "ended", "outside"]
    at: AwareDatetime
    next_run_at: AwareDatetime | None
    normal_interval_minutes: int
    effective_interval_minutes: int
    window: PromotionWindow | None
    daily_remaining: int | None
    general_remaining: int | None
    budget_applicable: bool
    today_demand: int | None
    today_notify_demand: int | None
    today_manual_demand: int | None
    additional_demand: int
    additional_notify_demand: int
    additional_manual_demand: int
    overlap_count: int | None


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: UpdateTaskSpec
    version: int = Field(strict=True, gt=0)
    expected_next_run_at: AwareDatetime | None = None


class TaskSnapshot(TaskSpec):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    # Responses always expose the effective setting, even for older snapshots.
    retain_connecting: bool = Field(default=False, strict=True)
    connecting_only: bool = Field(default=False, strict=True)
    retry_timeouts: bool = Field(default=False, strict=True)
    enrich_conditions: bool = Field(default=False, strict=True)
    notify_baggage: bool = Field(default=False, strict=True)
    telegram_offer_count: int = Field(default=3, strict=True, ge=1, le=10)
    schedule_jitter_enabled: bool = Field(default=False, strict=True)
    schedule_jitter_ratio: float = Field(default=0.025, ge=0, le=0.25, strict=True, allow_inf_nan=False)
    schedule_jitter_max_seconds: float = Field(default=120, ge=0, le=3600, strict=True, allow_inf_nan=False)
    request_jitter_enabled: bool = Field(default=False, strict=True)
    request_delay_min_seconds: float = Field(default=1, ge=1, le=60, strict=True, allow_inf_nan=False)
    request_delay_max_seconds: float = Field(default=1.5, ge=1, le=60, strict=True, allow_inf_nan=False)


class Task(BaseModel):
    id: str
    version: int
    spec: TaskSnapshot
    custom_source_lock: bool = Field(default_factory=bool, exclude_if=lambda v: not v)
    flight_filter_lock: Literal["active", "history", "paired"] | None
    next_run_at: AwareDatetime | None
    initial_due_at: AwareDatetime | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    deleted: bool


RunStatus = Literal[
    "queued",
    "running",
    "succeeded",
    "empty",
    "partial",
    "scope_gap",
    "failed",
    "cancelled",
    "interrupted",
    "config_error",
]


class TaskListItem(Task):
    latest_status: RunStatus | None


class Run(BaseModel):
    id: str
    task_id: str
    task_version: int
    snapshot: TaskSnapshot
    trigger: Literal["manual", "scheduled", "cli"]
    status: RunStatus
    stop_origin: StopOrigin | None = None
    stop_detail: StopDetail | None = None
    stop_source: Source | None = None
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    cancel_requested: bool
    completed: int
    planned: int
    requests: int
    error: (
        Literal["budget", "timeout", "rate_limited", "provider", "config", "internal"]
        | None
    )




class Observation(BaseModel):
    task_id: str
    origin: str
    destination: str
    source: Source
    mode: Mode
    departure_date: date
    observed_at: AwareDatetime
    verified: bool
    currency: Literal["TWD"]


class RankedOffer(FareOffer):
    model_config = ConfigDict(strict=False)
    price_minor: MoneyMinor
    change_fee_minor: MoneyMinor | None = None
    observed_at: AwareDatetime


CatalogKind = Literal["direct", "connecting", "stopover", "unknown"]


class CatalogOffer(RankedOffer):
    ordinal: int = Field(ge=0, lt=500)
    kind: CatalogKind


class CatalogSource(BaseModel):
    """Coverage of the stored list before filtering, independent of alert eligibility."""

    source: Source
    status: Literal["full", "partial", "truncated", "summary_only", "pruned", "missing"]
    observed_at: AwareDatetime | None
    offer_count: int | None = Field(ge=0, le=500)
    truncated: bool


class FareCatalogPage(BaseModel):
    task_id: str
    run_id: str
    departure_date: date
    sources: list[CatalogSource]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    offset: int = Field(ge=0)
    offers: list[CatalogOffer] = Field(max_length=100)
    snapshot: str


class ScopeSummary(BaseModel):
    scope: FareScope
    first_at: AwareDatetime | None
    total: int
    complete: int
    comparable: int


class FareScopes(BaseModel):
    start_date: date
    end_date: date
    current: FareScope
    retained_history: bool
    pending: bool
    report_pending: bool
    scopes: list[ScopeSummary]


class OfferComparison(BaseModel):
    """Catalog flags describe the entire run and day, independently of history filters."""

    catalog_available: bool | None = None
    catalog_summary_only: bool | None = None
    catalog_cached: bool | None = Field(
        default=None, description="Any cached source. Null if no cache hit is known but evidence is incomplete."
    )
    catalog_current_version: bool | None = None
    task_id: str
    run_id: str
    departure_date: date
    direct_only: bool
    sources: list[Source]
    received_sources: list[Source]
    source_status: dict[Source, Literal[
        "complete", "incomplete", "scope_gap", "unavailable", "unknown", "no_details",
    ]]
    candidates: list[RankedOffer] = Field(max_length=6)
    covered_sources: list[Source]
    complete: bool
    offers: list[RankedOffer] = Field(max_length=3)


class PriceObservation(Observation):
    diagnostic: DetailDiagnostic | None = None
    flight: FlightInfo | None = None
    id: str
    run_id: str
    status: Literal[
        "price",
        "sold_out",
        "scope_gap",
        "blank",
        "not_loaded",
        "missing",
        "error",
        "stale",
        "unknown",
    ]
    complete: bool
    price_minor: MoneyMinor | None

    @model_validator(mode="after")
    def check_diagnostic(self):
        if self.diagnostic is not None:
            self.diagnostic = self.diagnostic.for_observation(self.status, self.complete)
        return self


class Price(PriceObservation):
    summary_offer: RankedOffer | None = None
    catalog_status: Literal["available", "pruned", "summary_only"] | None = None
    offer_comparison_available: bool = False
    run_status: RunStatus
    comparison_eligible: bool


class CalendarRow(PriceObservation):
    low_minor: MoneyMinor | None


class CalendarWindow(BaseModel):
    first_month: date
    observed_at: AwareDatetime
    valid_until: AwareDatetime


class CalendarStatus(BaseModel):
    source: Literal["EzTravel"]
    checked_at: AwareDatetime
    last_success_at: AwareDatetime | None
    total_days: int
    fresh_days: int
    stale_days: int
    missing_dates: list[date]
    windows: list[CalendarWindow]
    skipped_files: int
    http_requests: Literal[0]
    source_requests: None


class DeliveryRecovery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirm: Literal[True]

    @field_validator("confirm", mode="before")
    @classmethod
    def explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("confirmation required")
        return value


class Delivery(BaseModel):
    id: str
    event_id: str
    channel: ChannelName | None
    status: Literal["pending", "sent", "failed", "retry"]
    attempts: int
    failure_reason: Literal["expired", "recipient_changed", "exhausted"] | None
    recovered_at: AwareDatetime | None
    next_attempt_at: AwareDatetime | None
    updated_at: AwareDatetime | None


class EventPayload(Observation):
    version: int
    task_version: int
    generation: int
    price_minor: MoneyMinor
    baseline_minor: MoneyMinor | None
    summary_date: date | None = None
    summary_count: int | None = None
    reasons: list[
        Literal[
            "target",
            "history_low",
            "relative_drop",
            "rearm",
            "first",
            "range_lowest",
            "summary",
        ]
    ]


class Event(BaseModel):
    id: str
    task_id: str
    run_id: str
    created_at: AwareDatetime | None
    dedupe_key: str
    rule: str
    payload: EventPayload | None
    deliveries: list[Delivery]


class Channel(BaseModel):
    channel: ChannelName
    configured: bool
    enabled: bool
    test: Literal["pending", "sending", "sent", "failed"] | None


class ChannelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    values: dict[str, Annotated[SecretStr, Field(max_length=2048)]] | None = None


class ReliabilityRate(BaseModel):
    numerator: int
    denominator: int
    rate: float | None


class SourceReliability(BaseModel):
    source: Source
    observations: int
    fresh: int
    cached: int
    unknown: int
    attempts: int
    price: int
    sold_out: int
    scope_gaps: int
    incomplete: int
    errors: int
    first_success: ReliabilityRate
    final_success: ReliabilityRate
    first_timeout: ReliabilityRate
    first_timeout_unknown_type: int
    connect_timeout: ReliabilityRate
    read_timeout: ReliabilityRate
    retry_recovery: ReliabilityRate = Field(description=(
        "Successful retries divided by retries with a recorded observation. "
        "Retries stopped before persistence are excluded and may inflate this rate."
    ))
    duration_samples: int
    average_duration_ms: float | None


class ReliabilityRuns(BaseModel):
    total: int
    active: int = Field(description="Queued or running detail runs, including any partial observations.")
    cancelled: int
    budget: int
    rate_limited: int
    timeout: int
    other_stops: int
    unknown: int


class Reliability(BaseModel):
    start: AwareDatetime
    end: AwareDatetime
    runs: ReliabilityRuns
    scopes: list[FareScope] = Field(description=(
        "Distinct run snapshot scopes after the time, retry_timeouts and scope filters, "
        "before the source and departure_date filters."
    ))
    sources: list[SourceReliability]
