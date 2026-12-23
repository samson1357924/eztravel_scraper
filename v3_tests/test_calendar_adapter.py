"""Exercise requests itself, without opening sockets."""

import gzip
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from urllib3 import HTTPResponse
from urllib3.response import BaseHTTPResponse

from backend import stops
from backend.calendar_guard import CalendarGuard
from backend.detail import StopQuery
from scripts import live_calendar as live
from v3_tests.test_live_calendar import DIRECT, response


class _SpyBody(BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size=-1):
        chunk = super().read(size)
        self.bytes_read += len(chunk)
        return chunk

    def read1(self, size=-1):
        chunk = super().read1(size)
        self.bytes_read += len(chunk)
        return chunk


class _SplitBody:
    def __init__(self, chunks, *, on_eof=None):
        self.chunks = list(chunks)
        self.on_eof = on_eof
        self._closed = False

    def read(self, size=-1):
        return self.read1(size)

    def read1(self, size=-1):
        if self._closed:
            return b""
        if not self.chunks:
            if self.on_eof is not None:
                self.on_eof()
            return b""
        return self.chunks.pop(0)

    def isclosed(self):
        return self._closed

    def close(self):
        self._closed = True


class _MinimalBaseHTTPResponse(BaseHTTPResponse):
    def __init__(self, chunks, *, isclosed_fn=None):
        super().__init__(
            headers=None, status=200, version=11, version_string="HTTP/1.1",
            reason="OK", decode_content=True, request_url=live.URL,
        )
        self._chunks = list(chunks)
        self._isclosed_fn = isclosed_fn
        self._finished = False
        self.released = False
        self.closed_called = False

    def read1(self, amt=None, decode_content=None):
        if self._chunks:
            step = self._chunks.pop(0)
            return step() if callable(step) else step
        self._finished = True
        return b""

    def isclosed(self):
        if self._isclosed_fn is not None:
            return self._isclosed_fn()
        return self._finished

    def release_conn(self):
        self.released = True

    def close(self):
        self.closed_called = True


