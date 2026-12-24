"""Immutable task configuration shared by API, store and worker."""

from datetime import UTC, date, datetime, timedelta
import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .rules import RuleOptions


def iso_date(value):
    """Reject datetime objects and implicit epoch conversions at data boundaries."""
    if type(value) is date or (
        isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
    ):
        return value
    raise ValueError("date must be YYYY-MM-DD")


FareScope = Literal["all", "direct", "connecting"]
CoverageIssue = Literal[
    "endpoint", "city_airport", "airport_change", "time", "segments",
    "price", "currency", "truncated", "empty", "scope_gap",
]
CoverageCount = Annotated[int, Field(ge=0, le=2147483647)]


class ScopeCoverage(BaseModel):
    """Counts before ranking. A routing may have several bad offers or none."""

    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    routes: CoverageCount
    offers: CoverageCount
    affected_routes: CoverageCount
    affected_offers: CoverageCount
    issues: dict[CoverageIssue, Annotated[int, Field(ge=1, le=2147483647)]] = Field(max_length=10)

    @property
    def blocked(self):
        return bool(self.issues.keys() - {"empty", "scope_gap"})

    @model_validator(mode="after")
    def check_counts(self):
        if (
            self.affected_routes > self.routes or self.affected_offers > self.offers
            or (self.offers and not self.routes)
            or (self.affected_offers and not self.affected_routes)
            or bool(self.affected_routes) != bool(self.issues.keys() - {"truncated", "empty", "scope_gap"})
            or any(self.issues.get(key, 1) != 1 for key in ("truncated", "empty", "scope_gap"))
            or ("empty" in self.issues and self.routes)
            or ("scope_gap" in self.issues and (self.blocked or self.offers))
        ):
            raise ValueError("invalid coverage counts")
        return self


StopOrigin = Literal["response", "local_guard"]
StopDetail = Literal[
    "http_401", "http_403", "access_page", "http_429", "http_503", "cooldown", "detail_in_flight", "blocked"
]


class DetailDiagnostic(BaseModel):
    """Allow only bounded, structured facts about the original list request."""

    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    parse_issue: Literal["json", "body", "head", "code", "data", "routings"] | None = Field(
        default=None, exclude_if=lambda v: v is None,
    )
    cached: bool
    coverage: dict[FareScope, ScopeCoverage] | None = Field(
        default=None, min_length=3, max_length=3, exclude_if=lambda v: v is None,
    )
    retry_count: int = Field(default_factory=int, ge=0, le=1, exclude_if=lambda v: v == 0)
    reason: Literal[
        "connect_timeout", "read_timeout", "network_error", "http_error",
        "invalid_response", "unknown",
    ] | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    duration_ms: int | None = Field(default=None, ge=0, le=2147483647)
    cache_expires_at: AwareDatetime | None = None

    @field_validator("coverage")
    @classmethod
    def validate_coverage(cls, value):
        if value is None:
            return None
        overall = value["all"]
        unclassified = {"endpoint", "city_airport", "airport_change", "time", "segments"}
        global_issues = unclassified | {"truncated", "empty"}
        for key in ("direct", "connecting"):
            scope = value[key]
            if (
                scope.routes > overall.routes or scope.offers > overall.offers
                or scope.affected_routes > overall.affected_routes
                or scope.affected_offers > overall.affected_offers
                or any(scope.issues.get(k) != overall.issues.get(k) for k in global_issues)
                or any(scope.issues.get(k, 0) > overall.issues.get(k, 0) for k in ("price", "currency"))
            ):
                raise ValueError("inconsistent coverage across scopes")
        if unclassified.isdisjoint(overall.issues):
            # Only unknown routes overlap the two narrower scopes. Without
            # them, every remaining count must describe a possible stopover.
            direct, connecting = value["direct"], value["connecting"]
            issues = {
                k: overall.issues.get(k, 0) - direct.issues.get(k, 0) - connecting.issues.get(k, 0)
                for k in ("price", "currency")
            }
            stopovers = ScopeCoverage(
                issues={k: n for k, n in issues.items() if n},
                **{
                    name: getattr(overall, name) - getattr(direct, name) - getattr(connecting, name)
                    for name in ("routes", "offers", "affected_routes", "affected_offers")
                },
            )
            for scope in (direct, connecting, stopovers):
                # Each damaged quote has one reason. A route with no
                # quotes contributes one price issue but no damaged quote.
                bad_currency = scope.issues.get("currency", 0)
                empty = scope.issues.get("price", 0) + bad_currency - scope.affected_offers
                if (
                    bad_currency > scope.affected_offers
                    or not 0 <= empty <= scope.affected_routes
                    or scope.affected_routes - empty > scope.affected_offers
                    or (scope.affected_routes == empty and scope.affected_offers)
                    or scope.routes - scope.affected_routes > scope.offers - scope.affected_offers
                    or (scope.routes == empty and scope.offers)
                ):
                    raise ValueError("inconsistent classified totals")
        return value

    def for_observation(self, status, complete):
        """Discard contradictory request facts without hiding a usable quote."""
        code = self.http_status
        non_success = code is not None and not 200 <= code < 300
        if (
            (self.parse_issue is not None and (status != "error" or self.reason != "invalid_response"))
            or (self.reason == "connect_timeout" and code is not None)
            or (status != "error" and non_success)
            or (status != "error" and self.reason is not None
                and (complete or status == "scope_gap" or self.reason != "invalid_response"))
            or (code is not None and self.reason is not None
                and non_success != (self.reason == "http_error"))
        ):
            return DetailDiagnostic(cached=self.cached, cache_expires_at=self.cache_expires_at)
        return self

    @field_validator("cache_expires_at", mode="before")
    @classmethod
    def parse_expiry(cls, value):
        if isinstance(value, str):
            if not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                r"(?:[.][0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value,
            ):
                raise ValueError("invalid cache expiry")
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value


