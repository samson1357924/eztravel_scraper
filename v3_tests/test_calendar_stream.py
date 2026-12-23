"""The calendar client shares one durable reservation with the detail worker."""

import time
from unittest.mock import MagicMock

import pytest
import requests

import request_ledger
from backend import stops
from backend.calendar_guard import CalendarGuard
from backend.detail import StopQuery
from scripts.live_calendar import CaptureError, request_prices
from v3_tests.test_live_calendar import DIRECT, response


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    return tmp_path


def used(root):
    return request_ledger.read_used(root / request_ledger.LEDGER_FILENAME)


def test_progress_failure_releases_only_unsent_marker(root):
    session = MagicMock()
    progress = MagicMock(side_effect=OSError("database unavailable"))
    with CalendarGuard(root) as guard:
        with pytest.raises(OSError):
            request_prices(guard, session, DIRECT, on_attempt=progress)
        with pytest.raises(StopQuery):
            guard.reserve()
    progress.assert_called_once_with()
    session.request.assert_not_called()
    assert stops.current(root).kind == "clear"
    assert used(root) == 1


def test_progress_cleanup_preserves_changed_stop(root):
    def progress():
        (root / ".scraper_state.json").write_text('{"request_blocked":"http_403"}')
        raise OSError("database unavailable")

    session = MagicMock()
    with CalendarGuard(root) as guard:
        with pytest.raises(OSError):
            request_prices(guard, session, DIRECT, on_attempt=progress)
    session.request.assert_not_called()
    assert stops.current(root).kind == "blocked"
    assert used(root) == 1


@pytest.mark.parametrize("failure", [requests.Timeout, OSError, SystemExit, CaptureError])
def test_incomplete_stream_preserves_reservation(root, failure):
    def stream(size):
        yield b"partial"
        assert stops.current(root).kind == "in_flight"
        if failure is CaptureError:
            yield bytes(8_000_000)
        else:
            raise failure()

    reply = response()
    reply.iter_content = stream
    session = MagicMock()
    session.request.return_value = reply
    with pytest.raises(failure), CalendarGuard(root) as guard:
        request_prices(guard, session, DIRECT)
    assert session.request.call_count == 1
    assert stops.current(root).kind == "in_flight"
    assert used(root) == 1


@pytest.mark.parametrize("exc_cls,expected_kind", [(OSError, "clear"), (SystemExit, "in_flight")])
def test_complete_stream_close_fault_handling(root, exc_cls, expected_kind):
    def stream(size):
        yield b"partial"

    def close():
        assert stops.current(root).kind == "in_flight"
        raise exc_cls("close")

    reply = response()
    reply.iter_content = stream
    reply.close = MagicMock(side_effect=close)
    session = MagicMock()
    session.request.return_value = reply
    if exc_cls is OSError:
        with CalendarGuard(root) as guard:
            assert request_prices(guard, session, DIRECT) == b"partial"
    else:
        with pytest.raises(SystemExit), CalendarGuard(root) as guard:
            request_prices(guard, session, DIRECT)
    reply.close.assert_called_once_with()
    assert session.request.call_count == 1
    assert stops.current(root).kind == expected_kind
    assert used(root) == 1


@pytest.mark.parametrize("status,kind", [(403, "blocked"), (429, "cooldown"), (500, "clear")])
def test_terminal_headers_do_not_wait_for_body(root, status, kind):
    reply = response(status)
    reply.headers["Retry-After"] = "600"
    reply.iter_content = MagicMock(side_effect=OSError("unreadable"))
    session = MagicMock()
    session.request.return_value = reply
    with CalendarGuard(root) as guard:
        with pytest.raises(StopQuery):
            request_prices(guard, session, DIRECT)
    reply.iter_content.assert_not_called()
    state = stops.current(root)
    assert state.kind == kind
    if status != 500:
        assert (state.until - state.issued).total_seconds() == 600
    assert used(root) == 1


def test_pacing_starts_after_successful_stream_close(root, monkeypatch):
    now = time.time()
    waits = []
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(time, "sleep", waits.append)

    def close():
        nonlocal now
        assert stops.current(root).kind == "in_flight"
        now += 10

    reply = response()
    reply.close = close
    session = MagicMock()
    session.request.return_value = reply
    with CalendarGuard(root) as guard:
        assert request_prices(guard, session, DIRECT) == b"ok"
        assert stops.current(root).kind == "clear"
        guard.reserve()
        guard.complete(200, {})
    assert waits == [1]
    assert used(root) == 2


def test_cancel_during_body_preserves_reservation(root):
    reading = False

    def checkpoint():
        if reading:
            raise InterruptedError()

    def stream(size):
        nonlocal reading
        reading = True
        yield b"partial"

    reply = response()
    reply.iter_content = stream
    session = MagicMock()
    session.request.return_value = reply
    with pytest.raises(InterruptedError), CalendarGuard(root, checkpoint=checkpoint) as guard:
        request_prices(guard, session, DIRECT, checkpoint=checkpoint)
    assert stops.current(root).kind == "in_flight"
    assert used(root) == 1
