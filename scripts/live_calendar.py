"""One opt-in public calendar read. Never perform a detail search or retry."""

import argparse
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from io import BufferedIOBase, BytesIO
import http.client
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
import zlib
from zoneinfo import ZoneInfo

import requests
from urllib3.exceptions import HeaderParsingError
from urllib3.response import BaseHTTPResponse
from urllib3.util.response import assert_header_parsing

from backend.calendar import Criteria, Export, advance_month
from backend.calendar_guard import CalendarGuard
from backend.calendar_import import PublishedDurabilityUnknown, import_calendar
from backend.detail import StopQuery
import scraper
from state_util import _object_pairs_no_duplicates


class CaptureError(Exception):
    pass


URL = "https://flight.eztravel.com.tw/www/api/flightLowPrice"


_HTML_START = re.compile(rb"(?:\xef\xbb\xbf)?\s*<", re.ASCII)
_INCAPSULA = re.compile(rb"incapsula", re.IGNORECASE)
_MAX_BODY_BYTES = 8_000_000
_MAX_META_BYTES = 65_536
_MAX_TRAILERS = 100
_CHUNK_SIZE_RE = re.compile(rb"[0-9A-Fa-f]{1,16}", re.ASCII)
_FIELD_NAME_RE = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", re.ASCII)
_FIELD_VALUE_RE = re.compile(rb"[\t\x20-\x7e\x80-\xff]*", re.ASCII)
_FORBIDDEN_TRAILERS = frozenset((
    b"content-encoding",
    b"transfer-encoding",
    b"content-length",
    b"retry-after",
))
_GUARD_FORBIDDEN_TRAILERS = frozenset((b"retry-after",))
_CONTENT_LENGTH_RE = re.compile(r"[0-9]+", re.ASCII)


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


def _parse_transfer_encoding(items):
    values = [value for key, value in items if key.lower() == "transfer-encoding"]
    if not values:
        return None
    if len(values) != 1 or type(values[0]) is not str:
        raise CaptureError()
    token = values[0].strip(" \t").lower()
    if token != "chunked":
        raise CaptureError()
    return "chunked"


def _parse_content_length(items):
    values = [value for key, value in items if key.lower() == "content-length"]
    if not values:
        return None
    if len(values) != 1 or type(values[0]) is not str:
        raise CaptureError()
    token = values[0].strip(" \t")
    if not _CONTENT_LENGTH_RE.fullmatch(token):
        raise CaptureError()
    stripped = token.lstrip("0") or "0"
    if len(stripped) > len(str(_MAX_BODY_BYTES)):
        raise CaptureError()
    length = int(stripped, 10)
    if length > _MAX_BODY_BYTES:
        raise CaptureError()
    return length


class _ChunkedReader:
    def __init__(self, fp, *, check):
        self._read_one = fp.read1 if hasattr(fp, "read1") else fp.read
        self._check = check
        self._buf = bytearray()

    def read_crlf_line(self, remaining_meta):
        if remaining_meta < 2:
            raise CaptureError()
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                end = nl + 1
                if not 2 <= end <= remaining_meta:
                    raise CaptureError()
                line = bytes(self._buf[:end])
                del self._buf[:end]
                if not line.endswith(b"\r\n"):
                    raise CaptureError()
                return line
            if len(self._buf) >= remaining_meta:
                raise CaptureError()
            amt = min(16384, remaining_meta - len(self._buf))
            self._check()
            part = self._read_one(amt)
            self._check()
            if not isinstance(part, (bytes, bytearray)) or not part or len(part) > amt:
                raise CaptureError()
            self._buf.extend(part)

    def read_chunk_bytes(self, count):
        remaining = count
        if self._buf:
            take = min(remaining, len(self._buf))
            piece = bytes(self._buf[:take])
            del self._buf[:take]
            remaining -= take
            yield piece
        while remaining > 0:
            amt = min(remaining, 16384)
            self._check()
            part = self._read_one(amt)
            self._check()
            if not isinstance(part, (bytes, bytearray)) or not part or len(part) > amt:
                raise CaptureError()
            remaining -= len(part)
            yield part

    def read_chunk_crlf(self):
        end = bytearray()
        if self._buf:
            take = min(2, len(self._buf))
            end.extend(self._buf[:take])
            del self._buf[:take]
        while len(end) < 2:
            amt = 2 - len(end)
            self._check()
            part = self._read_one(amt)
            self._check()
            if not isinstance(part, (bytes, bytearray)) or not part or len(end) + len(part) > 2:
                raise CaptureError()
            end.extend(part)
        if end != b"\r\n":
            raise CaptureError()


