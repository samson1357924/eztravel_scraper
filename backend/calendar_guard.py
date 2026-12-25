"""Serialized calendar requests sharing the detail worker's durable safety boundary."""

from collections.abc import Mapping
import os
from pathlib import Path
import time
from types import SimpleNamespace

from requests.structures import CaseInsensitiveDict

import scraper
from . import detail


def _normalize_headers(headers):
    try:
        if headers is None:
            return CaseInsensitiveDict()
        if isinstance(headers, Mapping):
            items = list(headers.items())
            if any(type(k) is not str for k, _ in items):
                raise TypeError("non-string header name")
            if sum(k.lower() == "retry-after" for k, _ in items) > 1:
                raise ValueError("ambiguous Retry-After header")
            return CaseInsensitiveDict(items)
        raise TypeError("headers must be a mapping")
    except Exception:
        return None


class CalendarGuard:
    """One synchronous capture. Once sent, only a verified response may close a reservation."""

    def __init__(self, root: Path, *, checkpoint=None):
        self._provider = detail.DetailProvider(root)
        # DetailProvider calls this after pacing and again after persisting
        # the reservation, before charging the shared request ledger.
        self._provider.cancelled = checkpoint
        self.requests = 0
        self._phase = "new"

    def set_pacing(self, pacing, deadline):
        self._provider.deadline = deadline
        if pacing is not None:
            self._provider.pacing = pacing

    @staticmethod
    def _check_enabled():
        if os.environ.get("EZTRAVEL_ALLOW_LIVE") != "1":
            raise detail.StopQuery("config")

    def __enter__(self):
        if self._phase != "new":
            raise detail.StopQuery("provider")
        self._check_enabled()
        self._provider.__enter__()
        try:
            detail._check_cooldown(detail._read(self._provider._state))
        except BaseException:
            self._provider.__exit__(None, None, None)
            raise
        self._phase = "ready"
        return self

    def __exit__(self, *exc):
        pending = self._phase == "pending"
        self._phase = "closed"
        self._provider.__exit__(*exc)
        if pending and exc[0] is None:
            raise detail.StopQuery("provider", self.requests)

    def reserve(self, *, on_attempt=None, checkpoint=None):
        if self._phase != "ready":
            raise detail.StopQuery("provider", self.requests)
        self._phase = "stopped"
        self._check_enabled()
        provider = self._provider
        detail._check_cooldown(detail._read(provider._state))
        self._cache = detail._read(provider._cache)
        provider._begin_request(self._cache)
        self.requests += 1
        # This callback persists local progress before any network I/O.
        # Keep the ledger charge, but never strand a known-unsent reservation.
        try:
            if on_attempt is not None:
                on_attempt()
            # Both the ledger and the progress write can block. Revalidate
            # after those writes, while we still know nothing was sent.
            provider._check_cancelled()
            if checkpoint is not None and checkpoint is not provider.cancelled and checkpoint():
                raise detail.StopQuery("cancelled")
            self._check_enabled()
            if not provider._remaining():
                raise detail.StopQuery("timeout")
            state = detail._read(provider._state)
            if state.get("request_blocked") != detail._IN_FLIGHT:
                detail._check_cooldown(state)
                raise detail.StopQuery("provider")
            del state["request_blocked"]
            detail._check_cooldown(state)
        except BaseException as exc:
            # Preserve a replacement stop and never mask the original error.
            # _finish_request rechecks ownership atomically under state_lock.
            try:
                detail._finish_request(provider._state)
            except (OSError, ValueError):
                pass
            if isinstance(exc, detail.StopQuery):
                exc.requests = self.requests
            raise
        self._started = time.monotonic_ns()
        self._phase = "pending"

    def access_page(self, headers=None):
        """Replace the live reservation with a denial, even though HTTP succeeded."""
        if self._phase != "pending":
            raise detail.StopQuery("provider", self.requests)
        self._phase = "stopped"
        response = SimpleNamespace(status_code=200, headers=_normalize_headers(headers))
        refusal = detail._stop_response(response, self._started)
        refusal.list_source = "EzTravel"
        try:
            detail._save_cooldown(self._provider._state, refusal, access_page=True)
        except (Exception, SystemExit):
            # The in-flight marker or a newer restriction remains authoritative.
            raise detail.StopQuery(
                "provider", self.requests, detail="access_page", source="EzTravel",
                origin="response", response_facts=refusal.stop_facts,
            ) from None
        raise detail.StopQuery(
            "rate_limited", self.requests, detail="access_page", source="EzTravel",
            origin="response", response_facts=refusal.stop_facts,
        )

    def complete(self, status: int, headers: dict):
        if self._phase != "pending":
            raise detail.StopQuery("provider", self.requests)
        self._phase = "stopped"
        # A lost connection, invalid status or crash keeps the persisted marker.
        if type(status) is not int or not 200 <= status < 600:
            raise detail.StopQuery("provider", self.requests)
        if status in scraper.STOP_STATUSES:
            response = SimpleNamespace(status_code=status, headers=_normalize_headers(headers))
            refusal = detail._stop_response(response, self._started)
            refusal.list_source = "EzTravel"
            detail._save_cooldown(self._provider._state, refusal)
            raise detail.StopQuery(
                "rate_limited", self.requests, detail=f"http_{status}", source="EzTravel",
                origin="response", response_facts=refusal.stop_facts,
            )
        self._provider._attempted = 1
        self._provider._finish_attempt(self._cache)
        if status >= 300:
            raise detail.StopQuery("provider", self.requests)
        self._phase = "ready"
