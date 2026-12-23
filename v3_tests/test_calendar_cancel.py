"""Recheck the live calendar after blocking writes, before network I/O."""

import json
import time
from unittest.mock import MagicMock

import pytest

import request_ledger
from backend import detail, stops
from backend.calendar_guard import CalendarGuard
from backend.detail import StopQuery
from scripts.live_calendar import request_prices
from v3_tests.test_live_calendar import response
from v3_tests.test_worker_live_calendar import DIRECT, NOW, prices, setup_run


class _FalsyCheckpoint:
    def __init__(self, predicate):
        self._predicate = predicate
        self.calls = 0

    def __bool__(self):
        return False

    def __call__(self):
        self.calls += 1
        return self._predicate()


@pytest.mark.parametrize("error", [InterruptedError, TimeoutError])
@pytest.mark.parametrize("location", ["guard", "request"])
def test_final_checkpoint_runs_after_attempt(tmp_path, monkeypatch, error, location):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    progress = MagicMock()
    session = MagicMock()

    def checkpoint():
        if progress.called:
            raise error()

    with pytest.raises(error), CalendarGuard(
        tmp_path, checkpoint=checkpoint if location == "guard" else None
    ) as guard:
        request_prices(guard, session, DIRECT, on_attempt=progress,
                       checkpoint=checkpoint if location == "request" else None)
    progress.assert_called_once_with()
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("location", ["guard", "request", "same"])
def test_final_checkpoint_returning_true_cancels_before_send(tmp_path, monkeypatch, location):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    progress = MagicMock()
    session = MagicMock()
    calls = 0

    def checkpoint():
        nonlocal calls
        if progress.called:
            calls += 1
            return True
        return False

    with pytest.raises(StopQuery) as caught, CalendarGuard(
        tmp_path, checkpoint=checkpoint if location in ("guard", "same") else None
    ) as guard:
        request_prices(guard, session, DIRECT, on_attempt=progress,
                       checkpoint=checkpoint if location in ("request", "same") else None)
    assert caught.value.reason == "cancelled"
    assert caught.value.requests == 1
    assert calls == 1
    progress.assert_called_once_with()
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("outcome", ["return_true", "raise"])
def test_distinct_guard_and_request_checkpoints_after_attempt(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    progress = MagicMock()
    session = MagicMock()
    guard_calls = 0
    guard_after_attempt = 0
    request_calls = 0

    def guard_cp():
        nonlocal guard_calls, guard_after_attempt
        guard_calls += 1
        if progress.called:
            guard_after_attempt += 1
        return False

    def request_cp():
        nonlocal request_calls
        request_calls += 1
        if progress.called:
            if outcome == "raise":
                raise InterruptedError("cancelled")
            return True
        return False

    expected = InterruptedError if outcome == "raise" else StopQuery
    with pytest.raises(expected) as caught, CalendarGuard(tmp_path, checkpoint=guard_cp) as guard:
        request_prices(guard, session, DIRECT, on_attempt=progress, checkpoint=request_cp)
    if outcome == "return_true":
        assert caught.value.reason == "cancelled"
        assert caught.value.requests == 1
    assert guard_calls >= 1
    assert guard_after_attempt == 1
    assert request_calls == 2
    progress.assert_called_once_with()
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("falsy", [False, True])
def test_pre_reserve_checkpoint_returning_true_cancels_without_charge(tmp_path, monkeypatch, falsy):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    progress = MagicMock()
    session = MagicMock()
    checkpoint = _FalsyCheckpoint(lambda: True) if falsy else lambda: True

    with pytest.raises(StopQuery) as caught, CalendarGuard(tmp_path, checkpoint=None) as guard:
        request_prices(guard, session, DIRECT, on_attempt=progress, checkpoint=checkpoint)
    assert caught.value.reason == "cancelled"
    assert caught.value.requests == 0
    if falsy:
        assert checkpoint.calls == 1
    progress.assert_not_called()
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 0
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("falsy", [False, True])
def test_streaming_checkpoint_returning_true_keeps_in_flight(tmp_path, monkeypatch, falsy):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reading = False
    progress = MagicMock()
    checkpoint = _FalsyCheckpoint(lambda: reading) if falsy else lambda: reading

    def stream(size):
        nonlocal reading
        reading = True
        yield b"partial"

    reply = response()
    reply.iter_content = stream
    session = MagicMock()
    session.request.return_value = reply
    with pytest.raises(StopQuery) as caught, CalendarGuard(tmp_path, checkpoint=None) as guard:
        request_prices(guard, session, DIRECT, on_attempt=progress, checkpoint=checkpoint)
    assert caught.value.reason == "cancelled"
    assert caught.value.requests == 1
    if falsy:
        assert checkpoint.calls == 3
    progress.assert_called_once_with()
    assert session.request.call_count == 1
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("location", ["guard", "request"])
def test_falsy_bool_checkpoint_after_attempt_cancels(tmp_path, monkeypatch, location):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    progress = MagicMock()
    session = MagicMock()
    checkpoint = _FalsyCheckpoint(lambda: progress.called)

    with pytest.raises(StopQuery) as caught, CalendarGuard(
        tmp_path, checkpoint=checkpoint if location == "guard" else None
    ) as guard:
        request_prices(guard, session, DIRECT, on_attempt=progress,
                       checkpoint=checkpoint if location == "request" else None)
    assert caught.value.reason == "cancelled"
    assert caught.value.requests == 1
    assert checkpoint.calls >= 1
    progress.assert_called_once_with()
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("cause,reason,detail_code,kind", [
    ("disabled", "config", None, "clear"),
    ("timeout", "timeout", None, "clear"),
    ("cooldown", "rate_limited", "cooldown", "cooldown"),
    ("blocked", "rate_limited", "http_403", "blocked"),
    ("removed", "provider", None, "clear"),
    ("unverifiable_cooldown", "rate_limited", "blocked", "unknown"),
])
def test_guard_post_ledger_stop_preserves_requests_count(tmp_path, monkeypatch, cause, reason, detail_code, kind):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    clock = [0.0]
    monkeypatch.setattr(detail.time, "monotonic", lambda: clock[0])
    path = tmp_path / ".scraper_state.json"
    session = MagicMock()
    cooldown_until = None

    def progress():
        nonlocal cooldown_until
        if cause == "disabled":
            monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE")
        elif cause == "timeout":
            clock[0] = 10.0
        elif cause == "cooldown":
            state = json.loads(path.read_text())
            now = time.time()
            cooldown_until = now + 600
            state.update(rate_limit_issued_at=now, rate_limit_until=cooldown_until)
            path.write_text(json.dumps(state))
        elif cause == "blocked":
            path.write_text('{"request_blocked":"http_403"}')
        elif cause == "removed":
            path.write_text("{}")
        elif cause == "unverifiable_cooldown":
            path.write_text('{"request_blocked":"detail_in_flight","rate_limit_until":"bad"}')

    with pytest.raises(StopQuery) as caught, CalendarGuard(tmp_path) as guard:
        if cause == "timeout":
            guard._provider.deadline = 10.0
        request_prices(guard, session, DIRECT, on_attempt=progress)
    assert caught.value.reason == reason
    assert caught.value.detail == detail_code
    assert caught.value.requests == 1
    if reason == "rate_limited":
        assert caught.value.origin == "local_guard"
        assert caught.value.source is None
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == kind
    if cause == "cooldown":
        saved = json.loads(path.read_text())
        assert "request_blocked" not in saved
        assert saved["rate_limit_until"] == cooldown_until
    elif cause == "blocked":
        assert json.loads(path.read_text()) == {"request_blocked": "http_403"}
    elif cause == "removed":
        assert path.read_text() == "{}"
    elif cause == "unverifiable_cooldown":
        assert json.loads(path.read_text()) == {"rate_limit_until": "bad"}


def test_remaining_deadline_is_rechecked_after_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    clock = [0.0]
    monkeypatch.setattr(detail.time, "monotonic", lambda: clock[0])
    session = MagicMock()

    def progress():
        clock[0] = 10.0

    with pytest.raises(StopQuery) as caught, CalendarGuard(tmp_path) as guard:
        guard._provider.deadline = 10.0
        request_prices(guard, session, DIRECT, on_attempt=progress)
    assert caught.value.reason == "timeout"
    assert caught.value.requests == 1
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "clear"


def test_revalidates_after_ledger_even_without_attempt_callback(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    original = request_ledger.record_attempt
    session = MagicMock()

    def record(*args, **kwargs):
        result = original(*args, **kwargs)
        monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE")
        return result

    monkeypatch.setattr(request_ledger, "record_attempt", record)
    with pytest.raises(StopQuery) as caught, CalendarGuard(tmp_path) as guard:
        request_prices(guard, session, DIRECT)
    assert caught.value.reason == "config"
    assert caught.value.requests == 1
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("mode", ["returned", "raised", "replacement", "non_dict"])
def test_corrupt_state_or_cleanup_failure_never_masks_error(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    path = tmp_path / ".scraper_state.json"
    session = MagicMock()

    def progress():
        if mode == "replacement":
            path.write_text('{"request_blocked":"access_page"}')
            raise RuntimeError("progress failed")
        path.write_text("[]" if mode == "non_dict" else "{corrupt")
        if mode == "raised":
            raise RuntimeError("progress failed")

    expected = ValueError if mode in ("returned", "non_dict") else RuntimeError
    with pytest.raises(expected) as caught, CalendarGuard(tmp_path) as guard:
        request_prices(guard, session, DIRECT, on_attempt=progress)
    if mode not in ("returned", "non_dict"):
        assert str(caught.value) == "progress failed"
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    if mode == "replacement":
        assert json.loads(path.read_text()) == {"request_blocked": "access_page"}
        assert stops.current(tmp_path).reason == "access_page"
    else:
        assert path.read_text() == ("[]" if mode == "non_dict" else "{corrupt")
        assert stops.current(tmp_path).kind == "unknown"


@pytest.mark.parametrize("failure", ["checkpoint", "attempt"])
def test_finish_request_disk_error_keeps_original_exception_and_in_flight(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    session = MagicMock()

    def fail_finish(*args, **kwargs):
        raise OSError("disk full")

    attempted = False

    def progress():
        nonlocal attempted
        attempted = True
        monkeypatch.setattr(detail, "_finish_request", fail_finish)
        if failure == "attempt":
            raise RuntimeError("progress failed")

    def checkpoint():
        return failure == "checkpoint" and attempted

    expected = StopQuery if failure == "checkpoint" else RuntimeError
    with CalendarGuard(tmp_path, checkpoint=checkpoint) as guard:
        with pytest.raises(expected) as caught:
            request_prices(guard, session, DIRECT, on_attempt=progress)
        with pytest.raises(StopQuery) as second:
            guard.reserve()
        assert second.value.reason == "provider"
    assert attempted
    if failure == "checkpoint":
        assert caught.value.reason == "cancelled"
        assert caught.value.requests == 1
    else:
        assert str(caught.value) == "progress failed"
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "in_flight"


def test_attempt_runtime_error_clears_own_in_flight(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    session = MagicMock()

    def progress():
        assert stops.current(tmp_path).kind == "in_flight"
        raise RuntimeError("progress failed")

    with CalendarGuard(tmp_path) as guard:
        with pytest.raises(RuntimeError, match="progress failed"):
            request_prices(guard, session, DIRECT, on_attempt=progress)
        with pytest.raises(StopQuery) as second:
            guard.reserve()
        assert second.value.reason == "provider"
    session.request.assert_not_called()
    assert guard.requests == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("cause,status,error,kind,detail_code", [
    ("cancel", "cancelled", None, "clear", None),
    ("timeout", "failed", "timeout", "clear", None),
    ("disabled", "config_error", "config", "clear", None),
    ("blocked", "failed", "rate_limited", "blocked", "http_403"),
    ("access_page", "failed", "rate_limited", "blocked", "access_page"),
    ("cooldown", "failed", "rate_limited", "cooldown", "cooldown"),
    ("removed", "failed", "provider", "clear", None),
    ("deleted", "failed", "provider", "clear", None),
    ("corrupt", "failed", "provider", "unknown", None),
])
def test_worker_rechecks_after_progress(tmp_path, monkeypatch, cause, status, error, kind, detail_code):
    worker, run = setup_run(tmp_path, monkeypatch)
    original = worker.store.progress
    elapsed = 0
    cooldown_until = None
    send = MagicMock()
    monkeypatch.setattr("requests.Session.request", send)
    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    path = tmp_path / ".scraper_state.json"

    def progress(run_id, **kwargs):
        nonlocal elapsed, cooldown_until
        original(run_id, **kwargs)
        assert stops.current(tmp_path).kind == "in_flight"
        if cause == "cancel":
            worker.store.cancel(run_id, NOW)
        elif cause == "timeout":
            elapsed += worker.timeout
        elif cause == "disabled":
            monkeypatch.delenv("EZTRAVEL_ALLOW_LIVE")
        elif cause == "blocked":
            path.write_text('{"request_blocked":"http_403"}')
        elif cause == "access_page":
            path.write_text('{"request_blocked":"access_page"}')
        elif cause == "cooldown":
            state = json.loads(path.read_text())
            now = time.time()
            cooldown_until = now + 600
            state.update(rate_limit_issued_at=now, rate_limit_until=cooldown_until)
            path.write_text(json.dumps(state))
        elif cause == "deleted":
            path.unlink()
        elif cause == "corrupt":
            path.write_text("{corrupt")
        else:
            path.write_text("{}")

    monkeypatch.setattr(worker.store, "progress", progress)
    result = worker.run_one(run)
    send.assert_not_called()
    assert (result["status"], result["error"]) == (status, error)
    assert result["completed"] == 0 and not prices(worker, run)
    assert result["requests"] == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert stops.current(tmp_path).kind == kind
    if kind in ("blocked", "cooldown"):
        assert result["stop_origin"] == "local_guard"
        assert result["stop_detail"] == detail_code
        assert result["stop_source"] is None
        saved = json.loads(path.read_text())
        if cause == "cooldown":
            assert "request_blocked" not in saved
            assert saved["rate_limit_until"] == cooldown_until
        else:
            assert saved == {"request_blocked": detail_code}
    elif cause == "removed":
        assert path.read_text() == "{}"
    elif cause == "deleted":
        assert not path.exists()
    elif cause == "corrupt":
        assert path.read_text() == "{corrupt"
