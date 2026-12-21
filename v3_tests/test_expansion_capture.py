"""Synthetic list responses only."""
from unittest.mock import Mock

import pytest

from v3_tests.test_catalog_parser import post as post, query
from v3_tests.test_scoped_collection import connecting, direct


@pytest.mark.parametrize("options", [{}, {"direct_only": True}, {"fare_scope": "direct"}, {"fare_scope": "all"}])
def test_capture_tracks_catalog_without_changing_summary(post, options):
    routes = [direct(), connecting(0)]
    matching = Mock(disabled=False)
    baseline = query(post, routes, matching=matching, **options)
    calls = matching.mock_calls
    matching.reset_mock()
    expansion = Mock(disabled=False)
    expansion.route.side_effect = lambda *args, eligible, itinerary: itinerary["kind"] if eligible else None
    result = query(post, routes, matching=matching, expansion=expansion, **options)
    assert post.call_count == 2
    assert result == baseline and result.catalog == baseline.catalog and result.offers == baseline.offers
    assert matching.mock_calls == calls
    assert expansion.route.call_count == 2
    assert expansion.route.call_args.kwargs["eligible"] == (not options.get("direct_only"))
    captured = [call.args[1] for call in expansion.capture.call_args_list]
    assert len(captured) == len(result.catalog["offers"]) > 3
    assert all(row in captured for row in result.catalog["offers"])
    expansion.clear.assert_not_called()


@pytest.mark.parametrize("failure", ["route", "capture", "pagination", "malformed", "overflow"])
def test_discard_incomplete_expansion_only(post, failure):
    routes = [direct()]
    expansion = Mock(disabled=False)
    options = {}
    if failure == "pagination":
        options["metadata"] = {"hasMore": True}
    elif failure == "malformed":
        routes.append(None)
    elif failure == "overflow":
        routes[0]["prices"] = [dict(price=i + 1) for i in range(501)]
    else:
        getattr(expansion, failure).side_effect = ValueError("synthetic")
    original = query(post, routes, **options)
    result = query(post, routes, expansion=expansion, **options)
    expansion.clear.assert_called()
    assert result == original and result.catalog == original.catalog and result.offers == original.offers


def test_hidden_identifiers_count_and_legacy_rows_reserve_aliases(post):
    route = direct()
    route["prices"].append(dict(price=100, currency="USD", remarkId="private"))
    legacy = dict(flightNo="XX234", prices=[dict(price=1, remarkId="private")])
    expansion = Mock(disabled=False)
    expansion.route.side_effect = ["verified", None]
    result = query(post, [route, legacy], expansion=expansion)
    assert len(result.catalog["offers"]) == 5
    assert expansion.route.call_args_list[0].args[1] == route
    assert expansion.route.call_args_list[1].kwargs["eligible"] is False
    assert expansion.capture.call_count == 5
    assert [call.args[0] for call in expansion.capture.call_args_list] == ["verified"] * 4 + [None]


def test_oversized_list_disables_capture_before_first_route(post):
    expansion = Mock(disabled=False)
    result = query(post, [direct()] * 5001, expansion=expansion)
    assert result.catalog["truncated"] and expansion.disabled
    expansion.route.assert_not_called()


@pytest.mark.parametrize("options", [{}, {"fare_scope": "direct"}, {"direct_only": True}])
def test_real_expansion_resolves_fourth_offer(post, options):
    from backend.expansion import Expansion

    route = direct()
    for i, price in enumerate(route["prices"]):
        price.update(remarkId=f"fake-{i}", routeSearchToken=f"token-{i}")
    expansion = Expansion()
    result = query(post, [route], expansion=expansion, **options)
    assert len(result.offers) == 3 and len(result.catalog["offers"]) == 4
    assert all(expansion.resolve(row) for row in result.catalog["offers"])
    assert post.call_count == 1


@pytest.mark.parametrize("legacy_first", [False, True])
def test_legacy_collision_only_blocks_summary_alias(post, legacy_first):
    from backend.expansion import Expansion

    verified = direct()
    verified["prices"] = [dict(price=4099, routeSearchToken="token-a", remarkId="fake-a")]
    leg = verified["sectors"][0]
    legacy = dict(leg, departureTime=leg["goTime"], arrivalTime=leg["toTime"],
                  prices=[dict(price=4099, routeSearchToken="token-b", remarkId="fake-b")])
    routes = [legacy, verified] if legacy_first else [verified, legacy]
    expansion = Expansion()
    result = query(post, routes, expansion=expansion)
    assert len(result.offers) == 1 and len(result.catalog["offers"]) == 2
    exact = next(row for row in result.catalog["offers"] if "itinerary" in row)
    assert expansion.resolve(exact)
    assert expansion.resolve(result.offers[0]) is None
