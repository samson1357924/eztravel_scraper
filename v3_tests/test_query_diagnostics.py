"""Offline list request diagnostics are independent of legacy CLI strings."""

from datetime import date
from unittest.mock import Mock

import pytest
import requests
from urllib3.exceptions import (
    ConnectTimeoutError, MaxRetryError, NewConnectionError, ProtocolError, ReadTimeoutError,
)

import scraper


def query(monkeypatch, reply, timeout=30, direct_only=False):
    clock = Mock(return_value=0)
    monkeypatch.setattr(scraper.time, "monotonic_ns", clock)

    def preflight():
        clock.return_value = 5_000_000_000
        return timeout

    def post(*args, **kwargs):
        clock.return_value += 52_000_000
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(requests, "post", post)
    return scraper.query_detail(
        date(2031, 1, 15), "Ct", origin="SPK", destination="TPE",
        to_minor=lambda n: n * 100, get_timeout=preflight, direct_only=direct_only,
    )


@pytest.mark.parametrize("exc,reason", [
    (requests.ConnectTimeout, "connect_timeout"),
    (requests.ReadTimeout, "read_timeout"),
    (requests.Timeout, "unknown"),
    (TimeoutError, "unknown"),
    (requests.ConnectionError, "network_error"),
    (RuntimeError, "unknown"),
])
def test_no_response(monkeypatch, exc, reason, capsys):
    result = query(monkeypatch, exc("sensitive?param=ReadTimeout"))
    assert result == (False, None, reason)
    assert result.diagnostic == dict(reason=reason, duration_ms=52)
    assert "sensitive" not in str(capsys.readouterr())


@pytest.mark.parametrize("status,reason", [(200, "read_timeout"), (502, "http_error")])
def test_stream_timeout_after_headers(monkeypatch, status, reason):
    response = Mock(status_code=status)
    def read(**kwargs):
        scraper.time.monotonic_ns.return_value += 20_000_000
        raise requests.ConnectionError(ReadTimeoutError(None, "sensitive", "sensitive"))

    response.json.side_effect = read
    result = query(monkeypatch, response)
    assert result == (False, None, reason)
    expected_ms = 72 if status == 200 else 52
    assert result.diagnostic == dict(reason=reason, http_status=status, duration_ms=expected_ms)
    response.close.assert_called_once()


@pytest.mark.parametrize("status", [200, 500, None, True, 600])
def test_invalid_body_and_status(monkeypatch, status):
    response = Mock(status_code=status, text="sensitive")
    response.json.side_effect = ValueError("sensitive")
    result = query(monkeypatch, response)
    reason = "http_error" if status == 500 else "invalid_response"
    assert result == (False, None, reason)
    assert result.diagnostic.get("http_status") == (status if status in (200, 500) else None)
    assert result.diagnostic["reason"] == reason


@pytest.mark.parametrize("routes,amount", [(None, None), ([], None), ([dict(prices=[dict(price=3)])], 300)])
def test_valid_response(monkeypatch, routes, amount):
    response = Mock(status_code=200)
    response.json.return_value = dict(head=dict(code=0), data=dict(routings=routes))
    result = query(monkeypatch, response)
    assert result == (True, amount, None)
    assert result.diagnostic == dict(http_status=200, duration_ms=52)


def test_partial_invalid_rows_retain_price(monkeypatch):
    response = Mock(status_code=200)
    routes = [dict(prices=[dict(price=3), dict(price="invalid")])]
    response.json.return_value = dict(head=dict(code=0), data=dict(routings=routes))
    result = query(monkeypatch, response)
    assert result == (True, 300, None)
    assert result.causes
    assert result.diagnostic == dict(reason="invalid_response", http_status=200, duration_ms=52)


def test_response_attached_to_exception_still_stops(monkeypatch):
    response = Mock(status_code=429, headers={"Retry-After": "30"})
    with pytest.raises(scraper._RateLimitedError) as caught:
        query(monkeypatch, requests.HTTPError("sensitive", response=response))
    assert caught.value.status_code == 429
    assert "sensitive" not in str(caught.value)
    response.json.assert_not_called()
    response.close.assert_called_once()


def test_attached_http_error_survives_clamped_timeout(monkeypatch):
    response = Mock(status_code=502)
    result = query(monkeypatch, requests.ReadTimeout("sensitive", response=response), timeout=10)
    assert not result.deadline_timed_out
    assert result.diagnostic == dict(reason="http_error", http_status=502, duration_ms=52)
    response.json.assert_not_called()
    response.close.assert_called_once()


@pytest.mark.parametrize("nested,reason", [
    (ReadTimeoutError(None, "sensitive", "sensitive"), "read_timeout"),
    (ConnectTimeoutError("sensitive"), "connect_timeout"),
    (NewConnectionError(None, "sensitive"), "network_error"),
    (TimeoutError("sensitive"), "unknown"),
])
def test_wrapped_timeout_preserves_phase_and_deadline(monkeypatch, nested, reason):
    wrapper = requests.ConnectionError(
        MaxRetryError(None, "sensitive", ProtocolError("sensitive", nested))
    )
    result = query(monkeypatch, wrapper)
    assert result.diagnostic == dict(reason=reason, duration_ms=52)
    limited = query(monkeypatch, wrapper, timeout=10)
    assert limited.deadline_timed_out == (reason != "network_error")


def test_wrapped_timeout_checks_exception_chain_without_cycles(monkeypatch):
    error = requests.ConnectionError("sensitive")
    error.__cause__ = requests.Timeout()
    error.__cause__.__context__ = requests.ReadTimeout()
    error.__context__ = error
    result = query(monkeypatch, error)
    assert result.diagnostic == dict(reason="read_timeout", duration_ms=52)


@pytest.mark.parametrize("code,direct,prices,amount", [
    (400405, False, [], None),
    (0, True, [dict(price=3)], None),
    (0, False, [dict(price=3, currency="USD")], None),
    (0, False, [dict(price=3, currency="sensitive"), dict(price=5)], 500),
])
def test_validation_diagnostics(monkeypatch, capsys, code, direct, prices, amount):
    response = Mock(status_code=200)
    response.json.return_value = dict(
        head=dict(code=code, message="sensitive"), data=dict(routings=[dict(prices=prices)])
    )
    result = query(monkeypatch, response, direct_only=direct)
    assert result == (amount is not None, amount, "invalid_response" if amount is None else None)
    assert result.causes
    expected = dict(reason="invalid_response", http_status=200, duration_ms=52)
    if code:
        expected["parse_issue"] = "code"
    assert result.diagnostic == expected
    assert "sensitive" not in str(capsys.readouterr())
