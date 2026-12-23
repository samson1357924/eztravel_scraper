"""Per-source diagnostics through the real worker, synthetic transport only."""

from datetime import datetime, timedelta
import json
from unittest.mock import Mock

import pytest
import requests

from backend.detail import CACHE_TTL, DetailProvider
from v3_tests.test_detail import DAY, NOW, STATE, TASK, response
from v3_tests.test_worker_conditions import listings, setup
from v3_tests.test_fare_matching import offer


@pytest.mark.parametrize("second", ["connect_timeout", "http_error", "price"])
def test_worker_preserves_per_source_facts_and_cached_origin(tmp_path, monkeypatch, capsys, second):
    worker, http, run = setup(tmp_path, monkeypatch, enabled=False)
    private = "synthetic-sensitive-marker"
    http.side_effect = [
        requests.ReadTimeout(private),
        {
            "connect_timeout": requests.ConnectTimeout(private),
            "http_error": response(status=502),
            "price": listings([offer(n) for n in (100, 120, 150, 170)])[1],
        }[second],
    ]

    def collect(cached):
        result = run()
        assert result["requests"] == (0 if cached else 2)
        assert result["status"] == ("partial" if second == "price" else "failed")
        rows = worker.store.list_prices(result["task_id"], run_id=result["id"])
        assert len(rows) == 2
        diagnostics = {row["source"]: row["diagnostic"] for row in rows}
        for item in diagnostics.values():
            assert item["cached"] is cached
            expiry = 60 if item.get("reason") in {"read_timeout", "connect_timeout"} else 900
            assert datetime.fromisoformat(item["cache_expires_at"]) == NOW + timedelta(seconds=expiry)
            assert item["duration_ms"] >= 0
        assert diagnostics["Ct"]["reason"] == "read_timeout"
        assert "http_status" not in diagnostics["Ct"]
        ez = diagnostics["EzTravel"]
        if second == "price":
            assert ez["http_status"] == 200 and "reason" not in ez
            assert next(row for row in rows if row["source"] == "EzTravel")["price_minor"] == 12000
        else:
            assert ez["reason"] == second
            assert ez.get("http_status") == (502 if second == "http_error" else None)
        return diagnostics

    first = collect(False)
    assert collect(True) == {src: dict(item, cached=True) for src, item in first.items()}
    assert http.call_count == 2
    assert private not in str(capsys.readouterr())
    for path in tmp_path.iterdir():
        if path.is_file():
            assert private.encode() not in path.read_bytes()


@pytest.mark.parametrize("value", [None, {"reason": "unsafe"}, {"reason": "read_timeout", "duration_ms": -1}])
def test_legacy_and_invalid_cached_diagnostics_are_unknown(tmp_path, monkeypatch, value):
    path = tmp_path / (STATE + ".detail")
    row = dict(observed_at=NOW.isoformat(), status="error", price_minor=None, complete=False)
    if value is not None:
        row["diagnostic"] = value
    path.write_text(json.dumps({"entries": {f"SPK>TPE|{DAY}|Ct": row}}))
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        hit = provider.fetch(TASK, DAY, "Ct", NOW + timedelta(seconds=899))
    assert hit["status"] == "error" and hit["requests"] == 0
    assert hit["observed_at"] == NOW
    assert hit["diagnostic"]["cached"] is True
    assert datetime.fromisoformat(hit["diagnostic"]["cache_expires_at"]) == NOW + CACHE_TTL
    assert hit["diagnostic"].keys() == {"cached", "cache_expires_at"}
    post.assert_not_called()