def _validate_trailer_line(content):
    sep = content.find(b":")
    if sep <= 0:
        raise CaptureError()
    name = content[:sep]
    value = content[sep + 1:]
    if not _FIELD_NAME_RE.fullmatch(name) or name.lower() in _FORBIDDEN_TRAILERS:
        raise CaptureError()
    if not _FIELD_VALUE_RE.fullmatch(value):
        raise CaptureError()


def _safe_close(obj):
    try:
        obj.close()
    except Exception:
        pass


def _iter_chunked_fp(http_resp, *, check):
    reader = _ChunkedReader(http_resp.fp, check=check)
    meta_used = 0
    body_used = 0
    while True:
        size_line = reader.read_crlf_line(_MAX_META_BYTES - meta_used)
        meta_used += len(size_line)
        size_token = size_line[:-2]
        if not _CHUNK_SIZE_RE.fullmatch(size_token):
            raise CaptureError()
        chunk_size = int(size_token, 16)
        if chunk_size > _MAX_BODY_BYTES - body_used:
            raise CaptureError()
        if chunk_size == 0:
            trailers = 0
            while True:
                line = reader.read_crlf_line(_MAX_META_BYTES - meta_used)
                meta_used += len(line)
                if line == b"\r\n":
                    break
                trailers += 1
                if trailers > _MAX_TRAILERS:
                    raise CaptureError()
                _validate_trailer_line(line[:-2])
            _safe_close(http_resp)
            return
        body_used += chunk_size
        yield from reader.read_chunk_bytes(chunk_size)
        if _MAX_META_BYTES - meta_used < 2:
            raise CaptureError()
        reader.read_chunk_crlf()
        meta_used += 2


def _trailer_header_issue(items, *, forbidden):
    for key, value in items:
        if key.lower() != "trailer":
            continue
        if type(value) is not str:
            return True
        try:
            raw_value = value.encode("ascii")
        except UnicodeEncodeError:
            return True
        for token in raw_value.split(b","):
            name = token.strip(b" \t")
            if not name:
                continue
            if not _FIELD_NAME_RE.fullmatch(name) or name.lower() in forbidden:
                return True
    return False


def _validate_declared_trailers(items, response, *, chunked):
    if _trailer_header_issue(items, forbidden=_FORBIDDEN_TRAILERS):
        raise CaptureError()
    try:
        raw_headers = getattr(getattr(response, "raw", None), "headers", None)
        if not isinstance(raw_headers, Mapping):
            return
        raw_items = list(raw_headers.items())
        has_non_str_key = any(type(key) is not str for key, _ in raw_items)
    except Exception:
        if chunked:
            raise CaptureError() from None
        return
    if has_non_str_key:
        if chunked:
            raise CaptureError()
        return
    if _trailer_header_issue(raw_items, forbidden=_FORBIDDEN_TRAILERS):
        raise CaptureError()


def _has_header_parse_defect(response) -> bool:
    try:
        raw = getattr(response, "raw", None)
        if raw is None:
            return False
        seen = set()
        for attr in ("_original_response", "_fp"):
            obj = getattr(raw, attr, None)
            if obj is None or id(obj) in seen:
                continue
            seen.add(id(obj))
            if not isinstance(obj, http.client.HTTPResponse):
                continue
            msg = obj.msg
            if not isinstance(msg, http.client.HTTPMessage):
                return True
            assert_header_parsing(msg)
            if msg.is_multipart() or msg.get_payload() or msg.get_unixfrom() is not None:
                return True
        return False
    except Exception:
        return True


