"""Synthetic date-picker labels, including rounded fares and blank days."""

import json

import pytest

from backend.calendar import Export


def parse(*labels, verified=False):
    return Export.from_bytes(
        json.dumps(
            dict(
                criteria=dict(origin="TPE", destination="NRT"),
                first_month="2028-02-01",
                observed_at="2028-01-01T10:00:00+08:00",
                currency="TWD",
                verified=verified,
                days=[
                    {"date": f"2028-02-{i:02}", "display_twd": label}
                    for i, label in enumerate(labels, 1)
                ],
            )
        ).encode()
    )


def test_displayed_twd_is_not_an_exact_quote_when_rounded():
    export = parse("3,426", "1.3萬", "", "查價", "4300")
    assert [(r.status, r.price_minor) for r in export.days] == [
        ("price", 342600),
        ("not_loaded", None),
        ("blank", None),
        ("not_loaded", None),
        ("price", 430000),
    ]
    with pytest.raises(ValueError):
        parse("3,426", verified=True)


@pytest.mark.parametrize(
    "label", ["0", 0, "3,42", "USD 40", "-1", "1.1", "1,000起", None]
)
def test_ambiguous_labels_rejected(label):
    with pytest.raises(ValueError):
        parse(label)


def test_limit_before_validating_individual_days():
    with pytest.raises(ValueError, match="more than 62 days"):
        parse(*(["invalid"] * 63))


@pytest.mark.parametrize(
    "month,total", [("2028-01", 60), ("2027-01", 59), ("2027-12", 62)]
)
def test_private_coverage_report(month, total):
    from io import BytesIO
    from datetime import datetime, UTC
    from scripts.check_calendar import summarize

    now = datetime(2027, 1, 1, tzinfo=UTC)
    payload = dict(
        criteria=dict(origin="TPE", destination="NRT"),
        first_month=month + "-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=[
            {"date": month + f"-{i:02}", "display_twd": s}
            for i, s in enumerate(["3,200", "1.1萬", ""], 1)
        ],
    )
    stream = BytesIO(json.dumps(payload).encode())
    assert summarize(stream, now) == dict(
        window_days=total,
        price=1,
        blank=1,
        sold_out=0,
        error=0,
        not_loaded=1,
        missing=total - 3,
        source_requests=None,
    )
    for raw in (
        b"x" * 2_000_001,
        b'{"invalid":"private"}',
        json.dumps(dict(payload, observed_at="2027-01-02T00:00:00Z")).encode(),
    ):
        with pytest.raises(ValueError):
            summarize(BytesIO(raw), now)


def test_repeated_calendar_reads_do_not_inflate_coverage(tmp_path):
    from datetime import UTC, datetime, timedelta
    from backend.calendar import OfflineCalendar
    from backend.contracts import TaskSpec
    from backend.providers import CalendarProvider

    now = datetime(2028, 1, 1, tzinfo=UTC)
    spec = TaskSpec(
        name="round", mode="calendar", origin="TPE", destination="NRT", rolling_days=60
    )
    days = [now.date() + timedelta(days=i) for i in range(60)]
    payload = dict(
        criteria=dict(origin="TPE", destination="NRT"),
        first_month=days[0].isoformat(),
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=[dict(date=day.isoformat(), display_twd="4500") for day in days],
    )
    (tmp_path / "flight.json").write_text(json.dumps(payload))
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    for hit in [0, 1]:
        provider = CalendarProvider(
            calendar, spec, days[0], days[-1], now, lambda _: None
        )
        assert calendar.counts.cache_hits == hit
        for day in days + days:
            assert provider.fetch(spec, day, "EzTravel", now)["requests"] == 0
        assert provider.metrics() == dict(
            windows_used=1,
            days_requested=60,
            priced_days=60,
            sold_out_days=0,
            page_navigations=0,
            http_requests=0,
            detail_queries=0,
        )
        assert (
            provider.fetch(spec, days[0], "EzTravel", now + timedelta(days=2))["status"]
            == "stale"
        )
        assert provider.metrics()["priced_days"] == 59
