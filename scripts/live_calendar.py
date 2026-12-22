"""One opt-in public calendar read. Never perform a detail search or retry."""

import argparse
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from zoneinfo import ZoneInfo

import requests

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
        "POST", URL, json=payload, timeout=(5, 10), allow_redirects=False, stream=True,
    ) as response:
        status = response.status_code
        headers = dict(response.headers)
        if not 200 <= status < 300:
            guard.complete(status, headers)
            raise CaptureError()
        data = bytearray()
        for chunk in response.iter_content(65536):
            if len(data) + len(chunk) > 8_000_000 or time.monotonic() >= deadline:
                raise CaptureError()
            if checkpoint is not None and checkpoint():
                raise StopQuery("cancelled", guard.requests)
            data.extend(chunk)
    if status == 200 and _HTML_START.match(data) and _INCAPSULA.search(data):
        guard.access_page(headers)
        raise CaptureError()
    guard.complete(status, headers)
    if status != 200:
        raise CaptureError()
    return bytes(data)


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
        prices = {}
        for row in rows:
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
    with CalendarGuard(root, checkpoint=checkpoint) as guard, requests.Session() as session:
        session.trust_env = False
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