@pytest.mark.parametrize("status,exc,kind", [
    (200.0, StopQuery, "in_flight"),
    (201, live.CaptureError, "clear"),
    (204, live.CaptureError, "clear"),
    (206, live.CaptureError, "clear"),
    (302, StopQuery, "clear"),
    (304, StopQuery, "clear"),
    (307, StopQuery, "clear"),
    (401, StopQuery, "blocked"),
    (403, StopQuery, "blocked"),
    (429, StopQuery, "cooldown"),
    (500, StopQuery, "clear"),
    (503, StopQuery, "cooldown"),
])
def test_non_200_body_never_consumed_even_for_redirect_preparation(
    tmp_path, monkeypatch, status, exc, kind,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = status
    reply.headers["Location"] = "https://example.invalid/"
    reply.raw = MagicMock()
    reply.raw.stream.side_effect = AssertionError("body must stay unread")
    reply.raw.read.side_effect = AssertionError("body must stay unread")
    reply.raw.read1.side_effect = AssertionError("body must stay unread")

    def fake_send(request, **kwargs):
        reply.request = request
        return reply

    send = MagicMock(side_effect=fake_send)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        with pytest.raises(exc):
            live.request_prices(guard, session, DIRECT)
        if status == 304:
            # 304 clears the in-flight marker but still terminates the guard session.
            with pytest.raises(StopQuery, match="provider"):
                guard.reserve()
            assert guard.requests == 1
    send.assert_called_once()
    assert send.call_args.args[0].headers["Accept-Encoding"] == "identity"
    assert reply.next is None
    assert reply._content_consumed is False
    reply.raw.stream.assert_not_called()
    reply.raw.read.assert_not_called()
    reply.raw.read1.assert_not_called()
    reply.raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == kind


def test_redirect_302_oversized_body_stays_unread_in_capture(tmp_path, monkeypatch):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    payload = _SpyBody(b"x" * 8_000_001)
    reply = requests.Response()
    reply.status_code = 302
    reply.url = live.URL
    reply.headers["Location"] = "https://example.invalid/next"
    reply.raw = HTTPResponse(
        body=payload, status=302, headers={"Location": "https://example.invalid/next"},
        preload_content=False,
    )

    def fake_send(request, **kwargs):
        reply.request = request
        return reply

    send = MagicMock(side_effect=fake_send)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(StopQuery, match="provider"):
        live.capture(tmp_path, DIRECT)
    send.assert_called_once()
    assert send.call_args.args[0].headers["Accept-Encoding"] == "identity"
    kwargs = send.call_args.kwargs
    assert kwargs["stream"] is True
    assert kwargs["timeout"] == (5, 10)
    assert kwargs["proxies"] == {}
    assert kwargs["verify"] is True
    assert payload.bytes_read == 0
    assert reply._content_consumed is False
    assert reply.next is None
    assert reply.raw.closed is True
    assert stops.current(tmp_path).kind == "clear"


def test_calendar_session_defaults_disable_env_retries_and_redirects(monkeypatch):
    reply = requests.Response()
    reply.status_code = 302
    reply.url = live.URL
    reply.headers["Location"] = "https://example.invalid/next"
    reply.request = requests.Request("POST", live.URL).prepare()
    reply.raw = MagicMock()
    reply.raw.stream.side_effect = AssertionError("redirect body must stay unread")
    reply.raw.read.side_effect = AssertionError("redirect body must stay unread")
    reply.raw.read1.side_effect = AssertionError("redirect body must stay unread")
    send = MagicMock(return_value=reply)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with live.CalendarSession() as session:
        assert session.trust_env is False
        adapter = session.get_adapter(live.URL)
        assert adapter.max_retries.total == 0
        assert adapter.max_retries.read is False
        assert list(session.resolve_redirects(reply, reply.request)) == []
        result = session.send(reply.request, allow_redirects=True, stream=True)
    assert result is reply and result.status_code == 302 and result.history == []
    assert reply._content_consumed is False
    send.assert_called_once()
    reply.raw.stream.assert_not_called()
    reply.raw.read.assert_not_called()
    reply.raw.read1.assert_not_called()


def test_deadline_checked_after_empty_stream(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = MagicMock()
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)

    def body(*args, **kwargs):
        clock.monotonic.return_value = 121
        return b""

    reply.raw.read1.side_effect = body
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is True
    reply.raw.read1.assert_called_once_with(16384, decode_content=True)
    reply.raw.stream.assert_not_called()
    reply.raw.close.assert_not_called()
    reply.raw.release_conn.assert_called_once()
    assert clock.monotonic.call_count == 2
    assert stops.current(tmp_path).kind == "in_flight"


def test_non_empty_post_eof_deadline_keeps_in_flight(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = MagicMock()
    reply.raw.read1.side_effect = [b'{"status":200}', b""]
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    reply.raw.release_conn.side_effect = lambda: setattr(clock.monotonic, "return_value", 121)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is True
    reply.raw.close.assert_not_called()
    reply.raw.release_conn.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


def test_access_page_persists_even_if_deadline_expires_during_close(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = MagicMock()
    reply.raw.read1.side_effect = [b"<html>Incapsula</html>", b""]
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    # After stream EOF, requests sets _content_consumed=True and calls release_conn() on close().
    reply.raw.release_conn.side_effect = lambda: setattr(clock.monotonic, "return_value", 121)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert (caught.value.detail, caught.value.origin, caught.value.source) == (
        "access_page", "response", "EzTravel",
    )
    status = stops.current(tmp_path)
    assert (status.kind, status.reason, status.source) == ("blocked", "access_page", "EzTravel")
    assert reply._content_consumed is True
    reply.raw.close.assert_not_called()
    reply.raw.release_conn.assert_called_once()
    assert clock.monotonic.return_value == 121


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_trickle_read1_checks_limits_after_single_byte(tmp_path, monkeypatch, trigger):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = MagicMock()
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    cancelled = False

    def trickle(size, *, decode_content):
        nonlocal cancelled
        if trigger == "deadline":
            clock.monotonic.return_value = 121
        else:
            cancelled = True
        return b"{"

    reply.raw.read1.side_effect = trickle
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT, checkpoint=lambda: cancelled)
    if trigger == "checkpoint":
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
    assert reply._content_consumed is False
    reply.raw.read1.assert_called_once_with(16384, decode_content=True)
    reply.raw.stream.assert_not_called()
    reply.raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_iter_content_fallback_checks_limits_on_empty_chunk(tmp_path, monkeypatch, trigger):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = response()
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    cancelled = False

    def empty_chunk(size):
        nonlocal cancelled
        assert size == 16384
        if trigger == "deadline":
            clock.monotonic.return_value = 121
        else:
            cancelled = True
        yield b""
        pytest.fail("must stop on empty chunk")

    reply.iter_content = empty_chunk
    session = MagicMock()
    session.request.return_value = reply
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught, CalendarGuard(tmp_path) as guard:
        live.request_prices(guard, session, DIRECT, checkpoint=lambda: cancelled)
    if trigger == "checkpoint":
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("kind", ["json", "incapsula"])
@pytest.mark.parametrize("premature_empty", [False, True])
def test_split_gzip_http_response_reads_full_body(tmp_path, monkeypatch, kind, premature_empty):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    if kind == "json":
        payload = (
            b'{"status":200,"data":{"fromCity":{"code":"SPK"},"toCity":{"code":"TPE"},'
            b'"lowPriceList":[{"outboundDate":"2027-03-01","inboundDate":null,"price":11109}]}}'
        )
    else:
        payload = b"<html>" + b" " * 128 + b"Incapsula challenge</html>"
    compressed = gzip.compress(payload)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    raw = HTTPResponse(
        body=_SplitBody([compressed[:4], compressed[4:]]),
        status=200,
        headers={"Content-Encoding": "gzip"},
        preload_content=False,
    )
    consumed_after_empty = []
    if premature_empty:
        real_read1 = raw.read1
        emitted_empty = False

        def read1_with_premature_empty(amt=None, decode_content=None):
            nonlocal emitted_empty
            if not emitted_empty:
                emitted_empty = True
                assert raw.isclosed() is False
                return b""
            consumed_after_empty.append(reply._content_consumed)
            return real_read1(amt, decode_content=decode_content)

        monkeypatch.setattr(raw, "read1", read1_with_premature_empty)
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        if kind == "json":
            assert live.request_prices(guard, session, DIRECT) == payload
        else:
            with pytest.raises(StopQuery, match="rate_limited") as caught:
                live.request_prices(guard, session, DIRECT)
            assert (caught.value.detail, caught.value.origin, caught.value.source) == (
                "access_page", "response", "EzTravel",
            )
    if premature_empty:
        assert consumed_after_empty and consumed_after_empty[0] is False
    assert reply._content_consumed is True
    assert raw.isclosed() is True
    status = stops.current(tmp_path)
    if kind == "json":
        assert status.kind == "clear"
    else:
        assert (status.kind, status.reason, status.source) == ("blocked", "access_page", "EzTravel")


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_premature_empty_read1_on_http_response_enforces_limits(tmp_path, monkeypatch, trigger):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    cancelled = False
    reply = requests.Response()
    reply.status_code = 200
    raw = HTTPResponse(
        body=_SplitBody([b'{"status":200}']),
        status=200,
        preload_content=False,
    )

    def premature_empty(amt=None, decode_content=None):
        nonlocal cancelled
        assert raw.isclosed() is False
        if trigger == "deadline":
            clock.monotonic.return_value = 121
        else:
            cancelled = True
        return b""

    monkeypatch.setattr(raw, "read1", premature_empty)
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT, checkpoint=lambda: cancelled)
    if trigger == "checkpoint":
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    assert stops.current(tmp_path).kind == "in_flight"


def test_http_response_checkpoint_during_eof_read_cancels(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    cancelled = False

    def flip_cancelled():
        nonlocal cancelled
        cancelled = True

    reply = requests.Response()
    reply.status_code = 200
    raw = HTTPResponse(
        body=_SplitBody([b'{"status":200}'], on_eof=flip_cancelled),
        status=200,
        preload_content=False,
    )
    release_spy = MagicMock(wraps=raw.release_conn)
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "release_conn", release_spy)
    monkeypatch.setattr(raw, "close", close_spy)
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery) as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT, checkpoint=lambda: cancelled)
    assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
    assert cancelled is True
    assert reply._content_consumed is True
    assert raw.isclosed() is True
    close_spy.assert_not_called()
    release_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("bad_chunk", [None, "abc"])
