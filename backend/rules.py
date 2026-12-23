"""Offline decisions for tasks explicitly opting into configurable rules.

The caller supplies one eligible, advancing quote and prior facts from its
own series. Daily summaries are scheduled separately from immediate decisions.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from fractions import Fraction
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from .contracts import TaskSpec


class RuleOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, revalidate_instances="always")

    mode: Literal["or", "and"] = "or"
    baseline: Literal["previous", "notified", "low", "observation_mean"] = "previous"
    dedupe: bool = True
    summary_time: str = Field(default="00:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    low_drop_minor: int | None = Field(default=None, ge=1, le=2147483647)
    observation_min_samples: int = Field(default=8, ge=2, le=2147483647)
    observation_drop_pct: int = Field(default=20, ge=1, le=100)
    observation_target_minor: int | None = Field(default=None, ge=1, le=2147483647)

    def validate_for(self, spec: "TaskSpec") -> None:
        if self.mode == "and" and spec.notify_first and (
            spec.history_low or spec.min_drop_minor or spec.relative_drop_pct
        ):
            raise ValueError("first and a historical drop cannot occur together")
        if spec.rearm_pct and not self.dedupe:
            raise ValueError("rearm requires same-price deduplication")
        if self.low_drop_minor and not spec.history_low:
            raise ValueError("minimum new-low drop requires history_low")
        if self.summary_time != "00:00" and not spec.daily_summary:
            raise ValueError("summary time requires daily_summary")
        if spec.range_lowest and spec.best_fare:
            raise ValueError("range minimum requires per-source comparison")
        if not spec.observe and (
            self.baseline == "observation_mean"
            or self.observation_min_samples != 8
            or self.observation_drop_pct != 20
            or self.observation_target_minor is not None
        ):
            raise ValueError("observation settings require observation mode")


@dataclass(frozen=True)
class Decision:
    reasons: frozenset[str]
    baseline_minor: int | None
    generation: int
    suppressed: tuple[str, ...]
    hits: tuple[str, ...]


def trace_row(trace, row):
    """Reserve one entry per evaluated fare, including provisional retries."""
    if trace is None:
        return None
    entry = {key: row[key] for key in ("source", "departure_date", "price_minor")}
    entry.update(baseline_minor=None, hits=[], suppressed=[])
    trace.append(entry)
    return entry


def decide(
    spec: "TaskSpec", *, amount: int, observed_at: datetime,
    previous: int | None = None, low: int | None = None,
    notified: int | None = None, notified_at: datetime | None = None,
    peak: int = 0, generation: int = 0, seen: bool = False,
    uncertain: bool = False, is_lowest: bool = False,
    observation_mean: int | Fraction | None = None,
    entry: dict | None = None,
) -> Decision:
    """Return all matching tests, plus the single resulting notification intent.

    Compare rationals exactly. Only the displayed reference is rounded to
    minor units. Drop tests take display precedence over new low and target.
    """
    options = spec.rules
    if options is None:
        raise ValueError("configurable rules required")
    if observed_at.utcoffset() is None or (notified_at is not None and notified_at.utcoffset() is None):
        raise ValueError("expected aware observation timestamps")
    if type(amount) is not int or amount < 1:
        raise ValueError("expected a positive integer fare")
    baseline = {
        "previous": previous, "low": low, "notified": notified,
        "observation_mean": observation_mean,
    }[options.baseline]
    tests = {}
    if spec.notify_first:
        tests["first"] = previous is None and low is None
    if spec.target_price_minor:
        tests["target"] = amount <= spec.target_price_minor
    if spec.history_low:
        tests["history_low"] = None if low is None else low - amount >= (options.low_drop_minor or 1)
    if spec.min_drop_minor:
        tests["min_drop_minor"] = None if baseline is None else baseline - amount >= spec.min_drop_minor
    if spec.relative_drop_pct:
        tests["relative_drop_pct"] = (
            None if baseline is None else amount * 100 <= baseline * (100 - spec.relative_drop_pct)
        )
    if spec.range_lowest:
        tests["range_lowest"] = is_lowest

    hits = tuple(key for key, hit in tests.items() if hit)
    if tests.get("min_drop_minor") or tests.get("relative_drop_pct"):
        reference = int(baseline + Fraction(1, 2))
    elif tests.get("history_low"):
        reference = low
    elif tests.get("target"):
        reference = spec.target_price_minor
    else:
        reference = None

    blocked = []
    if not hits or (options.mode == "and" and len(hits) != len(tests)):
        if None in tests.values():
            blocked.append("missing_baseline")
        blocked.append("and_incomplete" if hits else "no_match")
    if uncertain:
        blocked.append("uncertain")
    if notified_at is not None:
        elapsed = observed_at.astimezone(UTC) - notified_at.astimezone(UTC)
        if elapsed <= timedelta(0):
            blocked.append("replay")
        elif elapsed < timedelta(minutes=spec.cooldown_minutes):
            blocked.append("cooldown")
    repeat = seen or amount == notified
    rearmed = bool(
        spec.rearm_pct and amount == notified and peak * 100 >= amount * (100 + spec.rearm_pct)
    )
    if repeat and options.dedupe and not rearmed:
        blocked.append("duplicate")
    if entry is not None:
        # A missed threshold still has a comparison price for display.
        comparison = reference
        if comparison is None and not hits:
            if spec.min_drop_minor or spec.relative_drop_pct:
                comparison = int(baseline + Fraction(1, 2)) if baseline is not None else None
            elif spec.history_low:
                comparison = low
            else:
                comparison = spec.target_price_minor
        entry.update(baseline_minor=comparison, hits=list(hits), suppressed=list(blocked))
    if blocked:
        return Decision(frozenset(), reference, generation, tuple(blocked), hits)

    # Keep stable event payload labels. Both drop tests can contribute to
    # one event, but their individual results remain available in hits.
    reasons = {"relative_drop" if key in ("min_drop_minor", "relative_drop_pct") else key for key in hits}
    if rearmed:
        reasons.add("rearm")
    if entry is not None and rearmed:
        entry["hits"] = [*entry["hits"], "rearm"]
    return Decision(frozenset(reasons), reference, generation + int(repeat), (), hits)


def summary_due(spec: "TaskSpec", finished_at: datetime) -> bool:
    """Caller separately guards against duplicate summaries for this local day."""
    if finished_at.utcoffset() is None:
        raise ValueError("expected aware finish timestamp")
    if not spec.daily_summary or spec.rules is None:
        return spec.daily_summary
    local = finished_at.astimezone(ZoneInfo(spec.timezone))
    scheduled = time.fromisoformat(spec.rules.summary_time)
    if local.fold:
        # The first occurrence already opened the window before the rollback.
        first = datetime.combine(local.date(), scheduled, local.tzinfo)
        return finished_at.astimezone(UTC) >= first.astimezone(UTC)
    # A skipped spring-forward time is due as soon as the clock jumps past it.
    return local.time() >= scheduled


def observation_exception(spec: "TaskSpec", previous: list[int], amount: int) -> bool:
    """Apply the strict observation gate against earlier samples only."""
    options = spec.rules
    minimum = options.observation_min_samples if options else 8
    percent = options.observation_drop_pct if options else 20
    if len(previous) < minimum or amount >= min(previous):
        return False
    if options and options.observation_target_minor and amount > options.observation_target_minor:
        return False
    ordered = sorted(previous)
    mid = len(ordered) // 2
    twice_median = ordered[mid] + ordered[(len(ordered) - 1) // 2]
    return 200 * amount <= (100 - percent) * twice_median
