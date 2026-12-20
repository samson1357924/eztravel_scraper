"""Immutable task configuration shared by API, store and worker."""

from datetime import date, datetime, timedelta
import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator


def iso_date(value):
    """Reject datetime objects and implicit epoch conversions at data boundaries."""
    if type(value) is date or (
        isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
    ):
        return value
    raise ValueError("date must be YYYY-MM-DD")


class DetailDiagnostic(BaseModel):
    """Allow only bounded, structured facts about the original list request."""

    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    cached: bool
    retry_count: int = Field(default_factory=int, ge=0, le=1, exclude_if=lambda v: v == 0)
    reason: Literal[
        "connect_timeout", "read_timeout", "network_error", "http_error",
        "invalid_response", "unknown",
    ] | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    duration_ms: int | None = Field(default=None, ge=0, le=2147483647)
    cache_expires_at: AwareDatetime | None = None

    def for_observation(self, status, complete):
        """Discard contradictory request facts without hiding a usable quote."""
        code = self.http_status
        non_success = code is not None and not 200 <= code < 300
        if (
            (self.reason == "connect_timeout" and code is not None)
            or (status != "error" and non_success)
            or (status != "error" and self.reason is not None
                and (complete or self.reason != "invalid_response"))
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


class FareOffer(BaseModel):
    """Bounded display facts for one quote. Unknown conditions stay absent."""

    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    price_minor: int = Field(gt=0, lt=2**63)
    source: Literal["Ct", "EzTravel"]
    flight: FlightInfo | None = None
    overseas: bool | None = None
    tax_included: bool | None = None
    ticketing_minutes: int | None = Field(default=None, ge=1, le=10080)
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


class TaskSpec(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", revalidate_instances="always"
    )

    name: str = Field(min_length=1, max_length=200)
    origin: str = Field(pattern=r"^[A-Z]{3,4}$")
    destination: str = Field(pattern=r"^[A-Z]{3,4}$")
    best_fare: bool = Field(default=False, strict=True)
    observe: bool = Field(default=False, strict=True)
    observe_until: AwareDatetime | None = None
    pair_with: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    direct_only: bool = Field(default=False, strict=True)
    # Keep snapshots without the opt-in readable by older deployments.
    retry_timeouts: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    enrich_conditions: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    enabled: bool = Field(default=True, strict=True)
    mode: Literal["detail", "calendar"] = "detail"
    start_date: date | None = None
    end_date: date | None = None
    rolling_days: int | None = Field(default=None, ge=1, le=366, strict=True)
    timezone: str = "Asia/Taipei"
    interval_minutes: int = Field(default=60, ge=60, le=525600, strict=True)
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
    alert_ttl_minutes: int = Field(default=1440, ge=1, le=10080, strict=True)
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

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def validate_date(cls, value):
        return None if value is None else iso_date(value)

    @model_validator(mode="after")
    def validate_task(self):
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
        if self.best_fare:
            if (
                self.mode != "detail"
                or self.start_date is None
                or self.start_date != self.end_date
            ):
                raise ValueError("best fare requires a fixed single-day detail task")
            if (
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
        if self.mode == "calendar" and self.enrich_conditions:
            raise ValueError("fare conditions require detail mode")
        if self.mode == "calendar" and self.direct_only:
            raise ValueError("direct flights require detail mode")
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