@pytest.mark.parametrize("status,body,reason", [
    (302, "timeout", "http_error"),
    (502, "timeout", "http_error"),
    (502, "gzip", "http_error"),
    (200, "gzip", "invalid_response"),
    (200, "json", "invalid_response"),
    (200, "timeout", "read_timeout"),
    (200, "disconnect", "network_error"),
    (200, "unexpected", "unknown"),
    *[(status, "timeout", "rate_limited") for status in (401, 403, 429, 503)],
])
def test_streamed_list_response(tmp_path, monkeypatch, capsys, status, body, reason):
    """Keep Requests' real hooks, redirect handling and urllib3 content decoding."""
    from io import BytesIO
    import time

    from urllib3 import HTTPResponse
    from urllib3.exceptions import ProtocolError, ReadTimeoutError

    import request_ledger
    from backend.detail import StopQuery

    private = "synthetic-sensitive-marker"
    reply = requests.Response()
    reply.status_code = status
    reply.url = f"https://example.invalid/?{private}"
    reply.headers.update({"Location": reply.url, "Retry-After": "60"})
    if body == "gzip":
        reply.headers["Content-Encoding"] = "gzip"
    reply.raw = HTTPResponse(
        body=BytesIO(private.encode()), headers=reply.headers, preload_content=False,
    )
    stream = Mock(wraps=reply.raw.stream)
    reply.raw.stream = stream
    stream.side_effect = {
        "timeout": ReadTimeoutError(None, reply.url, private),
        "disconnect": ProtocolError(private),
        "unexpected": RuntimeError(private),
    }.get(body)
    reply.close = Mock(wraps=reply.close)
    send = Mock(return_value=reply)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

    with DetailProvider(tmp_path, allow_live=True) as provider:
        if status != 200:
            provider.deadline = time.monotonic() + 20  # clamp per-request timeout
        if reason == "rate_limited":
            for source, attempts in (("Ct", 1), ("EzTravel", 0)):
                with pytest.raises(StopQuery, match="rate_limited") as exc:
                    provider.fetch(TASK, DAY, source, NOW)
                assert exc.value.requests == attempts
            state = json.loads((tmp_path / STATE).read_text())
            assert state["rate_limit_until"] - state["rate_limit_issued_at"] == 60
        else:
            row = provider.fetch(TASK, DAY, "Ct", NOW)
            assert row["requests"] == 1 and row["status"] == "error"
            facts = row["diagnostic"]
            assert facts["http_status"] == status and facts["reason"] == reason
            assert facts["duration_ms"] >= 0 and not facts["cached"]
            assert private not in str(row)

    send.assert_called_once()
    reply.close.assert_called_once()
    if status != 200:
        stream.assert_not_called()
        assert reply.raw.closed
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    assert private not in str(capsys.readouterr())
    for path in tmp_path.iterdir():
        if path.is_file():
            assert private.encode() not in path.read_bytes()


@pytest.mark.parametrize("code", [401, 403, 429, 503])
def test_stop_origin_and_later_local_guard(tmp_path, monkeypatch, code):
    from backend.dto import Run

    worker, http, run = setup(tmp_path, monkeypatch, enabled=False)
    http.return_value = response(status=code, retry="300")
    for live in (True, False):
        result = run()
        saved = Run.model_validate(worker.store.get_run(result["id"]))
        assert saved.error == "rate_limited"
        assert saved.requests == int(live)
        assert saved.stop_detail == (f"http_{code}" if live or code in (401, 403) else "cooldown")
        assert saved.stop_source == ("Ct" if live else None)
        assert saved.stop_origin == ("response" if live else "local_guard")
    assert http.call_count == 1


def test_worker_records_safe_parse_stage(tmp_path, monkeypatch):
    worker, http, run = setup(tmp_path, monkeypatch, enabled=False)
    reply = response()
    reply.json.return_value = {"head": {"code": 0}, "data": {}}
    http.return_value = reply
    result = run()
    rows = worker.store.list_prices(result["task_id"], run_id=result["id"])
    assert len(rows) == 2
    for row in rows:
        assert row["diagnostic"]["parse_issue"] == "routings"


@pytest.mark.parametrize("mime,expected", [
    ("Text/HTML; charset=private-marker", "text/html"),
    ("application/json", "application/json"),
    ("private-marker", "other"),
])
def test_403_log_separates_live_response_and_guard(tmp_path, monkeypatch, capsys, mime, expected):
    _, http, run = setup(tmp_path, monkeypatch, enabled=False)
    reply = response(status=403, retry="private-marker")
    reply.headers.update({"Content-Type": mime, "Set-Cookie": "private-marker"})
    http.return_value = reply
    first, second = run(), run()
    assert http.call_count == 1
    reply.json.assert_not_called()
    logs = capsys.readouterr().err
    assert "private-marker" not in logs
    live, local = [r for r in map(json.loads, logs.splitlines()) if r["event"] == "access_denied"]
    assert live["run_id"] == first["id"] and live["origin"] == "response"
    assert live["http_status"] == 403 and live["source"] == "Ct" and live["requests"] == 1
    facts = live["response_facts"]
    assert facts["duration_ms"] >= 0
    assert facts["content_type"] == expected and facts["retry_after_present"] is True
    assert local["run_id"] == second["id"] and local["origin"] == "local_guard"
    assert local["http_status"] is local["source"] is local["response_facts"] is None
    assert local["requests"] == 0


