"""Offline calendar exports. This module never fetches flight details or performs HTTP."""

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
import re
import stat
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from state_util import _object_pairs_no_duplicates

from .contracts import iso_date

MAX_CALENDAR_NEXT_CLICKS = 12


class Criteria(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    origin: str = Field(pattern=r"^[A-Z]{3,4}$")
    destination: str = Field(pattern=r"^[A-Z]{3,4}$")
    journey: Literal["oneway"] = "oneway"
    cabin: Literal["Any"] = "Any"
    adults: Literal[1] = 1
    source: Literal["EzTravel"] = "EzTravel"
    direct_only: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def distinct_airports(self):
        if self.origin == self.destination:
            raise ValueError("origin and destination must differ")
        return self

    @field_validator("adults", mode="before")
    @classmethod
    def strict_adults(cls, value):
        if type(value) is not int or value != 1:
            raise ValueError("adults must be integer 1")
        return value


class Day(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    date: date
    status: Literal["price", "sold_out", "blank", "not_loaded", "error"]
    price_minor: int | None = Field(default=None, strict=True, gt=0, le=2147483647)

    _validate_date = field_validator("date", mode="before")(iso_date)

    @model_validator(mode="after")
    def validate_price(self):
        if (self.status == "price") != (self.price_minor is not None):
            raise ValueError("only price status has a positive price_minor")
        return self


class Export(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    criteria: Criteria
    first_month: date
    observed_at: datetime
    currency: Literal["TWD"]
    verified: bool = Field(strict=True)
    days: tuple[Day, ...]

    _validate_date = field_validator("first_month", mode="before")(iso_date)

    @classmethod
    def from_bytes(cls, data: bytes) -> "Export":
        # A duplicate price or route must never be silently resolved by key order.
        try:
            payload = json.loads(
                data.decode("utf-8"), object_pairs_hook=_object_pairs_no_duplicates
            )
        except RecursionError:
            raise ValueError("export is nested too deeply") from None
        return cls.model_validate(payload)

    @model_validator(mode="before")
    @classmethod
    def displayed_days(cls, value):
        """Optional transcription of a TWD per-adult date picker, never verified."""
        if not isinstance(value, dict) or not isinstance(
            value.get("days"), (list, tuple)
        ):
            return value
        if len(value["days"]) > 62:
            raise ValueError("two months cannot contain more than 62 days")
        days = []
        for row in value["days"]:
            if not isinstance(row, dict) or "display_twd" not in row:
                days.append(row)
                continue
            if (
                set(row) != {"date", "display_twd"}
                or value.get("verified") is not False
            ):
                raise ValueError("display rows require date only and verified=false")
            label = row["display_twd"]
            if not isinstance(label, str):
                raise ValueError("expected a displayed TWD string")
            label = label.strip()
            day = {"date": row["date"]}
            if not label:
                day["status"] = "blank"
            elif label == "查價" or re.fullmatch(r"[1-9][0-9]*(?:[.][0-9]+)?萬", label):
                # A rounded label cannot establish a precise low or trigger an alert.
                day["status"] = "not_loaded"
            elif len(label) <= 10 and re.fullmatch(
                r"[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+", label
            ):
                day.update(
                    status="price", price_minor=int(label.replace(",", "")) * 100
                )
            else:
                raise ValueError("unsupported TWD display label")
            days.append(day)
        return {**value, "days": days}

    @field_validator("days")
    @classmethod
    def by_departure_date(cls, days):
        return tuple(sorted(days, key=lambda day: day.date))

    @field_validator("first_month")
    @classmethod
    def month_start(cls, value):
        if value.day != 1:
            raise ValueError("first_month must be the first day of a month")
        return value

    @field_validator("observed_at", mode="before")
    @classmethod
    def timestamp(cls, value):
        # Pydantic would also accept numbers and numeric strings as UNIX time.
        if isinstance(value, datetime) or (
            isinstance(value, str)
            and re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}"
                r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:[Zz]|[+-][0-9]{2}:?[0-9]{2})",
                value,
            )
        ):
            return value
        raise ValueError("observed_at must be an ISO timestamp with a timezone")

    @field_validator("observed_at")
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("observed_at must include a timezone")
        try:
            return value.astimezone(timezone.utc)
        except OverflowError as exc:
            raise ValueError("observation outside supported dates") from exc

    @model_validator(mode="after")
    def validate_days(self):
        end = advance_month(self.first_month, 2)
        dates = [d.date for d in self.days]
        if len(set(dates)) != len(dates) or any(
            not self.first_month <= d < end for d in dates
        ):
            raise ValueError("days must be unique and inside the visible window")
        return self


