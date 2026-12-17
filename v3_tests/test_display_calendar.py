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
