"""One worker round of strictly serialized, opt-in ezTravel detail queries."""

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from hashlib import sha256
import json
import logging
import os
import math
from pathlib import Path
from threading import local
import time

import requests
from urllib3.exceptions import HTTPError

import cli_policy
import timing_policy
import request_ledger
import scraper
import state_util

from . import stops
from .catalog import validate_observation_catalog
from .contracts import checked_itineraries, DetailDiagnostic, FlightInfo, TaskSpec, validate_offers, validate_projections
from .maintenance import legacy_price_minor

CACHE_TTL = timedelta(minutes=15)
MIN_FRESH_TTL = timedelta(minutes=1)
INCOMPLETE_CACHE_TTL = timedelta(minutes=2)
TIMEOUT_CACHE_TTL = timedelta(seconds=60)
MIN_DELAY_SECONDS = 1.0
RETRY_DELAY_SECONDS = 2.0
MAX_CONDITION_BYTES = 2_000_000
# Unlike a transport failure, a rejected prices body can conceal duplicate IDs.
# Pass a non-list to the matching layer so it blocks unverifiable joins.
OVERSIZED_PRICES = object()
MAX_CATALOG_CACHE_BYTES = 4 * 1024 * 1024
_IN_FLIGHT = "detail_in_flight"


class _SkipOptionalRequest(Exception):
    """Leave capacity for the remaining list requests."""


class StopQuery(Exception):
    """Stop this round. Count even the HTTP request that caused a stop."""

    def __init__(self, reason: str, requests: int = 0, *, detail=None, source=None, response_facts=None, origin=None):
        super().__init__(reason)
        self.reason = reason
        self.origin = origin
        self.response_facts = response_facts
        self.detail = detail
        self.source = source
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
    if "request_blocked" in state:
        marker = state["request_blocked"]
        detail = marker if marker in ("http_401", "http_403", "access_page", _IN_FLIGHT) else "blocked"
        if marker in ("clock_unavailable", "retry_after_out_of_range"):
            code = state.get("blocked_http_status")
            if type(code) is int and code in (429, 503):
                detail = f"http_{code}"
        raise StopQuery("rate_limited", detail=detail, origin="local_guard")
    if not math.isfinite(now) or cli_policy._active_cooldown_state_unverifiable(state, now):
        raise StopQuery("rate_limited", detail="blocked", origin="local_guard")
    if state.get("rate_limit_until", now) > now:
        raise StopQuery("rate_limited", detail="cooldown", origin="local_guard")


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


def _save_cooldown(path, error, *, access_page=False):
    if access_page and (type(error.status_code) is not int or error.status_code != 200):
        raise ValueError("access_page requires HTTP 200")
    fields = {}
    if access_page:
        fields["request_blocked"] = "access_page"
    elif error.status_code in scraper.ACCESS_DENIED_STATUSES:
        fields["request_blocked"] = f"http_{error.status_code}"
    elif error.retry_after_clamped:
        fields["request_blocked"] = "retry_after_out_of_range"
    elif error.clock_unavailable:
        fields["request_blocked"] = "clock_unavailable"
    if "request_blocked" in fields:
        fields["blocked_http_status"] = error.status_code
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
    fields["detail_stop"] = scraper._stop_event(error, fields)
    if access_page:
        fields["detail_stop"]["reason"] = "access_page"
    _finish_request(path, **fields)


def _stop_response(response, started_ns):
    headers = None
    try:
        now = time.time()
        headers = response.headers
        raw = headers.get("Retry-After")
        if raw is None and "Retry-After" in headers:
            raw = ""  # Present but invalid, not an absent header.
        info = scraper._retry_after_cooldown_info(raw, now)
    except Exception:
        info = None
    values = info or {}
    refusal = scraper._RateLimitedError(
        "condition request stopped", response.status_code,
        retry_after_seconds=values.get("seconds"),
        retry_after_deadline=values.get("deadline"),
        retry_after_issued_at=values.get("issued_at"),
        retry_after_evidence=values.get("evidence", "unreadable"),
        retry_after_clamped=values.get("clamped"),
        clock_unavailable=info is None,
        redact=scraper._redact_without_config,
    )
    refusal.stop_facts = scraper._stop_facts(headers, started_ns)
    return refusal


