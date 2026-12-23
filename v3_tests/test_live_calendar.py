"""The live calendar contacts only its fixed endpoint. All responses are synthetic."""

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


def response(status=200, body=b"ok"):
    result = requests.Response()
    result.status_code = status
    result.headers["Content-Type"] = "application/json; charset=utf-8"
    result._content = body.encode() if isinstance(body, str) else body
    result._content_consumed = True
    return result


@pytest.mark.parametrize("origin,destination,direct", [
    ("SPK", "TPE", True), ("TPE", "SPK", False),
])
def test_sole_calendar_request_binds_criteria(tmp_path, monkeypatch, origin, destination, direct):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    criteria = Criteria(origin=origin, destination=destination, direct_only=direct)
    session = MagicMock()
    session.request.return_value = response(body=b'{"sample":1}')
    progress = MagicMock()
    with CalendarGuard(tmp_path) as guard:
        assert live.request_prices(guard, session, criteria, on_attempt=progress) == b'{"sample":1}'
        assert guard.requests == 1
    progress.assert_called_once_with()
    session.request.assert_called_once_with(
        "POST", "https://flight.eztravel.com.tw/www/api/flightLowPrice",
        json={"tripType": "oneway", "fromCity": origin, "toCity": destination,
              "fromAirport": "", "toAirport": "", "direct": direct},
        headers={"Accept-Encoding": "identity"},
        timeout=(5, 10), allow_redirects=False, stream=True,
    )
    assert stops.current(tmp_path).kind == "clear"


@pytest.mark.parametrize("status,kind", [(403, "blocked"), (429, "cooldown"), (302, "clear"), (None, "in_flight")])
def test_first_failure_never_retries_or_follows_redirects(tmp_path, monkeypatch, status, kind):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    session = MagicMock()
    if status:
        session.request.return_value = response(status)
    else:
        session.request.side_effect = requests.Timeout()
    with pytest.raises(StopQuery if status else requests.Timeout), CalendarGuard(tmp_path) as guard:
        live.request_prices(guard, session, DIRECT)
    assert stops.current(tmp_path).kind == kind
    assert session.request.call_count == 1
    args = session.request.call_args.kwargs
    assert args["allow_redirects"] is False


def test_preexisting_stop_refuses_request(tmp_path, monkeypatch):
    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    (tmp_path / ".scraper_state.json").write_text('{"request_blocked":"http_403"}')
    send = MagicMock()
    monkeypatch.setattr(requests.Session, "request", send)
    with pytest.raises(StopQuery, match="rate_limited"):
        live.run(tmp_path, DIRECT, True)
    send.assert_not_called()
    assert not (tmp_path / "calendar").exists()


def sample():
    return Export.model_validate(dict(
        criteria=DIRECT, first_month="2027-01-01", observed_at=datetime.now(UTC),
        currency="TWD", verified=False, days=[{"date": "2027-01-02", "display_twd": "5,758"}],
    ))


def test_only_publish_on_explicit_opt_in(tmp_path, monkeypatch):
    result = sample()
    monkeypatch.setattr(live, "capture", lambda *_: (result, 1))
    preview = live.run(tmp_path, DIRECT)
    assert not preview["committed"] and preview["requests"] == 1
    assert not (tmp_path / "calendar").exists()
    assert live.run(tmp_path, DIRECT, True)["committed"]
    path = tmp_path / "calendar" / "TPE-SPK-2027-01-01-direct.json"
    assert Export.from_bytes(path.read_bytes()) == result


def test_reject_wrong_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "capture", lambda *_: (sample(), 1))
    with pytest.raises(live.CaptureError):
        live.run(tmp_path, Criteria(origin="TPE", destination="SPK"), True)
    assert not (tmp_path / "calendar").exists()


@pytest.mark.parametrize("month", ["2027-01-02", "2027-02-01", "2027-03-01"])
def test_wrong_or_unpriced_target_month_cannot_publish(tmp_path, monkeypatch, month):
    from datetime import date

    monkeypatch.setattr(live, "capture", lambda *_: (sample(), 1))
    with pytest.raises(live.CaptureError):
        live.run(tmp_path, DIRECT, True, date.fromisoformat(month))
    assert not (tmp_path / "calendar").exists()
