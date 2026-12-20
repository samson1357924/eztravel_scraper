"""Synthetic offer selection without additional requests or saved upstream text."""

import json
from unittest.mock import Mock

import pytest

import scraper
from backend.detail import DetailProvider
from backend.store import Store, migrate
from v3_tests.test_detail import DAY, NOW, TASK, response


def test_three_distinct_offers_in_stable_order_and_cache(tmp_path, monkeypatch):
    plan = dict(
        price="1234.50", productDesc="由海外供應商提供", ticketingDesc="付款後24小時出票",
        priceWithTax="1234.5", freeBaggage=3, refundable=False,
        changeFee="123.45", changeCurrency="TWD", checkedBaggage=False,
    )
    routes = [
        {"flightNo": "XA100", "prices": [
            {"price": 1400}, plan, dict(plan, routeSearchToken="SECRET"),
            dict(plan, freeBaggage=1, checkedBaggage=True, baggageKg=20),
        ]},
        {"flightNo": "XB200", "prices": [
            {"price": 1234.50}, {"price": 990, "ticketingDesc": "付款後5分鐘出票"},
        ]},
    ]
    post = Mock(return_value=response(routes))
    monkeypatch.setattr(scraper.requests, "post", post)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        cached = provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 1
    assert cached == dict(row, requests=0, diagnostic=dict(row["diagnostic"], cached=True))
    assert row["complete"] and row["price_minor"] == 99000
    first, second, third = row["offers"]
    assert first == dict(
        price_minor=99000, source="Ct", flight={"flight_number": "XB200"},
        ticketing_minutes=5,
    )
    assert first["flight"] == row["flight"]
    assert second == dict(
        price_minor=123450, source="Ct", flight={"flight_number": "XA100"},
        overseas=True, ticketing_minutes=1440, tax_included=True, baggage_code=3,
        checked_baggage=False, refundable=False, change_fee_minor=12345,
        change_currency="TWD",
    )
    assert third == dict(second, baggage_code=1, checked_baggage=True, baggage_kg=20)
    assert "SECRET" not in (tmp_path / ".scraper_state.json.detail").read_text()


def test_unknown_terms_and_noncomparable_prices(tmp_path, monkeypatch):
    info = dict(
        price=4200, engineType="TravelFusion", productDesc="other",
        ticketingDesc="付款後99999小時出票", freeBaggage=True, priceWithTax=4201,
        refundable="false", changeFee=500, changeCurrency="USD", baggageKg=500,
    )
    routes = [{"prices": [info, dict(info, price=100, currency="USD"), {"price": -1}]}]
    monkeypatch.setattr(scraper.requests, "post", Mock(return_value=response(routes)))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "EzTravel", NOW)
    assert not row["complete"]
    assert row["offers"] == [{"price_minor": 420000, "source": "EzTravel"}]


@pytest.mark.parametrize("damaged", [None, [{"source": "Ct", "price_minor": 1}],
                                      [{"source": "EzTravel", "price_minor": 50000}]])
def test_old_or_damaged_cache_uses_only_legacy_price(tmp_path, monkeypatch, damaged):
    post = Mock(return_value=response([{"prices": [{"price": 500}]}]))
    monkeypatch.setattr(scraper.requests, "post", post)
    path = tmp_path / ".scraper_state.json.detail"
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        cache = json.loads(path.read_text())
        entry = next(iter(cache["entries"].values()))
        if damaged is None:
            del entry["offers"]
        else:
            entry["offers"] = damaged
        path.write_text(json.dumps(cache))
        hit = provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 1
    assert hit["price_minor"] == row["price_minor"] and "offers" not in hit


@pytest.mark.parametrize("flight", [{}, {"airline": None, "flight_number": None}])
def test_empty_flights_on_cache_hit_still_record_price(tmp_path, monkeypatch, flight):
    post = Mock(return_value=response([{"prices": [{"price": 500}]}]))
    monkeypatch.setattr(scraper.requests, "post", post)
    path = tmp_path / ".scraper_state.json.detail"
    with DetailProvider(tmp_path, allow_live=True) as provider:
        original = provider.fetch(TASK, DAY, "Ct", NOW)
        cache = json.loads(path.read_text())
        entry = next(iter(cache["entries"].values()))
        entry["flight"] = entry["offers"][0]["flight"] = flight
        path.write_text(json.dumps(cache))
        hit = provider.fetch(TASK, DAY, "Ct", NOW)
    assert hit.pop("requests") == 0 and post.call_count == 1
    db = tmp_path / "db"
    migrate(db)
    store = Store(db)
    task = store.create_task(TASK, NOW)["id"]
    run = store.enqueue(task, NOW)["id"]
    store.claim(NOW)
    store.record_price(run, DAY, "Ct", **hit)
    saved = store.list_prices(task)[0]
    assert saved["flight"] is None and saved["price_minor"] == 50000
    assert saved["offers"] == original["offers"]


def test_zero_change_fee_and_missing_fee_both_remain_unknown(tmp_path, monkeypatch):
    prices = [{"price": 500}, {"price": 500, "changeCurrency": "TWD", "changeFee": 0}]
    monkeypatch.setattr(scraper.requests, "post", Mock(return_value=response([{"prices": prices}])))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["offers"] == [{"source": "Ct", "price_minor": 50000}]


def test_legacy_query_does_not_collect_offers(monkeypatch):
    post = Mock(return_value=response([{"prices": [{"price": 500}]}]))
    monkeypatch.setattr(scraper.requests, "post", post)
    result = scraper.query_detail(DAY, "Ct", origin="TPE", destination="SPK")
    assert result == (True, 500, None) and result.offers is None
