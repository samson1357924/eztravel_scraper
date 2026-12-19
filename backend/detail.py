"""One worker round of strictly serialized, opt-in ezTravel detail queries."""

from datetime import date, datetime, timedelta, timezone
import os
import math
from pathlib import Path
import time

import cli_policy
import request_ledger
import scraper
import state_util

from .contracts import FlightInfo, TaskSpec, validate_offers
from .maintenance import legacy_price_minor

CACHE_TTL = timedelta(minutes=15)
MIN_DELAY_SECONDS = 1.0
_IN_FLIGHT = "detail_in_flight"


class StopQuery(Exception):
    """Stop this round. Count even the HTTP request that caused a stop."""

    def __init__(self, reason: str, requests: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.requests = requests


def _read(path):
    if path.is_symlink():
        raise OSError("unexpected symlink")
    try:
        return state_util._read_dict_strict(path)
    except FileNotFoundError:
        return {}


def _check_cooldown(state):
    now = time.time()
    if (
        "request_blocked" in state
        or not math.isfinite(now)
        or cli_policy._active_cooldown_state_unverifiable(state, now)
        or state.get("rate_limit_until", now) > now
    ):
        raise StopQuery("rate_limited")


def _reserve_request(path):
    # The CLI already refuses any request_blocked state. Leave this guard in
    # place across crashes and failed cooldown writes, even after releasing flock.
    with state_util.state_lock(path):
        state = _read(path)
        _check_cooldown(state)
        state["request_blocked"] = _IN_FLIGHT
        state_util.atomic_write_json(path, state, indent=1, require_dir_sync=True)


def _finish_request(path, **fields):
    # Clear the guard and install the actual restriction in a single replace.
    with state_util.state_lock(path):
        state = state_util._read_dict_strict(path)
        if state.pop("request_blocked", None) != _IN_FLIGHT:
            raise OSError("request guard changed")
        state_util.atomic_write_json(
            path, state | fields, indent=1, require_dir_sync=True
        )


def _save_cooldown(path, error):
    fields = {}
    if error.status_code in scraper.ACCESS_DENIED_STATUSES:
        fields["request_blocked"] = f"http_{error.status_code}"
    elif error.retry_after_clamped:
        fields["request_blocked"] = "retry_after_out_of_range"
    elif error.clock_unavailable:
        fields["request_blocked"] = "clock_unavailable"
    if not error.clock_unavailable:
        fields.update(
            rate_limit_until=max(
                error.retry_after_deadline,
                error.retry_after_issued_at + MIN_DELAY_SECONDS,
            ),
            rate_limit_issued_at=error.retry_after_issued_at,
            rate_limit_extended=(
                error.retry_after_seconds
                > scraper.LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS
            ),
        )
    _finish_request(path, **fields)


def _cache_hit(row, source):
    status, price, complete = row["status"], row["price_minor"], row["complete"]
    if (
        type(complete) is not bool
        or status not in ("price", "sold_out", "error")
        or (status == "price" and (type(price) is not int or not 0 < price < 2**63))
        or (status != "price" and price is not None)
        or (status == "error" and complete)
    ):
        raise StopQuery("provider")
    flight = None
    if status == "price" and "flight" in row:
        try:
            flight = (
                FlightInfo.model_validate(row["flight"]).model_dump(exclude_none=True) or None
            )
        except ValueError:
            # Optional display labels cannot invalidate a checked fare.
            pass
    offers = None
    if status == "price" and "offers" in row:
        try:
            checked = validate_offers(row["offers"], source, price)
            if checked and checked[0].get("flight") == flight:
                offers = checked
        except (TypeError, ValueError):
            # Legacy or damaged optional details cannot replace the winner.
            pass
    return dict(
        status=status,
        price_minor=price,
        complete=complete,
        verified=False,
        observed_at=datetime.fromisoformat(row["observed_at"]),
        requests=0,
        **({"flight": flight} if flight else {}),
        **({"offers": offers} if offers else {}),
    )


def _observation(result, now):
    ok, amount, _ = result
    return dict(
        status="error" if not ok else "sold_out" if amount is None else "price",
        price_minor=amount,
        complete=ok and not result.causes,
        verified=False,
        observed_at=now,
        **({"flight": result.flight} if result.flight else {}),
        **({"offers": result.offers} if result.offers else {}),
    )


class DetailProvider:
    def __init__(self, data_dir: Path, *, allow_live: bool = False):
        self._state = Path(data_dir) / ".scraper_state.json"
        if ".." in self._state.parent.parts:
            raise StopQuery("config")
        self._ledger = request_ledger.ledger_path_for_state_file(self._state)
        self._cache = self._state.with_name(".scraper_state.json.detail")
        self._live = allow_live is True
        self.deadline: float | None = None
        self._fd = None

    def __enter__(self):
        if self._fd is not None or state_util.fcntl is None:
            raise StopQuery("provider")
        try:
            directory = self._state.parent
            if directory.is_symlink() or directory.stat().st_mode & 0o077:
                raise StopQuery("config")
            self._fd = state_util.try_acquire_lock(self._state)
        except OSError:
            raise StopQuery("provider") from None
        if self._fd is None:
            raise StopQuery("provider")
        self._stop = None
        return self

    def __exit__(self, *_):
        fd, self._fd = self._fd, None
        os.close(fd)

    def fetch(self, spec: TaskSpec, day: date, source: str, now: datetime) -> dict:
        if self._fd is None:
            raise StopQuery("provider")
        if self._stop:
            raise StopQuery(self._stop)
        if (
            not self._live
            or spec.mode != "detail"
            or source not in ("Ct", "EzTravel")
            or source not in spec.sources
            or type(day) is not date
            or now.utcoffset() is None
        ):
            raise StopQuery("config")
        self._attempted = 0
        try:
            return self._fetch(spec, day, source, now.astimezone(timezone.utc))
        except StopQuery as exc:
            self._stop = exc.reason
            raise
        except (Exception, SystemExit):
            # Never return a raw HTTP, filesystem or legacy bootstrap error.
            self._stop = "provider"
            raise StopQuery(self._stop, self._attempted) from None

    def _remaining(self):
        if self.deadline is None:
            return math.inf
        return max(0.0, self.deadline - time.monotonic())

    def _request_timeout(self):
        # Requests applies the same limit separately to connect and read.
        remaining = self._remaining()
        if not remaining:
            raise StopQuery("timeout", self._attempted)
        # Count attempts only at the POST boundary, independently of the ledger.
        self._attempted = 1
        return min(scraper.API_TIMEOUT, remaining / 2)

    def _fetch(self, spec, day, source, now):
        _check_cooldown(_read(self._state))
        key = f"{spec.origin}>{spec.destination}|{day}|{source}"
        if spec.direct_only:
            key += "|direct"
        cache = _read(self._cache)
        entries = {
            k: v
            for k, v in cache.get("entries", {}).items()
            if timedelta(0)
            <= now - datetime.fromisoformat(v["observed_at"])
            < CACHE_TTL
        }
        if not self._remaining():
            raise StopQuery("timeout")
        if key in entries:
            return _cache_hit(entries[key], source)

        last_response = cache.get("last_response_at", 0)
        if type(last_response) not in (int, float) or not math.isfinite(last_response):
            raise StopQuery("rate_limited")
        remaining = last_response + MIN_DELAY_SECONDS - time.time()
        if remaining > MIN_DELAY_SECONDS:
            raise StopQuery("rate_limited")  # local clock rolled back
        if remaining > 0:
            if remaining >= self._remaining():
                raise StopQuery("timeout")
            time.sleep(remaining)
        if not self._remaining():
            raise StopQuery("timeout")
        _reserve_request(self._state)
        try:
            # Establishing the guard can itself block on the state lock or fsync.
            if not self._remaining():
                raise StopQuery("timeout")
            request_ledger.record_attempt(
                self._ledger, budget=request_ledger.DAILY_REQUEST_BUDGET
            )
        except request_ledger.BudgetExhausted:
            _finish_request(self._state)
            raise StopQuery("budget") from None
        except Exception:
            _finish_request(self._state)
            raise
        # Never refund a successful reservation, even if preparation times out.
        try:
            if not self._remaining():
                raise StopQuery("timeout")
            result = scraper.query_detail(
                day,
                source,
                origin=spec.origin,
                destination=spec.destination,
                direct_only=spec.direct_only,
                to_minor=lambda price: legacy_price_minor(price, 2**63 - 1),
                get_timeout=self._request_timeout,
                deadline=self.deadline,
            )
        except StopQuery:
            # The preflight callback stopped the request before POST.
            _finish_request(self._state)
            raise
        except scraper._RateLimitedError as exc:
            _save_cooldown(self._state, exc)
            raise StopQuery("rate_limited", 1) from None

        # Keep pacing durable even when a late response cannot supply a fare.
        if result.deadline_timed_out or not self._remaining():
            row = None
        else:
            row = _observation(result, now)
            entries[key] = dict(row, observed_at=now.isoformat())
        state_util.atomic_write_json(
            self._cache,
            dict(last_response_at=time.time(), entries=entries),
            require_dir_sync=True,
        )
        _finish_request(self._state)
        if row is None or not self._remaining():
            raise StopQuery("timeout", self._attempted)
        return dict(row, requests=1)
