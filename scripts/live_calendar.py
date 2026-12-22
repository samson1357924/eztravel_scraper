"""One opt-in public calendar read. Never perform a detail search or retry."""

import argparse
from contextlib import closing
from datetime import date
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import sys
import time
from urllib.parse import urlsplit

import requests

from backend.calendar import Criteria, Export, advance_month
from backend.calendar_guard import CalendarGuard
from backend.calendar_import import PublishedDurabilityUnknown, import_calendar
from backend.detail import StopQuery
from scripts.calendar_picker import HOME, read_calendar


class CaptureError(Exception):
    pass


def allowed(request):
    url = urlsplit(request.url)
    if url.scheme != "https" or not url.hostname or url.hostname != url.netloc:
        return False
    if request.resource_type == "document":
        return request.method == "GET" and request.url == HOME
    if request.resource_type in ("script", "stylesheet"):
        return request.method == "GET" and url.hostname in ("assets.eztravel.com.tw", "flight.eztravel.com.tw")
    return (request.resource_type in ("xhr", "fetch")
            and request.method in ("GET", "POST")
            and url.hostname in (urlsplit(HOME).hostname, "assets.eztravel.com.tw"))


class Transport:
    """Keep Chromium offline. Only the serialized relay may contact the site."""

    def __init__(self, guard, session, checkpoint=None, on_attempt=None):
        self.checkpoint = checkpoint
        self.on_attempt = on_attempt
        self.guard = guard
        self.session = session
        self.failed = None
        self.deadline = time.monotonic() + 120
        self.documents = 0
        self.main_frame = None
        self.generation = 0
        self.resource = self.status = None

    def handle(self, route):
        try:
            request = route.request
            if self.failed or not allowed(request):
                route.abort()
                return
            self.resource = request.resource_type
            self.status = None
            if request.resource_type == "document":
                # Only the original page may reload HOME once during startup.
                if self.main_frame is not None and request.frame != self.main_frame:
                    route.abort()
                    return
                if self.documents and (
                    self.documents >= 2 or self.main_frame is None
                    or getattr(self.main_frame.page, "_calendar_stage", None) not in ("home", "journey")
                ):
                    raise CaptureError()
                self.documents += 1
            if time.monotonic() >= self.deadline or self.guard.requests >= 60:
                raise CaptureError()
            headers = {k: v for k, v in request.headers.items()
                       if k in ("content-type", "accept", "accept-language", "origin", "referer")}
            body = request.post_data_buffer
            if body and len(body) > 65536:
                raise CaptureError()
            if self.checkpoint:
                self.checkpoint()
            self.guard.reserve(on_attempt=self.on_attempt)
            with self.session.request(
                request.method, request.url, headers=headers, data=body, timeout=(5, 10),
                allow_redirects=False, stream=True,
            ) as response:
                self.status = response.status_code
                response_headers = dict(response.headers)
                # Refusals and other terminal HTTP failures are known at
                # headers. Persist them immediately without reading a body.
                if not 200 <= self.status < 300 and self.status != 304:
                    self.guard.complete(self.status, response_headers)
                    raise CaptureError()
                data = bytearray()
                for chunk in response.iter_content(65536):
                    if len(data) + len(chunk) > 8_000_000 or time.monotonic() >= self.deadline:
                        raise CaptureError()
                    if self.checkpoint:
                        self.checkpoint()
                    data.extend(chunk)
            # Only a complete, closed stream establishes success. Lost
            # bodies retain the durable marker, and pacing starts here.
            self.guard.complete(self.status, response_headers)
            if request.resource_type in ("xhr", "fetch") and urlsplit(request.url).hostname == urlsplit(HOME).hostname and data:
                self.generation += 1
            # Decoded bytes, no provider cookies or redirect instructions in Chromium.
            public = {k: v for k, v in response.headers.items() if k.lower() in (
                "content-type", "content-security-policy", "x-content-type-options",
                "access-control-allow-origin", "access-control-allow-credentials",
            )}
            route.fulfill(status=response.status_code, headers=public, body=bytes(data))
        except Exception as exc:
            self.failed = self.failed or exc
            route.abort()


def capture(root, criteria, month=None, *, checkpoint=None, on_attempt=None):
    if root.resolve() != root.absolute():
        raise CaptureError()
    info = root.stat()
    db = root / "monitor.sqlite3"
    if (info.st_uid != os.geteuid() or info.st_mode & 0o077 or
            not stat.S_ISREG(db.lstat().st_mode)):
        raise CaptureError()
    with CalendarGuard(root, checkpoint=checkpoint) as guard:
        from playwright.sync_api import sync_playwright

        shell = Path("/usr/bin/chromium-headless-shell")
        executable = str(shell) if shell.exists() else None
        with sync_playwright() as pw, closing(pw.chromium.launch(executable_path=executable)) as browser, requests.Session() as session:
            session.trust_env = False
            relay = Transport(guard, session, checkpoint, on_attempt)
            context = browser.new_context(
                offline=True, service_workers="block", accept_downloads=False,
                locale="zh-TW", timezone_id="Asia/Taipei",
            )
            context.route("**/*", relay.handle)
            context.route_web_socket("**/*", lambda socket: socket.close())
            page = context.new_page()
            relay.main_frame = page.main_frame
            page._calendar_generation = lambda: relay.generation
            page.set_default_timeout(20000)
            page.set_default_navigation_timeout(90000)
            try:
                result = read_calendar(page, criteria, month)
            except Exception:
                # Only fixed stage names and HTTP metadata. URLs and browser
                # exception strings can contain itinerary data or credentials.
                print(json.dumps(dict(
                    event="calendar_capture_failed", stage=getattr(page, "_calendar_stage", "start"),
                    documents=relay.documents, resource=relay.resource, http_status=relay.status, requests=guard.requests,
                )), file=sys.stderr)
                raise
            finally:
                try:
                    context.close()
                finally:
                    if relay.failed:
                        raise relay.failed
            if not relay.documents or not guard.requests or time.monotonic() >= relay.deadline:
                raise CaptureError()
            return result, guard.requests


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
    except ImportError:
        sys.exit("請安裝相容的 Playwright 與 Chromium。")
    except Exception:
        sys.exit("無法確認日曆結果，請核對資料目錄、瀏覽器、停查狀態及網頁條件。")


if __name__ == "__main__":
    main()