def _headers_for_guard(response, headers):
    try:
        if _has_header_parse_defect(response):
            return ()
        if _trailer_header_issue(headers.items(), forbidden=_GUARD_FORBIDDEN_TRAILERS):
            return ()
        raw_headers = getattr(getattr(response, "raw", None), "headers", None)
        if raw_headers is None or not isinstance(raw_headers, Mapping):
            return headers
        raw_items = list(raw_headers.items())
        if any(type(key) is not str for key, _ in raw_items):
            return ()
        if sum(key.lower() == "retry-after" for key, _ in raw_items) > 1:
            return ()
        if _trailer_header_issue(raw_items, forbidden=_GUARD_FORBIDDEN_TRAILERS):
            return ()
    except Exception:
        return ()
    return headers


class _Urllib3HeaderWarningFilter(logging.Filter):
    def filter(self, record):
        if not getattr(_HEADER_FILTER_STATE, "active", False):
            return True
        exc = (
            record.exc_info[1]
            if isinstance(record.exc_info, tuple) and len(record.exc_info) >= 2
            else None
        )
        msg = record.msg
        if isinstance(exc, (HeaderParsingError, TypeError)) or (
            type(msg) is str and "Failed to parse headers" in msg
        ):
            record.msg = "Failed to parse headers (redacted)"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
            record.__dict__.pop("message", None)
        return True


_HEADER_FILTER_STATE = threading.local()
_HEADER_FILTER_LOCK = threading.Lock()
_HEADER_FILTER_REFS = 0
_HEADER_FILTER = _Urllib3HeaderWarningFilter()


def _acquire_header_warning_filter():
    global _HEADER_FILTER_REFS
    with _HEADER_FILTER_LOCK:
        if _HEADER_FILTER_REFS == 0:
            logging.getLogger("urllib3.connection").addFilter(_HEADER_FILTER)
        _HEADER_FILTER_REFS += 1


def _release_header_warning_filter():
    global _HEADER_FILTER_REFS
    with _HEADER_FILTER_LOCK:
        _HEADER_FILTER_REFS -= 1
        if _HEADER_FILTER_REFS == 0:
            logging.getLogger("urllib3.connection").removeFilter(_HEADER_FILTER)


class CalendarSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False
        self._used = False

    def __exit__(self, *args):
        _safe_close(self)

    def send(self, *args, **kwargs):
        if self._used:
            raise CaptureError()
        self._used = True
        prev = getattr(_HEADER_FILTER_STATE, "active", False)
        _acquire_header_warning_filter()
        try:
            _HEADER_FILTER_STATE.active = True
            return super().send(*args, **kwargs)
        finally:
            _HEADER_FILTER_STATE.active = prev
            _release_header_warning_filter()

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


def _iter_chunks(response, *, transfer_encoding=None, check=None):
    raw = response.raw
    http_resp = getattr(raw, "_fp", None)
    if transfer_encoding == "chunked":
        if (
            getattr(raw, "chunked", False) is not True
            or not isinstance(http_resp, http.client.HTTPResponse)
            or http_resp.chunked is not True
            or getattr(http_resp, "chunk_left", None) is not None
            or getattr(http_resp, "length", None) is not None
            or http_resp.fp is None
            or getattr(http_resp, "closed", False)
            or getattr(http_resp.fp, "closed", False)
        ):
            raise CaptureError()
        yield from _iter_chunked_fp(http_resp, check=check)
        return
    if getattr(raw, "chunked", False) is True or getattr(http_resp, "chunked", False) is True:
        raise CaptureError()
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


