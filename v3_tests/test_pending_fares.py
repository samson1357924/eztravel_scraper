"""Volatile joins must not survive changes to a quote or search."""
from datetime import date
from unittest.mock import Mock

import pytest

from backend.pending_fares import PendingFares


DAY = date(2030, 1, 1)


def pending():
    match = Mock(disabled=False)
    rows = {"Ct": dict(status="price", complete=True, offers=[{"price_minor": 100}]),
            "EzTravel": dict(status="sold_out", complete=True)}
    return match, rows


def test_consume_once():
    cache = PendingFares()
    match, rows = pending()
    cache.remember("a", DAY, match, rows)
    match.compact.assert_called_once_with(rows)
    assert cache.take("other", DAY, rows) is None
    assert cache.take("a", DAY, rows) is match
    assert cache.take("a", DAY, rows) is None


@pytest.mark.parametrize("reason", ["restart", "evict", "expiry", "changed", "cached", "missing"])
def test_untrusted_or_missing_pairing(reason):
    cache = PendingFares()
    cache.MAX_DAYS = 1
    match, rows = pending()
    if reason == "cached":
        rows["EzTravel"]["diagnostic"] = {"cached": True}
    cache.remember("a", DAY, match, rows)
    if reason == "restart":
        cache = PendingFares()
    if reason == "evict":
        cache.remember("b", DAY, *pending())
    if reason == "expiry":
        cache.MAX_AGE = 0
    if reason == "changed":
        rows["Ct"]["offers"][0]["price_minor"] += 1
    if reason == "missing":
        rows.pop("EzTravel")
    assert cache.take("a", DAY, rows) is None
    if reason != "restart":
        match.clear.assert_called_once()


def test_duplicate_capture_invalidates_both_sets_of_handles():
    cache = PendingFares()
    first, rows = pending()
    second, _ = pending()
    cache.remember("a", DAY, first, rows)
    cache.remember("a", DAY, second, rows)
    assert cache.take("a", DAY, rows) is None
    first.clear.assert_called_once()
    second.clear.assert_called_once()