class FlightInfo(BaseModel):
    """Optional display labels for the selected fare, never search inputs."""

    model_config = ConfigDict(extra="forbid", strict=True, str_max_length=64)

    airline: str | None = None
    flight_number: str | None = None
    departure: str | None = None
    arrival: str | None = None

    @field_validator("*")
    @classmethod
    def printable(cls, value):
        if value is not None and (not value.strip() or not value.isprintable()):
            raise ValueError("invalid flight label")
        return value


Passenger = Literal["adult", "child", "infant"]
Allowance = Annotated[str, Field(pattern=r"^(?:無|[1-9][0-9]?(?:件|KG)(?:每件[1-9][0-9]?KG)?)$")]
_FEE = r"(?:免費|(?:TWD|USD|JPY|HKD|EUR|CNY|GBP|SGD|AUD)[0-9]{1,9}(?:[.][0-9]{1,2})?起?)"
FareFee = Annotated[str, Field(pattern=f"^{_FEE}$")]
PENALTY_PERIOD = (
    r"^(?:航班|班機)?(?:起飛|出發)(?:前|後)"
    r"(?:[0-9]{1,4}(?:小時|天|分鐘)(?:內|外|以外|以上|之前|或之前)?)?$"
)


class Baggage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    segment: int = Field(ge=0, le=99)
    sequence: int | None = Field(default=None, ge=0, le=99)
    passenger: Passenger
    check_in: Allowance | None = None
    carry_on: Allowance | None = None
    personal: Allowance | None = None
    combined_kg: int | None = Field(default=None, ge=1, le=99)


class Penalty(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["refund", "change", "service"]
    usage: str | None = Field(default=None, pattern=r"^(?:機票|客票|全程)?(?:完全未使用|全部未使用|部分使用|已使用|未使用)$")
    passenger: Passenger | None = None
    period: str | None = Field(default=None, pattern=PENALTY_PERIOD)
    allowed: bool | None = None
    fee: str | None = Field(default=None, pattern=f"^{_FEE}(?:/人)?$")
    service_for: Literal["change", "refund"] | None = None
    restriction: Literal["不可退票及退稅", "不可改期", "不可退票"] | None = None


LocationCode = Annotated[str, Field(pattern=r"^[A-Z]{3,4}$")]
LocalTime = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[+-][0-9]{2}:[0-9]{2})?$")]


