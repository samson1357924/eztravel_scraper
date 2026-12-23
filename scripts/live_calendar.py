"""One opt-in public calendar read. Never perform a detail search or retry."""

import argparse
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from io import BufferedIOBase, BytesIO
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import zlib
from zoneinfo import ZoneInfo

import requests
from urllib3.response import BaseHTTPResponse

from backend.calendar import Criteria, Export, advance_month
from backend.calendar_guard import CalendarGuard
from backend.calendar_import import PublishedDurabilityUnknown, import_calendar
from backend.detail import StopQuery
from state_util import _object_pairs_no_duplicates


class CaptureError(Exception):
    pass


URL = "https://flight.eztravel.com.tw/www/api/flightLowPrice"


_HTML_START = re.compile(rb"(?:\xef\xbb\xbf)?\s*<", re.ASCII)
_INCAPSULA = re.compile(rb"incapsula", re.IGNORECASE)
_MAX_BODY_BYTES = 8_000_000


class _HeaderSnapshot(Mapping):
    def __init__(self, items):
        self._items = tuple(items)
        self._values = dict(self._items)

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def items(self):
        return iter(self._items)


def _snapshot_headers(headers):
    try:
        if not isinstance(headers, Mapping):
            raise CaptureError()
        items = list(headers.items())
        for key, _ in items:
            if type(key) is not str:
                raise CaptureError()
        return items
    except CaptureError:
        raise
    except Exception:
        raise CaptureError() from None


def _parse_content_encoding(items):
    values = [value for key, value in items if key.lower() == "content-encoding"]
    if not values:
        return "identity"
    if len(values) != 1 or type(values[0]) is not str:
        raise CaptureError()
    token = values[0].strip(" \t").lower()
    if token in ("", "identity"):
        return "identity"
    if token in ("gzip", "x-gzip"):
        return "gzip"
    raise CaptureError()


def _content_encoding(headers):
    return _parse_content_encoding(_snapshot_headers(headers))


class CalendarSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False

    def resolve_redirects(self, *args, **kwargs):
        # Even with redirects disabled, Session normally consumes the body
        # while preparing Response.next. Never prepare a second request.
        return iter(())


def _raw_stream_finished(raw):
    if not isinstance(raw, BaseHTTPResponse):
        return True
    if hasattr(raw, "isclosed"):
        try:
            if not raw.isclosed():
                return False
        except ValueError:
            raise CaptureError() from None
    else:
        try:
            if not raw.closed:
                return False
        except ValueError:
            raise CaptureError() from None
    return True


def _iter_chunks(response):
    raw = response.raw
    # urllib3 read1 returns after one read, so a trickle of bytes cannot
    # postpone deadline or cancel checks until a full chunk has filled.
    if hasattr(raw, "read1") and not isinstance(raw, BufferedIOBase):
        while True:
            chunk = raw.read1(16384, decode_content=False)
            if chunk == b"":
                if _raw_stream_finished(raw):
                    return
                yield chunk
                continue
            if not isinstance(chunk, (bytes, bytearray)):
                raise CaptureError()
            yield chunk
    elif raw is None or not hasattr(raw, "stream"):
        yield from response.iter_content(16384)
    else:
        raise CaptureError()


