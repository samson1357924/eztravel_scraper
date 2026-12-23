"""HTTP 200 access pages share the persistent stop and manual release path."""

from collections.abc import Mapping
from datetime import datetime, timedelta
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from requests.structures import CaseInsensitiveDict

import cli_policy
import request_ledger
import scraper
from backend import database, detail, stops
from backend.calendar import Criteria
from backend.calendar_guard import CalendarGuard
from backend.channels import Channels
from backend.contracts import TaskSpec
from backend.detail import StopQuery
from backend.worker import Worker
from scripts import live_calendar
from v3_tests import test_api
from v3_tests.test_live_calendar import response
from v3_tests.test_live_schedule import task
from v3_tests.test_worker_live_calendar import DIRECT, MARCH, NOW, prices, setup_run, window

data = test_api.data
client = test_api.client
STOP_URL = "/api/v1/stop"


def test_denial_survives_worker_restart_and_blocks_other_live_requests(tmp_path, monkeypatch, capsys):
    worker, run = setup_run(tmp_path, monkeypatch)
    reply = response(200, "<html>Incapsula PRIVATE</html>")
    reply.headers["Set-Cookie"] = "PRIVATE"
    reply.headers["X-Iinfo"] = "PRIVATE_IINFO"
    send = Mock(return_value=reply)
    monkeypatch.setattr("requests.Session.request", send)
    result = worker.run_one(run)
    assert result["error"] == "rate_limited" and result["stop_detail"] == "access_page"
    assert result["stop_origin"] == "response" and result["stop_source"] == "EzTravel"
    assert result["requests"] == 1 and not prices(worker, run)
    logs = capsys.readouterr().err
    assert "PRIVATE" not in logs and "PRIVATE_IINFO" not in logs
    events = [json.loads(line) for line in logs.splitlines()]
    event, = [item for item in events if item.get("event") == "access_denied"]
    assert event["http_status"] == 200 and event["stop_detail"] == "access_page"
    assert event["origin"] == "response" and event["source"] == "EzTravel"
    assert event["persistence_failed"] is False
    capture_event, = [item for item in events if item.get("event") == "calendar_capture_failed"]
    assert capture_event == dict(event="calendar_capture_failed", stage="access_page", http_status=200, requests=1)
    before = (tmp_path / stops.STATE).read_bytes()
    saved = json.loads(before)
    assert b"PRIVATE" not in before and b"PRIVATE_IINFO" not in before
    assert b"http_403" not in before and b"http_200" not in before
    assert saved["blocked_http_status"] == 200
    assert saved["detail_stop"]["reason"] == "access_page"
    assert saved["detail_stop"]["retry_after_evidence"] == "absent"

    restarted = Worker(tmp_path, now=lambda: NOW)
    restarted.store.enqueue(run["task_id"], NOW)
    local = restarted.run_one(restarted.store.claim(NOW))
    assert local["status"] == "failed" and local["error"] == "rate_limited"
    assert local["stop_origin"] == "local_guard" and local["stop_source"] is None
    assert local["stop_detail"] == "access_page" and local["requests"] == 0
    assert not prices(restarted, local)

    second_live = restarted.store.create_task(TaskSpec(
        name="calendar-2", origin="TPE", destination="SPK", direct_only=True,
        mode="calendar", live_calendar=True, enabled=False,
        start_date=MARCH, end_date=MARCH + timedelta(days=30),
    ), NOW)
    restarted.store.enqueue(second_live["id"], NOW)
    second_result = restarted.run_one(restarted.store.claim(NOW))
    assert second_result["status"] == "failed" and second_result["error"] == "rate_limited"
    assert second_result["stop_origin"] == "local_guard" and second_result["stop_source"] is None
    assert second_result["stop_detail"] == "access_page" and second_result["requests"] == 0
    assert not prices(restarted, second_result)

    detail_task = restarted.store.create_task(TaskSpec(
        name="detail-1", origin="SPK", destination="TPE", mode="detail",
        sources=("Ct",), enabled=False, start_date=MARCH, end_date=MARCH,
    ), NOW)
    restarted.store.enqueue(detail_task["id"], NOW)
    detail_result = restarted.run_one(restarted.store.claim(NOW))
    assert detail_result["status"] == "failed" and detail_result["error"] == "rate_limited"
    assert detail_result["stop_origin"] == "local_guard" and detail_result["stop_source"] is None
    assert detail_result["stop_detail"] == "access_page" and detail_result["requests"] == 0
    assert not prices(restarted, detail_result)

    local_events = [
        item for item in (json.loads(line) for line in capsys.readouterr().err.splitlines())
        if item.get("event") == "access_denied"
    ]
    assert len(local_events) == 3
    for item in local_events:
        assert item["origin"] == "local_guard"
        assert item["stop_detail"] == "access_page"
        assert item["http_status"] is None
        assert item["source"] is None
        assert item["requests"] == 0
        assert item["persistence_failed"] is False

    for criteria in (DIRECT, Criteria(origin="TPE", destination="SPK")):
        with pytest.raises(StopQuery, match="rate_limited") as denied:
            live_calendar.capture(tmp_path, criteria, MARCH)
        assert denied.value.detail == "access_page" and denied.value.requests == 0
        assert denied.value.origin == "local_guard"
    with detail.DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="rate_limited") as denied:
            provider.fetch(task(), MARCH, "Ct", NOW)
        assert denied.value.detail == "access_page" and denied.value.requests == 0
        assert denied.value.origin == "local_guard"

    offline_dir = tmp_path / "calendar"
    offline_dir.mkdir(mode=0o700)
    (offline_dir / "export.json").write_text(window().model_dump_json())
    enabled_live = restarted.store.create_task(TaskSpec(
        name="live-enabled", origin="SPK", destination="TPE", direct_only=True,
        mode="calendar", live_calendar=True, enabled=True,
        start_date=MARCH, end_date=MARCH + timedelta(days=30),
    ), NOW)
    enabled_detail = restarted.store.create_task(TaskSpec(
        name="detail-enabled", origin="SPK", destination="TPE", mode="detail",
        sources=("Ct",), enabled=True, start_date=MARCH, end_date=MARCH,
    ), NOW)
    enabled_offline = restarted.store.create_task(TaskSpec(
        name="offline-enabled", origin="SPK", destination="TPE", direct_only=True,
        mode="calendar", enabled=True, start_date=MARCH, end_date=MARCH + timedelta(days=30),
    ), NOW)
    before_runs = {item["id"] for item in restarted.store.list_runs()}
    restarted.tick()
    new_runs = [item for item in restarted.store.list_runs() if item["id"] not in before_runs]
    assert [item["task_id"] for item in new_runs] == [enabled_offline["id"]]
    assert restarted.store.get_task(enabled_live["id"])["next_run_at"] is not None
    assert restarted.store.get_task(enabled_detail["id"])["next_run_at"] is not None

    assert (tmp_path / stops.STATE).read_bytes() == before
    assert send.call_count == request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1