class ItineraryLeg(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    departure_city: LocationCode
    departure_airport: LocationCode
    arrival_city: LocationCode
    arrival_airport: LocationCode
    airline: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,3}$")
    flight_number: str | None = Field(default=None, pattern=r"^(?:[A-Z0-9]{2,3})?[0-9]{1,4}[A-Z]?$")
    departure: LocalTime
    arrival: LocalTime
    stop_count: int = Field(ge=0, le=8)
    transfer_minutes: int | None = Field(default=None, ge=1, le=4320)

    @model_validator(mode="after")
    def check_leg(self):
        from scraper import _DIRECT_CITY_AIRPORTS

        for city, airport in (
            (self.departure_city, self.departure_airport),
            (self.arrival_city, self.arrival_airport),
        ):
            if city == "TPE" and airport not in ("TPE", "TSA"):
                raise ValueError("inconsistent Taipei airport")
            if city in _DIRECT_CITY_AIRPORTS and airport not in _DIRECT_CITY_AIRPORTS[city]:
                raise ValueError("inconsistent itinerary city and airport")
        start, end = datetime.fromisoformat(self.departure), datetime.fromisoformat(self.arrival)
        if (
            self.departure_airport == self.arrival_airport
            or start.isoformat() != self.departure or end.isoformat() != self.arrival
            or (start.tzinfo is None) != (end.tzinfo is None)
            # Allow a date-line crossing only within the civil offset range.
            or not timedelta(hours=-26 if start.tzinfo is None else 0) < end - start <= timedelta(hours=96)
        ):
            raise ValueError("inconsistent itinerary leg")
        return self


class Itinerary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    kind: Literal["direct", "connecting", "stopover", "unknown"]
    legs: list[ItineraryLeg] = Field(max_length=4)

    @model_validator(mode="after")
    def check_connections(self):
        from scraper import _itinerary_chronological

        if not self.legs:
            if self.kind != "unknown":
                raise ValueError("missing itinerary legs")
            return self
        first = self.legs[0]
        kind = "connecting" if len(self.legs) > 1 else "stopover" if first.stop_count else "direct"
        if self.kind != kind or first.transfer_minutes is not None:
            raise ValueError("inconsistent itinerary classification")
        for previous, leg in zip(self.legs, self.legs[1:]):
            arrival = datetime.fromisoformat(previous.arrival)
            departure = datetime.fromisoformat(leg.departure)
            if (
                previous.arrival_airport != leg.departure_airport
                or previous.arrival_city != leg.departure_city
                or (arrival.tzinfo is None) != (departure.tzinfo is None)
                or leg.transfer_minutes is None
                or departure - arrival != timedelta(minutes=leg.transfer_minutes)
            ):
                raise ValueError("inconsistent connection")
        if len(self.legs) > 1 and not _itinerary_chronological(
            (leg.departure, leg.arrival) for leg in self.legs
        ):
            raise ValueError("inconsistent itinerary chronology")
        return self


