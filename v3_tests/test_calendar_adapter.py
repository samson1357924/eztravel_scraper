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
from requests.structures import CaseInsensitiveDict
from urllib3 import HTTPResponse
from urllib3._collections import HTTPHeaderDict
from urllib3.exceptions import ProtocolError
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

    def flush(self):
        pass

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


class _FakeSocket:
    def __init__(self, buf):
        self._buf = buf
        self.closed = False

    def makefile(self, *args, **kwargs):
        return self._buf

    def close(self):
        self.closed = True


def _chunked_raw_from_wire_body(wire_body: bytes, *, encoding=None, body_cls=BytesIO):
    header_lines = [b"HTTP/1.1 200 OK\r\n", b"Transfer-Encoding: chunked\r\n"]
    if encoding is not None:
        header_lines.append(f"Content-Encoding: {encoding}\r\n".encode("ascii"))
    wire = b"".join(header_lines) + b"\r\n" + wire_body
    sock = _FakeSocket(body_cls(wire))
    fp = http.client.HTTPResponse(sock)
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


def _chunked_gzip_raw(chunks, *, encoding="gzip", trailers=b""):
    body = b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in chunks) + b"0\r\n" + trailers + b"\r\n"
    return _chunked_raw_from_wire_body(body, encoding=encoding)


def test_chunked_gzip_http_response_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    gz = gzip.compress(payload)
    raw = _chunked_gzip_raw([gz[:5], gz[5:17], gz[17:]])
    assert raw.chunked is True
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "gzip"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_chunked_gzip_slow_fname_header_stops_at_limit(tmp_path, monkeypatch, trigger):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    gz = _gzip_with_fname(_valid_calendar_json(), b"a" * 150)
    assert gzip.decompress(gz) == _valid_calendar_json()
    wire_body = f"{len(gz):x}\r\n".encode() + gz + b"\r\n0\r\n\r\n"
    raw = _chunked_raw_from_wire_body(b"", encoding="gzip")
    assert raw.chunked is True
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

    body = _BytePerReadBody(wire_body, on_read)
    raw._fp.fp = body
    close_spy = MagicMock(wraps=raw.close)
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
        assert body.reads == 120
        assert now == 120.0
    else:
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
        assert body.reads == 10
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