@pytest.mark.parametrize("headers,wait_source,evidence,delay", [
    (None, "local", "absent", cli_policy.RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS),
    ({}, "local", "absent", cli_policy.RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS),
    ({"retry-after": "710"}, "provider", "parsed", 710),
])
def test_denial_requires_wait_confirmation_and_backup(tmp_path, monkeypatch, headers, wait_source, evidence, delay):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited"):
            guard.access_page(headers)
    status = stops.current(tmp_path)
    assert (status.kind, status.reason, status.source) == ("blocked", "access_page", "EzTravel")
    assert status.wait_source == wait_source and status.wait_verified and not status.releasable
    assert (status.until - status.issued).total_seconds() == delay
    confirmed = stops.Release(revision=status.revision, permission_confirmed=True)
    with pytest.raises(stops.Refused, match="unavailable"):
        stops.release(tmp_path, confirmed)
    monkeypatch.setattr(time, "time", lambda: status.until.timestamp() + 1)
    assert stops.current(tmp_path).releasable
    with pytest.raises(StopQuery, match="rate_limited"), CalendarGuard(tmp_path):
        pytest.fail("the waiting period cannot auto-release a denial")
    with pytest.raises(stops.Refused, match="unconfirmed"):
        stops.release(tmp_path, stops.Release(revision=status.revision, permission_confirmed=False))
    before = json.loads((tmp_path / stops.STATE).read_text())
    assert before["blocked_http_status"] == 200
    assert before["detail_stop"]["retry_after_evidence"] == evidence
    stops.release(tmp_path, confirmed)
    after = json.loads((tmp_path / stops.STATE).read_text())
    assert "request_blocked" not in after and "detail_stop" not in after
    backup, = tmp_path.glob(".stop-backup-*.json")
    assert json.loads(backup.read_text()) == before
    report = stops.report(tmp_path)
    assert report.kind == "clear" and report.actions[0].reason == "access_page"
    assert report.actions[0].result == "released"