class FareOffer(BaseModel):
    """Bounded display facts for one quote. Unknown conditions stay absent."""

    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    price_minor: int = Field(gt=0, lt=2**63)
    source: Literal["Ct", "EzTravel"]
    flight: FlightInfo | None = None
    itinerary: Itinerary | None = None
    overseas: bool | None = None
    tax_included: bool | None = None
    ticketing_minutes: int | None = Field(default=None, ge=1, le=10080)
    condition_status: Literal[
        "matched", "unavailable", "skipped", "unmatched", "failed", "partial", "conflict"
    ] | None = None
    baggage_evidence: Literal["detail", "tag", "conflict", "unavailable"] | None = None
    penalties_status: Literal["provided", "unavailable", "skipped", "failed"] | None = None
    baggage_code: int | None = Field(default=None, ge=0, le=99)
    checked_baggage: bool | None = None
    baggage_kg: int | None = Field(default=None, ge=1, le=100)
    refundable: bool | None = None
    change_fee_minor: int | None = Field(default=None, gt=0, lt=2**63)
    change_currency: Literal["TWD"] | None = None

    baggage: list[Baggage] | None = Field(default=None, max_length=8)
    penalties: list[Penalty] | None = Field(default=None, max_length=12)
    change_tag: FareFee | Literal["不可改票"] | None = None
    refund_tag: FareFee | None = None

    @field_validator("flight")
    @classmethod
    def normalize_flight(cls, value):
        return value if value is not None and value.model_dump(exclude_none=True) else None

    @model_validator(mode="after")
    def check_conditions(self):
        if self.overseas is False:
            raise ValueError("unknown supplier is not evidence of a domestic supplier")
        if self.tax_included is False:
            raise ValueError("unknown tax status is not evidence of excluded taxes")
        if self.checked_baggage is False and self.baggage_kg is not None:
            raise ValueError("inconsistent baggage allowance")
        if (self.change_fee_minor is None) != (self.change_currency is None):
            raise ValueError("change fee requires amount and currency")
        return self


def validate_offers(value, source, amount):
    """Require a distinct, ordered list with the same winner as the observation."""
    if not isinstance(value, list) or not 1 <= len(value) <= 3:
        raise ValueError("expected one to three fare offers")
    result = []
    for item in value:
        offer = FareOffer.model_validate(item)
        if offer.source != source or (
            offer.price_minor < result[-1]["price_minor"] if result
            else offer.price_minor != amount
        ):
            raise ValueError("inconsistent fare offers")
        row = offer.model_dump(exclude_none=True)
        if row in result:
            raise ValueError("duplicate fare offer")
        result.append(row)
    return result



class PreservedSettingsError(ValueError):
    """An omitted setting conflicts with an updated task."""


EnrichmentPolicy = Literal["never", "notify", "always", "manual"]


AlertTTLMinutes = Annotated[int, Field(ge=1, le=10080, strict=True)]


class PromotionWindow(BaseModel):
    """One absolute half-open window. The IANA zone is for local display."""

    model_config = ConfigDict(frozen=True, extra="forbid", revalidate_instances="always")
    start_at: AwareDatetime
    end_at: AwareDatetime
    timezone: str
    interval_minutes: int = Field(strict=True, ge=5, le=525600)

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError("invalid promotion timezone") from exc
        return value

    @field_validator("start_at", "end_at", mode="before")
    @classmethod
    def timestamp(cls, value):
        if isinstance(value, datetime) or (
            isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}[Tt ]", value)
        ):
            return value
        raise ValueError("expected a timestamp with offset")

    @field_validator("start_at", "end_at")
    @classmethod
    def instant(cls, value):
        try:
            return value.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("promotion timestamp out of range") from exc

    @model_validator(mode="after")
    def ordered(self):
        if self.end_at <= self.start_at:
            raise ValueError("promotion must end after it starts")
        return self


