"""One worker round of strictly serialized, opt-in ezTravel detail queries."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
import os
import math
from pathlib import Path
import time
from types import SimpleNamespace

import request_ledger
import state_util

from .contracts import TaskSpec

CACHE_TTL = timedelta(minutes=15)
MIN_DELAY_SECONDS = 1.0
_IN_FLIGHT = "detail_in_flight"


class StopQuery(Exception):
    """Stop this round. Count even the HTTP request that caused a stop."""

    def __init__(self, reason: str, requests: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.requests = requests


def _client(spec: TaskSpec):
    """Isolate legacy module globals, never registering config or scraper in sys.modules."""
    path = Path(__file__).resolve().parents[1] / "scraper.py"
    module = spec_from_file_location("_detail_scraper", path)
    client = module_from_spec(module)
    client._detail_config = SimpleNamespace(
        FROM_CITY=spec.origin,
        TO_CITY=spec.destination,
        RESOURCE_TYPES=spec.sources,
        # CLI-only fields, unused by query_one_resource.
        START_DATE=spec.start_date,
        END_DATE=spec.end_date,
        TARGET_PRICE=1,
    )
    module.loader.exec_module(client)
    return client


def _read(path):
    if path.is_symlink():
        raise OSError("unexpected symlink")
    try:
        return state_util._read_dict_strict(path)
    except FileNotFoundError:
        return {}


def _check_cooldown(state):
    if "request_blocked" in state:
        raise StopQuery("rate_limited")
    if "rate_limit_issued_at" in state and "rate_limit_until" not in state:
        raise StopQuery("rate_limited")
    for field in ("rate_limit_until", "rate_limit_issued_at"):
        if field in state:
            value = state[field]
            if (
                type(value) not in (float, int)
                or not math.isfinite(value)
                or value > time.time()
            ):
                raise StopQuery("rate_limited")
    if (
        "rate_limit_issued_at" in state
        and state["rate_limit_until"] < state["rate_limit_issued_at"]
    ):
        raise StopQuery("rate_limited")


def _reserve_request(path):
    # The CLI already refuses any request_blocked state. Leave this guard in
    # place across crashes and failed cooldown writes, even after releasing flock.
    with state_util.state_lock(path):
        state = _read(path)
        _check_cooldown(state)
        state["request_blocked"] = _IN_FLIGHT
        state_util.atomic_write_json(path, state, indent=1)


def _finish_request(path, **fields):
    # Clear the guard and install the actual restriction in a single replace.
    with state_util.state_lock(path):
        state = state_util._read_dict_strict(path)
        if state.pop("request_blocked", None) != _IN_FLIGHT:
            raise OSError("request guard changed")
        state_util.atomic_write_json(path, state | fields, indent=1)


def _save_cooldown(path, client, error):
    fields = {}
    if error.status_code in client.ACCESS_DENIED_STATUSES:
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
                > client.LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS
            ),
        )
    _finish_request(path, **fields)


def _cache_hit(row):
    status, price, complete = row["status"], row["price_minor"], row["complete"]
    if (
        type(complete) is not bool
        or status not in ("price", "sold_out", "error")
        or (status == "price" and (type(price) is not int or not 0 < price < 2**63))
        or (status != "price" and price is not None)
        or (status == "error" and complete)
    ):
        raise StopQuery("provider")
    return dict(
        status=status,
        price_minor=price,
        complete=complete,
        verified=False,
        observed_at=datetime.fromisoformat(row["observed_at"]),
        requests=0,
    )


def _observation(result, now):
    ok, price, _ = result
    amount = None
    if ok and price is not None:
        minor = Decimal(str(price)) * 100
        if 0 < minor < 2**63 and minor == minor.to_integral_value():
            amount = int(minor)
        else:
            ok = False
    return dict(
        status="error" if not ok else "sold_out" if amount is None else "price",
        price_minor=amount,
        complete=ok and not result.causes,
        verified=False,
        observed_at=now,
    )


class DetailProvider:
    def __init__(self, data_dir: Path, *, allow_live: bool = False):
        self._state = Path(data_dir) / ".scraper_state.json"
        self._ledger = request_ledger.ledger_path_for_state_file(self._state)
        self._cache = self._state.with_name(".scraper_state.json.detail")
        self._live = allow_live is True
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
        self._spec = None
        self._client = None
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

    def _fetch(self, spec, day, source, now):
        _check_cooldown(_read(self._state))
        key = f"{spec.origin}>{spec.destination}|{day}|{source}"
        cache = _read(self._cache)
        entries = {
            k: v
            for k, v in cache.get("entries", {}).items()
            if timedelta(0)
            <= now - datetime.fromisoformat(v["observed_at"])
            < CACHE_TTL
        }
        if key in entries:
            return _cache_hit(entries[key])

        if self._spec != spec:
            self._client = _client(spec)
            self._spec = spec
        client = self._client
        last_response = cache.get("last_response_at", 0)
        if type(last_response) not in (int, float) or not math.isfinite(last_response):
            raise StopQuery("rate_limited")
        remaining = last_response + MIN_DELAY_SECONDS - time.time()
        if remaining > MIN_DELAY_SECONDS:
            raise StopQuery("rate_limited")  # local clock rolled back
        if remaining > 0:
            time.sleep(remaining)
        _reserve_request(self._state)
        try:
            request_ledger.record_attempt(
                self._ledger, budget=request_ledger.DAILY_REQUEST_BUDGET
            )
        except (
            request_ledger.BudgetExhausted,
            request_ledger.UnverifiableClockRollbackError,
        ):
            _finish_request(self._state)
            raise StopQuery("budget") from None
        except Exception:
            _finish_request(self._state)
            raise
        self._attempted = 1
        try:
            result = client.query_one_resource(day, source)
        except client._RateLimitedError as exc:
            _save_cooldown(self._state, client, exc)
            raise StopQuery("rate_limited", 1) from None

        row = _observation(result, now)
        entries[key] = dict(row, observed_at=now.isoformat())
        state_util.atomic_write_json(
            self._cache, dict(last_response_at=time.time(), entries=entries)
        )
        _finish_request(self._state)
        return dict(row, requests=1)