def advance_month(month: date, count: int) -> date:
    index = month.year * 12 + month.month - 1 + count
    if index // 12 > 9999:
        raise ValueError("window exceeds supported dates")
    return date(index // 12, index % 12 + 1, 1)


def _check_range(start: date, end: date):
    if end < start:
        raise ValueError("end precedes start")
    if (end - start).days >= 366:
        raise ValueError("range must not exceed 366 days")


def plan(start: date, end: date) -> list[date]:
    """First months of the minimum non-overlapping two-month windows."""
    _check_range(start, end)
    month = start.replace(day=1)
    result = []
    while month <= end:
        next_month = advance_month(month, 2)
        result.append(month)
        month = next_month
    return result


@dataclass(frozen=True)
class Result:
    date: date
    status: str
    price_minor: int | None = None
    observed_at: datetime | None = None
    currency: str | None = None
    verified: bool | None = None
    semantic: str = "calendar_reference"
    criteria: Criteria | None = None
    first_month: date | None = None


@dataclass
class ScanCounts:
    files_read: int = 0
    cache_hits: int = 0


def _identity(info: os.stat_result):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class ExportCache:
    """Keep parsed immutable exports only. Each scan builds its own active windows."""

    capacity = 128

    def __init__(self):
        self._entries: OrderedDict[tuple[int, ...], Export] = OrderedDict()
        self._previous = {}

    @contextmanager
    def scan(self):
        # Keep the old prefix available until the new one is complete.
        # Inserting an early filename must not evict the next 128 hits.
        self._previous, self._entries = self._entries, OrderedDict()
        try:
            yield
        except BaseException:
            self._entries = self._previous
            raise
        finally:
            self._previous = {}

    def read(self, stream, *, cache: bool, counts: ScanCounts) -> Export:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 2_000_000:
            raise ValueError("export must be a regular file under 2 MB")
        key = _identity(info)
        if cache and (key in self._entries or key in self._previous):
            counts.cache_hits += 1
            if key in self._entries:
                self._entries.move_to_end(key)
            else:
                self._entries[key] = self._previous[key]
            return self._entries[key]

        counts.files_read += 1
        data = stream.read(2_000_001)
        if len(data) != info.st_size or _identity(os.fstat(stream.fileno())) != key:
            raise ValueError("export changed during read")
        export = Export.from_bytes(data)
        if not cache:
            return export
        self._entries[key] = export
        if len(self._entries) > self.capacity:
            self._entries.popitem(last=False)
        return export


class OfflineCalendar:
    """Import only explicitly named JSON files directly inside a private directory."""

    def __init__(
        self,
        private_dir: Path,
        max_age: timedelta,
        *,
        exports: ExportCache | None = None,
    ):
        if max_age <= timedelta(0):
            raise ValueError("max_age must be positive")
        directory = Path(private_dir)
        if directory.is_symlink():
            raise ValueError("private directory must not be a symlink")
        self.private_dir = directory.resolve()
        self._check_directory(self.private_dir.lstat())
        self.max_age = max_age
        self._exports = exports if exports is not None else ExportCache()
        self.counts = ScanCounts()
        self._cache: dict[tuple[Criteria, date], Export] = {}

    def _check_directory(self, info):
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError(
                "private directory must be owned by the user and inaccessible to group/others"
            )

    scan_limit = 4096

    @contextmanager
    def _directory(self):
        self._check_directory(self.private_dir.lstat())
        directory = os.open(
            self.private_dir, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        )
        try:
            self._check_directory(os.fstat(directory))
            yield directory
        finally:
            os.close(directory)

    def scan(self, criteria, start, end, now, checkpoint):
        """Build just the overlapping windows, returning the number of unusable files."""
        self._cache.clear()
        self.counts = ScanCounts()
        _check_range(start, end)
        if now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        windows = {}
        conflicts = set()
        skipped = 0
        with self._exports.scan(), self._directory() as directory:
            names = []
            checkpoint(0)
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries, 1):
                    checkpoint(index)
                    if index > self.scan_limit:
                        raise ValueError("calendar directory exceeds scan limit")
                    if entry.name.endswith(".json"):
                        names.append(entry.name)
            for index, name in enumerate(sorted(names)):
                checkpoint(index)
                self._check_directory(os.fstat(directory))
                try:
                    export = self._read(
                        directory, name, now, index < self._exports.capacity
                    )
                except (OSError, ValueError, OverflowError):
                    skipped += 1
                    continue
                if (
                    export.criteria == criteria
                    and export.first_month <= end
                    and advance_month(export.first_month, 2) > start
                ):
                    self._retain(windows, export, conflicts)
            self._check_directory(os.fstat(directory))
            if conflicts:
                selected = self._select(windows, criteria, now)
                if any(
                    start.replace(day=1) <= month <= end
                    and now - export.observed_at <= self.max_age
                    and (criteria, export.first_month) in conflicts
                    for month, export in selected.items()
                ):
                    raise ValueError(
                        "conflicting exports at the latest observation time"
                    )
                # Keep stale/missing coverage without retaining any disputed
                # price for a subsequent query outside the scanned range.
                for key in conflicts:
                    windows[key] = windows[key].model_copy(
                        update={"days": (), "verified": False}
                    )
        self._cache = windows
        return skipped

    @property
    def has_windows(self):
        return bool(self._cache)

    def import_file(
        self, filename: str, now: datetime | None = None, *, cache: bool = True
    ) -> Export:
        if Path(filename).name != filename or not filename.endswith(".json"):
            raise ValueError("expected a JSON filename in the private directory")
        with self._directory() as directory:
            export = self._read(directory, filename, now, cache)
        return self._retain(self._cache, export)

    def _read(self, directory, filename, now, cache):
        info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("expected a regular file inside the private directory")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(filename, flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            export = self._exports.read(stream, cache=cache, counts=self.counts)
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None or export.observed_at > now:
            raise ValueError(
                "now must be aware and observation must not be in the future"
            )
        return export

    @staticmethod
    def _retain(windows, export, conflicts=None):
        key = (export.criteria, export.first_month)
        previous = windows.get(key)
        if previous is None or export.observed_at > previous.observed_at:
            windows[key] = export
            if conflicts is not None:
                conflicts.discard(key)
        elif export.observed_at == previous.observed_at and export != previous:
            if conflicts is None:
                raise ValueError(
                    "conflicting export data for the same observation time"
                )
            # A later file may supersede both versions during a directory scan.
            conflicts.add(key)
        elif export == previous:
            windows[key] = export
        return windows[key]

    @staticmethod
    def _select(windows, criteria, now):
        # Select once per month, without substituting older observations for
        # holes in the latest window. Overlapping exports never duplicate a day.
        selected = {}
        for (key, month), export in windows.items():
            if key != criteria or export.observed_at > now:
                continue
            for covered in (month, advance_month(month, 1)):
                previous = selected.get(covered)
                if previous is None or (export.observed_at, month) > (
                    previous.observed_at,
                    previous.first_month,
                ):
                    selected[covered] = export

        return selected

    def query(
        self,
        criteria: Criteria,
        start: date,
        end: date,
        now: datetime,
        *,
        checkpoint=None,
    ) -> list[Result]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        _check_range(start, end)
        selected = self._select(self._cache, criteria, now)
        results = []
        current = start
        while current <= end:
            month = current.replace(day=1)
            export = selected.get(month)
            if current == start or current == month:
                if checkpoint is not None:
                    checkpoint(len(results))
                days = {d.date: d for d in export.days} if export else {}
            if export is None:
                results.append(Result(current, "missing", criteria=criteria))
            else:
                stale = now - export.observed_at > self.max_age
                day = None if stale else days.get(current)
                results.append(
                    Result(
                        current,
                        day.status if day else "stale" if stale else "missing",
                        day.price_minor if day else None,
                        export.observed_at,
                        export.currency,
                        export.verified if day else False,
                        criteria=criteria,
                        first_month=export.first_month,
                    )
                )
            if current == end:
                break
            current += timedelta(days=1)
        return results