def test_non_bytes_read1_chunk_rejected(tmp_path, monkeypatch, bad_chunk):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = MagicMock()
    reply.raw.read1.return_value = bad_chunk
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    reply.raw.read1.assert_called_once_with(16384, decode_content=True)
    reply.raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("mode", ["read1_none", "read1_empty"])
def test_http_response_with_none_fp_fails_fast(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    reply = requests.Response()
    reply.status_code = 200
    raw = HTTPResponse(status=200, preload_content=False)
    assert raw._fp is None
    if mode == "read1_empty":
        read1_spy = MagicMock(return_value=b"")
        monkeypatch.setattr(raw, "read1", read1_spy)
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError) as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    if mode == "read1_empty":
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__ is True
        read1_spy.assert_called_once_with(16384, decode_content=True)
    assert clock.monotonic.call_count == 1
    assert reply._content_consumed is False
    assert stops.current(tmp_path).kind == "in_flight"


def test_base_http_response_without_private_attrs_completes(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = b'{"status":200}'
    reply = requests.Response()
    reply.status_code = 200
    raw = _MinimalBaseHTTPResponse([payload])
    del raw._decoder
    assert not hasattr(raw, "_fp")
    assert not hasattr(raw, "_decoded_buffer")
    assert not hasattr(raw, "_decoder")
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert reply._content_consumed is True
    assert raw.released is True
    assert raw.closed_called is False
    assert stops.current(tmp_path).kind == "clear"


def test_base_http_response_decoder_without_has_unconsumed_tail_completes(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = b'{"status":200}'
    reply = requests.Response()
    reply.status_code = 200
    raw = _MinimalBaseHTTPResponse([payload])
    raw._decoder = object()
    assert not hasattr(raw._decoder, "has_unconsumed_tail")
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert reply._content_consumed is True
    assert raw.released is True
    assert raw.closed_called is False
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("pending", ["decoded_buffer", "unconsumed_tail"])
def test_raw_stream_finished_false_while_decoder_has_pending_data(tmp_path, monkeypatch, pending):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    consumed_after_empty = []

    def resume_after_empty():
        consumed_after_empty.append(reply._content_consumed)
        assert live._raw_stream_finished(raw) is False
        if pending == "decoded_buffer":
            raw._decoded_buffer.clear()
        else:
            raw._decoder.has_unconsumed_tail = False
        return b"200}"

    raw = _MinimalBaseHTTPResponse(
        [b'{"status":', b"", resume_after_empty],
        isclosed_fn=lambda: True,
    )
    if pending == "decoded_buffer":
        raw._decoded_buffer = bytearray(b"pending")
        raw._decoder = None
    else:
        raw._decoder = SimpleNamespace(has_unconsumed_tail=True)
    assert live._raw_stream_finished(raw) is False
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == b'{"status":200}'
    assert consumed_after_empty == [False]
    assert reply._content_consumed is True
    assert raw.released is True
    assert raw.closed_called is False
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("flip_at", ["eof", "release_conn"])
def test_access_page_persists_even_if_checkpoint_flips_during_eof_or_release(
    tmp_path, monkeypatch, flip_at,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    cancelled = False

    def flip_cancelled():
        nonlocal cancelled
        cancelled = True

    reply = requests.Response()
    reply.status_code = 200
    raw = HTTPResponse(
        body=_SplitBody(
            [b"<html>Incapsula</html>"],
            on_eof=flip_cancelled if flip_at == "eof" else None,
        ),
        status=200,
        preload_content=False,
    )
    real_release = raw.release_conn

    def release_conn():
        if flip_at == "release_conn":
            flip_cancelled()
        return real_release()

    release_spy = MagicMock(side_effect=release_conn)
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "release_conn", release_spy)
    monkeypatch.setattr(raw, "close", close_spy)
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT, checkpoint=lambda: cancelled)
    assert (caught.value.detail, caught.value.origin, caught.value.source) == (
        "access_page", "response", "EzTravel",
    )
    status = stops.current(tmp_path)
    assert (status.kind, status.reason, status.source) == ("blocked", "access_page", "EzTravel")
    assert cancelled is True
    assert reply._content_consumed is True
    assert raw.isclosed() is True
    close_spy.assert_not_called()
    release_spy.assert_called_once()


def test_buffered_io_base_raw_uses_iter_content_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = b'{"status":200}'
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = BytesIO(payload)
    iter_spy = MagicMock(wraps=reply.iter_content)
    reply.iter_content = iter_spy
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    iter_spy.assert_called_once_with(16384)
    assert reply._content_consumed is True
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("path", ["read1", "iter_content"])
def test_oversized_200_body_rejected_and_stops_reading(tmp_path, monkeypatch, path):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    chunks = [b"x" * 8_000_000, b"x"]
    if path == "read1":
        reply.raw = MagicMock()
        calls = 0

        def read1(size, *, decode_content):
            nonlocal calls
            assert (size, decode_content) == (16384, True)
            calls += 1
            if calls > len(chunks):
                pytest.fail("must stop after exceeding body cap")
            return chunks[calls - 1]

        reply.raw.read1.side_effect = read1
    else:
        reply.raw = BytesIO(b"")

        def iter_chunks(size):
            assert size == 16384
            yield from chunks
            pytest.fail("must stop after exceeding body cap")

        reply.iter_content = iter_chunks
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    if path == "read1":
        assert calls == 2
        reply.raw.close.assert_called_once()
    else:
        assert reply.raw.closed is True
    assert stops.current(tmp_path).kind == "in_flight"
