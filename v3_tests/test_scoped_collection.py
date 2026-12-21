"""Synthetic list responses on the real detail provider and a private ledger."""

import json
from unittest.mock import Mock

import pytest
import requests

from backend.contracts import TaskSpec
from backend.detail import DetailProvider, StopQuery
from v3_tests import test_detail
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_itinerary import nonstop, via

post = test_detail.post
TASK = TaskSpec(
    name="BKI", origin="BKI", destination="TPE", rolling_days=2,
    direct_only=True, retain_connecting=True,
)


def direct():
    return dict(sectors=[nonstop()], prices=[
        dict(price=4082, refundable=True, remarkId="private"),
        dict(price=4082, refundable=False), dict(price=5500), dict(price=6000),
    ])


def connecting(index):
    sectors = via()
    sectors[1]["flightNo"] = f"YY{index}"
    return dict(sectors=sectors, prices=[dict(price=3834 + index // 2, routeSearchToken="private")])


def test_scoped_rank_and_cache(tmp_path, post):
    post.return_value = response([*(connecting(i) for i in range(5)), direct()])
    match = Mock(disabled=False)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW, matching=match)
        hit = provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 1 and not post.call_args.kwargs["json"]["data"]["isDirectFlight"]
    assert row["price_minor"] == 408200 and row["complete"]
    assert [item.get("refundable") for item in row["offers"]] == [True, False, None]
    others = row["other_scopes"]
    assert others["all"] == others["connecting"]
    assert [item["itinerary"]["legs"][1]["flight_number"]
            for item in others["all"]["offers"]] == ["YY0", "YY1", "YY2"]
    assert all(call.args[1]["itinerary"]["kind"] == "direct" for call in match.capture.call_args_list)
    assert match.capture.called and match.route.call_count == 6
    assert hit == test_detail.cached(row)
    assert "private" not in provider._cache.read_text() and "private" not in str(row)


@pytest.mark.parametrize("data", [None, {"routings": None}, {"routings": []}, {"routings": [connecting(1)]}])
def test_missing_is_not_sold_out(tmp_path, post, data):
    post.return_value.json.return_value["data"] = data
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        assert provider.fetch(TASK, DAY, "Ct", NOW) == test_detail.cached(row)
    assert row["status"] == "scope_gap" and not row["complete"]
    assert row["price_minor"] is None and "flight" not in row and "offers" not in row
    assert "reason" not in row["diagnostic"] and row["diagnostic"]["http_status"] == 200
    assert row["diagnostic"]["duration_ms"] >= 0 and post.call_count == 1
    for other in row["other_scopes"].values():
        if data and data["routings"]:
            assert other["complete"] and other["price_minor"] == 383400
        else:
            assert other["status"] == "scope_gap" and not other["complete"]


@pytest.mark.parametrize("data", [
    {}, False, {"routings": False}, {"routings": [{"prices": [{"price": 1}]}]},
    {"routings": None, "hasMore": True}, {"routings": [connecting(1)], "totalCount": 2},
])
def test_malformed_or_partial_not_gap(tmp_path, post, data):
    post.return_value.json.return_value["data"] = data
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["status"] == "error" and not row["complete"]
    assert row["diagnostic"]["reason"] == "invalid_response"


def test_retry_to_gap_and_inconsistent_cache(tmp_path, post):
    post.side_effect = [requests.ReadTimeout(), response([connecting(1)])]
    task = TASK.model_copy(update={"retry_timeouts": True})
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(task, DAY, "Ct", NOW)
        assert row["status"] == "scope_gap" and row["requests"] == 2
        assert row["diagnostic"]["retry_count"] == 1 and "reason" not in row["diagnostic"]
        assert provider.fetch(task, DAY, "Ct", row["observed_at"]) == test_detail.cached(row)
        cache = json.loads(provider._cache.read_text())
        for other in next(iter(cache["entries"].values()))["other_scopes"].values():
            other["complete"] = False
        provider._cache.write_text(json.dumps(cache))
        with pytest.raises(StopQuery, match="provider"):
            provider.fetch(task, DAY, "Ct", row["observed_at"])
    assert post.call_count == 2


@pytest.mark.parametrize("metadata", [
    {"hasMore": True}, {"totalCount": 5}, {"pagination": {}}, {"nextPageToken": "secret"},
    {"isPartial": True}, {"page": 2}, {"truncated": True}, {"hasNextPage": "true"},
])
def test_insufficient_coverage(tmp_path, post, metadata):
    post.return_value = response([direct(), connecting(0)])
    post.return_value.json.return_value["data"].update(metadata)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["price_minor"] == 408200 and not row["complete"]
    assert not any(other["complete"] for other in row["other_scopes"].values())
    assert post.call_count == 1


@pytest.mark.parametrize("level", ["body", "head", "data"])
@pytest.mark.parametrize("metadata", [
    {"hasPreviousPage": True}, {"has_prev": True}, {"isFirstPage": False},
    {"currentPage": 2}, {"offset": 20, "pageSize": 20}, {"previousPageToken": "private"},
])
def test_missing_earlier_pages_only_cache_incomplete_candidates(tmp_path, post, level, metadata):
    post.return_value = response([direct(), connecting(0)])
    body = post.return_value.json.return_value
    (body if level == "body" else body[level]).update(metadata)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        hit = provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 1 and hit == test_detail.cached(row)
    for candidate in (row, *row["other_scopes"].values()):
        assert candidate["price_minor"] and not candidate["complete"]


def test_single_page_evidence_preserves_complete_fares(tmp_path, post):
    post.return_value = response([direct(), connecting(0)])
    post.return_value.json.return_value["data"].update(
        hasPreviousPage=False, isFirstPage=True, currentPage=1, offset=0, previousPageToken=None,
    )
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["complete"] and all(other["complete"] for other in row["other_scopes"].values())


def test_unclassified_route_prevents_false_low(tmp_path, post):
    post.return_value = response([direct(), {"prices": [{"price": 1000}]}])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["price_minor"] == 408200 and not row["complete"]


def test_legacy_and_scoped_cache_isolation(tmp_path, post):
    post.side_effect = [
        response([dict(sectors=[nonstop()], prices=[{"price": 1000}])]),
        response([direct(), connecting(1)]), response([direct(), connecting(1)]),
    ]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        old = provider.fetch(TASK.model_copy(update={"retain_connecting": False}), DAY, "Ct", NOW)
        new = provider.fetch(TASK, DAY, "Ct", NOW)
        changed = TASK.model_copy(update={"direct_only": False, "connecting_only": True})
        transfer = provider.fetch(changed, DAY, "Ct", NOW)
    assert [r["price_minor"] for r in (old, new, transfer)] == [100000, 408200, 383400]
    assert [call.kwargs["json"]["data"]["isDirectFlight"] for call in post.call_args_list] == [True, False, False]


@pytest.mark.parametrize("damage", ["missing", "price", "complete"])
def test_damaged_scoped_cache_fails_closed(tmp_path, post, damage):
    post.return_value = response([direct(), connecting(1)])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(TASK, DAY, "Ct", NOW)
        cache = json.loads(provider._cache.read_text())
        entry = next(iter(cache["entries"].values()))
        if damage == "missing":
            entry["other_scopes"].pop("all")
        elif damage == "price":
            # Internally valid per scope but cheaper than the unrestricted minimum.
            entry["price_minor"] = entry["offers"][0]["price_minor"] = 100
        else:
            entry["other_scopes"]["all"]["complete"] = False
        provider._cache.write_text(json.dumps(cache))
        with pytest.raises(StopQuery, match="provider"):
            provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 1


def test_scoped_retry_and_stop(tmp_path, post):
    post.side_effect = [requests.ReadTimeout(), response([direct()]), response(status=429)]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"retry_timeouts": True}), DAY, "Ct", NOW)
        assert row["requests"] == 2 and row["diagnostic"]["retry_count"] == 1
        with pytest.raises(StopQuery, match="rate_limited"):
            provider.fetch(TASK, DAY, "EzTravel", NOW)
        with pytest.raises(StopQuery):
            provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 3