def request_prices(guard, session, criteria, *, checkpoint=None, on_attempt=None):
    """Only the public one-way calendar contract, with no browser-controlled URLs."""
    payload = dict(
        tripType="oneway", fromCity=criteria.origin, toCity=criteria.destination,
        fromAirport="", toAirport="", direct=criteria.direct_only,
    )
    if checkpoint is not None and checkpoint():
        raise StopQuery("cancelled")
    guard.reserve(on_attempt=on_attempt, checkpoint=checkpoint)
    deadline = time.monotonic() + 120
    with session.request(
        "POST", URL, json=payload, headers={"Accept-Encoding": "identity"},
        timeout=(5, 10), allow_redirects=False, stream=True,
    ) as response:
        status = response.status_code
        try:
            items = _snapshot_headers(response.headers)
        except CaptureError:
            raise
        except Exception:
            raise CaptureError() from None
        headers = _HeaderSnapshot(items)
        if type(status) is not int or status != 200:
            guard.complete(status, headers)
            raise CaptureError()
        encoding = _parse_content_encoding(items)
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
        raw_size = 0
        data = bytearray()
        for chunk in _iter_chunks(response):
            raw_size += len(chunk)
            if raw_size > _MAX_BODY_BYTES or time.monotonic() >= deadline:
                raise CaptureError()
            if checkpoint is not None and checkpoint():
                raise StopQuery("cancelled", guard.requests)
            if decoder is None:
                data.extend(chunk)
                continue
            if not chunk:
                continue
            if decoder.eof:
                raise CaptureError()
            try:
                while chunk:
                    limit = _MAX_BODY_BYTES - len(data) + 1
                    piece = decoder.decompress(chunk, max_length=limit)
                    if len(data) + len(piece) > _MAX_BODY_BYTES or time.monotonic() >= deadline:
                        raise CaptureError()
                    if checkpoint is not None and checkpoint():
                        raise StopQuery("cancelled", guard.requests)
                    data.extend(piece)
                    if decoder.eof:
                        if decoder.unused_data:
                            raise CaptureError()
                        chunk = b""
                    else:
                        chunk = decoder.unconsumed_tail
                        if chunk and not piece:
                            raise CaptureError()
            except zlib.error:
                raise CaptureError() from None
        if decoder is not None:
            try:
                tail = decoder.flush()
            except zlib.error:
                raise CaptureError() from None
            if len(data) + len(tail) > _MAX_BODY_BYTES or not decoder.eof or decoder.unused_data:
                raise CaptureError()
            data.extend(tail)
        response._content_consumed = True
    if _HTML_START.match(data) and _INCAPSULA.search(data):
        guard.access_page(headers)
        raise CaptureError()
    if time.monotonic() >= deadline:
        raise CaptureError()
    if checkpoint is not None and checkpoint():
        raise StopQuery("cancelled", guard.requests)
    guard.complete(status, headers)
    return bytes(data)


def _check_terms(obj, criteria, *, is_row=False):
    # These fields are not echoed by all calendar responses. Explicit
    # contradictions invalidate the entire result, including adjacent days.
    if not isinstance(obj, dict):
        raise CaptureError()
    terms = dict(
        direct=criteria.direct_only, directOnly=criteria.direct_only,
        currency="TWD", currencyCode="TWD", tripType="oneway",
        adults=1, adult=1, adultCount=1, children=0, infants=0,
        fromAirport="", toAirport="",
    )
    for key, expected in terms.items():
        if key in obj and (type(obj[key]) is not type(expected) or obj[key] != expected):
            raise CaptureError()
    for key in ("returnDate", "inboundDate"):
        if key in obj and obj[key] is not None and obj[key] != "":
            raise CaptureError()
    direct_claims = []
    for key in ("isDirect", "isDirectFlight", "nonstop"):
        if key in obj and obj[key] is not None:
            value = obj[key]
            if type(value) is not bool:
                raise CaptureError()
            if criteria.direct_only and not value:
                raise CaptureError()
            if not is_row and not criteria.direct_only and value:
                raise CaptureError()
            direct_claims.append(value)
    if "stopCount" in obj and obj["stopCount"] is not None:
        count = obj["stopCount"]
        if type(count) is not int or count < 0:
            raise CaptureError()
        if criteria.direct_only and count != 0:
            raise CaptureError()
        if not is_row and not criteria.direct_only and count == 0:
            raise CaptureError()
        direct_claims.append(count == 0)
    if len(set(direct_claims)) > 1:
        raise CaptureError()


