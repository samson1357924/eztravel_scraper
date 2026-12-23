"""Exercise requests itself, without opening sockets."""

from collections.abc import Mapping
from datetime import date
import gzip
import http.client
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from urllib3 import HTTPResponse
from urllib3._collections import HTTPHeaderDict
from urllib3.response import BaseHTTPResponse

import request_ledger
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
    reply.raw.read1.assert_called_once_with(16384, decode_content=False)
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
    reply.raw.read1.assert_called_once_with(16384, decode_content=False)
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


@pytest.mark.parametrize("encoding", ["gzip", "x-gzip"])
@pytest.mark.parametrize("kind", ["json", "incapsula"])
@pytest.mark.parametrize("premature_empty", [False, True])
def test_split_gzip_http_response_reads_full_body(tmp_path, monkeypatch, encoding, kind, premature_empty):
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
    reply.headers["Content-Encoding"] = encoding
    raw = HTTPResponse(
        body=_SplitBody([compressed[:4], compressed[4:]]),
        status=200,
        headers={"Content-Encoding": encoding},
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
@pytest.mark.parametrize("encoding", [None, "gzip"])
def test_premature_empty_read1_on_http_response_enforces_limits(
    tmp_path, monkeypatch, trigger, encoding,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    cancelled = False
    reply = requests.Response()
    reply.status_code = 200
    headers = {}
    if encoding is not None:
        headers["Content-Encoding"] = encoding
        reply.headers["Content-Encoding"] = encoding
        body_chunks = [gzip.compress(_valid_calendar_json())]
    else:
        body_chunks = [b'{"status":200}']
    raw = HTTPResponse(
        body=_SplitBody(body_chunks),
        status=200,
        headers=headers,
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
    reply.raw.read1.assert_called_once_with(16384, decode_content=False)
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
        read1_spy.assert_called_once_with(16384, decode_content=False)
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


def test_raw_stream_finished_ignores_unused_decoder_attrs(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    raw = _MinimalBaseHTTPResponse(
        [b'{"status":', b"", b"200}"],
        isclosed_fn=lambda: raw._finished,
    )
    raw._decoded_buffer = bytearray(b"unused")
    raw._decoder = SimpleNamespace(has_unconsumed_tail=True)
    assert live._raw_stream_finished(raw) is False
    raw._finished = True
    assert live._raw_stream_finished(raw) is True
    raw._finished = False
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == b'{"status":200}'
    assert reply._content_consumed is True
    assert raw.released is True
    assert raw.closed_called is False
    assert stops.current(tmp_path).kind == "clear"


def test_raw_stream_finished_closed_attr_fallback():
    class _OnlyClosed(BaseHTTPResponse):
        def __init__(self, closed, *, raise_value_error=False):
            super().__init__(
                headers=None, status=200, version=11, version_string="HTTP/1.1",
                reason="OK", decode_content=False, request_url=live.URL,
            )
            self._is_closed = closed
            self._raise_value_error = raise_value_error

        def __getattribute__(self, name):
            if name == "isclosed":
                raise AttributeError(name)
            return super().__getattribute__(name)

        @property
        def closed(self):
            if self._raise_value_error:
                raise ValueError("I/O operation on closed file")
            return self._is_closed

        def close(self):
            self._is_closed = True

    assert live._raw_stream_finished(_OnlyClosed(False)) is False
    assert live._raw_stream_finished(_OnlyClosed(True)) is True
    with pytest.raises(live.CaptureError) as caught:
        live._raw_stream_finished(_OnlyClosed(False, raise_value_error=True))
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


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
            assert (size, decode_content) == (16384, False)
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


def _valid_calendar_json():
    return (
        b'{"status":200,"data":{"fromCity":{"code":"TPE"},"toCity":{"code":"SPK"},'
        b'"lowPriceList":[{"outboundDate":"2027-03-01","inboundDate":null,"price":6314}]}}'
    )


def _gzip_with_fname(payload: bytes, name: bytes) -> bytes:
    compressed = gzip.compress(payload)
    # RFC 1952: FLG.FNAME is bit 3 (0x08); NUL-terminated FNAME follows the 10-byte header.
    return (
        compressed[:3]
        + bytes([compressed[3] | 0x08])
        + compressed[4:10]
        + name
        + b"\x00"
        + compressed[10:]
    )


class _BytePerReadBody:
    def __init__(self, data: bytes, on_read):
        self.data = data
        self.pos = 0
        self.reads = 0
        self.on_read = on_read
        self._closed = False

    def read(self, size=-1):
        return self.read1(size)

    def read1(self, size=-1):
        if self._closed:
            return b""
        self.reads += 1
        self.on_read(self.reads)
        if self.pos >= len(self.data):
            return b""
        chunk = self.data[self.pos:self.pos + 1]
        self.pos += 1
        return chunk

    def isclosed(self):
        return self._closed

    def close(self):
        self._closed = True


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_gzip_slow_fname_header_stops_at_limit(tmp_path, monkeypatch, trigger):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    gz = _gzip_with_fname(_valid_calendar_json(), b"a" * 150)
    assert gzip.decompress(gz) == _valid_calendar_json()
    assert len(gz) > 160
    now = 0.0
    clock = MagicMock()
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(live, "time", clock)
    cancelled = False

    def on_read(count):
        nonlocal now, cancelled
        now += 1.0
        if trigger == "checkpoint" and count == 10:
            cancelled = True

    body = _BytePerReadBody(gz, on_read)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = HTTPResponse(
        body=body, status=200, headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    send = MagicMock(return_value=reply)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught:
        live.capture(tmp_path, DIRECT, date(2027, 3, 1), checkpoint=lambda: cancelled)
    send.assert_called_once()
    if trigger == "deadline":
        assert body.reads == 120
        assert now == 120.0
    else:
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
        assert body.reads == 10
        assert now == 10.0
    assert reply._content_consumed is False
    assert reply.raw.isclosed() is True
    assert stops.current(tmp_path).kind == "in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert not (tmp_path / "calendar").exists()


class _StrSub(str):
    pass


class _BytesSub(bytes):
    pass


class _ItemsMapping(Mapping):
    def __init__(self, pairs):
        self._pairs = list(pairs)

    def __getitem__(self, key):
        for k, v in self._pairs:
            if k == key:
                return v
        raise KeyError(key)

    def __iter__(self):
        return (k for k, _ in self._pairs)

    def __len__(self):
        return len(self._pairs)

    def items(self):
        return list(self._pairs)


class _RaisingItemsMapping(Mapping):
    def __getitem__(self, key):
        raise KeyError(key)

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def items(self):
        raise RuntimeError("broken headers")


def _encode_chunked(parts):
    return b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in parts) + b"0\r\n\r\n"


class _FakeSocket:
    def __init__(self, data: bytes):
        self._buf = BytesIO(data)
        self.closed = False

    def makefile(self, *args, **kwargs):
        return self._buf

    def close(self):
        self.closed = True


def _chunked_gzip_raw(chunks, *, encoding="gzip"):
    wire = (
        b"HTTP/1.1 200 OK\r\n"
        b"Transfer-Encoding: chunked\r\n"
        + f"Content-Encoding: {encoding}\r\n".encode("ascii")
        + b"\r\n"
        + _encode_chunked(chunks)
    )
    fp = http.client.HTTPResponse(_FakeSocket(wire))
    fp.begin()
    return HTTPResponse(
        body=fp,
        headers=HTTPHeaderDict(fp.msg.items()),
        status=fp.status,
        version=fp.version,
        reason=fp.reason,
        preload_content=False,
        decode_content=False,
    )


def test_chunked_gzip_http_response_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    gz = gzip.compress(payload)
    raw = _chunked_gzip_raw([gz[:5], gz[5:17], gz[17:]])
    assert raw.chunked is True
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert reply._content_consumed is True
    assert raw.isclosed() is True
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_chunked_gzip_slow_fname_header_stops_at_limit(tmp_path, monkeypatch, trigger):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    gz = _gzip_with_fname(_valid_calendar_json(), b"a" * 150)
    assert gzip.decompress(gz) == _valid_calendar_json()
    raw = _chunked_gzip_raw([bytes([b]) for b in gz])
    assert raw.chunked is True
    now = 0.0
    clock = MagicMock()
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(live, "time", clock)
    cancelled = False
    reads = 0
    real_read1 = raw.read1

    def observed_read1(amt=None, decode_content=None):
        nonlocal now, cancelled, reads
        chunk = real_read1(amt, decode_content=decode_content)
        assert len(chunk) == 1
        reads += 1
        now += 1.0
        if trigger == "checkpoint" and reads == 10:
            cancelled = True
        return chunk

    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "read1", observed_read1)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = raw
    send = MagicMock(return_value=reply)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught:
        live.capture(tmp_path, DIRECT, date(2027, 3, 1), checkpoint=lambda: cancelled)
    send.assert_called_once()
    if trigger == "deadline":
        assert reads == 120
        assert now == 120.0
    else:
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
        assert reads == 10
        assert now == 10.0
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert not (tmp_path / "calendar").exists()


def test_chunked_gzip_truncated_missing_trailer_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    truncated = gzip.compress(_valid_calendar_json())[:-8]
    raw = _chunked_gzip_raw([truncated[:10], truncated[10:]])
    assert raw.chunked is True
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("cut", [-1, -4, -8])
def test_truncated_gzip_missing_trailer_fails_closed_and_blocks_followup(tmp_path, monkeypatch, cut):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    truncated = gzip.compress(_valid_calendar_json())[:cut]
    reply = requests.Response()
    reply.status_code = 200
    headers = {"Content-Encoding": "gzip", "Content-Length": str(len(truncated))}
    reply.headers.update(headers)
    raw = HTTPResponse(
        body=BytesIO(truncated), status=200, headers=headers, preload_content=False,
    )
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply.raw = raw
    send = MagicMock(return_value=reply)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(live.CaptureError):
        live.capture(tmp_path, DIRECT, date(2027, 3, 1))
    send.assert_called_once()
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert not (tmp_path / "calendar").exists()
    assert stops.current(tmp_path).kind == "in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1

    send.reset_mock()
    with pytest.raises(StopQuery, match="rate_limited") as caught:
        live.capture(tmp_path, DIRECT, date(2027, 3, 1))
    assert (caught.value.detail, caught.value.requests) == ("detail_in_flight", 0)
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    send.assert_not_called()


def test_decoder_eof_premature_empty_then_trailing_chunk_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    valid = gzip.compress(_valid_calendar_json())
    raw = HTTPResponse(
        body=_SplitBody([valid, b"x"]), status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    steps = iter([valid, b"", b"x"])
    calls = 0
    real_read1 = raw.read1

    def sequenced_read1(amt=None, decode_content=None):
        nonlocal calls
        calls += 1
        item = next(steps, None)
        if item == b"":
            assert raw.isclosed() is False
            return b""
        return real_read1(amt, decode_content=decode_content)

    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "read1", sequenced_read1)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert calls == 3
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


def test_decoder_eof_premature_empty_then_clean_eof_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    valid = gzip.compress(payload)
    raw = HTTPResponse(
        body=_SplitBody([valid]), status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    steps = iter([valid, b""])
    calls = 0
    real_read1 = raw.read1

    def sequenced_read1(amt=None, decode_content=None):
        nonlocal calls
        calls += 1
        item = next(steps, None)
        if item == b"":
            assert raw.isclosed() is False
            return b""
        return real_read1(amt, decode_content=decode_content)

    monkeypatch.setattr(raw, "read1", sequenced_read1)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert calls == 3
    assert reply._content_consumed is True
    assert raw.isclosed() is True
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("bad_index", [-8, -5, -4, -1])
def test_corrupt_gzip_trailer_fails_closed(tmp_path, monkeypatch, bad_index):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    corrupted = bytearray(gzip.compress(_valid_calendar_json()))
    corrupted[bad_index] ^= 0x01
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = HTTPResponse(
        body=BytesIO(bytes(corrupted)), status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    close_spy = MagicMock(wraps=reply.raw.close)
    monkeypatch.setattr(reply.raw, "close", close_spy)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    assert reply.raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("case", [
    "trailing_same_chunk",
    "trailing_next_chunk",
    "multi_member",
    "empty",
    "truncated_incapsula",
])
def test_invalid_gzip_framing_fails_closed(tmp_path, monkeypatch, case):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    valid = gzip.compress(_valid_calendar_json())
    if case == "trailing_same_chunk":
        chunks = [valid + b"x"]
    elif case == "trailing_next_chunk":
        chunks = [valid, b"x"]
    elif case == "multi_member":
        chunks = [gzip.compress(b'{"a":1}') + gzip.compress(b'{"b":2}')]
    elif case == "empty":
        chunks = []
    else:
        chunks = [gzip.compress(b"<html>Incapsula challenge</html>")[:-8]]
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = HTTPResponse(
        body=_SplitBody(chunks), status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    close_spy = MagicMock(wraps=reply.raw.close)
    monkeypatch.setattr(reply.raw, "close", close_spy)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    assert reply.raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


def test_gzip_bomb_stopped_at_decoded_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    bomb = gzip.compress(b" " * 9_000_000)
    assert len(bomb) < 100_000
    body = _SplitBody([bomb, b"never-read"])
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = HTTPResponse(
        body=body, status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert body.chunks == [b"never-read"]
    assert reply._content_consumed is False
    assert reply.raw.isclosed() is True
    assert stops.current(tmp_path).kind == "in_flight"


def test_gzip_exact_decoded_cap_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = b"a" * 8_000_000
    gz = gzip.compress(payload)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = HTTPResponse(
        body=_SplitBody([gz[:-8], gz[-8:]]), status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert reply._content_consumed is True
    assert stops.current(tmp_path).kind == "clear"


def test_gzip_raw_cap_exceeded_stops_reading(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    oversized_header = b"\x1f\x8b\x08\x08" + b"\x00" * 6 + b"a" * 8_000_001
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = MagicMock()
    calls = 0

    def read1(size, *, decode_content):
        nonlocal calls
        assert (size, decode_content) == (16384, False)
        calls += 1
        if calls == 1:
            return oversized_header[:8_000_000]
        if calls == 2:
            return oversized_header[8_000_000:]
        pytest.fail("must stop after exceeding raw cap")

    reply.raw.read1.side_effect = read1
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert calls == 2
    assert reply._content_consumed is False
    reply.raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("headers", [
    {"Content-Encoding": "deflate"},
    {"Content-Encoding": "br"},
    {"Content-Encoding": "zstd"},
    {"Content-Encoding": "gzip, gzip"},
    {"Content-Encoding": "gzip, identity"},
    {"Content-Encoding": ", gzip"},
    {"Content-Encoding": "gzip, "},
    {"Content-Encoding": ","},
    {"Content-Encoding": "identity", "content-encoding": "gzip"},
    {"Content-Encoding": "gzip", "content-encoding": "gzip"},
    {"Content-Encoding": 123},
    {"Content-Encoding": None},
    {"Content-Encoding": b"gzip"},
    {"Content-Encoding": _StrSub("gzip")},
    {_StrSub("Content-Encoding"): "gzip"},
    {_BytesSub(b"Content-Encoding"): "gzip"},
    {b"Content-Encoding": "gzip"},
    {b"Content-Encoding": b"gzip"},
    _ItemsMapping([(bytearray(b"Content-Encoding"), "gzip")]),
    {memoryview(b"Content-Encoding"): "gzip"},
    {"Content-Encoding": "gzip\n"},
    {"Content-Encoding": "\r"},
    {"Content-Encoding": "\v"},
    {"Content-Encoding": "\f"},
    {"Content-Encoding": "\xa0"},
    None,
    [("Content-Encoding", "gzip")],
    _RaisingItemsMapping(),
    HTTPHeaderDict([("Content-Encoding", "gzip"), ("Content-Encoding", "identity")]),
])
def test_bad_content_encoding_fails_closed_without_reading_body(tmp_path, monkeypatch, headers):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    reply.headers = headers
    reply.raw = MagicMock()
    reply.raw.read1.side_effect = AssertionError("body must stay unread")
    reply.raw.read.side_effect = AssertionError("body must stay unread")
    reply.raw.stream.side_effect = AssertionError("body must stay unread")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError) as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert caught.value.__cause__ is None
    if isinstance(headers, _RaisingItemsMapping):
        assert caught.value.__suppress_context__ is True
    else:
        assert caught.value.__context__ is None
    assert reply._content_consumed is False
    reply.raw.read1.assert_not_called()
    reply.raw.read.assert_not_called()
    reply.raw.stream.assert_not_called()
    reply.raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"
    with pytest.raises(live.CaptureError):
        live._content_encoding(headers)


def test_response_headers_read_once_and_raising_property_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    gz = gzip.compress(payload)

    class _SingleReadResponse(requests.Response):
        def __init__(self, data, *, fail=False):
            super().__init__()
            self._data = data
            self._fail = fail
            self.header_reads = 0

        @property
        def headers(self):
            self.header_reads += 1
            if self._fail:
                raise RuntimeError("headers failed")
            return self._data

        @headers.setter
        def headers(self, value):
            self._data = value

    reply = _SingleReadResponse(
        HTTPHeaderDict([("Content-Encoding", "gzip")]),
    )
    reply.status_code = 200
    reply.raw = HTTPResponse(
        body=BytesIO(gz), status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert reply.header_reads == 1
    assert stops.current(tmp_path).kind == "clear"

    broken = _SingleReadResponse({}, fail=True)
    broken.status_code = 200
    broken.raw = MagicMock()
    broken.raw.read1.side_effect = AssertionError("body must stay unread")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=broken))
    with pytest.raises(live.CaptureError) as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True
    assert broken.header_reads == 1
    assert broken._content_consumed is False
    broken.raw.read1.assert_not_called()
    broken.raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("header_value", ["", "   ", "\t", "identity", "IDENTITY", " \t identity \t "])
def test_identity_content_encoding_variants_succeed(tmp_path, monkeypatch, header_value):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    reply = response(200, payload)
    reply.headers["Content-Encoding"] = header_value
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("header_value", ["gzip", " \t gzip \t ", "x-gzip", "X-GZIP"])
def test_gzip_content_encoding_variants_succeed(tmp_path, monkeypatch, header_value):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    reply = response(200, gzip.compress(payload))
    reply.headers["Content-Encoding"] = header_value
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("truncated", [False, True])
def test_gzip_buffered_response_without_raw_decodes_and_rejects_truncation(
    tmp_path, monkeypatch, truncated,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    body = gzip.compress(payload)[:-8] if truncated else gzip.compress(payload)
    reply = response(200, body)
    assert reply.raw is None
    reply.headers["Content-Encoding"] = "gzip"
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    if truncated:
        with pytest.raises(live.CaptureError), live.CalendarSession() as session:
            with CalendarGuard(tmp_path) as guard:
                live.request_prices(guard, session, DIRECT)
        assert stops.current(tmp_path).kind == "in_flight"
    else:
        with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
            assert live.request_prices(guard, session, DIRECT) == payload
        assert stops.current(tmp_path).kind == "clear"


def test_gzip_access_page_persists_if_deadline_expires_during_release(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    gz = gzip.compress(b"<html>Incapsula challenge</html>")
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Encoding"] = "gzip"
    raw = HTTPResponse(
        body=_SplitBody([gz[:5], gz[5:]]), status=200,
        headers={"Content-Encoding": "gzip"}, preload_content=False,
    )
    real_release = raw.release_conn

    def release_conn():
        clock.monotonic.return_value = 121
        return real_release()

    monkeypatch.setattr(raw, "release_conn", release_conn)
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert (caught.value.detail, caught.value.origin, caught.value.source) == (
        "access_page", "response", "EzTravel",
    )
    assert reply._content_consumed is True
    assert raw.isclosed() is True
    status = stops.current(tmp_path)
    assert (status.kind, status.reason, status.source) == ("blocked", "access_page", "EzTravel")


@pytest.mark.parametrize(
    ("status_code", "body", "expected_detail", "expected_blocked"),
    [
        (429, None, "http_429", "clock_unavailable"),
        (200, b"<html>Incapsula challenge</html>", "access_page", "access_page"),
    ],
)
def test_duplicate_exact_case_retry_after_fails_closed(
    tmp_path, monkeypatch, status_code, body, expected_detail, expected_blocked,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = status_code
    reply.headers = _ItemsMapping([("Retry-After", "600"), ("Retry-After", "10")])
    if body is None:
        reply.raw = MagicMock()
        reply.raw.read1.side_effect = AssertionError("body must stay unread")
    else:
        reply.raw = HTTPResponse(body=BytesIO(body), status=status_code, preload_content=False)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert (caught.value.reason, caught.value.detail, caught.value.origin, caught.value.source) == (
        "rate_limited", expected_detail, "response", "EzTravel",
    )
    if body is None:
        assert reply._content_consumed is False
        reply.raw.read1.assert_not_called()
        reply.raw.close.assert_called_once()
    else:
        assert reply._content_consumed is True
        assert reply.raw.isclosed() is True
    saved = json.loads((tmp_path / ".scraper_state.json").read_text())
    assert saved["request_blocked"] == expected_blocked
    assert saved["blocked_http_status"] == status_code
    assert saved["detail_stop"]["retry_after_evidence"] == "unreadable"
    status = stops.current(tmp_path)
    assert status.kind == "blocked"
    assert status.reason == expected_blocked
    assert status.wait_verified is False
    assert status.releasable is False


def test_iter_chunks_rejects_raw_with_stream_and_no_read1(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    raw = SimpleNamespace(
        stream=MagicMock(side_effect=AssertionError("must not call stream")),
        close=MagicMock(),
    )
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    raw.stream.assert_not_called()
    raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"