@pytest.mark.parametrize(
    ("status_code", "body_bytes", "expected_detail", "expected_blocked"),
    [
        (429, b"rate limited", "http_429", "clock_unavailable"),
        (503, b"unavailable", "http_503", "clock_unavailable"),
        (200, b"<html>Incapsula challenge</html>", "access_page", "access_page"),
    ],
)
def test_duplicate_raw_retry_after_in_http_header_dict_fails_closed(
    tmp_path, monkeypatch, status_code, body_bytes, expected_detail, expected_blocked,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    raw_hdrs = HTTPHeaderDict([("Retry-After", "600"), ("Retry-After", "10")])
    spy = _SpyBody(body_bytes)
    reply = requests.Response()
    reply.status_code = status_code
    reply.headers = CaseInsensitiveDict(raw_hdrs)
    reply.raw = HTTPResponse(body=spy, status=status_code, headers=raw_hdrs, preload_content=False)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert (caught.value.reason, caught.value.detail, caught.value.origin, caught.value.source) == (
        "rate_limited", expected_detail, "response", "EzTravel",
    )
    if status_code != 200:
        assert spy.bytes_read == 0
        assert reply._content_consumed is False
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


@pytest.mark.parametrize("raw_headers", [_RaisingItemsMapping(), {b"Retry-After": "10"}])
@pytest.mark.parametrize(
    ("status_code", "body_bytes", "expected_detail", "expected_blocked"),
    [
        (429, b"rate limited", "http_429", "clock_unavailable"),
        (200, b"<html>Incapsula challenge</html>", "access_page", "access_page"),
    ],
)
def test_unreadable_raw_headers_on_stop_status_or_access_page_fails_closed(
    tmp_path, monkeypatch, raw_headers, status_code, body_bytes, expected_detail, expected_blocked,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = status_code
    reply.headers = CaseInsensitiveDict({"Retry-After": "60"})
    reply.raw = HTTPResponse(body=_SpyBody(body_bytes), status=status_code, preload_content=False)
    reply.raw.headers = raw_headers
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert (caught.value.reason, caught.value.detail, caught.value.origin, caught.value.source) == (
        "rate_limited", expected_detail, "response", "EzTravel",
    )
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


class _StepBody:
    def __init__(self, pieces, on_read=None):
        self.pieces = list(pieces)
        self.on_read = on_read
        self.reads = 0
        self._closed = False

    def read(self, size=-1):
        return self.read1(size)

    def read1(self, size=-1):
        if self._closed:
            return b""
        self.reads += 1
        if not self.pieces:
            return b""
        piece = self.pieces.pop(0)
        if self.on_read is not None:
            self.on_read(self.reads, piece)
        return piece

    def isclosed(self):
        return self._closed

    def flush(self):
        pass

    def close(self):
        self._closed = True


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_chunked_slow_trailers_stop_at_limit(tmp_path, monkeypatch, trigger):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    trailer_count = 80 if trigger == "deadline" else 30
    pieces = [
        f"{len(payload):x}\r\n".encode(),
        payload,
        b"\r\n",
        b"0\r\n",
        *(f"X-Test-{i}: val\r\n".encode("ascii") for i in range(trailer_count)),
        b"\r\n",
    ]
    raw = _chunked_raw_from_wire_body(b"", encoding="identity")
    now = 0.0
    clock = MagicMock()
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(live, "time", clock)
    cancelled = False
    trailer_lines = 0

    def on_read(_count, piece):
        nonlocal now, cancelled, trailer_lines
        if piece.startswith(b"X-Test-"):
            trailer_lines += 1
            now += 2.0
            if trigger == "checkpoint" and trailer_lines == 10:
                cancelled = True

    raw._fp.fp = _StepBody(pieces, on_read)
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.raw = raw
    send = MagicMock(return_value=reply)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught:
        live.capture(tmp_path, DIRECT, date(2027, 3, 1), checkpoint=lambda: cancelled)
    send.assert_called_once()
    if trigger == "deadline":
        assert trailer_lines == 60
        assert now == 120.0
    else:
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
        assert trailer_lines == 10
        assert now == 20.0
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert not (tmp_path / "calendar").exists()


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_chunked_slow_chunk_size_lines_stop_at_limit(tmp_path, monkeypatch, trigger):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    pieces = []
    for b in payload:
        pieces.extend((b"1\r\n", bytes([b]), b"\r\n"))
    pieces.append(b"0\r\n\r\n")
    raw = _chunked_raw_from_wire_body(b"", encoding="identity")
    now = 0.0
    clock = MagicMock()
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(live, "time", clock)
    cancelled = False
    size_lines = 0

    def on_read(_count, piece):
        nonlocal now, cancelled, size_lines
        if piece == b"1\r\n":
            size_lines += 1
            now += 2.0
            if trigger == "checkpoint" and size_lines == 10:
                cancelled = True

    raw._fp.fp = _StepBody(pieces, on_read)
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught:
        live.capture(tmp_path, DIRECT, date(2027, 3, 1), checkpoint=lambda: cancelled)
    if trigger == "deadline":
        assert size_lines == 60
        assert now == 120.0
    else:
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
        assert size_lines == 10
        assert now == 20.0
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert not (tmp_path / "calendar").exists()


@pytest.mark.parametrize("line_kind", ["chunk_size", "trailer"])
@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_chunked_single_slow_line_stops_at_limit(tmp_path, monkeypatch, line_kind, trigger):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    raw = _chunked_raw_from_wire_body(b"", encoding="identity")
    now = 0.0
    clock = MagicMock()
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(live, "time", clock)
    cancelled = False
    drip_reads = 0

    def on_drip(count):
        nonlocal now, cancelled, drip_reads
        drip_reads = count
        now += 2.0
        if trigger == "checkpoint" and count == 10:
            cancelled = True

    if line_kind == "chunk_size":
        body = _BytePerReadBody(b"0" * 80 + b"\r\n\r\n", on_drip)
        raw._fp.fp = body
    else:
        trailer_drip = _BytePerReadBody(b"X-Slow: " + b"a" * 80 + b"\r\n\r\n", on_drip)

        class _ZeroChunkThenDrip:
            def __init__(self):
                self._sent_zero = False

            def read1(self, size=-1):
                if not self._sent_zero:
                    self._sent_zero = True
                    return b"0\r\n"
                return trailer_drip.read1(size)

            def flush(self):
                pass

            def close(self):
                trailer_drip.close()

        raw._fp.fp = _ZeroChunkThenDrip()
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught:
        live.capture(tmp_path, DIRECT, date(2027, 3, 1), checkpoint=lambda: cancelled)
    if trigger == "deadline":
        assert drip_reads == 60
        assert now == 120.0
    else:
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
        assert drip_reads == 10
        assert now == 20.0
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert not (tmp_path / "calendar").exists()


@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_chunked_slow_split_crlf_stops_at_limit(tmp_path, monkeypatch, trigger):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    raw = _chunked_raw_from_wire_body(b"", encoding="identity")
    now = 0.0
    clock = MagicMock()
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(live, "time", clock)
    cancelled = False
    crlf_reads = 0

    def on_read(_count, piece):
        nonlocal now, cancelled, crlf_reads
        if piece == b"\r":
            crlf_reads += 1
            if trigger == "deadline":
                now = 120.0
            else:
                cancelled = True

    body = _StepBody([f"{len(payload):x}\r\n".encode() + payload, b"\r", b"\n", b"0\r\n\r\n"], on_read)
    raw._fp.fp = body
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "identity"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    expected = live.CaptureError if trigger == "deadline" else StopQuery
    with pytest.raises(expected) as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT, checkpoint=lambda: cancelled)
    if trigger == "checkpoint":
        assert (caught.value.reason, caught.value.requests) == ("cancelled", 1)
    assert crlf_reads == 1
    assert body.pieces == [b"\n", b"0\r\n\r\n"]
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("tail,ok", [
    ([b"\r", b"\n"], True),
    ([b"\r", b"x"], False),
    ([b"\n", b"\r"], False),
    ([b"\r", b""], False),
])
def test_chunked_split_crlf_outcomes(tmp_path, monkeypatch, tail, ok):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    raw = _chunked_raw_from_wire_body(b"", encoding="identity")
    raw._fp.fp = _StepBody([f"{len(payload):x}\r\n".encode() + payload, *tail, b"0\r\n\r\n"])
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "identity"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    if ok:
        with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
            assert live.request_prices(guard, session, DIRECT) == payload
    else:
        with pytest.raises(live.CaptureError), live.CalendarSession() as session:
            with CalendarGuard(tmp_path) as guard:
                live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == ("clear" if ok else "in_flight")


@pytest.mark.parametrize("close_step", ["http_resp_close", "raw_close"])
@pytest.mark.parametrize("trigger", ["deadline", "checkpoint"])
def test_chunked_access_page_persists_if_limits_flip_during_close(
    tmp_path, monkeypatch, close_step, trigger,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    clock = MagicMock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(live, "time", clock)
    cancelled = False

    def flip():
        nonlocal cancelled
        if trigger == "deadline":
            clock.monotonic.return_value = 121
        else:
            cancelled = True

    raw = _chunked_gzip_raw([b"<html>Incapsula challenge</html>"], encoding="identity")
    if close_step == "http_resp_close":
        real_http_close = raw._fp.close

        def spy_http_close():
            flip()
            return real_http_close()

        monkeypatch.setattr(raw._fp, "close", spy_http_close)
    else:
        real_raw_close = raw.close

        def spy_raw_close():
            flip()
            return real_raw_close()

        monkeypatch.setattr(raw, "close", spy_raw_close)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "identity"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT, checkpoint=lambda: cancelled)
    assert (caught.value.detail, caught.value.origin, caught.value.source) == (
        "access_page", "response", "EzTravel",
    )
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    status = stops.current(tmp_path)
    assert (status.kind, status.reason, status.source) == ("blocked", "access_page", "EzTravel")


@pytest.mark.parametrize("sizes", [(8_000_001,), (4_000_000, 4_000_001), (8_000_000, 1)])
def test_chunked_body_cap_rejected_at_header_without_reading_body(tmp_path, monkeypatch, sizes):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    pieces = []
    for size in sizes[:-1]:
        pieces.append(f"{size:x}\r\n".encode())
        full, rem = divmod(size, 16384)
        pieces.extend([b"a" * 16384] * full)
        if rem:
            pieces.append(b"a" * rem)
        pieces.append(b"\r\n")
    last_header = f"{sizes[-1]:x}\r\n".encode()
    pieces.extend([last_header, b"never-read"])
    body = _StepBody(pieces)
    raw = _chunked_raw_from_wire_body(b"", encoding="identity")
    raw._fp.fp = body
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "identity"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert body.pieces == [b"never-read"]
    if len(sizes) == 1:
        assert body.reads == 1
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
@pytest.mark.parametrize("case", [
    "missing_final_blank_line",
    "corrupt_chunk_crlf",
    "unterminated_trailer",
])
def test_exact_malformed_chunked_framing_fails_closed_and_blocks_followup(
    tmp_path, monkeypatch, encoding, case,
):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    wire_payload = gzip.compress(payload) if encoding == "gzip" else payload
    prefix = f"{len(wire_payload):x}\r\n".encode() + wire_payload
    if case == "missing_final_blank_line":
        wire_body = prefix + b"\r\n0\r\n"
    elif case == "corrupt_chunk_crlf":
        wire_body = prefix + b"xx0\r\n\r\n"
    else:
        wire_body = prefix + b"\r\n0\r\nX-Test: abc"
    raw = _chunked_raw_from_wire_body(wire_body, encoding=encoding)
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = encoding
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


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
@pytest.mark.parametrize("case", [
    "bare_lf_size",
    "double_cr_size",
    "lf_data_then_cr",
    "bare_lf_data_end",
    "bare_lf_final",
    "bare_lf_trailer",
    "chunk_ext_data",
    "chunk_ext_zero",
    "plus_size",
    "minus_size",
    "hex_prefix_size",
    "empty_size",
    "bad_hex_size",
    "leading_space_size",
    "trailing_space_size",
    "underscore_size",
    "seventeen_hex_digits",
    "oversized_chunk_size",
    "truncated_mid_chunk",
    "missing_zero_chunk",
    "truncated_crlf",
    "too_many_trailers",
    "meta_over_limit",
    "forbidden_content_encoding_trailer",
    "forbidden_transfer_encoding_trailer",
    "forbidden_content_length_trailer",
    "trailer_no_colon",
    "trailer_empty_name",
    "trailer_bad_name",
    "trailer_space_before_colon",
    "trailer_nul_value",
    "trailer_cr_value",
    "trailer_vt_value",
    "trailer_ff_value",
    "trailer_del_value",
    "trailer_obs_fold",
    "trailer_obs_fold_tab",
])
def test_malformed_chunked_framing_variants_fail_closed(tmp_path, monkeypatch, encoding, case):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    wire_payload = gzip.compress(payload) if encoding == "gzip" else payload
    size_hex = f"{len(wire_payload):x}".encode()
    cases = {
        "bare_lf_size": size_hex + b"\n" + wire_payload + b"\r\n0\r\n\r\n",
        "double_cr_size": size_hex + b"\r\r\n" + wire_payload + b"\r\n0\r\n\r\n",
        "lf_data_then_cr": b"5\n\r\nhello\r\n0\r\n\r\n",
        "bare_lf_data_end": size_hex + b"\r\n" + wire_payload + b"\n0\r\n\r\n",
        "bare_lf_final": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n\n",
        "bare_lf_trailer": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nX-Test: abc\n\r\n",
        "chunk_ext_data": size_hex + b";ext=val\r\n" + wire_payload + b"\r\n0\r\n\r\n",
        "chunk_ext_zero": size_hex + b"\r\n" + wire_payload + b"\r\n0;ext=val\r\n\r\n",
        "plus_size": b"+" + size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n\r\n",
        "minus_size": b"-1\r\n0\r\n\r\n",
        "hex_prefix_size": b"0x" + size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n\r\n",
        "empty_size": b"\r\n0\r\n\r\n",
        "bad_hex_size": b"G\r\n0\r\n\r\n",
        "leading_space_size": b" " + size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n\r\n",
        "trailing_space_size": size_hex + b" \r\n" + wire_payload + b"\r\n0\r\n\r\n",
        "underscore_size": b"1_0\r\n" + b"a" * 16 + b"\r\n0\r\n\r\n",
        "seventeen_hex_digits": b"00000000000000000\r\n\r\n",
        "oversized_chunk_size": f"{8_000_001:x}\r\n".encode() + b"a",
        "truncated_mid_chunk": f"{len(wire_payload) + 5:x}\r\n".encode() + wire_payload,
        "missing_zero_chunk": size_hex + b"\r\n" + wire_payload + b"\r\n",
        "truncated_crlf": size_hex + b"\r\n" + wire_payload + b"\r",
        "too_many_trailers": (
            size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n"
            + b"".join(f"X-T-{i}: 1\r\n".encode() for i in range(101))
            + b"\r\n"
        ),
        "meta_over_limit": (
            size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n"
            + b"X-Big: " + b"a" * live._MAX_META_BYTES + b"\r\n\r\n"
        ),
        "forbidden_content_encoding_trailer": (
            size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nContent-Encoding: gzip\r\n\r\n"
        ),
        "forbidden_transfer_encoding_trailer": (
            size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nTransfer-Encoding: chunked\r\n\r\n"
        ),
        "forbidden_content_length_trailer": (
            size_hex + b"\r\n" + wire_payload + b"\r\n0\r\ncontent-length: 10\r\n\r\n"
        ),
        "trailer_no_colon": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nno-colon\r\n\r\n",
        "trailer_empty_name": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n: val\r\n\r\n",
        "trailer_bad_name": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nBad Name: val\r\n\r\n",
        "trailer_space_before_colon": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nX-Test : val\r\n\r\n",
        "trailer_nul_value": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nX-Test: a\x00b\r\n\r\n",
        "trailer_cr_value": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nX-Test: a\rb\r\n\r\n",
        "trailer_vt_value": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nX-Test: a\x0bb\r\n\r\n",
        "trailer_ff_value": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nX-Test: a\x0cb\r\n\r\n",
        "trailer_del_value": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\nX-Test: a\x7fb\r\n\r\n",
        "trailer_obs_fold": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n X-Test: val\r\n\r\n",
        "trailer_obs_fold_tab": size_hex + b"\r\n" + wire_payload + b"\r\n0\r\n\tX-Test: val\r\n\r\n",
    }
    raw = _chunked_raw_from_wire_body(cases[case], encoding=encoding)
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = encoding
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError):
        live.capture(tmp_path, DIRECT, date(2027, 3, 1))
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert not (tmp_path / "calendar").exists()
    assert stops.current(tmp_path).kind == "in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