@pytest.mark.parametrize("broken", ["direct", "connecting", "stopover"])
def test_scope_coverage_accounts_for_routes_and_prices_separately(tmp_path, post, broken):
    bad = connecting(2) if broken == "connecting" else direct()
    if broken == "stopover":
        bad["sectors"][0]["stopList"] = [{}]
    bad["prices"] = [dict(price=1, currency="USD"), dict(price="private"), dict(price=7300)]
    post.return_value = response([direct(), connecting(0), bad])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        assert provider.fetch(TASK, DAY, "Ct", NOW) == test_detail.cached(row)
    evidence = row["diagnostic"]["coverage"]
    assert evidence["all"] == dict(routes=3, offers=8, affected_routes=1, affected_offers=2,
                                   issues=dict(price=1, currency=1))
    assert "private" not in str(row)
    for scope, projection in dict(direct=row, **row["other_scopes"]).items():
        blocked = scope in ("all", broken)
        assert projection["complete"] is not blocked
        assert evidence[scope]["affected_offers"] == (2 if blocked else 0)


@pytest.mark.parametrize("bad_prices", [None, False, [], "private"])
def test_omit_only_proven_unrelated_scope_with_missing_price_list(tmp_path, post, bad_prices):
    post.return_value = response([direct(), dict(connecting(2), prices=bad_prices)])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["complete"] and "reason" not in row["diagnostic"]
    assert row["other_scopes"]["connecting"]["status"] == "error"
    evidence = row["diagnostic"]["coverage"]["connecting"]
    assert evidence == dict(routes=1, offers=0, affected_routes=1, affected_offers=0, issues={"price": 1})


def test_empty_and_unknown_counters(tmp_path, post):
    post.side_effect = [response([]), response([direct(), dict(prices=[{}, {}])])]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        empty = provider.fetch(TASK, DAY, "Ct", NOW)
        partial = provider.fetch(TASK, DAY, "EzTravel", NOW)
    for counts in empty["diagnostic"]["coverage"].values():
        assert counts["issues"] == {"empty": 1, "scope_gap": 1}
    for counts in partial["diagnostic"]["coverage"].values():
        assert counts["issues"] == {"segments": 1}
        assert counts["affected_offers"] == 2 and counts["affected_routes"] == 1
