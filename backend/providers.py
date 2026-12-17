"""Common collection boundary for a worker round."""

from datetime import date, datetime
from typing import Protocol

from .calendar import OfflineCalendar, Criteria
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
        if spec.mode != "calendar" or spec.sources != ("EzTravel",):
            raise ValueError("expected a calendar task")
        criteria = Criteria(origin=spec.origin, destination=spec.destination)
        self.skipped = calendar.scan(criteria, start, end, now, checkpoint)
        self.has_windows = calendar.has_windows
        self._spec = spec
        self._max_age = calendar.max_age
        self._days = {
            r.date: r
            for r in calendar.query(criteria, start, end, now, checkpoint=checkpoint)
        }
        self._windows = set()
        self._priced = self._sold_out = 0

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
            elif status != "stale":
                self._windows.add(result.first_month)
        self._priced += status == "price"
        self._sold_out += status == "sold_out"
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
            windows_used=len(self._windows),
            days_requested=len(self._days),
            priced_days=self._priced,
            sold_out_days=self._sold_out,
            page_navigations=0,
            http_requests=0,
            detail_queries=0,
        )