class TaskSpec(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", revalidate_instances="always"
    )

    name: str = Field(min_length=1, max_length=200)
    origin: str = Field(pattern=r"^[A-Z]{3,4}$")
    destination: str = Field(pattern=r"^[A-Z]{3,4}$")
    rules: RuleOptions | None = Field(default=None, exclude_if=lambda v: v is None)
    best_fare: bool = Field(default=False, strict=True)
    observe: bool = Field(default=False, strict=True)
    observe_until: AwareDatetime | None = None
    pair_with: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    direct_only: bool = Field(default=False, strict=True)
    # Keep snapshots without the opt-in readable by older deployments.
    retain_connecting: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    connecting_only: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    retry_timeouts: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    enrich_conditions: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    notify_baggage: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    telegram_offer_count: int = Field(
        default=3, strict=True, ge=1, le=10, exclude_if=lambda v: v == 3,
        description=(
            "Telegram-only same-round comparison count (1–10, default 3). "
            "PUT omission preserves the existing value. "
            "Values >3 require EZTRAVEL_FARE_CATALOG=1 and verified complete local catalogs "
            "(otherwise falls back to 3). Ignored by calendar tasks."
        ),
    )
    enrichment: EnrichmentPolicy | None = Field(
        default=None, exclude_if=lambda v: v is None,
        description="New detail tasks default to notify if both condition fields are omitted. "
                    "Older snapshots without a policy use enrich_conditions.",
    )
    enabled: bool = Field(default=True, strict=True)
    mode: Literal["detail", "calendar"] = "detail"
    live_calendar: bool = Field(default_factory=bool, strict=True, exclude_if=lambda v: not v)
    start_date: date | None = None
    end_date: date | None = None
    rolling_days: int | None = Field(default=None, ge=1, le=366, strict=True)
    timezone: str = "Asia/Taipei"
    promotion: PromotionWindow | None = Field(default=None, exclude_if=lambda v: v is None)
    interval_minutes: int = Field(
        default=60, ge=5, le=525600, strict=True,
        description="Detail intervals are at least 5 minutes; calendar intervals are at least 60 minutes.",
    )
    schedule_jitter_enabled: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    schedule_jitter_ratio: float = Field(default=0.025, ge=0, le=0.25, strict=True, allow_inf_nan=False, exclude_if=lambda v: v == 0.025)
    schedule_jitter_max_seconds: float = Field(default=120, ge=0, le=3600, strict=True, allow_inf_nan=False, exclude_if=lambda v: v == 120)
    request_jitter_enabled: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    request_delay_min_seconds: float = Field(default=1, ge=1, le=60, strict=True, allow_inf_nan=False, exclude_if=lambda v: v == 1)
    request_delay_max_seconds: float = Field(default=1.5, ge=1, le=60, strict=True, allow_inf_nan=False, exclude_if=lambda v: v == 1.5)
    sources: tuple[Literal["Ct", "EzTravel"], ...] = ("Ct", "EzTravel")
    target_price_minor: int | None = Field(
        default=None, gt=0, le=2147483647, strict=True
    )
    history_low: bool = Field(default=False, strict=True)
    range_lowest: bool = Field(default=False, strict=True)
    daily_summary: bool = Field(default=False, strict=True)
    min_drop_minor: int | None = Field(default=None, gt=0, le=2147483647, strict=True)
    relative_drop_pct: int | None = Field(default=None, ge=1, le=100, strict=True)
    rearm_pct: int | None = Field(default=None, ge=1, le=100, strict=True)
    cooldown_minutes: int = Field(default=0, ge=0, le=525600, strict=True)
    alert_ttl_minutes: AlertTTLMinutes = Field(
        default_factory=lambda: 1440,
        description="PUT omission preserves the existing value. Legacy records without this field use 1440 minutes.",
    )
    notify_first: bool = Field(default=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def calendar_default_source(cls, value):
        if (
            isinstance(value, dict)
            and value.get("mode") == "calendar"
            and "sources" not in value
        ):
            return {**value, "sources": ("EzTravel",)}
        return value

    @model_validator(mode="after")
    def ordered_request_delays(self):
        if self.request_delay_min_seconds > self.request_delay_max_seconds:
            raise ValueError("request delay minimum exceeds maximum")
        return self

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def validate_date(cls, value):
        return None if value is None else iso_date(value)

    @property
    def enrichment_policy(self) -> EnrichmentPolicy:
        return self.enrichment or ("always" if self.enrich_conditions else "never")

    @property
    def notify_conditions(self) -> bool:
        return self.enrichment_policy == "notify" or (
            self.notify_baggage and self.enrichment_policy == "never"
        )

    def for_creation(self):
        """Apply new defaults only at creation, never on persisted task or run reads."""
        if self.mode == "detail" and not {"enrichment", "enrich_conditions"} & self.model_fields_set:
            return self.model_copy(update={"enrichment": "notify"})
        return self

    def preserve_enrichment(self, previous):
        """A client unaware of the policy cannot silently disable or reset it."""
        updates = {}
        for field in ("schedule_jitter_enabled", "schedule_jitter_ratio", "schedule_jitter_max_seconds",
                      "request_jitter_enabled", "request_delay_min_seconds", "request_delay_max_seconds"):
            if field not in self.model_fields_set:
                updates[field] = getattr(previous, field)
        if "promotion" not in self.model_fields_set:
            updates["promotion"] = previous.promotion
        if "alert_ttl_minutes" not in self.model_fields_set:
            updates["alert_ttl_minutes"] = previous.alert_ttl_minutes
        if "telegram_offer_count" not in self.model_fields_set:
            updates["telegram_offer_count"] = previous.telegram_offer_count
        if "notify_baggage" not in self.model_fields_set:
            updates["notify_baggage"] = previous.notify_baggage
        if self.mode == "detail" and previous.mode == "detail" and (
            self.enrichment_policy == previous.enrichment_policy or (
                self.enrichment is None and not self.enrich_conditions
                and (previous.enrichment is not None or "enrich_conditions" not in self.model_fields_set)
            )
        ):
            updates.update(enrichment=previous.enrichment, enrich_conditions=previous.enrich_conditions)
        try:
            return TaskSpec.model_validate(self.model_copy(update=updates))
        except ValueError as exc:
            raise PreservedSettingsError("preserved settings conflict with update") from exc

    @property
    def fare_scope(self) -> FareScope:
        if self.connecting_only:
            return "connecting"
        return "direct" if self.direct_only else "all"

    def effective_interval(self, now: datetime) -> int:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        window = self.promotion
        if window and window.start_at <= now.astimezone(UTC) < window.end_at:
            return window.interval_minutes
        return self.interval_minutes

    @model_validator(mode="after")
    def validate_task(self):
        if self.promotion:
            if self.mode == "calendar" and self.promotion.interval_minutes < 60:
                raise ValueError("calendar promotion interval must be at least 60 minutes")
            if self.promotion.interval_minutes > self.interval_minutes:
                raise ValueError("promotion interval cannot exceed the normal interval")
        if self.live_calendar and self.mode != "calendar":
            raise ValueError("live_calendar requires calendar mode")
        if self.mode == "calendar" and self.interval_minutes < 60:
            raise ValueError("calendar interval must be at least 60 minutes")
        if self.retain_connecting and self.mode != "detail":
            raise ValueError("retaining connections requires detail mode")
        if self.connecting_only and (not self.retain_connecting or self.direct_only):
            raise ValueError("connecting alerts require a retained, non-direct search")
        if not (
            (
                self.rolling_days is not None
                and self.start_date is None
                and self.end_date is None
            )
            or (
                self.rolling_days is None
                and self.start_date is not None
                and self.end_date is not None
            )
        ):
            raise ValueError(
                "provide either rolling_days or both start_date and end_date"
            )
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must not be after end_date")
        limit = 62 if self.mode == "detail" else 366
        if (
            self.rolling_days is not None
            and self.rolling_days > limit
            or self.start_date
            and self.end_date
            and (self.end_date - self.start_date).days + 1 > limit
        ):
            raise ValueError("date range exceeds mode limit")
        if self.observe_until is not None and not self.observe:
            raise ValueError("observation deadline requires observation mode")
        if (self.observe or self.pair_with is not None) and not self.best_fare:
            raise ValueError("observation and pairing require best fare")
        if self.rules is not None:
            self.rules.validate_for(self)
        if self.best_fare:
            if (
                self.mode != "detail"
                or self.start_date is None
                or self.start_date != self.end_date
            ):
                raise ValueError("best fare requires a fixed single-day detail task")
            if self.rules is None and (
                not self.notify_first
                or not self.history_low
                or self.target_price_minor is not None
                or self.range_lowest
                or self.daily_summary
                or self.min_drop_minor is not None
                or self.relative_drop_pct is not None
                or self.rearm_pct is not None
                or self.cooldown_minutes
            ):
                raise ValueError("best fare requires only first and history low alerts")
        if self.mode == "calendar" and self.retry_timeouts:
            raise ValueError("timeout retry requires detail mode")
        if self.enrich_conditions and self.enrichment_policy != "always":
            raise ValueError("enrich_conditions conflicts with enrichment")
        if self.mode == "calendar" and self.enrichment_policy != "never":
            raise ValueError("fare conditions require detail mode")
        if self.notify_baggage and (self.mode == "calendar" or self.enrichment_policy == "manual"):
            raise ValueError("notification baggage requires detail mode and automatic enrichment")
        if self.mode == "calendar" and self.sources != ("EzTravel",):
            raise ValueError("calendar supports only EzTravel")
        if not self.sources or len(set(self.sources)) != len(self.sources):
            raise ValueError("sources must be nonempty and unique")
        if self.origin == self.destination:
            raise ValueError("origin and destination must differ")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError("invalid timezone") from exc
        return self

    @staticmethod
    def alert_times(row, created_at):
        """Validate stored timestamps separately from checking the current TTL."""
        departure = date.fromisoformat(row["departure_date"])
        observed = datetime.fromisoformat(row["observed_at"])
        created = datetime.fromisoformat(created_at) if created_at is not None else None
        if observed.utcoffset() is None or (
            created is not None and created.utcoffset() is None
        ):
            raise ValueError("alert timestamps must be timezone-aware")
        return departure, observed, created

    def alert_fresh(self, row, now, *, created_at=None):
        """Both the original observation and its event must still be current."""
        if (
            not isinstance(now, datetime)
            or now.tzinfo is None
            or now.utcoffset() is None
        ):
            raise ValueError("now must be timezone-aware")
        try:
            departure, observed, created = self.alert_times(row, created_at)
        except (KeyError, TypeError, ValueError):
            return False
        if now.astimezone(ZoneInfo(self.timezone)).date() > departure:
            return False
        ttl = timedelta(minutes=self.alert_ttl_minutes)
        if not timedelta(0) <= now - observed < ttl:
            return False
        if created is None:
            return True
        return observed <= created and timedelta(0) <= now - created < ttl

    def expired(self, now: datetime) -> bool:
        """The final departure remains valid through its local calendar day."""
        if now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        return (
            self.end_date is not None
            and now.astimezone(ZoneInfo(self.timezone)).date() > self.end_date
        )

    def dates(self, now: datetime) -> tuple[date, date]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if self.rolling_days is not None:
            start = now.astimezone(ZoneInfo(self.timezone)).date()
            try:
                return start, start + timedelta(days=self.rolling_days - 1)
            except OverflowError as exc:
                raise ValueError("date range exceeds supported dates") from exc
        assert self.start_date is not None and self.end_date is not None
        return self.start_date, self.end_date

    def run_dates(
        self, created_at: datetime, started_at: datetime
    ) -> tuple[date, date]:
        """Freeze the requested window at enqueue and skip expired days at claim."""
        start, end = self.dates(created_at)
        if started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")
        return max(start, started_at.astimezone(ZoneInfo(self.timezone)).date()), end


class UpdateTaskSpec(TaskSpec):
    """Validate an update's effective delay range after preserving omitted fields."""

    @model_validator(mode="after")
    def ordered_request_delays(self):
        if {"request_delay_min_seconds", "request_delay_max_seconds"} <= self.model_fields_set:
            return super().ordered_request_delays()
        return self


class CreateTaskSpec(TaskSpec):
    """New tasks use a shorter TTL than legacy tasks and queued snapshots."""

    alert_ttl_minutes: AlertTTLMinutes = 60


def validate_scope(scope: FareScope, projection, source, spec: TaskSpec, day: str):
    """Revalidate a bounded local projection before cache reuse or persistence."""
    from scraper import _matches_direct_endpoint

    if (
        scope not in ("all", "direct", "connecting")
        or not isinstance(projection, dict)
        or projection.keys() - {"status", "price_minor", "complete", "offers", "flight"}
        or type(projection.get("complete")) is not bool
    ):
        raise ValueError("invalid scope projection")
    row = dict.fromkeys(("price_minor", "flight", "offers")) | projection
    price = row["price_minor"]
    if row.get("status") in ("error", "scope_gap"):
        if not row["complete"] and price is None and row["flight"] is None and row["offers"] is None:
            return row
        raise ValueError("invalid scope error")
    if row.get("status") != "price" or type(price) is not int:
        raise ValueError("expected scoped price")
    row["offers"] = validate_offers(row["offers"], source, price)
    if row["offers"][0].get("flight") != row["flight"]:
        raise ValueError("inconsistent scoped flight")
    for offer in row["offers"]:
        route = offer.get("itinerary")
        if not route or not route["legs"] or (scope != "all" and route["kind"] != scope):
            raise ValueError("missing or inconsistent scope evidence")
        legs = route["legs"]
        if legs[0]["departure"][:10] != day:
            raise ValueError("inconsistent scope date")
        for prefix, leg, expected in (
            ("departure", legs[0], spec.origin), ("arrival", legs[-1], spec.destination)
        ):
            endpoint = {
                prefix + "CityCode": leg[prefix + "_city"],
                prefix + "AirportCode": leg[prefix + "_airport"],
            }
            if _matches_direct_endpoint([{}, endpoint], prefix, expected, stored=True) is not True:
                raise ValueError("inconsistent scope endpoint")
        flight = offer.get("flight")
        if flight and (len(legs) != 1 or any(legs[0].get(k) != v for k, v in flight.items())):
            raise ValueError("inconsistent scoped flight labels")
    return row


def checked_itineraries(offers, source, spec, day):
    """Recheck dedicated search legs without requiring evidence from legacy summaries."""
    structured = [item for item in offers if item.get("itinerary")]
    if structured:
        first = structured[0]
        validate_scope(spec.fare_scope, dict(
            status="price", complete=True, price_minor=first["price_minor"],
            flight=first.get("flight"), offers=structured,
        ), source, spec, day)
    return structured


def validate_projections(projections, source, spec: TaskSpec, day: str, *, coverage=None):
    """Check that all three rankings could have come from one list response."""
    if not isinstance(projections, dict) or projections.keys() != {"all", "direct", "connecting"}:
        raise ValueError("incomplete scope set")
    rows = {
        scope: validate_scope(scope, projection, source, spec, day)
        for scope, projection in projections.items()
    }
    if coverage is not None:
        if not spec.retain_connecting:
            raise ValueError("unexpected coverage")
        # Contradictory evidence must not promote damaged cache entries to
        # complete prices or gaps. Older snapshots have no per-scope proof.
        evidence = DetailDiagnostic(cached=False, coverage=coverage).coverage
        for key, row in rows.items():
            counts = evidence[key]
            priced = row["status"] == "price"
            if (
                row["complete"] != (priced and not counts.blocked)
                or (row["status"] == "scope_gap") != ("scope_gap" in counts.issues)
                or (row["status"] == "error" and not counts.blocked)
                or len(row["offers"] or []) > counts.offers - counts.affected_offers
                or (not priced and counts.offers != counts.affected_offers)
            ):
                raise ValueError("inconsistent scope evidence")
    else:
        if len({row["complete"] for row in rows.values() if row["status"] == "price"}) > 1:
            raise ValueError("inconsistent scope completeness")
        if any(row["status"] == "scope_gap" for row in rows.values()) and (
            not spec.retain_connecting
            or any(row["status"] != "scope_gap" and not row["complete"] for row in rows.values())
        ):
            raise ValueError("inconsistent scope gap")
    combined = rows["all"]["offers"] or []
    for kind in ("direct", "connecting"):
        offers = rows[kind]["offers"] or []
        # Stable supplier order also settles ties. Stopovers only appear in
        # the combined ranking, and may displace any kind at the cutoff.
        visible = [o for o in combined if o["itinerary"]["kind"] == kind]
        if offers[:len(visible)] != visible:
            raise ValueError("inconsistent scope ranking")
        if len(offers) > len(visible) and (
            len(combined) < 3 or offers[len(visible)]["price_minor"] < combined[-1]["price_minor"]
        ):
            raise ValueError("missing combined fare")
    return rows
