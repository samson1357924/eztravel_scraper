import json
import time

import pytest

import request_ledger
from backend import detail, stops
from backend.calendar_guard import CalendarGuard
from backend.detail import StopQuery


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    return tmp_path


def test_opt_in_and_shared_lock(root, monkeypatch):
    monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE")
    with pytest.raises(StopQuery, match="config"), CalendarGuard(root):
        pytest.fail()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(root) as guard:
        with pytest.raises(StopQuery, match="provider"), detail.DetailProvider(root):
            pytest.fail()
        monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE")
        with pytest.raises(StopQuery, match="config"):
            guard.reserve()
        assert guard.requests == 0
    with detail.DetailProvider(root):
        pass


def test_reservations_and_pacing(root, monkeypatch):
    delays = []
    monkeypatch.setattr(time, "sleep", delays.append)
    with CalendarGuard(root) as guard:
        guard.reserve()
        assert stops.current(root).kind == "in_flight"
        with pytest.raises(StopQuery):
            guard.reserve()
        guard.complete(200, {})
        guard.reserve()
        guard.complete(204, {})
        assert guard.requests == 2
        assert any(0 < d <= 1 for d in delays)
    assert request_ledger.read_used(root / request_ledger.LEDGER_FILENAME) == 2
    assert stops.current(root).kind == "clear"


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_refusal_stops_future_captures(root, status):
    with CalendarGuard(root) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited") as caught:
            guard.complete(status, {"retry-after": "650", "set-cookie": "private"})
        assert caught.value.detail == f"http_{status}"
        with pytest.raises(StopQuery):
            guard.reserve()
    state = stops.current(root)
    assert state.kind == ("blocked" if status in (401, 403) else "cooldown")
    assert state.source == "EzTravel"
    assert (state.until - state.issued).total_seconds() == 650
    assert "private" not in (root / ".scraper_state.json").read_text()
    with pytest.raises(StopQuery), CalendarGuard(root):
        pytest.fail()
    with pytest.raises(StopQuery):
        detail._check_cooldown(json.loads((root / ".scraper_state.json").read_text()))


@pytest.mark.parametrize("status", [None, 0, 101, 600, "200"])
def test_unknown_response_preserves_marker(root, status):
    with pytest.raises(StopQuery), CalendarGuard(root) as guard:
        guard.reserve()
        if status is not None:
            guard.complete(status, {})
    assert stops.current(root).kind == "in_flight"


def test_budget_denial_before_network(root, monkeypatch):
    def deny(*args, **kwargs):
        raise request_ledger.BudgetExhausted(100, 100)
    monkeypatch.setattr(request_ledger, "record_attempt", deny)
    with pytest.raises(StopQuery, match="budget"), CalendarGuard(root) as guard:
        guard.reserve()
    assert guard.requests == 0
    assert stops.current(root).kind == "clear"


@pytest.mark.parametrize("status", [302, 404, 500])
def test_verified_error_stops_round_without_following_redirects(root, status):
    with CalendarGuard(root) as guard:
        guard.reserve()
        with pytest.raises(StopQuery):
            guard.complete(status, {})
        with pytest.raises(StopQuery):
            guard.reserve()
        assert guard.requests == 1
    assert stops.current(root).kind == "clear"


def test_failed_refusal_persistence_does_not_release_guard(root, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk full")
    with pytest.raises(OSError), CalendarGuard(root) as guard:
        guard.reserve()
        monkeypatch.setattr(detail.state_util, "atomic_write_json", fail)
        guard.complete(403, {})
    assert stops.current(root).kind == "in_flight"


@pytest.mark.parametrize("reason", [TimeoutError, InterruptedError])
@pytest.mark.parametrize("phase", ["after_sleep", "after_reservation"])
def test_checkpoint_stops_before_charging(root, monkeypatch, phase, reason):
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)

    def checkpoint():
        if waits and (phase == "after_sleep" or stops.current(root).kind == "in_flight"):
            raise reason()

    with CalendarGuard(root, checkpoint=checkpoint) as guard:
        guard.reserve()
        guard.complete(200, {})
        with pytest.raises(reason):
            guard.reserve()
        assert guard.requests == 1
    assert stops.current(root).kind == "clear"
    assert request_ledger.read_used(root / request_ledger.LEDGER_FILENAME) == 1


def test_custom_calendar_pacing_respects_deadline_and_clock_rollback(root, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: pytest.fail("must stop before sleeping"))
    with CalendarGuard(root) as guard:
        guard.reserve()
        guard.complete(200, {})
    with CalendarGuard(root) as guard:
        guard.set_pacing((True, 5, 5), time.monotonic() + 2)
        with pytest.raises(StopQuery, match="timeout"):
            guard.reserve()
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now - 10)
    with CalendarGuard(root) as guard:
        guard.set_pacing((True, 1, 1.5), None)
        with pytest.raises(StopQuery, match="rate_limited"):
            guard.reserve()
    assert request_ledger.read_used(root / request_ledger.LEDGER_FILENAME) == 1


def test_long_calendar_pacing_runs_checkpoints_before_cancellation(root, monkeypatch):
    elapsed = 0
    checks = []
    sleeps = []
    epoch = time.time()

    def advance(seconds):
        nonlocal elapsed
        sleeps.append(seconds)
        elapsed += seconds

    def checkpoint():
        checks.append(elapsed)
        if elapsed >= 10:
            raise InterruptedError()

    monkeypatch.setattr(time, "time", lambda: epoch + elapsed)
    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(time, "sleep", advance)
    with CalendarGuard(root, checkpoint=checkpoint) as guard:
        guard.set_pacing((True, 60, 60), 300)
        guard.reserve()
        guard.complete(200, {})
        with pytest.raises(InterruptedError):
            guard.reserve()
        assert guard.requests == 1
    assert sleeps == [5, 5]
    assert checks[-2:] == [5, 10]
    assert request_ledger.read_used(root / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(root).kind == "clear"