@pytest.mark.parametrize("stamp", ["bad", 9999999999, 10**400])
def test_invalid_pacing_stops_before_post(tmp_path, monkeypatch, stamp):
    _, http, run = setup(tmp_path, monkeypatch, enabled=False)
    (tmp_path / (STATE + ".detail")).write_text(json.dumps({"entries": {}, "last_response_at": stamp}))
    done = run()
    assert done["requests"] == 0 and done["stop_detail"] == "blocked"
    assert done["stop_origin"] == "local_guard"
    http.assert_not_called()


@pytest.mark.parametrize("code", [401, 403])
@pytest.mark.parametrize("mode", ["manual", "notify", "always", "early"])
def test_denial_once_for_conditions(tmp_path, monkeypatch, capsys, code, mode):
    from v3_tests.test_deferred_enrichment import collected
    from v3_tests.test_worker_conditions import DAY as travel_day, reply

    if mode in ("manual", "notify"):
        worker, http, done = collected(tmp_path, monkeypatch, mode)
        http.side_effect = [reply(status=code)]
        worker.supplement(done["task_id"], done["id"], travel_day,
                          **({"version": 1} if mode == "manual" else {"guard": lambda: True}))
        done = worker.store.get_run(done["id"])
    else:
        worker, http, run = setup(tmp_path, monkeypatch, days=2 if mode == "early" else 1)
        http.side_effect = [*listings([offer(n) for n in (100, 150, 170, 200)]), reply(status=code)]
        done = run()
    assert done["status"] == ("partial" if mode == "early" else "succeeded")
    assert done["requests"] == 3
    events = map(json.loads, capsys.readouterr().err.splitlines())
    event, = [e for e in events if e["event"] == "access_denied"]
    assert event["origin"] == "response" and event["http_status"] == code
    assert event["source"] == "Ct" and event["run_id"] == done["id"]


def test_persistent_clamp_keeps_original_status(tmp_path, monkeypatch):
    _, http, run = setup(tmp_path, monkeypatch, enabled=False)
    http.return_value = response(status=503, retry="9999999999")
    first, second = run(), run()
    assert first["stop_detail"] == second["stop_detail"] == "http_503"
    assert second["stop_origin"] == "local_guard" and http.call_count == 1


def test_local_guard_after_other_requests(tmp_path, monkeypatch):
    from backend.detail import StopQuery

    _, http, run = setup(tmp_path, monkeypatch, enabled=False)
    first = listings([offer(n) for n in (100, 150, 170, 200)])[0]
    original = DetailProvider.fetch

    def fetch(provider, spec, day, source, now, **kw):
        if source == "EzTravel":
            raise StopQuery("rate_limited", detail="http_403", origin="local_guard")
        return original(provider, spec, day, source, now, **kw)

    monkeypatch.setattr(DetailProvider, "fetch", fetch)
    http.return_value = first
    done = run()
    assert done["requests"] == 1 and done["stop_origin"] == "local_guard"
    assert done["stop_source"] is None


@pytest.mark.parametrize("mode", ["manual", "notify"])
def test_deferred_local_guard_keeps_success(tmp_path, monkeypatch, capsys, mode):
    from v3_tests.test_deferred_enrichment import collected
    from v3_tests.test_worker_conditions import DAY as travel_day

    worker, http, done = collected(tmp_path, monkeypatch, mode)
    (tmp_path / STATE).write_text(json.dumps({"request_blocked": "http_403"}))
    worker.supplement(done["task_id"], done["id"], travel_day,
                      **({"version": 1} if mode == "manual" else {"guard": lambda: True}))
    assert worker.store.get_run(done["id"])["status"] == "succeeded"
    assert http.call_count == 2
    events = map(json.loads, capsys.readouterr().err.splitlines())
    event, = [e for e in events if e["event"] == "access_denied"]
    assert event["origin"] == "local_guard" and event["http_status"] is None
    assert event["requests"] == 0