def _cache_policy(row):
    # Only original, validated evidence can shorten the error/partial backoff.
    # Stored expiry is display metadata, never the authority for cache reuse.
    facts = row.get("diagnostic")
    if not isinstance(facts, dict):
        return CACHE_TTL, None
    try:
        info = DetailDiagnostic.model_validate(facts | {"cache_expires_at": None})
    except ValueError:
        return CACHE_TTL, None
    if row.get("short_incomplete") is True and _recoverable(row, info):
        return INCOMPLETE_CACHE_TTL, info
    return (TIMEOUT_CACHE_TTL if _list_timeout(row, info) else CACHE_TTL), info


def _recoverable(row, info):
    others = row.get("other_scopes")
    if (
        info is None or info.cached or info.http_status != 200
        or info.reason != "invalid_response"
        or row.get("complete") is not False or row.get("status") != "price" or not row.get("offers")
        or type(row.get("price_minor")) is not int or row["price_minor"] <= 0
    ):
        return False
    if not info.coverage:
        return others is None
    if (
        not isinstance(others, dict) or len(others) != 2
        or not others.keys() < info.coverage.keys()
    ):
        return False
    selected, = info.coverage.keys() - others.keys()
    counts = info.coverage[selected]
    return counts.routes > 0 and bool(counts.issues) and counts.issues.keys() <= {"price", "truncated"}


def _list_timeout(row, info):
    return (
        row.get("status") == "error"
        and row.get("complete") is False
        and "price_minor" in row and row["price_minor"] is None
        and not info.cached
        and info.reason in ("connect_timeout", "read_timeout")
        and (info.http_status is None or (
            info.reason == "read_timeout" and 200 <= info.http_status < 300
        ))
    )


def _reader_interval(spec, now):
    minutes = spec.interval_minutes
    if getattr(spec, "promotion", None) is not None:
        minutes = spec.effective_interval(now)
    return timedelta(minutes=minutes)


def _fresh_ttl(row, observed_at, interval, now):
    # Only usable results follow the reader's cadence. A scoped gap is a
    # successful list with no selected fare. Errors and partials keep backoff.
    if interval > CACHE_TTL or not (
        (row["status"] in ("price", "sold_out") and row["complete"] is True)
        or row["status"] == "scope_gap"
    ):
        return CACHE_TTL
    # enqueue_due advances from enqueue time. Later sources and retries may
    # have much newer observations. Still deduplicate a newly arrived result
    # when the queue or a long round consumed almost the whole interval.
    delay = timedelta(0)
    if "scheduled_at" in row:
        try:
            delay = max(delay, observed_at - datetime.fromisoformat(row["scheduled_at"]))
        except (ValueError, TypeError, OverflowError):
            pass  # Optional metadata cannot invalidate a usable observation.
    elapsed = timedelta(0)
    if "completed_at" in row:
        try:
            completed_at = datetime.fromisoformat(row["completed_at"])
            if observed_at <= completed_at <= now:
                elapsed = completed_at - observed_at
        except (ValueError, TypeError, OverflowError):
            pass  # Older or damaged entries fall back to observation time.
    return min(CACHE_TTL, max(elapsed + MIN_FRESH_TTL, interval - delay))


def _diagnostic(row, observed_at, *, cached, fresh_ttl):
    ttl, info = _cache_policy(row)
    ttl = min(ttl, fresh_ttl)
    try:
        expires = observed_at + ttl
    except OverflowError:
        expires = None
    info = (info or DetailDiagnostic(cached=cached)).for_observation(row["status"], row["complete"])
    return info.model_copy(update={"cached": cached, "cache_expires_at": expires}).model_dump(
        mode="json", exclude_none=True
    )


