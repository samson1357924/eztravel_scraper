"""Synthetic supplier labels independent of resource type or booking engine."""

import pytest

import scraper


@pytest.mark.parametrize("source", ["Ct", "EzTravel"])
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"productDesc": "由海外供應商提供"}, True),
        ({}, None),
        ({"productDesc": None}, None),
        ({"productDesc": ""}, None),
        ({"productDesc": "其他說明"}, None),
        ({"productDesc": "非由海外供應商提供"}, None),
        ({"productDesc": ["由海外供應商提供"]}, None),
    ],
)
def test_supplier_label_requires_explicit_offer_text(source, fields, expected):
    price = dict(resourceType=source, engineType="TravelFusion", ticketingDesc="即時出票")
    assert scraper._overseas_supplier(price | fields) is expected