def test_cli_supersedes_previous_status(tmp_path, monkeypatch):
    import scraper
    from backend.detail import StopQuery, _check_cooldown

    path = tmp_path / STATE
    path.write_text('{"blocked_http_status":503}')
    monkeypatch.setattr(scraper, "STATE_FILE", str(path))
    monkeypatch.setattr(requests, "post", Mock(return_value=response(status=429, retry="9999999999")))
    with pytest.raises(scraper._RateLimitedError) as exc:
        scraper.query_detail(DAY, "Ct", origin="TPE", destination="BKI")
    scraper._persist_http_stop(exc.value, DAY)
    with pytest.raises(StopQuery) as guard:
        _check_cooldown(json.loads(path.read_text()))
    assert guard.value.detail == "http_429" and guard.value.origin == "local_guard"


@pytest.mark.parametrize("code", [401, 403])
def test_denial_survives_failed_state_write(tmp_path, monkeypatch, capsys, code):
    import request_ledger
    import state_util

    _, http, run = setup(tmp_path, monkeypatch, enabled=False)
    http.return_value = response(status=code)
    write = state_util.atomic_write_json
    path = tmp_path / STATE

    def fail(target, data, **kwargs):
        if target == path and "rate_limit_until" in data:
            raise OSError("private-marker")
        return write(target, data, **kwargs)

    monkeypatch.setattr(state_util, "atomic_write_json", fail)
    first, second = run(), run()
    assert first["error"] == "provider" and first["requests"] == 1
    assert second["requests"] == 0 and http.call_count == 1
    assert json.loads(path.read_text())["request_blocked"] == "detail_in_flight"
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    logs = capsys.readouterr().err
    assert "private-marker" not in logs
    event, = [row for row in map(json.loads, logs.splitlines()) if row["event"] == "access_denied"]
    assert event["http_status"] == code and event["origin"] == "response"
    assert event["persistence_failed"] and event["run_id"] == first["id"]


def test_stop_facts_reports_retry_after_header_with_none_value():
    import time
    from scraper import _stop_facts

    assert _stop_facts({"Retry-After": None}, time.monotonic_ns())["retry_after_present"] is True
    assert _stop_facts({}, time.monotonic_ns())["retry_after_present"] is False


@pytest.mark.parametrize("days", [1, 2], ids=["last_day", "mid_round"])
@pytest.mark.parametrize("source", ["Ct", "EzTravel"])
def test_supplement_stop_through_runs_api(tmp_path, monkeypatch, capsys, days, source):
    from backend.auth import set_password
    from v3_tests.test_api import API, PASSWORD, browser, login
    from v3_tests.test_worker_conditions import check_count, prices, reply

    worker, http, run = setup(tmp_path, monkeypatch, days=days)
    amounts = (150, 100, 170, 200) if source == "EzTravel" else (100, 150, 170, 200)
    rows = [offer(n) for n in amounts]
    private = "synthetic-denied-body"
    http.side_effect = [
        *listings(rows), prices(rows), reply(private.encode(), status=403),
    ]
    done = run()
    check_count(tmp_path, http, done, 4)
    stop = json.loads((tmp_path / STATE).read_text())["detail_stop"]
    assert stop["source"] == source and stop["reason"] == "http_403"
    saved = worker.store.get_run(done["id"])
    set_password(tmp_path, PASSWORD)
    with browser(tmp_path) as client:
        login(client)
        published, = client.get(API + "/runs").json()
    logs = capsys.readouterr()
    output = str((logs, saved, published))
    assert private not in output
    for row in rows:
        assert row["routeSearchToken"] not in output and row["remarkId"] not in output
    for record in (saved, published):
        assert record["id"] == done["id"] and record["completed"] == 2
        if days == 2:
            assert record["status"] == "partial" and record["error"] == "rate_limited"
            assert record["stop_detail"] == "http_403" and record["stop_origin"] == "response"
            assert record["stop_source"] == source
        else:
            assert record["status"] == "succeeded" and record["error"] is None
            assert record["stop_source"] is None
    events = map(json.loads, logs.err.splitlines())
    denied, = [event for event in events if event["event"] == "access_denied"]
    assert denied["source"] == source and denied["origin"] == "response"