def test_stop_api_reports_and_releases_access_page(data, client, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(data) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited"):
            guard.access_page({"Retry-After": "120"})
    status = client.get(STOP_URL)
    assert status.status_code == 200
    body = status.json()
    assert (body["kind"], body["reason"], body["source"]) == ("blocked", "access_page", "EzTravel")
    assert body["wait_source"] == "provider" and body["wait_verified"] and not body["releasable"]
    before = json.loads((data / stops.STATE).read_text())
    assert client.post(STOP_URL + "/release", json={
        "revision": body["revision"], "permission_confirmed": True,
    }).status_code == 409
    until_ts = stops.current(data).until.timestamp()
    monkeypatch.setattr(time, "time", lambda: until_ts + 1)
    ready = client.get(STOP_URL).json()
    assert ready["releasable"]
    assert client.post(STOP_URL + "/release", json={
        "revision": ready["revision"], "permission_confirmed": True,
    }).status_code == 200
    backup, = data.glob(".stop-backup-*.json")
    assert json.loads(backup.read_text()) == before
    after = json.loads((data / stops.STATE).read_text())
    assert "request_blocked" not in after and "detail_stop" not in after
    cleared = client.get(STOP_URL).json()
    assert cleared["kind"] == "clear"
    assert [(a["reason"], a["result"]) for a in cleared["actions"]] == [
        ("access_page", "released"), (None, "unavailable"),
    ]


def test_denial_never_replaces_changed_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        (tmp_path / stops.STATE).write_text('{"request_blocked":"http_403"}')
        with pytest.raises(StopQuery, match="provider") as caught:
            guard.access_page()
    assert (caught.value.detail, caught.value.origin, caught.value.source) == ("access_page", "response", "EzTravel")
    assert stops.current(tmp_path).reason == "http_403"


@pytest.mark.parametrize("failure,expected_kind,expected_reason", [
    ("disk_full", "in_flight", "detail_in_flight"),
    ("replaced", "blocked", "http_403"),
    ("corrupt", "unknown", None),
    ("cooldown", "cooldown", None),
    ("deleted", "clear", None),
])
def test_persistence_failure_logs_denial_and_preserves_guard(
    tmp_path, monkeypatch, capsys, failure, expected_kind, expected_reason,
):
    worker, run = setup_run(tmp_path, monkeypatch)
    reply = response(200, "<html>Incapsula PRIVATE</html>")
    expected_bytes = None

    def send(*args, **kwargs):
        nonlocal expected_bytes
        if failure == "disk_full":
            monkeypatch.setattr(detail.state_util, "atomic_write_json", Mock(side_effect=OSError("disk full")))
        elif failure == "replaced":
            expected_bytes = b'{"request_blocked":"http_403"}'
            (tmp_path / stops.STATE).write_bytes(expected_bytes)
        elif failure == "corrupt":
            expected_bytes = b"{not json"
            (tmp_path / stops.STATE).write_bytes(expected_bytes)
        elif failure == "cooldown":
            now = time.time()
            expected_bytes = json.dumps({"rate_limit_issued_at": now, "rate_limit_until": now + 120}).encode()
            (tmp_path / stops.STATE).write_bytes(expected_bytes)
        elif failure == "deleted":
            (tmp_path / stops.STATE).unlink()
        return reply

    monkeypatch.setattr("requests.Session.request", send)
    result = worker.run_one(run)
    assert result["status"] == "failed" and result["error"] == "provider"
    assert result["stop_detail"] is None and result["stop_origin"] is None and result["stop_source"] is None
    assert result["requests"] == 1 and not prices(worker, run)
    logs = capsys.readouterr().err
    assert "PRIVATE" not in logs
    events = [json.loads(line) for line in logs.splitlines()]
    event, = [item for item in events if item.get("event") == "access_denied"]
    assert event["http_status"] == 200 and event["stop_detail"] == "access_page"
    assert event["origin"] == "response" and event["source"] == "EzTravel"
    assert event["persistence_failed"] is True
    capture_event, = [item for item in events if item.get("event") == "calendar_capture_failed"]
    assert capture_event == dict(event="calendar_capture_failed", stage="access_page", http_status=200, requests=1)
    status = stops.current(tmp_path)
    assert (status.kind, status.reason) == (expected_kind, expected_reason)
    if expected_bytes is not None:
        assert (tmp_path / stops.STATE).read_bytes() == expected_bytes
    elif failure == "deleted":
        assert not (tmp_path / stops.STATE).exists()


@pytest.mark.parametrize("persist_fails", [False, True])
def test_partial_live_calendar_hit_on_second_window(tmp_path, monkeypatch, capsys, persist_fails):
    worker, run = setup_run(tmp_path, monkeypatch, length=62)
    march_rows = [
        {"outboundDate": (MARCH + timedelta(days=i)).isoformat(), "inboundDate": None, "price": 5700 + i}
        for i in range(61)
    ]
    first_reply = response(200, json.dumps({
        "status": 200,
        "data": {"fromCity": {"code": "SPK"}, "toCity": {"code": "TPE"}, "lowPriceList": march_rows},
    }))
    second_reply = response(200, "<html>Incapsula PRIVATE</html>")
    calls = 0

    def send(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return first_reply
        if persist_fails:
            monkeypatch.setattr(detail.state_util, "atomic_write_json", Mock(side_effect=OSError("disk full")))
        return second_reply

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(live_calendar, "datetime", _FixedDatetime)
    monkeypatch.setattr("requests.Session.request", send)
    result = worker.run_one(run)
    assert calls == 2 and result["status"] == "partial" and result["completed"] == 61
    assert result["requests"] == 2 and len(prices(worker, run)) == 61
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    event, = [item for item in events if item.get("event") == "access_denied"]
    assert event["http_status"] == 200 and event["stop_detail"] == "access_page"
    assert event["persistence_failed"] is persist_fails
    if persist_fails:
        assert result["error"] == "provider"
        assert result["stop_detail"] is None and result["stop_origin"] is None and result["stop_source"] is None
        assert (stops.current(tmp_path).kind, stops.current(tmp_path).reason) == ("in_flight", "detail_in_flight")
    else:
        assert result["error"] == "rate_limited" and result["stop_detail"] == "access_page"
        assert result["stop_origin"] == "response" and result["stop_source"] == "EzTravel"
        assert (stops.current(tmp_path).kind, stops.current(tmp_path).reason) == ("blocked", "access_page")


@pytest.mark.parametrize("exc", [RuntimeError("boom"), SystemExit(1)])
def test_access_page_catches_unexpected_save_errors(tmp_path, monkeypatch, exc):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        monkeypatch.setattr(detail, "_save_cooldown", Mock(side_effect=exc))
        with pytest.raises(StopQuery, match="provider") as caught:
            guard.access_page()
    assert (caught.value.detail, caught.value.origin, caught.value.source) == ("access_page", "response", "EzTravel")
    assert (stops.current(tmp_path).kind, stops.current(tmp_path).reason) == ("in_flight", "detail_in_flight")


def test_access_page_outside_pending_has_no_denial_detail(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        with pytest.raises(StopQuery, match="provider") as caught:
            guard.access_page()
    assert caught.value.detail is None and caught.value.origin is None
    assert stops.current(tmp_path).kind == "clear"


def test_bad_wait_evidence_stays_blocked_and_notifies_once(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    t0 = time.time()
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited"):
            guard.access_page({"Retry-After": "PRIVATE"})
    status = stops.current(tmp_path)
    assert status.kind == "blocked" and not status.wait_verified and not status.releasable
    monkeypatch.setattr(time, "time", lambda: t0 + cli_policy.RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS + 1)
    assert not stops.current(tmp_path).releasable
    with pytest.raises(stops.Refused, match="unavailable"):
        stops.release(tmp_path, stops.Release(revision=status.revision, permission_confirmed=True))
    send = Mock(return_value=True)
    monkeypatch.setattr(Channels, "enabled_revisions", lambda self, **kw: {"telegram": "fake"})
    monkeypatch.setattr(Channels, "_send_once", send)
    for _ in range(2):
        assert Channels(tmp_path).warn_stop(stops.current(tmp_path))
    assert send.call_count == 1
    message = send.call_args.args[1]
    assert "連線查價" in message and "網站回傳存取驗證頁" in message and "EzTravel" in message
    assert "等待期限" not in message and "HTTP 403" not in message and "PRIVATE" not in message


def test_verified_access_page_notification_includes_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited"):
            guard.access_page({"Retry-After": "120"})
    status = stops.current(tmp_path)
    assert status.wait_verified and status.until is not None
    send = Mock(return_value=True)
    monkeypatch.setattr(Channels, "enabled_revisions", lambda self, **kw: {"telegram": "fake"})
    monkeypatch.setattr(Channels, "_send_once", send)
    for _ in range(2):
        assert Channels(tmp_path).warn_stop(status)
    assert send.call_count == 1
    message = send.call_args.args[1]
    assert "連線查價" in message and "網站回傳存取驗證頁" in message and "EzTravel" in message
    assert f"等待期限 {status.until.isoformat()}" in message


class _RaisingMapping(Mapping):
    def __getitem__(self, key):
        raise RuntimeError("broken mapping")

    def __iter__(self):
        raise RuntimeError("broken mapping")

    def __len__(self):
        return 1


@pytest.mark.parametrize("bad_headers", [
    {1: "bad"},
    {b"Retry-After": b"999999"},
    CaseInsensitiveDict({b"Retry-After": b"999999"}),
    _RaisingMapping(),
    {"Retry-After": "10", "retry-after": "999999"},
    [("Retry-After", "999999"), ("retry-after", "10")],
])
def test_malformed_headers_fail_closed(tmp_path, monkeypatch, bad_headers):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited"):
            guard.access_page(bad_headers)
    status = stops.current(tmp_path)
    assert (status.kind, status.reason) == ("blocked", "access_page")
    assert not status.wait_verified and not status.releasable and status.until is None
    saved = json.loads((tmp_path / stops.STATE).read_text())
    assert saved["detail_stop"]["retry_after_evidence"] == "unreadable"
    assert saved["detail_stop"]["clock_unavailable"] is True


def test_complete_malformed_headers_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited") as caught:
            guard.complete(429, [("Retry-After", "999999"), ("retry-after", "10")])
    assert (caught.value.detail, caught.value.origin, caught.value.source) == ("http_429", "response", "EzTravel")
    status = stops.current(tmp_path)
    assert (status.kind, status.reason) == ("blocked", "clock_unavailable")
    assert not status.wait_verified and not status.releasable and status.until is None
    saved = json.loads((tmp_path / stops.STATE).read_text())
    assert saved["blocked_http_status"] == 429
    assert saved["detail_stop"]["retry_after_evidence"] == "unreadable"
    assert saved["detail_stop"]["clock_unavailable"] is True


def test_clamped_retry_after_stays_unverified(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        with pytest.raises(StopQuery, match="rate_limited"):
            guard.access_page({"Retry-After": str(scraper.RATE_LIMIT_MAX_COOLDOWN_SECONDS + 1)})
    status = stops.current(tmp_path)
    assert (status.kind, status.reason) == ("blocked", "access_page")
    assert not status.wait_verified and not status.releasable and status.until is None
    saved = json.loads((tmp_path / stops.STATE).read_text())
    assert saved["detail_stop"]["clamped"] is True


def test_clock_unavailable_stays_unverified(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    with CalendarGuard(tmp_path) as guard:
        guard.reserve()
        with monkeypatch.context() as broken_clock:
            broken_clock.setattr(detail.time, "time", Mock(side_effect=OSError("clock broken")))
            with pytest.raises(StopQuery, match="rate_limited"):
                guard.access_page({"Retry-After": "120"})
    status = stops.current(tmp_path)
    assert (status.kind, status.reason) == ("blocked", "access_page")
    assert not status.wait_verified and not status.releasable and status.until is None
    saved = json.loads((tmp_path / stops.STATE).read_text())
    assert saved["detail_stop"]["clock_unavailable"] is True


def test_bom_doctype_uppercase_non_utf8_and_html_start_regex(tmp_path, monkeypatch, capsys):
    for sample in (
        b"\xef\xbb\xbf\t\r\n\x0b\x0c<html",
        b"  <!DOCTYPE HTML>",
        b"\xef\xbb\xbf\xef\xbb\xbf<",
        b"\xa0<",
        b"\xef\xbb\xbf  {",
    ):
        assert bool(live_calendar._HTML_START.match(sample)) == sample.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<")
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    raw = b"\xef\xbb\xbf  \n<!DOCTYPE HTML><HTML>INCAPSULA \xff\xfe</HTML>"
    monkeypatch.setattr("requests.Session.request", Mock(return_value=response(200, raw)))
    with pytest.raises(StopQuery, match="rate_limited"):
        live_calendar.capture(tmp_path, DIRECT, MARCH)
    status = stops.current(tmp_path)
    assert (status.kind, status.reason, status.source) == ("blocked", "access_page", "EzTravel")
    assert json.loads(capsys.readouterr().err) == dict(
        event="calendar_capture_failed", stage="access_page", http_status=200, requests=1,
    )


@pytest.mark.parametrize("error", [
    BrokenPipeError("broken pipe"),
    ValueError("I/O operation on closed file"),
])
def test_broken_stderr_does_not_mask_access_page_stop(tmp_path, monkeypatch, error):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr("requests.Session.request", Mock(return_value=response(200, "<html>Incapsula</html>")))
    broken = Mock()
    broken.write.side_effect = error
    monkeypatch.setattr(sys, "stderr", broken)
    with pytest.raises(StopQuery, match="rate_limited") as caught:
        live_calendar.capture(tmp_path, DIRECT, MARCH)
    assert (caught.value.detail, caught.value.origin, caught.value.source) == ("access_page", "response", "EzTravel")
    assert (stops.current(tmp_path).kind, stops.current(tmp_path).reason) == ("blocked", "access_page")


@pytest.mark.parametrize("kind", ["unknown", "orphan"])
def test_operational_stop_notifications_use_live_pricing_wording(tmp_path, monkeypatch, kind):
    send = Mock(return_value=True)
    monkeypatch.setattr(Channels, "_send_once", send)
    Channels(tmp_path).send_operational(kind, "fake")
    assert send.call_count == 1
    message = send.call_args.args[1]
    assert "連線查價" in message and "明細排程" not in message


@pytest.mark.parametrize("body", ["<html>maintenance</html>", "{}", "invalid", '{"error":"incapsula"}'])
def test_ordinary_parse_failure_is_not_a_denial(tmp_path, monkeypatch, body):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    send = Mock(return_value=response(200, body))
    monkeypatch.setattr("requests.Session.request", send)
    with pytest.raises(live_calendar.CaptureError):
        live_calendar.capture(tmp_path, DIRECT, MARCH)
    status = stops.current(tmp_path)
    assert status.kind == "in_flight"
    assert status.reason == "detail_in_flight"
    assert status.releasable is False
    # Still not classified as a denial / access_page stop.
    assert status.kind != "blocked" and status.reason != "access_page"
    saved = json.loads((tmp_path / stops.STATE).read_bytes())
    assert saved["request_blocked"] == "detail_in_flight"
    for key in ("blocked_http_status", "detail_stop", "rate_limit_until", "rate_limit_issued_at"):
        assert key not in saved
    send.reset_mock()
    with pytest.raises(StopQuery, match="rate_limited") as caught:
        live_calendar.capture(tmp_path, DIRECT, MARCH)
    assert (caught.value.detail, caught.value.requests) == ("detail_in_flight", 0)
    send.assert_not_called()


def test_direct_request_prices_unexpected_html_keeps_in_flight(tmp_path, monkeypatch):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    send = Mock(return_value=response(200, b"<html>maintenance</html>"))
    monkeypatch.setattr("requests.Session.request", send)
    session = Mock()
    session.request = send
    with pytest.raises(live_calendar.CaptureError), CalendarGuard(tmp_path) as guard:
        live_calendar.request_prices(guard, session, DIRECT)
    status = stops.current(tmp_path)
    assert status.kind == "in_flight"
    assert status.reason == "detail_in_flight"
    assert status.releasable is False
    saved = json.loads((tmp_path / stops.STATE).read_bytes())
    assert saved["request_blocked"] == "detail_in_flight"
    for key in ("blocked_http_status", "detail_stop", "rate_limit_until", "rate_limit_issued_at"):
        assert key not in saved
    send.assert_called_once()
    send.reset_mock()
    with pytest.raises(StopQuery, match="rate_limited") as caught:
        live_calendar.capture(tmp_path, DIRECT, MARCH)
    assert (caught.value.detail, caught.value.requests) == ("detail_in_flight", 0)
    send.assert_not_called()


def test_stream_failure_after_access_page_prefix_keeps_in_flight(tmp_path, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    reply = response(200, "")

    def stream(size):
        yield b"<html>Incapsula"
        raise requests.Timeout()

    reply.iter_content = stream
    session = Mock()
    session.request.return_value = reply
    with pytest.raises(requests.Timeout), CalendarGuard(tmp_path) as guard:
        live_calendar.request_prices(guard, session, DIRECT)
    assert stops.current(tmp_path).kind == "in_flight"


def test_normalize_stop_for_access_page():
    base = dict(status="failed", error="rate_limited", requests=1,
                stop_detail="access_page", stop_origin="response", stop_source="EzTravel")
    assert database.normalize_stop(dict(base)) == base
    unsent = database.normalize_stop(dict(base, requests=0))
    assert (unsent["stop_detail"], unsent["stop_origin"], unsent["stop_source"]) == ("access_page", None, None)
    local = database.normalize_stop(dict(base, stop_origin="local_guard", requests=0))
    assert (local["stop_detail"], local["stop_origin"], local["stop_source"]) == ("access_page", "local_guard", None)
    local_sent = database.normalize_stop(dict(base, stop_origin="local_guard", requests=1))
    assert (local_sent["stop_detail"], local_sent["stop_origin"], local_sent["stop_source"]) == ("access_page", "local_guard", None)
    for status in ("succeeded", "cancelled"):
        cleared = database.normalize_stop(dict(base, status=status))
        assert (cleared["stop_detail"], cleared["stop_origin"], cleared["stop_source"]) == (None, None, None)
    provider = database.normalize_stop(dict(base, error="provider"))
    assert (provider["stop_detail"], provider["stop_origin"], provider["stop_source"]) == (None, None, None)


def test_save_cooldown_rejects_non_200_access_page(tmp_path):
    refusal = detail._stop_response(SimpleNamespace(status_code=403, headers={}), time.monotonic_ns())
    with pytest.raises(ValueError, match="HTTP 200"):
        detail._save_cooldown(tmp_path / stops.STATE, refusal, access_page=True)
    assert not (tmp_path / stops.STATE).exists()


@pytest.mark.parametrize("status_code", [401, 403])
@pytest.mark.parametrize("failure,expected_kind,expected_reason", [
    ("disk_full", "in_flight", "detail_in_flight"),
    ("replaced", "blocked", "http_403"),
    ("cooldown", "cooldown", None),
])
def test_complete_denial_persistence_failure_preserves_guard_without_denial_log(
    tmp_path, monkeypatch, capsys, status_code, failure, expected_kind, expected_reason,
):
    worker, run = setup_run(tmp_path, monkeypatch)
    reply = response(status_code, "")
    expected_bytes = None

    def send(*args, **kwargs):
        nonlocal expected_bytes
        if failure == "disk_full":
            expected_bytes = (tmp_path / stops.STATE).read_bytes()
            monkeypatch.setattr(detail.state_util, "atomic_write_json", Mock(side_effect=OSError("disk full")))
        elif failure == "replaced":
            expected_bytes = b'{"request_blocked":"http_403"}'
            (tmp_path / stops.STATE).write_bytes(expected_bytes)
        elif failure == "cooldown":
            now = time.time()
            expected_bytes = json.dumps({"rate_limit_issued_at": now, "rate_limit_until": now + 120}).encode()
            (tmp_path / stops.STATE).write_bytes(expected_bytes)
        return reply

    monkeypatch.setattr("requests.Session.request", send)
    result = worker.run_one(run)
    assert result["status"] == "failed" and result["error"] == "provider"
    assert result["stop_detail"] is None and result["stop_origin"] is None and result["stop_source"] is None
    assert result["requests"] == 1 and not prices(worker, run)
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [item for item in events if item.get("event") == "access_denied"] == []
    status = stops.current(tmp_path)
    assert (status.kind, status.reason) == (expected_kind, expected_reason)
    assert (tmp_path / stops.STATE).read_bytes() == expected_bytes
