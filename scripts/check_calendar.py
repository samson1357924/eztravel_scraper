"""Summarize one private, offline calendar export without emitting itinerary data."""

from collections import Counter
from datetime import datetime, timezone
import json
import sys

from backend.calendar import Export, advance_month


def summarize(stream, now):
    data = stream.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("oversize")
    export = Export.from_bytes(data)
    if export.observed_at > now:
        raise ValueError("future")
    total = (advance_month(export.first_month, 2) - export.first_month).days
    counts = Counter(row.status for row in export.days)
    return {
        "window_days": total,
        "missing": total - len(export.days),
        **{k: counts[k] for k in ("price", "blank", "not_loaded", "sold_out", "error")},
        "source_requests": None,
    }


def main():
    try:
        result = summarize(sys.stdin.buffer, datetime.now(timezone.utc))
    except (OSError, ValueError, OverflowError, RecursionError):
        sys.exit("無法驗證日曆，請核對格式、大小、日期與觀測時間。")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