@pytest.mark.parametrize("multi", [False, True])
def test_valid_chunked_with_trailers_and_stops_at_final_crlf(tmp_path, monkeypatch, encoding, multi):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    wire_payload = gzip.compress(payload) if encoding == "gzip" else payload
    chunks = [wire_payload[:7], wire_payload[7:19], wire_payload[19:]] if multi else [wire_payload]
    trailers = b"X-Trace: ok\r\nX-Other: 1\t2\r\n"
    pipelined = b"PIPELINED-UNREAD" * 2000
    body = (
        b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in chunks)
        + b"0000000000000000\r\n"
        + trailers
        + b"\r\n"
        + pipelined
    )
    raw = _chunked_raw_from_wire_body(body, encoding=encoding)
    buf = raw._fp.fp
    total_len = len(buf.getvalue())
    positions_at_close = []
    real_http_close = raw._fp.close

    def spy_http_close():
        if raw._fp.fp is not None:
            positions_at_close.append(raw._fp.fp.tell())
        return real_http_close()

    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw._fp, "close", spy_http_close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = encoding
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert len(positions_at_close) == 1
    assert positions_at_close[0] < total_len
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "clear"


def test_chunked_trailer_count_and_meta_exact_boundaries(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    size_line = f"{len(payload):x}\r\n".encode()
    trailers_100 = b"".join(f"X-T-{i}: 1\r\n".encode() for i in range(100))
    body_100 = size_line + payload + b"\r\n0\r\n" + trailers_100 + b"\r\n"
    raw = _chunked_raw_from_wire_body(body_100, encoding="identity")
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    reply.headers["Content-Encoding"] = "identity"
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert stops.current(tmp_path).kind == "clear"

    # Fixed overhead: size_line + data CRLF (2) + "0\r\n" (3) + final "\r\n" (2) + "X-M: \r\n" (7).
    exact_val_len = live._MAX_META_BYTES - (len(size_line) + 2 + 3 + 2 + 7)
    body_exact = size_line + payload + b"\r\n0\r\nX-M: " + b"a" * exact_val_len + b"\r\n\r\n"
    raw_ok = _chunked_raw_from_wire_body(body_exact, encoding="identity")
    reply_ok = requests.Response()
    reply_ok.status_code = 200
    reply_ok.headers["Transfer-Encoding"] = "chunked"
    reply_ok.headers["Content-Encoding"] = "identity"
    reply_ok.raw = raw_ok
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply_ok))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert stops.current(tmp_path).kind == "clear"

    body_over = size_line + payload + b"\r\n0\r\nX-M: " + b"a" * (exact_val_len + 1) + b"\r\n\r\n"
    raw_bad = _chunked_raw_from_wire_body(body_over, encoding="identity")
    reply_bad = requests.Response()
    reply_bad.status_code = 200
    reply_bad.headers["Transfer-Encoding"] = "chunked"
    reply_bad.headers["Content-Encoding"] = "identity"
    reply_bad.raw = raw_bad
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply_bad))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply_bad._content_consumed is False
    assert raw_bad.isclosed() is True
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("headers", [
    {"Transfer-Encoding": "chunked", "Content-Length": "10"},
    {"Transfer-Encoding": "identity", "Content-Length": "10"},
    {"Transfer-Encoding": "gzip, chunked"},
    {"Transfer-Encoding": "chunked, chunked"},
    {"Transfer-Encoding": "identity"},
    {"Transfer-Encoding": ""},
    {"Transfer-Encoding": "   "},
    {"Transfer-Encoding": "chunked\n"},
    {"Transfer-Encoding": "\vchunked"},
    {"Transfer-Encoding": _StrSub("chunked")},
    {"Transfer-Encoding": "chunked", "transfer-encoding": "chunked"},
    HTTPHeaderDict([("Transfer-Encoding", "chunked"), ("Transfer-Encoding", "chunked")]),
    {"Content-Length": "+10"},
    {"Content-Length": "-1"},
    {"Content-Length": "1_0"},
    {"Content-Length": "10, 10"},
    {"Content-Length": "10 10"},
    {"Content-Length": "abc"},
    {"Content-Length": ""},
    {"Content-Length": "   "},
    {"Content-Length": "10\n"},
    {"Content-Length": "１０"},
    {"Content-Length": _StrSub("10")},
    {"Content-Length": "10", "content-length": "10"},
    HTTPHeaderDict([("Content-Length", "10"), ("Content-Length", "10")]),
    {"Content-Length": "8000001"},
    {"Content-Length": "9" * 5000},
])
def test_bad_framing_headers_fail_closed_without_reading_body(tmp_path, monkeypatch, headers):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = requests.Response()
    reply.status_code = 200
    reply.headers = headers
    reply.raw = MagicMock()
    reply.raw.read1.side_effect = AssertionError("body must stay unread")
    reply.raw.read.side_effect = AssertionError("body must stay unread")
    reply.raw.stream.side_effect = AssertionError("body must stay unread")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    reply.raw.read1.assert_not_called()
    reply.raw.read.assert_not_called()
    reply.raw.stream.assert_not_called()
    reply.raw.close.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("raw_kind", [
    "mock",
    "bytesio",
    "none",
    "raw_not_chunked",
    "http_resp_not_chunked",
    "http_resp_partial_chunk_left",
    "http_resp_length_set",
    "http_resp_closed",
    "http_resp_closed_fp",
    "http_resp_none_fp",
])
def test_chunked_header_rejects_invalid_underlying_stream(tmp_path, monkeypatch, raw_kind):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = response(200, b"0\r\n\r\n") if raw_kind == "none" else requests.Response()
    reply.status_code = 200
    reply.headers["Transfer-Encoding"] = "chunked"
    closed_fp = None
    if raw_kind == "mock":
        reply.raw = MagicMock()
        reply.raw.read1.side_effect = AssertionError("must not delegate chunked to mock")
    elif raw_kind == "bytesio":
        reply.raw = BytesIO(b"0\r\n\r\n")
    elif raw_kind == "none":
        assert reply.raw is None
    else:
        raw = _chunked_gzip_raw([_valid_calendar_json()], encoding="identity")
        if raw_kind == "raw_not_chunked":
            raw.chunked = False
        elif raw_kind == "http_resp_not_chunked":
            raw._fp.chunked = False
        elif raw_kind == "http_resp_partial_chunk_left":
            raw._fp.chunk_left = 0
        elif raw_kind == "http_resp_length_set":
            raw._fp.length = 5
        elif raw_kind == "http_resp_closed":
            raw._fp.close()
        elif raw_kind == "http_resp_closed_fp":
            closed_fp = SimpleNamespace(
                closed=True,
                close=MagicMock(),
                flush=MagicMock(),
                read1=MagicMock(side_effect=AssertionError("must not read closed fp")),
            )
            raw._fp.fp = closed_fp
        else:
            raw._fp.fp = None
        reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is (raw_kind == "none")
    if raw_kind == "mock":
        reply.raw.read1.assert_not_called()
        reply.raw.close.assert_called_once()
    elif raw_kind == "bytesio":
        assert reply.raw.closed is True
    elif raw_kind != "none":
        assert reply.raw.isclosed() is True
    if closed_fp is not None:
        closed_fp.read1.assert_not_called()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("mismatch_on", ["http_resp", "raw"])
