"""The only freshness evidence is this request's own city/one-way price list."""

from datetime import UTC, date, datetime
import json

import pytest

from backend import stops
from backend.calendar import Criteria
from backend.detail import StopQuery
from scripts.live_calendar import CaptureError, parse_prices

SPEC = Criteria(origin="SPK", destination="TPE", direct_only=True)
MONTH = date(2027, 3, 1)
NOW = datetime(2026, 12, 23, tzinfo=UTC)


def row(day="2027-03-01", price=11109, inbound=None):
    return dict(outboundDate=day, inboundDate=inbound, price=price)


def body(rows, origin="SPK", destination="TPE", status=200):
    return json.dumps(dict(status=status, data=dict(
        fromCity=dict(code=origin), toCity=dict(code=destination), lowPriceList=rows,
    ))).encode()


@pytest.mark.parametrize("raw", [
    b"{}", b"<html></html>", b'{"status":200,"data":{}}', b'{"status":200,"status":200}',
    body([row()], origin="CTS"), body([row()], destination="TSA"), body([row()], status=400),
    body([]), body([row("2027-04-01")]), body([row(), row()]), body([row(inbound="2027-03-02")]),
    body([row(), row("2027-03-02", True)]), body([row(price=0)]), body([row(price=99999999)]),
    body([row(price="11109")]), body([row(price=11.2)]), body([row(day="20270301")]),
    body([row(), {}]), body([row()]).replace(b'"price":', b'"price": 7200,"price":'),
])
def test_reject_unrelated_wrong_or_malformed_response(raw):
    with pytest.raises(CaptureError):
        parse_prices(raw, SPEC, MONTH, NOW)


def test_no_carryover_from_another_response_even_when_prices_match():
    old = parse_prices(body([row(), row("2027-03-02")]), SPEC, MONTH, NOW)
    new = parse_prices(body([row(), row("2027-05-01")]), SPEC, MONTH, NOW)
    assert old.days[0].price_minor == new.days[0].price_minor == 1110900
    assert old.days[1].price_minor == 1110900
    assert new.days[1].status == "blank" and new.days[1].price_minor is None
    assert len(new.days) == 61 and not new.verified and new.criteria == SPEC


@pytest.mark.parametrize("raw,stage", [
    (b"<html>" + b" " * 5000 + b"Incapsula PRIVATE", "access_page"),
    (b"<html>Incapsula PRIVATE</html>", "access_page"),
    (b"\xef\xbb\xbf <HTML>INCAPSULA PRIVATE", "access_page"),
    (b"  <html>PRIVATE</html>", "unexpected_html"),
    (b'{"error":"PRIVATE"}', "response"),
])
def test_response_diagnostic_does_not_leak_or_publish(tmp_path, monkeypatch, capsys, raw, stage):
    from scripts import live_calendar
    from v3_tests.test_live_calendar import response

    (tmp_path / "monitor.sqlite3").touch()
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr("requests.Session.request", lambda *a, **kw: response(200, raw))
    with pytest.raises(StopQuery if stage == "access_page" else CaptureError):
        live_calendar.run(tmp_path, SPEC, True, MONTH)
    assert json.loads(capsys.readouterr().err) == dict(
        event="calendar_capture_failed", stage=stage, http_status=200, requests=1,
    )
    assert stops.current(tmp_path).kind == ("blocked" if stage == "access_page" else "clear")
    if stage == "access_page":
        current = stops.current(tmp_path)
        assert current.reason == "access_page" and current.source == "EzTravel"
        assert b"PRIVATE" not in (tmp_path / stops.STATE).read_bytes()
    assert not (tmp_path / "calendar").exists()
