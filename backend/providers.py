"""Common collection boundary for a worker round."""

from datetime import date, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from .calendar import MAX_LIVE_MONTH_OFFSET, Criteria, Export, OfflineCalendar, advance_month
from .contracts import TaskSpec


class Provider(Protocol):
    def fetch(self, spec: TaskSpec, day: date, source: str, now: datetime) -> dict:
        """Return one observation and its count of underlying HTTP attempts."""
        ...


class CalendarProvider:
    """Project a single offline window query onto the worker's daily rows."""

    def __init__(
        self,
        calendar: OfflineCalendar,
        spec: TaskSpec,
        start: date,
        end: date,
        now: datetime,
        checkpoint,
    ):
        if spec.mode != "calendar" or spec.live_calendar or spec.sources != ("EzTravel",):
            raise ValueError("expected a calendar task")
        criteria = Criteria(
            origin=spec.origin, destination=spec.destination, direct_only=spec.direct_only
        )
        self.skipped = calendar.scan(criteria, start, end, now, checkpoint)
        self.has_windows = calendar.has_windows
        self._spec = spec
        self._max_age = calendar.max_age
        self._days = {
            r.date: r
            for r in calendar.query(criteria, start, end, now, checkpoint=checkpoint)
        }
        self._observations = {}

    def fetch(self, spec: TaskSpec, day: date, source: str, now: datetime) -> dict:
        if (
            spec != self._spec
            or source not in spec.sources
            or day not in self._days
            or now.utcoffset() is None
        ):
            raise ValueError("outside calendar task")
        result = self._days[day]
        observed = result.observed_at
        status = result.status
        if observed is not None:
            if observed > now:
                raise ValueError("future calendar observation")
            if now - observed > self._max_age:
                status = "stale"
        # A repeated read of one day must not inflate window coverage.
        self._observations[day] = (status, result.first_month)
        return dict(
            status=status,
            price_minor=result.price_minor if status == "price" else None,
            complete=status in ("price", "sold_out"),
            verified=bool(result.verified) and status != "stale",
            observed_at=observed or now,
            currency=result.currency or "TWD",
            requests=0,
        )

    def metrics(self):
        # No browser, HTTP client or detail provider participates in this import.
        return dict(
            windows_used=len(
                {
                    month
                    for status, month in self._observations.values()
                    if month is not None and status != "stale"
                }
            ),
            days_requested=len(self._days),
            priced_days=sum(s == "price" for s, _ in self._observations.values()),
            sold_out_days=sum(s == "sold_out" for s, _ in self._observations.values()),
            page_navigations=0,
            http_requests=0,
            detail_queries=0,
        )


class LiveCalendarProvider:
    """Read fresh two-month windows lazily, without consulting the offline cache."""

    def __init__(self, root, spec, start, end, clock, *, checkpoint, on_attempt, deadline=None):
        if spec.mode != "calendar" or not spec.live_calendar or spec.sources != ("EzTravel",):
            raise ValueError("expected a live calendar task")
        self._deadline = deadline
        self._root, self._spec = root, spec
        self._start, self._end = start, end
        self._clock, self._checkpoint, self._on_attempt = clock, checkpoint, on_attempt
        self._criteria = Criteria(
            origin=spec.origin, destination=spec.destination, direct_only=spec.direct_only
        )
        self._requests = self._windows = self._priced = 0
        self._first = self._until = self._observed = None
        self._days = {}

    def _attempt(self):
        self._requests += 1
        self._on_attempt()

    def _load(self, month, started):
        from .detail import StopQuery

        before = self._requests
        self._checkpoint()
        # Bound planning to the same horizon as the public two-month calendar.
        # Check the whole requested range before spending the first request.
        local = started.astimezone(ZoneInfo("Asia/Taipei"))
        distance = (self._end.year - local.year) * 12 + self._end.month - local.month
        if distance > MAX_LIVE_MONTH_OFFSET:
            raise StopQuery("config")
        try:
            from scripts.live_calendar import capture

            result, attempts = capture(
                self._root, self._criteria, month,
                checkpoint=self._checkpoint, on_attempt=self._attempt,
                **({"pacing": (True, self._spec.request_delay_min_seconds, self._spec.request_delay_max_seconds),
                    "deadline": self._deadline}
                   if self._spec.request_jitter_enabled else {}),
            )
            self._checkpoint()
            result = Export.model_validate(result.model_dump())
            until = advance_month(result.first_month, 2)
            if (
                result.verified or result.criteria != self._criteria
                or not result.first_month <= month < until
                or not started <= result.observed_at <= self._clock()
                or type(attempts) is not int or attempts < 1 or attempts != self._requests - before
                or not any(
                    day.status == "price" and day.date.replace(day=1) == month
                    for day in result.days
                )
            ):
                raise StopQuery("provider")
        except StopQuery as exc:
            # The guard may report attempts for this window already counted by
            # the callback. Never charge those twice in Worker.run_one().
            exc.requests = max(0, exc.requests - (self._requests - before))
            raise
        except (InterruptedError, TimeoutError):
            raise
        except ImportError:
            raise StopQuery("config") from None
        except Exception:
            # Do not expose raw responses or transport errors.
            raise StopQuery("provider") from None

        self._windows += 1
        self._first, self._until = result.first_month, until
        self._observed = result.observed_at
        self._days = {day.date: day for day in result.days}

    def fetch(self, spec: TaskSpec, day: date, source: str, now: datetime) -> dict:
        if spec != self._spec or source != "EzTravel" or not self._start <= day <= self._end:
            raise ValueError("outside live calendar task")
        if self._first is None or not self._first <= day < self._until:
            self._load(day.replace(day=1), now)
        row = self._days.get(day)
        status = row.status if row else "missing"
        self._priced += status == "price"
        return dict(
            status=status, price_minor=row.price_minor if row else None,
            complete=status in ("price", "sold_out"), verified=False,
            observed_at=self._observed, currency="TWD", requests=0,
        )

    def metrics(self):
        return dict(
            windows_used=self._windows, days_requested=(self._end - self._start).days + 1,
            priced_days=self._priced, http_requests=self._requests, detail_queries=0,
        )