def test_missing_chunked_header_with_chunked_stream_fails_closed(tmp_path, monkeypatch, mismatch_on):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    raw = _chunked_gzip_raw([_valid_calendar_json()], encoding="identity")
    if mismatch_on == "http_resp":
        raw.chunked = False
    else:
        raw._fp.chunked = False
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply = requests.Response()
    reply.status_code = 200
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(live.CaptureError), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("mode", ["short", "short_urllib3", "long", "long_extra"])
def test_content_length_mismatch_fails_closed(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = b'{"status":200}'
    if mode in ("short", "short_urllib3"):
        declared = len(payload) + 5
        body = _SplitBody([payload])
    elif mode == "long":
        declared = len(payload) - 5
        body = _SplitBody([payload, b"never-read"])
    else:
        declared = len(payload)
        body = _SplitBody([payload, b"extra", b"never-read"])
    reply = requests.Response()
    reply.status_code = 200
    reply.headers["Content-Length"] = str(declared)
    # Omit Content-Length on raw except for short_urllib3 so live.py's own
    # raw_size checks are exercised instead of urllib3 truncating or raising first.
    raw_headers = {"Content-Length": str(declared)} if mode == "short_urllib3" else {}
    raw = HTTPResponse(
        body=body,
        status=200,
        headers=raw_headers,
        preload_content=False,
    )
    close_spy = MagicMock(wraps=raw.close)
    monkeypatch.setattr(raw, "close", close_spy)
    reply.raw = raw
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    expected = ProtocolError if mode == "short_urllib3" else live.CaptureError
    with pytest.raises(expected), live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    if mode in ("short", "short_urllib3"):
        assert body.chunks == []
    else:
        assert body.chunks == [b"never-read"]
    assert reply._content_consumed is False
    assert raw.isclosed() is True
    close_spy.assert_called_once()
    assert stops.current(tmp_path).kind == "in_flight"


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_content_length_exact_match_succeeds(tmp_path, monkeypatch, encoding):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    payload = _valid_calendar_json()
    wire = gzip.compress(payload) if encoding == "gzip" else payload
    reply = requests.Response()
    reply.status_code = 200
    headers = {"Content-Encoding": encoding, "Content-Length": str(len(wire))}
    reply.headers.update(headers)
    reply.raw = HTTPResponse(body=BytesIO(wire), status=200, headers=headers, preload_content=False)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with live.CalendarSession() as session, CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, DIRECT) == payload
    assert reply._content_consumed is True
    assert reply.raw.isclosed() is True
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("status_code,expected_reason", [
    (401, "http_401"),
    (403, "http_403"),
    (429, "clock_unavailable"),
    (503, "clock_unavailable"),
])
@pytest.mark.parametrize("broken_kind", ["non_str_key", "raising_headers"])
def test_stop_status_with_unreadable_headers_persists_stop_marker(
    tmp_path, monkeypatch, status_code, expected_reason, broken_kind,
):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")

    class _BrokenHeadersResponse(requests.Response):
        @property
        def headers(self):
            if broken_kind == "raising_headers":
                raise RuntimeError("broken headers")
            return self._bad

        @headers.setter
        def headers(self, value):
            self._bad = value

    reply = _BrokenHeadersResponse()
    reply.status_code = status_code
    reply.headers = {b"Retry-After": "10"}
    reply.raw = MagicMock()
    reply.raw.read1.side_effect = AssertionError("body must stay unread")
    reply.raw.read.side_effect = AssertionError("body must stay unread")
    reply.raw.stream.side_effect = AssertionError("body must stay unread")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", MagicMock(return_value=reply))
    with pytest.raises(StopQuery, match="rate_limited") as caught, live.CalendarSession() as session:
        with CalendarGuard(tmp_path) as guard:
            live.request_prices(guard, session, DIRECT)
    assert (caught.value.reason, caught.value.detail, caught.value.origin, caught.value.source) == (
        "rate_limited", f"http_{status_code}", "response", "EzTravel",
    )
    assert reply._content_consumed is False
    reply.raw.read1.assert_not_called()
    reply.raw.read.assert_not_called()
    reply.raw.stream.assert_not_called()
    reply.raw.close.assert_called_once()
    saved = json.loads((tmp_path / ".scraper_state.json").read_text())
    assert saved["request_blocked"] == expected_reason
    assert saved["blocked_http_status"] == status_code
    assert saved["detail_stop"]["retry_after_evidence"] == "unreadable"
    status = stops.current(tmp_path)
    assert status.kind == "blocked"
    assert status.reason == expected_reason
    assert status.wait_verified is False
    assert status.releasable is False
