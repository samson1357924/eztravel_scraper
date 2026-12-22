"""One live listing request. Only fixed diagnostics may leave the process."""
import os
import secrets
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone

import scraper
from backend.maintenance import legacy_price_minor

DESTINATIONS = "TYO OSA SEL HKG BKK SIN SGN LAX LON SYD".split()


def probe(day, destination, source):
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            result = scraper.query_detail(
                day, source, origin="TPE", destination=destination,
                to_minor=lambda value: legacy_price_minor(value, 2**63 - 1),
                collect_catalog=True,
            )
    except scraper._RateLimitedError as exc:
        return f"http-{exc.status_code}"
    except Exception:
        return "probe-error"
    status = result.diagnostic.get("http_status")
    if not status:
        return "transport-error"
    if not 200 <= status < 300:
        return f"http-{status}"
    if result.causes:
        return "+".join(sorted(result.causes))
    return "ok" if result[0] else "invalid-response"


def main():
    destination = secrets.choice(DESTINATIONS)
    source = secrets.choice(("Ct", "EzTravel"))
    day = datetime.now(timezone(timedelta(hours=8))).date() + timedelta(days=45)
    outcome = probe(day, destination, source)
    summary = f"TPE-{destination} {source} {outcome}"
    print(day, summary)
    if outcome != "ok" and "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"summary={summary}", f"day={day}", sep="\n", file=output)
    return int(outcome != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
