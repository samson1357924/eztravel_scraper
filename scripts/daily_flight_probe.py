"""One live listing request. Only fixed diagnostics may leave the process."""
import os
import secrets
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone

import scraper
from backend.maintenance import legacy_price_minor
from scripts.daily_flight_state import Guard, StateError

DESTINATIONS = "TYO OSA SEL HKG BKK SIN SGN LAX LON SYD".split()


CAUSES = {"currency_excluded", "price_parse_failed", "routing_structure", "other_query_failure"}
PARSE_ISSUES = {"json", "body", "head", "code", "data", "routings"}


def classify(result):
    if result.deadline_timed_out:
        return "timeout"
    diagnostic = result.diagnostic
    status = diagnostic.get("http_status")
    if status is None:
        return "transport-error"
    if type(status) is not int or not 100 <= status <= 599:
        return "invalid-response"
    if not 200 <= status < 300:
        return f"http-{status}"
    if diagnostic.get("reason") in ("connect_timeout", "read_timeout", "network_error"):
        return "transport-error"
    issue = diagnostic.get("parse_issue")
    if issue in PARSE_ISSUES:
        return f"parse-{issue}"
    if result.causes:
        if not result.causes <= CAUSES:
            return "invalid-response"
        return "+".join(sorted(result.causes))
    return "ok" if result[0] else "invalid-response"


class _BeforePostTimeout(TimeoutError):
    """The pre-request timeout callback prevented the POST."""


def probe(day, destination, source, guard):
    deadline = time.monotonic() + 60

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise _BeforePostTimeout
        return min(scraper.API_TIMEOUT, seconds)

    try:
        result = scraper.query_detail(
            day, source, origin="TPE", destination=destination,
            to_minor=lambda value: legacy_price_minor(value, 2**63 - 1),
            collect_catalog=True, deadline=deadline, get_timeout=remaining,
        )
    except _BeforePostTimeout:
        guard.finish(None)
        return "timeout"
    except scraper._RateLimitedError as exc:
        if type(exc.status_code) is not int or exc.status_code not in (401, 403, 429, 503):
            raise
        guard.finish(exc)
        return f"http-{exc.status_code}"

    outcome = classify(result)
    status = result.diagnostic.get("http_status")
    # Missing or provisional status cannot rule out a provider stop. Keep
    # in_flight even when the local deadline expired after dispatch.
    if type(status) is int and 200 <= status <= 599 and status not in (401, 403, 429, 503):
        guard.finish(None)
    return outcome


def main():
    destination = secrets.choice(DESTINATIONS)
    source = secrets.choice(("Ct", "EzTravel"))
    day = datetime.now(timezone(timedelta(hours=8))).date() + timedelta(days=45)
    with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            guard = Guard()
            guard.reserve()
            outcome = probe(day, destination, source, guard)
        except StateError:
            outcome = "state-error"
        except Exception:
            # Leave the reservation in place when the provider decision is unknown.
            outcome = "probe-error"
    summary = f"TPE-{destination} {source} {outcome}"
    print(day, summary)
    if outcome != "ok" and "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"summary={summary}", f"day={day}", sep="\n", file=output)
    return int(outcome != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