def parse_prices(raw, criteria, month, observed):
    """Derive the whole window solely from the response to this exact POST."""
    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs_no_duplicates)
        data = result["data"]
        rows = data["lowPriceList"]
        if (
            type(result["status"]) is not int or result["status"] != 200
            or data["fromCity"]["code"] != criteria.origin
            or data["toCity"]["code"] != criteria.destination
            or not isinstance(rows, list) or len(rows) > 730
        ):
            raise CaptureError()
        _check_terms(result, criteria)
        _check_terms(data, criteria)
        prices = {}
        for row in rows:
            _check_terms(row, criteria, is_row=True)
            day = date.fromisoformat(row["outboundDate"])
            price = row["price"]
            if (
                day.isoformat() != row["outboundDate"] or day in prices
                or row["inboundDate"] is not None or type(price) is not int
                or not 0 < price <= 21474836
            ):
                raise CaptureError()
            prices[day] = price * 100
    except (KeyError, TypeError, ValueError, RecursionError):
        raise CaptureError() from None
    if not any(day.replace(day=1) == month for day in prices):
        raise CaptureError()
    days = []
    day = month
    until = advance_month(month, 2)
    while day < until:
        days.append(dict(date=day, status="price" if day in prices else "blank",
                         price_minor=prices.get(day)))
        day += timedelta(days=1)
    return Export(criteria=criteria, first_month=month, observed_at=observed,
                  currency="TWD", verified=False, days=days)


def capture(root, criteria, month=None, *, checkpoint=None, on_attempt=None):
    if root.resolve() != root.absolute():
        raise CaptureError()
    info = root.stat()
    db = root / "monitor.sqlite3"
    if (info.st_uid != os.geteuid() or info.st_mode & 0o077 or
            not stat.S_ISREG(db.lstat().st_mode)):
        raise CaptureError()
    if month is None:
        month = datetime.now(ZoneInfo("Asia/Taipei")).date().replace(day=1)
    if type(month) is not date or month.day != 1:
        raise CaptureError()
    advance_month(month, 2)
    with CalendarGuard(root, checkpoint=checkpoint) as guard, CalendarSession() as session:
        stage = "request"
        try:
            raw = request_prices(guard, session, criteria, checkpoint=checkpoint, on_attempt=on_attempt)
            stage = "response"
            # Classify a 200 interstitial without logging vendor HTML, IDs or cookies.
            if _HTML_START.match(raw):
                stage = "unexpected_html"
                raise CaptureError()
            return parse_prices(raw, criteria, month, datetime.now(UTC)), guard.requests
        except Exception as exc:
            if isinstance(exc, StopQuery) and exc.detail == "access_page" and exc.origin == "response":
                stage = "access_page"
            try:
                print(json.dumps(dict(event="calendar_capture_failed", stage=stage,
                                      http_status=None if stage == "request" else 200,
                                      requests=guard.requests)), file=sys.stderr)
            except (OSError, ValueError):
                pass
            raise


def run(root, criteria, publish=False, month=None):
    if month is not None and month.day != 1:
        raise CaptureError()
    result, attempts = capture(root, criteria, month)
    raw = result.model_dump_json().encode()
    validated = Export.from_bytes(raw)
    if month is not None and not validated.first_month <= month < advance_month(validated.first_month, 2):
        raise CaptureError()
    if validated.verified or validated.criteria != criteria or not any(
        day.status == "price" and (month is None or day.date.replace(day=1) == month)
        for day in validated.days
    ):
        raise CaptureError()
    preview = import_calendar(root, BytesIO(raw))
    if publish:
        preview = import_calendar(root, BytesIO(raw), confirm=preview["digest"])
    return {
        "source": "EzTravel", "mode": "calendar_reference", "verified": False,
        "direct_only": criteria.direct_only, "requests": attempts,
        "committed": preview["committed"], "first_month": preview["first_month"],
        "observed_at": preview["observed_at"], "counts": preview["counts"],
        "days": [d.model_dump(mode="json") for d in validated.days],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--month", type=lambda s: date.fromisoformat(s + "-01"), metavar="YYYY-MM")
    parser.add_argument("--direct-only", action="store_true")
    parser.add_argument("--publish", action="store_true", help="Import this result for local calendar tasks")
    args = parser.parse_args()
    try:
        criteria = Criteria(origin=args.origin, destination=args.destination, direct_only=args.direct_only)
        print(json.dumps(run(args.data_dir, criteria, args.publish, args.month)))
    except PublishedDurabilityUnknown:
        sys.exit("日曆可能已寫入，請先核對檔案，勿立即重試。")
    except StopQuery as exc:
        sys.exit(f"已停止查詢 ({exc.reason})，請先核對停查狀態和額度。")
    except Exception:
        sys.exit("無法確認日曆結果，請核對資料目錄、停查狀態及日曆回應。")


if __name__ == "__main__":
    main()