def request_prices(guard, session, criteria, *, checkpoint=None, on_attempt=None, validate=None):
    """Only the public one-way calendar contract, with no browser-controlled URLs."""
    payload = dict(
        tripType="oneway", fromCity=criteria.origin, toCity=criteria.destination,
        fromAirport="", toAirport="", direct=criteria.direct_only,
    )
    if checkpoint is not None and checkpoint():
        raise StopQuery("cancelled")
    if isinstance(session, CalendarSession) and session._used:
        raise CaptureError()
    guard.reserve(on_attempt=on_attempt, checkpoint=checkpoint)
    deadline = time.monotonic() + 120

    def check():
        if time.monotonic() >= deadline:
            raise CaptureError()
        if checkpoint is not None and checkpoint():
            raise StopQuery("cancelled", guard.requests)

    response = None
    response_closed = False
    try:
        response = session.request(
            "POST", URL, json=payload, headers={"Accept-Encoding": "identity"},
            timeout=(5, 10), allow_redirects=False, stream=True,
        )
        status = response.status_code
        try:
            items = _snapshot_headers(response.headers)
        except CaptureError:
            if type(status) is int and status in scraper.STOP_STATUSES:
                guard.complete(status, ())
            raise
        except Exception:
            if type(status) is int and status in scraper.STOP_STATUSES:
                guard.complete(status, ())
            raise CaptureError() from None
        headers = _HeaderSnapshot(items)
        if type(status) is not int or status != 200:
            guard_headers = (
                _headers_for_guard(response, headers)
                if type(status) is int and status in scraper.STOP_STATUSES
                else headers
            )
            guard.complete(status, guard_headers)
            raise CaptureError()
        if _has_header_parse_defect(response):
            raise CaptureError()
        encoding = _parse_content_encoding(items)
        transfer_encoding = _parse_transfer_encoding(items)
        content_length = _parse_content_length(items)
        if transfer_encoding is not None and content_length is not None:
            raise CaptureError()
        _validate_declared_trailers(items, response, chunked=transfer_encoding == "chunked")
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
        raw_size = 0
        data = bytearray()
        for chunk in _iter_chunks(response, transfer_encoding=transfer_encoding, check=check):
            raw_size += len(chunk)
            if raw_size > _MAX_BODY_BYTES:
                raise CaptureError()
            if content_length is not None and raw_size > content_length:
                raise CaptureError()
            check()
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
                    if len(data) + len(piece) > _MAX_BODY_BYTES:
                        raise CaptureError()
                    check()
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
        if content_length is not None and raw_size != content_length:
            raise CaptureError()
        if decoder is not None:
            try:
                tail = decoder.flush()
            except zlib.error:
                raise CaptureError() from None
            if len(data) + len(tail) > _MAX_BODY_BYTES or not decoder.eof or decoder.unused_data:
                raise CaptureError()
            data.extend(tail)
        if transfer_encoding != "chunked":
            response._content_consumed = True
        is_access_page = bool(_HTML_START.match(data) and _INCAPSULA.search(data))
        guard_headers = _headers_for_guard(response, headers) if is_access_page else headers
        response_closed = True
        _safe_close(response)
        if is_access_page:
            guard.access_page(guard_headers)
            raise CaptureError()
        check()
        data_bytes = bytes(data)
        del data
        if validate is not None:
            result = validate(data_bytes)
            check()
            guard.complete(status, headers)
            return result
        if _HTML_START.match(data_bytes):
            raise CaptureError()
        guard.complete(status, headers)
        return data_bytes
    finally:
        try:
            if response is not None and not response_closed:
                _safe_close(response)
        finally:
            if isinstance(session, CalendarSession):
                _safe_close(session)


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


def capture(root, criteria, month=None, *, checkpoint=None, on_attempt=None, pacing=None, deadline=None):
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
        if pacing is not None:
            guard.set_pacing(pacing, deadline)
        stage = "request"
        try:
            def validate(raw):
                nonlocal stage
                stage = "response"
                # Classify a 200 interstitial without logging vendor HTML, IDs or cookies.
                if _HTML_START.match(raw):
                    stage = "unexpected_html"
                    raise CaptureError()
                return parse_prices(raw, criteria, month, datetime.now(UTC))

            result = request_prices(
                guard, session, criteria,
                checkpoint=checkpoint, on_attempt=on_attempt, validate=validate,
            )
            return result, guard.requests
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
