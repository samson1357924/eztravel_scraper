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
    current = stops.current(tmp_path)
    assert current.kind == ("blocked" if stage == "access_page" else "in_flight")
    if stage == "access_page":
        assert current.reason == "access_page" and current.source == "EzTravel"
        assert b"PRIVATE" not in (tmp_path / stops.STATE).read_bytes()
    else:
        assert current.reason == "detail_in_flight" and current.releasable is False
        state_bytes = (tmp_path / stops.STATE).read_bytes()
        assert b"PRIVATE" not in state_bytes
        saved = json.loads(state_bytes)
        assert saved["request_blocked"] == "detail_in_flight"
        for key in ("blocked_http_status", "detail_stop", "rate_limit_until", "rate_limit_issued_at"):
            assert key not in saved
    assert not (tmp_path / "calendar").exists()


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("location", ["root", "data", "price"])
def test_explicit_terms_must_agree_on_every_level(direct, location):
    spec = Criteria(origin="SPK", destination="TPE", direct_only=direct)
    result = json.loads(body([row()]))
    target = {"root": result, "data": result["data"], "price": result["data"]["lowPriceList"][0]}[location]
    target.update(
        direct=direct, directOnly=direct, currency="TWD", currencyCode="TWD",
        tripType="oneway", adults=1, adult=1, adultCount=1, children=0, infants=0,
        fromAirport="", toAirport="", returnDate=None,
    )
    if location != "price":
        target["inboundDate"] = ""

    def parse():
        return parse_prices(json.dumps(result).encode(), spec, MONTH, NOW)

    parsed = parse()
    assert parsed.criteria == spec and not parsed.verified
    bad_fields = [
        ("currency", "USD"), ("currency", "twd"), ("currency", None), ("currencyCode", "JPY"),
        ("direct", not direct), ("direct", int(direct)), ("direct", None),
        ("directOnly", not direct), ("directOnly", int(direct)), ("directOnly", None),
        ("adultCount", True), ("adultCount", 2), ("adults", True), ("adults", 1.0), ("adult", 0),
        ("children", False), ("children", 1), ("infants", False), ("infants", 1),
        ("tripType", "roundtrip"), ("tripType", "ONEWAY"),
        ("fromAirport", "CTS"), ("fromAirport", None),
        ("toAirport", "TSA"), ("toAirport", None),
        ("returnDate", "2027-03-02"), ("returnDate", "   "), ("returnDate", 0), ("returnDate", False),
    ]
    if location != "price":
        bad_fields.extend([("inboundDate", "2027-03-02"), ("inboundDate", False)])
    for key, value in bad_fields:
        original = dict(target)
        target[key] = value
        with pytest.raises(CaptureError):
            parse()
        target.clear()
        target.update(original)
    # Empty returnDate is accepted on one-way responses, while inboundDate on a row must stay null.
    target["returnDate"] = ""
    assert parse().criteria == spec
    if location == "price":
        for bad_inbound in ("", False):
            target["inboundDate"] = bad_inbound
            with pytest.raises(CaptureError):
                parse()


@pytest.mark.parametrize("location", ["root", "data", "price"])
def test_stop_fields_validate_envelope_vs_row_and_types(location):
    def make():
        return json.loads(body([row()]))

    def target(payload):
        return {"root": payload, "data": payload["data"], "price": payload["data"]["lowPriceList"][0]}[location]

    unrestricted = Criteria(origin="SPK", destination="TPE", direct_only=False)
    for key in ("isDirect", "isDirectFlight", "nonstop", "stopCount"):
        for spec in (SPEC, unrestricted):
            ok = make()
            target(ok)[key] = None
            assert parse_prices(json.dumps(ok).encode(), spec, MONTH, NOW).criteria == spec

    fields = [
        ("isDirect", True, False, [1, 0, "true", "bad"]),
        ("isDirectFlight", True, False, [1, 0, "true", "bad"]),
        ("nonstop", True, False, [1, 0, "true", "bad"]),
        ("stopCount", 0, 1, [False, True, 0.0, 1.0, -1, "0", "bad"]),
    ]
    for key, direct_val, connecting_val, malformed in fields:
        # direct_only=True requires direct values on all 3 levels.
        ok = make()
        target(ok)[key] = direct_val
        assert parse_prices(json.dumps(ok).encode(), SPEC, MONTH, NOW).criteria == SPEC
        for bad in [connecting_val, *malformed]:
            broken = make()
            target(broken)[key] = bad
            with pytest.raises(CaptureError):
                parse_prices(json.dumps(broken).encode(), SPEC, MONTH, NOW)

        # direct_only=False allows connecting values on all 3 levels, rejects
        # direct claims on envelope levels, allows direct rows, and rejects malformed types.
        connecting = make()
        target(connecting)[key] = connecting_val
        parsed = parse_prices(json.dumps(connecting).encode(), unrestricted, MONTH, NOW)
        assert parsed.criteria == unrestricted and not parsed.verified

        direct_claim = make()
        target(direct_claim)[key] = direct_val
        if location == "price":
            parsed = parse_prices(json.dumps(direct_claim).encode(), unrestricted, MONTH, NOW)
            assert parsed.criteria == unrestricted and not parsed.verified
        else:
            with pytest.raises(CaptureError):
                parse_prices(json.dumps(direct_claim).encode(), unrestricted, MONTH, NOW)

        for bad in malformed:
            broken = make()
            target(broken)[key] = bad
            with pytest.raises(CaptureError):
                parse_prices(json.dumps(broken).encode(), unrestricted, MONTH, NOW)


def test_check_terms_rejects_non_dict():
    from scripts.live_calendar import _check_terms

    for value in (None, [], "direct", 1):
        with pytest.raises(CaptureError):
            _check_terms(value, SPEC)


@pytest.mark.parametrize("fields", [
    dict(isDirect=True, stopCount=1),
    dict(isDirect=False, stopCount=0),
    dict(isDirect=True, isDirectFlight=False),
    dict(isDirect=True, nonstop=False),
    dict(isDirectFlight=False, stopCount=0),
    dict(nonstop=True, stopCount=2),
])
def test_row_rejects_contradictory_stop_fields_when_direct_only_false(fields):
    unrestricted = Criteria(origin="SPK", destination="TPE", direct_only=False)
    payload = json.loads(body([row()]))
    payload["data"]["lowPriceList"][0].update(fields)
    with pytest.raises(CaptureError):
        parse_prices(json.dumps(payload).encode(), unrestricted, MONTH, NOW)


@pytest.mark.parametrize("fields", [
    dict(isDirect=True, isDirectFlight=True, nonstop=True, stopCount=0),
    dict(isDirect=False, isDirectFlight=False, nonstop=False, stopCount=1),
    dict(isDirect=True, stopCount=None),
])
def test_row_accepts_consistent_stop_fields_when_direct_only_false(fields):
    unrestricted = Criteria(origin="SPK", destination="TPE", direct_only=False)
    payload = json.loads(body([row()]))
    payload["data"]["lowPriceList"][0].update(fields)
    assert parse_prices(json.dumps(payload).encode(), unrestricted, MONTH, NOW).criteria == unrestricted
