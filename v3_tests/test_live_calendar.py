"""All web responses are synthetic, including the optional Chromium integration."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
import requests

from backend import stops
from backend.calendar import Criteria, Export
from backend.calendar_guard import CalendarGuard
from backend.detail import StopQuery
from scripts import live_calendar as live

DIRECT = Criteria(origin="TPE", destination="SPK", direct_only=True)


def response(status=200, html="ok"):
    result = requests.Response()
    result.status_code = status
    result.headers["Content-Type"] = "text/html; charset=utf-8"
    result._content = html.encode()
    result._content_consumed = True
    return result


def route():
    obj = MagicMock()
    req = obj.request
    req.url = live.HOME
    req.resource_type = "document"
    req.method = "GET"
    req.headers = {"authorization": "secret", "cookie": "private"}
    req.post_data_buffer = None
    return obj


@pytest.mark.parametrize("url,kind,method", [
    ("https://other.invalid/file", "script", "GET"),
    ("https://flight.eztravel.com.tw.other.invalid/", "fetch", "GET"),
    ("https://flight.eztravel.com.tw@other.invalid/", "xhr", "POST"),
    ("http://flight.eztravel.com.tw/", "document", "GET"),
    (live.HOME, "xhr", "DELETE"), (live.HOME, "image", "GET"),
    (live.HOME + "other", "document", "GET"),
])
def test_no_other_navigation_or_external_requests(url, kind, method):
    obj = route()
    obj.request.url, obj.request.resource_type, obj.request.method = url, kind, method
    guard, session = MagicMock(), MagicMock()
    live.Transport(guard, session).handle(obj)
    obj.abort.assert_called_once()
    session.request.assert_not_called()
    guard.reserve.assert_not_called()


@pytest.mark.parametrize("status,kind", [(403, "blocked"), (429, "cooldown"), (302, "clear"), (None, "in_flight")])
def test_first_failure_stops_all_routes(tmp_path, monkeypatch, status, kind):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    session = MagicMock()
    if status:
        session.request.return_value = response(status)
    else:
        session.request.side_effect = requests.Timeout()
    with pytest.raises(Exception) as caught, CalendarGuard(tmp_path) as guard:
        relay = live.Transport(guard, session)
        relay.handle(route())
        relay.handle(route())
        assert relay.failed
        raise relay.failed
    assert isinstance(caught.value, StopQuery if status else requests.Timeout)
    assert stops.current(tmp_path).kind == kind
    assert session.request.call_count == 1
    args = session.request.call_args.kwargs
    assert args["allow_redirects"] is False and args["headers"] == {}


def test_preexisting_stop_does_not_open_browser(tmp_path, monkeypatch):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    (tmp_path / ".scraper_state.json").write_text('{"request_blocked":"http_403"}')
    with pytest.raises(StopQuery, match="rate_limited"):
        live.run(tmp_path, DIRECT, True)
    assert not (tmp_path / "calendar").exists()


def sample():
    return Export.model_validate(dict(
        criteria=DIRECT, first_month="2027-01-01", observed_at=datetime.now(UTC),
        currency="TWD", verified=False, days=[{"date": "2027-01-02", "display_twd": "5,758"}],
    ))


def test_only_publish_on_explicit_opt_in(tmp_path, monkeypatch):
    result = sample()
    monkeypatch.setattr(live, "capture", lambda *_: (result, 3))
    preview = live.run(tmp_path, DIRECT)
    assert not preview["committed"] and preview["requests"] == 3
    assert not (tmp_path / "calendar").exists()
    assert live.run(tmp_path, DIRECT, True)["committed"]
    path = tmp_path / "calendar" / "TPE-SPK-2027-01-01-direct.json"
    assert Export.from_bytes(path.read_bytes()) == result


def test_reject_wrong_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "capture", lambda *_: (sample(), 2))
    with pytest.raises(live.CaptureError):
        live.run(tmp_path, Criteria(origin="TPE", destination="SPK"), True)
    assert not (tmp_path / "calendar").exists()


def test_browser_relay_and_import(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from v3_tests.test_calendar_picker import picker_html

    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    relay = MagicMock(return_value=response(200, picker_html()))
    monkeypatch.setattr(requests.Session, "request", relay)
    result = live.run(tmp_path, DIRECT, True)
    assert result["requests"] == relay.call_count == 1
    assert result["committed"] and result["direct_only"] and not result["verified"]
    assert result["days"][3]["price_minor"] == 631400


@pytest.mark.parametrize("month", ["2027-01-02", "2027-02-01", "2027-03-01"])
def test_wrong_or_unpriced_target_month_cannot_publish(tmp_path, monkeypatch, month):
    from datetime import date

    monkeypatch.setattr(live, "capture", lambda *_: (sample(), 3))
    with pytest.raises(live.CaptureError):
        live.run(tmp_path, DIRECT, True, date.fromisoformat(month))
    assert not (tmp_path / "calendar").exists()


@pytest.mark.parametrize("stage,expected", [("home", 2), ("journey", 2), ("origin", 1)])
def test_only_one_guarded_startup_reload(stage, expected):
    guard = MagicMock(requests=0)
    session = MagicMock()
    session.request.side_effect = lambda *a, **kw: response()
    relay = live.Transport(guard, session)
    relay.main_frame = MagicMock()
    relay.main_frame.page._calendar_stage = stage
    child = route()
    relay.handle(child)
    child.abort.assert_called_once()
    assert not relay.failed and not relay.documents
    for _ in range(3):
        main = route()
        main.request.frame = relay.main_frame
        relay.handle(main)
    assert isinstance(relay.failed, live.CaptureError)
    assert session.request.call_count == guard.reserve.call_count == guard.complete.call_count == expected


def test_browser_startup_reload(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from v3_tests.test_calendar_picker import picker_html

    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    relay = MagicMock(side_effect=[
        response(200, "<script>setTimeout(()=>location.reload(), 50)</script>"),
        response(200, picker_html()),
    ])
    monkeypatch.setattr(requests.Session, "request", relay)
    result = live.run(tmp_path, DIRECT, False)
    assert result["requests"] == relay.call_count == 2
    assert result["days"][3]["price_minor"] == 631400