def _cache_hit(row, source, *, scoped=False, fresh_ttl=CACHE_TTL):
    status, price, complete = row["status"], row["price_minor"], row["complete"]
    if (
        type(complete) is not bool
        or (status not in ("price", "sold_out", "error") and not (scoped and status == "scope_gap"))
        or (status == "price" and (type(price) is not int or not 0 < price < 2**63))
        or (status != "price" and price is not None)
        or (status in ("error", "scope_gap") and complete)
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
        raw = row["offers"]
        try:
            checked = validate_offers(raw, source, price)
            if checked and checked[0].get("flight") == flight:
                offers = checked
        except (TypeError, ValueError):
            # Legacy or damaged optional details cannot replace the winner.
            pass
        # Dedicated summaries may omit legs. Supplied route evidence must
        # survive validation so checked_itineraries can verify the search.
        if not scoped and raw is not None:
            if not isinstance(raw, list) or any(
                isinstance(item, dict) and "itinerary" in item
                and (offers is None or item["itinerary"] is None)
                for item in raw
            ):
                raise StopQuery("provider")
    observed_at = datetime.fromisoformat(row["observed_at"])
    return dict(
        status=status,
        price_minor=price,
        complete=complete,
        verified=False,
        observed_at=observed_at,
        diagnostic=_diagnostic(row, observed_at, cached=True, fresh_ttl=fresh_ttl),
        requests=0,
        **({"flight": flight} if flight else {}),
        **({"offers": offers} if offers else {}),
    )


def _scoped_cache_hit(row, spec, day, source, fresh_ttl):
    hit = _cache_hit(row, source, scoped=True, fresh_ttl=fresh_ttl)
    others = row.get("other_scopes")
    if others is None and hit["status"] == "error":
        return hit
    if not isinstance(others, dict) or set(others) != {"all", "direct", "connecting"} - {spec.fare_scope}:
        raise StopQuery("provider")
    selected = {key: row.get(key) for key in ("status", "complete", "price_minor", "flight", "offers")}
    coverage = hit["diagnostic"].get("coverage")
    if coverage is None:
        raise StopQuery("provider")
    checked_scopes = validate_projections(
        {spec.fare_scope: selected, **others}, source, spec, day.isoformat(), coverage=coverage
    )
    hit["other_scopes"] = {}
    for scope in others:
        checked = checked_scopes[scope]
        hit["other_scopes"][scope] = {
            key: value for key, value in checked.items() if key == "price_minor" or value is not None
        }
    return hit


def _catalog_digest(key, entry, catalog):
    # Bind the payload to this particular request and summary, including its
    # timestamp. A stale file after an interrupted write is a summary-only hit.
    summary = {k: v for k, v in entry.items() if k != "catalog_digest"}
    return sha256(json.dumps([key, summary, catalog], sort_keys=True).encode()).hexdigest()


def _read_catalogs(path):
    try:
        return state_util._read_dict_strict(path, max_bytes=MAX_CATALOG_CACHE_BYTES)
    except (OSError, ValueError):
        return {}


def _restore_catalog(path, key, entry, hit, spec, day, source):
    digest = entry.get("catalog_digest")
    if not isinstance(digest, str) or len(digest) != 64:
        return
    catalog = _read_catalogs(path).get(digest)
    if catalog is None or _catalog_digest(key, entry, catalog) != digest:
        return
    try:
        hit["catalog"] = validate_observation_catalog(
            catalog, source, spec, day.isoformat(),
            {spec.fare_scope: hit, **hit.get("other_scopes", {})},
            coverage=hit["diagnostic"].get("coverage"),
        )
    except (TypeError, ValueError, LookupError, OverflowError):
        # A missing or inconsistent optional payload never prompts a refresh.
        pass


def _save_catalog(path, entries, key, catalog):
    # Independently replace the optional file *after* committing pacing and
    # summaries. Keep newer catalogs first, evicting only whole payloads.
    try:
        if path.is_symlink():
            return
        previous = _read_catalogs(path)
        current = entries[key]["catalog_digest"]
        previous.pop(current, None)
        previous[current] = catalog
        active = {row["catalog_digest"] for row in entries.values()
                  if isinstance(row.get("catalog_digest"), str)}
        remaining = MAX_CATALOG_CACHE_BYTES
        retained = {}
        for digest, payload in reversed(previous.items()):
            if digest not in active:
                continue
            # One pair's braces cost the same two bytes as the ", " between
            # pairs in state_util.atomic_write_json's unindented JSON.
            size = len(json.dumps({digest: payload}, ensure_ascii=False).encode())
            if size <= remaining:
                retained[digest] = payload
                remaining -= size
        state_util.atomic_write_json(path, dict(reversed(retained.items())))
    except (OSError, ValueError):
        pass  # Summary reuse and fresh catalog storage remain available.


def _observation(result, now):
    ok, amount, _ = result
    row = dict(
        status="error" if not ok else "sold_out" if amount is None else "price",
        price_minor=amount,
        complete=ok and not result.causes,
        verified=False,
        observed_at=now,
        **({"flight": result.flight} if result.flight else {}),
        **({"offers": result.offers} if result.offers else {}),
    )
    if getattr(result, "other_scopes", None) is not None:
        row["other_scopes"] = result.other_scopes
        # A successful scoped list without a selected fare does not prove
        # unavailability, even if the unrestricted list was empty.
        if ok and amount is None:
            row.update(status="scope_gap", complete=False)
    facts = getattr(result, "diagnostic", None)
    if isinstance(facts, dict):
        row["diagnostic"] = dict(facts, cached=False)
    return row


def _condition_source(endpoint, data):
    # Prices carry one source token, penalties an explicit resourceType.
    # Never retain the token or assume the last list's source.
    if type(data) is dict:
        if endpoint == "penalties":
            source = data.get("resourceType")
            if type(source) is str and source in ("Ct", "EzTravel"):
                return source
        elif endpoint == "prices" and ("ctripToken" in data) != ("eztravelToken" in data):
            from .fare_matching import _handle

            if "ctripToken" in data:
                return "Ct" if _handle(data["ctripToken"]) else None
            return "EzTravel" if _handle(data["eztravelToken"]) else None
    return None


_dispatch = local()


@contextmanager
def reserve_round(root):
    """Hand off one flock to the first synchronous detail or calendar provider."""
    path = Path(root) / stops.STATE
    reserved = {}

    def acquire():
        try:
            fd = state_util.try_acquire_lock(path)
        except OSError:
            logging.getLogger(__name__).warning("Online round unavailable")
            return False
        if fd is None:
            return False
        reserved[path] = fd
        return True

    previous = getattr(_dispatch, "reserved", None)
    _dispatch.reserved = reserved
    try:
        yield acquire
    finally:
        _dispatch.reserved = previous
        if path in reserved:  # claim failed, expired window, or no provider entered
            os.close(reserved.pop(path))


class DetailProvider:
    def __init__(self, data_dir: Path, *, allow_live: bool = False):
        self._state = Path(data_dir) / ".scraper_state.json"
        if ".." in self._state.parent.parts:
            raise StopQuery("config")
        self._ledger = request_ledger.ledger_path_for_state_file(self._state)
        self._cache = self._state.with_name(".scraper_state.json.detail")
        self._catalog_cache = self._cache.with_suffix(".detail.catalog")
        self.collect_catalog = False
        self._live = allow_live is True
        self._notification = False
        self.pacing = (False, MIN_DELAY_SECONDS, MIN_DELAY_SECONDS)
        self._retry_spacing = MIN_DELAY_SECONDS
        self.deadline: float | None = None
        self.cancelled = None
        self.scheduled_at: datetime | None = None
        self.now = None
        self.retry_now = None
        self.remaining_pairs = 0
        self._fd = None

    def __enter__(self):
        if self._fd is not None or state_util.fcntl is None:
            raise StopQuery("provider")
        try:
            directory = self._state.parent
            if directory.is_symlink() or directory.stat().st_mode & 0o077:
                raise StopQuery("config")
            reserved = getattr(_dispatch, "reserved", None)
            if reserved and self._state in reserved:
                self._fd = reserved.pop(self._state)
            else:
                self._fd = state_util.try_acquire_lock(self._state)
            if self._fd is None and stops.current(directory).kind == "clear":
                # Clear may be visible just before release unlocks the round.
                # Retry only that lock, without depending on history writers.
                until = time.monotonic() + min(0.25, self._remaining())
                while self._fd is None:
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.025, remaining))
                    if time.monotonic() >= until:
                        break
                    self._fd = state_util.try_acquire_lock(self._state)
                if self._fd is None and not self._remaining():
                    raise StopQuery("timeout")
        except OSError:
            raise StopQuery("provider") from None
        if self._fd is None:
            raise StopQuery("provider")
        self._stop = None
        self._budget_deferred = False
        self.extra_requests = 0
        self._retried = False
        self.remaining_pairs = 0
        self._referer = None
        return self

    def __exit__(self, *_):
        fd, self._fd = self._fd, None
        os.close(fd)

    def fetch(self, spec: TaskSpec, day: date, source: str, now: datetime, *, matching=None, expansion=None) -> dict:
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
        self._prior_attempts = 0
        try:
            self.prepare_conditions(spec)
            return self._fetch(spec, day, source, now.astimezone(timezone.utc), matching, expansion)
        except StopQuery as exc:
            self._stop = exc.reason
            exc.requests = self._prior_attempts + self._attempted
            raise
        except (Exception, SystemExit):
            # Never return a raw HTTP, filesystem or legacy bootstrap error.
            self._stop = "provider"
            raise StopQuery(self._stop, self._prior_attempts + self._attempted) from None

    def _remaining(self):
        if self.deadline is None:
            return math.inf
        return max(0.0, self.deadline - time.monotonic())

    def _check_cancelled(self):
        if self.cancelled is not None and self.cancelled():
            raise StopQuery("cancelled")

    def _wait(self, seconds):
        """Wait the full pacing interval while keeping long waits observable."""
        until = time.monotonic() + seconds
        while seconds > 5:
            time.sleep(5)
            self._check_cancelled()
            if not self._remaining():
                raise StopQuery("timeout")
            # The detail worker supplies a heartbeat clock. Calendar's
            # cancellation checkpoint already publishes its heartbeat.
            if self.retry_now is not None:
                self.retry_now()
            # Checkpoint I/O also counts towards the sampled interval.
            seconds = max(0, until - time.monotonic())
            if self._remaining() <= seconds:
                raise StopQuery("timeout")
        if seconds > 0:
            time.sleep(seconds)

    def _request_timeout(self, *, retry=False):
        # Requests applies the same limit separately to connect and read.
        self._check_cancelled()
        remaining = self._remaining()
        if not remaining:
            raise StopQuery("timeout", self._attempted)
        if retry and remaining <= self._retry_seconds():
            raise _SkipOptionalRequest()
        # Count attempts only at the POST boundary, independently of the ledger.
        self._attempted = 1
        return min(scraper.API_TIMEOUT, remaining / 2)

    def prepare_conditions(self, spec, *, notification=False):
        # Only Worker.supplement opts in after checking delivery eligibility.
        self.pacing = (spec.request_jitter_enabled, spec.request_delay_min_seconds, spec.request_delay_max_seconds)
        self._notification = notification and spec.notify_conditions
        self._referer = (
            "https://flight.eztravel.com.tw/tickets-oneway-"
            f"{spec.origin.lower()}-{spec.destination.lower()}/"
        )

    def post_matched(self, endpoint, data):
        """Preserve the distinction between data=null and a failed exchange."""
        from .fare_matching import BUDGET_DEFERRED, NO_REQUEST, REQUEST_FAILED

        before = self.extra_requests
        self._valid_reply = False
        self._budget_deferred = False
        self._oversized_prices = False
        self._received_prices = False
        try:
            value = self.post(endpoint, data)
        except StopQuery as exc:
            # Pacing writes or the deadline can stop a request after its body
            # arrives. Preserve the stop and signal that IDs could not be checked.
            if self._received_prices:
                exc.unscannable_prices = True
            raise
        if self._oversized_prices:
            return OVERSIZED_PRICES
        if value is not None or self._valid_reply:
            return value
        if self.extra_requests == before:
            return BUDGET_DEFERRED if self._budget_deferred else NO_REQUEST
        return REQUEST_FAILED

    def post(self, endpoint, data):
        """Only for in-memory matches from this live provider, never replayed."""
        if self._fd is None:
            raise StopQuery("provider")
        if self._stop:
            raise StopQuery(self._stop)
        if not self._live or not self._referer or endpoint not in ("prices", "penalties"):
            raise StopQuery("config")
        self._attempted = 0
        try:
            _check_cooldown(_read(self._state))
            cache = _read(self._cache)
            with self._request(cache, supplement=True, source=_condition_source(endpoint, data)):
                result = self._post_conditions(endpoint, data)
            if not self._remaining():
                raise StopQuery("timeout", self._attempted)
            return result
        except _SkipOptionalRequest:
            return None
        except StopQuery as exc:
            self._stop = exc.reason
            raise
        except (Exception, SystemExit):
            self._stop = "provider"
            raise StopQuery(self._stop, self._attempted) from None

    def _post_conditions(self, endpoint, data):
        client, transaction = scraper.generate_ids()
        head = dict(clientID=client, transactionID=transaction,
                    userAgent=scraper.USER_AGENT, appid=scraper.APP_ID)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "appid": scraper.APP_ID,
            "clientid": client,
            "transactionid": transaction,
            "Origin": "https://flight.eztravel.com.tw",
            "Referer": self._referer,
            "User-Agent": scraper.USER_AGENT,
        }
        timeout = self._request_timeout()
        response = None
        self.extra_requests += 1
        started_ns = time.monotonic_ns()
        try:
            response = requests.post(
                scraper.API_URL.rsplit("/", 1)[0] + "/" + endpoint,
                json={"head": head, "data": data},
                headers=headers, timeout=timeout, stream=True, allow_redirects=False,
                hooks={"response": scraper._disable_redirect_body},
            )
            status = response.status_code
            if status in scraper.STOP_STATUSES:
                raise _stop_response(response, started_ns)
            if status != 200 or not self._remaining():
                return None
            raw = bytearray()
            # A streaming read that waits for a full chunk can stall on a
            # trickle of bytes long after an optional lookup should end.
            if isinstance(response, requests.Response) and hasattr(response.raw, "read1"):
                chunks = iter(lambda: response.raw.read1(16384, decode_content=True), b"")
            else:
                chunks = response.iter_content(chunk_size=16384)
            for chunk in chunks:
                if endpoint == "prices" and chunk:
                    self._received_prices = True
                if len(raw) + len(chunk) > MAX_CONDITION_BYTES:
                    self._oversized_prices = endpoint == "prices"
                    return None
                if not self._remaining():
                    return None
                raw.extend(chunk)
            body = json.loads(
                raw, parse_float=Decimal,
                object_pairs_hook=state_util._object_pairs_no_duplicates,
                parse_constant=state_util._reject_json_constant,
            )
            code = body["head"]["code"]
            if type(code) is int and code == 0 and "data" in body:
                self._valid_reply = True
                return body["data"]
        except (requests.RequestException, HTTPError, TimeoutError) as exc:
            if timeout < scraper.API_TIMEOUT and scraper._is_timeout_error(exc):
                raise StopQuery("timeout", self._attempted) from None
            return None
        except (DecimalException, ValueError, KeyError, TypeError, RecursionError):
            # No upstream text, credentials or exception messages cross this boundary.
            return None
        finally:
            scraper._close_quietly(response)
        return None

    @contextmanager
    def _request(self, cache, *, retry=False, supplement=False, source=None):
        self._begin_request(cache, retry=retry, supplement=supplement)
        try:
            yield
        except scraper._RateLimitedError as exc:
            # Use the same request source for the persisted event and StopQuery.
            safe_source = source if source in ("Ct", "EzTravel") else None
            exc.list_source = safe_source
            # A failed restriction write must leave the in-flight guard intact.
            try:
                _save_cooldown(self._state, exc)
            except (Exception, SystemExit):
                # Keep the failure semantics and the in-flight guard. Carry only
                # the safe response facts to the worker's single logging boundary.
                reason = "provider"
            else:
                reason = "rate_limited"
            raise StopQuery(
                reason, self._attempted, detail=f"http_{exc.status_code}", source=safe_source,
                origin="response", response_facts=getattr(exc, "stop_facts", None)
            ) from None
        except (Exception, SystemExit):
            self._finish_attempt(cache)
            raise
        else:
            self._finish_attempt(cache)

    def _finish_attempt(self, cache):
        # Even a malformed or late reply advances the durable pacing clock.
        # Fail closed on a failed write or crash, never unconditionally unblock.
        if self._attempted:
            cache["last_response_at"] = time.time()
            state_util.atomic_write_json(self._cache, cache, require_dir_sync=True)
        _finish_request(self._state)

    def _begin_request(self, cache, *, retry=False, supplement=False):
        last_response = cli_policy._finite_epoch_number(cache.get("last_response_at", 0))
        if last_response is None:
            raise StopQuery("rate_limited", detail="blocked", origin="local_guard")
        now = time.time()
        if last_response > now:
            raise StopQuery("rate_limited", detail="blocked", origin="local_guard")  # local clock rolled back
        spacing = self._retry_spacing if retry else timing_policy.request_delay(MIN_DELAY_SECONDS, *self.pacing)
        remaining = last_response + spacing - now
        if remaining > 0:
            if remaining >= self._remaining():
                raise StopQuery("timeout")
            self._wait(remaining)
            if time.time() < last_response:
                raise StopQuery("rate_limited", detail="blocked", origin="local_guard")
        self._check_cancelled()
        if not self._remaining():
            raise StopQuery("timeout")
        _reserve_request(self._state)
        try:
            # Establishing the guard can itself block on the state lock or fsync.
            self._check_cancelled()
            if not self._remaining():
                raise StopQuery("timeout")
            # Protect pending lists from both retries and conditions lookups
            # under the ledger lock, even when timeout retries are disabled.
            optional = retry or (supplement and self.remaining_pairs > 0)
            notification = supplement and self._notification and self.cancelled is not None
            if retry and self._remaining() <= self._retry_seconds():
                raise _SkipOptionalRequest()
            request_ledger.record_attempt(
                self._ledger, budget="notification" if notification else "general",
                holdback=self.remaining_pairs if optional else 0,
            )
        except request_ledger.BudgetExhausted:
            _finish_request(self._state)
            if not notification:
                self._budget_deferred = True
            if optional:
                raise _SkipOptionalRequest() from None
            raise StopQuery("budget") from None
        except Exception:
            _finish_request(self._state)
            raise

    def _retry_timeout(self):
        # Recheck the durable guard after any blocking ledger sync. The
        # reservation belongs to us under the round lock, never remove it here.
        state = _read(self._state)
        if state.pop("request_blocked", None) != _IN_FLIGHT:
            raise StopQuery("provider")
        _check_cooldown(state)
        return self._request_timeout(retry=True)

    def _retry_seconds(self):
        return 2 * scraper.API_TIMEOUT + self.remaining_pairs * (self.pacing[2] if self.pacing[0] else MIN_DELAY_SECONDS)

    def _retry_fits(self, delay):
        self._check_cancelled()
        _check_cooldown(_read(self._state))
        # Leave room for the other list calls and their minimum spacing.
        # The normal reservation under lock is still authoritative.
        return (
            self._remaining() > delay + self._retry_seconds()
            and request_ledger.planned_fits_budget(
                self._ledger, 1 + self.remaining_pairs,
                budget="general",
            )
        )

    def _fetch(self, spec, day, source, now, matching, expansion=None):
        _check_cooldown(_read(self._state))
        key = f"{spec.origin}>{spec.destination}|{day}|{source}"
        if spec.retain_connecting:
            key += "|scoped-v3|" + spec.fare_scope
        else:
            legacy_key = key + ("|direct" if spec.direct_only else "")
            key = legacy_key + "|dedicated-v2"
        cache = _read(self._cache)
        # A timeout can replace the cached response without restarting the
        # partial-response window. Keep only timestamps for expired responses.
        backoff = {
            k: stamp for k, stamp in cache.get("partial_since", {}).items()
            if k == key or timedelta(0) <= now - datetime.fromisoformat(stamp) < CACHE_TTL
        }
        entries = {}
        for k, v in cache.get("entries", {}).items():
            age = now - datetime.fromisoformat(v["observed_at"])
            if k == key or timedelta(0) <= age < CACHE_TTL:
                ttl, _ = _cache_policy(v)
                if timedelta(0) <= age < ttl:
                    entries[k] = v
                if ttl == INCOMPLETE_CACHE_TTL:
                    backoff[k] = v["observed_at"]
        if not self._remaining():
            raise StopQuery("timeout")
        # Apply the reader's interval only to this lookup, never to retention
        # or to other keys (including a slower task's last valid observation).
        if key in entries:
            entry = entries[key]
            observed_at = datetime.fromisoformat(entry["observed_at"])
            fresh_ttl = _fresh_ttl(entry, observed_at, _reader_interval(spec, now), now)
            if spec.retain_connecting:
                hit = _scoped_cache_hit(entry, spec, day, source, fresh_ttl)
            else:
                hit = _cache_hit(entry, source, fresh_ttl=fresh_ttl)
                checked_itineraries(hit.get("offers", []), source, spec, day.isoformat())
            if now - observed_at < fresh_ttl:
                if self.collect_catalog:
                    _restore_catalog(self._catalog_cache, key, entry, hit, spec, day, source)
                    if not self._remaining():
                        raise StopQuery("timeout")
                return hit
        # Previous dedicated searches could miss truncation. Never reuse their
        # prices or sold-out results, but respect original error backoff.
        elif not spec.retain_connecting and legacy_key in entries:
            legacy = entries[legacy_key]
            if legacy.get("status") == "error":
                return _cache_hit(legacy, source)

        cache = {"entries": entries, "last_response_at": cache.get("last_response_at", 0)}
        if backoff:
            cache["partial_since"] = backoff
        previous = datetime.fromisoformat(backoff[key]) if key in backoff else None
        retry_enabled = spec.retry_timeouts and not self._retried
        started = time.monotonic() if self.now is None else None

        def current_time():
            if self.now is not None:
                return self.now().astimezone(timezone.utc)
            return now + timedelta(seconds=time.monotonic() - started)

        def save_result(row, observed_at):
            # Prune this key only once the final attempt's clock is known.
            if previous is not None and observed_at - previous >= CACHE_TTL:
                del backoff[key]
                if not backoff:
                    cache.pop("partial_since", None)
            entries[key] = dict(row, observed_at=observed_at.isoformat())

        def attempt(observed_at, *, retry=False):
            with self._request(cache, retry=retry, source=source):
                # Never refund a successful reservation, even if preparation times out.
                if not self._remaining():
                    raise StopQuery("timeout")
                result = scraper.query_detail(
                    day,
                    source,
                    origin=spec.origin,
                    destination=spec.destination,
                    direct_only=spec.direct_only and not spec.retain_connecting,
                    **({"fare_scope": spec.fare_scope} if spec.retain_connecting else {}),
                    **({"matching": matching} if matching is not None else {}),
                    **({"expansion": expansion} if expansion is not None else {}),
                    **({"collect_catalog": True} if self.collect_catalog else {}),
                    to_minor=lambda price: legacy_price_minor(price, 2**63 - 1),
                    get_timeout=self._retry_timeout if retry else self._request_timeout,
                    deadline=self.deadline,
                )
                if result.deadline_timed_out or not self._remaining():
                    raise StopQuery("timeout")
                row = _observation(result, observed_at)
                if (
                    (previous is None or observed_at - previous >= CACHE_TTL)
                    and getattr(result, "partial_candidates", False) is True
                    and _recoverable(row, _cache_policy(row)[1])
                ):
                    row["short_incomplete"] = True
                if self.scheduled_at is not None:
                    row["scheduled_at"] = self.scheduled_at.isoformat()
                completed_at = current_time()
                if row["complete"] or row["status"] == "scope_gap":
                    row["completed_at"] = completed_at.isoformat()
                fresh_ttl = _fresh_ttl(
                    row, observed_at, _reader_interval(spec, completed_at), completed_at
                )
                row["diagnostic"] = _diagnostic(row, observed_at, cached=False, fresh_ttl=fresh_ttl)
                if retry:
                    row["diagnostic"]["retry_count"] = 1
                pending = retry_enabled and not retry and _list_timeout(
                    row, DetailDiagnostic.model_validate(row["diagnostic"])
                )
                if not pending:
                    save_result(row, observed_at)
                    if self.collect_catalog and getattr(result, "catalog", None) is not None:
                        row["catalog"] = result.catalog
                        entries[key]["catalog_digest"] = _catalog_digest(key, entries[key], result.catalog)
                    row.pop("short_incomplete", None)
                row.pop("scheduled_at", None)
                row.pop("completed_at", None)
            if not self._remaining():
                raise StopQuery("timeout")
            if "catalog" in row:
                _save_catalog(self._catalog_cache, entries, key, row["catalog"])
                if not self._remaining():
                    raise StopQuery("timeout")
            return row, pending

        row, pending = attempt(now)
        if not pending:
            return dict(row, requests=1)

        # The first attempt persisted only the pacing timestamp. Never
        # release the provider lock or re-enter through a cache lookup.
        # Draw once before budgeting. A custom pacing floor may exceed the backoff.
        self._retry_spacing = timing_policy.request_delay(MIN_DELAY_SECONDS, *self.pacing)
        retry_delay = max(self._retry_spacing,
                          timing_policy.request_delay(RETRY_DELAY_SECONDS, self.pacing[0], 2, 3))
        if self._retry_fits(retry_delay):
            self._wait(retry_delay)
            if self._retry_fits(0):
                self._retried = True
                self._prior_attempts = self._attempted
                self._attempted = 0
                retry_at = (self.retry_now().astimezone(timezone.utc) if self.retry_now is not None
                            else current_time())
                try:
                    final, _ = attempt(retry_at, retry=True)
                except _SkipOptionalRequest:
                    pass
                else:
                    return dict(final, requests=2)

        # No spare time or budget. The original timeout is now final.
        if not self._remaining():
            raise StopQuery("timeout")
        save_result(row, now)
        state_util.atomic_write_json(self._cache, cache, require_dir_sync=True)
        if not self._remaining():
            raise StopQuery("timeout")
        return dict(row, requests=1)
