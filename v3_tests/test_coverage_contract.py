"""Bounded scoped coverage is evidence, never a substitute for valid prices."""

import json

import pytest

from backend.contracts import DetailDiagnostic
from backend.detail import DetailProvider, StopQuery
from v3_tests import test_detail, test_scope_record
from v3_tests.test_scope_record import others, record
from v3_tests.test_scoped_collection import DAY, NOW, TASK, connecting, direct, response

active = test_scope_record.active
post = test_detail.post


def evidence():
    return {
        "all": dict(routes=2, offers=3, affected_routes=1, affected_offers=1, issues={"price": 1}),
        "connecting": dict(routes=1, offers=2, affected_routes=1, affected_offers=1, issues={"price": 1}),
        "direct": dict(routes=1, offers=1, affected_routes=0, affected_offers=0, issues={}),
    }


@pytest.mark.parametrize("damage", [
    dict(routes=-1), dict(routes=2**31), dict(offers=True), dict(affected_offers=3),
    dict(affected_routes=2), dict(issues={"price": 0}), dict(issues={"price": 2**31}),
    dict(issues={"price": True}), dict(issues={"provider text": 1}), dict(token="private"),
    dict(issues={"segments": 1}), dict(issues={"truncated": 1, "price": 1}),
])
def test_corrupt_coverage_rejected(damage):
    counts = evidence()
    counts["connecting"].update(damage)
    with pytest.raises(ValueError):
        DetailDiagnostic(cached=False, coverage=counts)


def test_independent_projection_requires_matching_evidence(active):
    store, key, run = active
    damaged = others(383400)
    for row in damaged.values():
        row["complete"] = False
    with pytest.raises(ValueError):
        record(active, other_scopes=damaged)
    facts = dict(cached=False, http_status=200, duration_ms=120, coverage=evidence())
    with pytest.raises(ValueError):
        record(active, diagnostic=facts)
    assert not store.list_prices(key)
    record(active, diagnostic=facts, other_scopes=damaged)
    store.finish(run, "succeeded", test_scope_record.NOW, completed=1, requests=1)
    selected, = store.list_prices(key, audit=True)
    assert selected["comparison_eligible"] and selected["diagnostic"] == facts
    for scope in ("all", "connecting"):
        sibling, = store.list_prices(key, scope=scope, audit=True)
        assert not sibling["comparison_eligible"]
        assert sibling["diagnostic"] == facts | {"reason": "invalid_response"}


@pytest.mark.parametrize("damage", ["missing", "invalid", "contradiction"])
def test_damaged_new_cache_cannot_promote_candidate(tmp_path, post, damage):
    via = connecting(0)
    via["prices"].append({"price": -1})
    post.return_value = response([direct(), via])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        assert row["complete"] and not row["other_scopes"]["all"]["complete"]
        cache = json.loads(provider._cache.read_text())
        entry, = cache["entries"].values()
        if damage == "missing":
            entry["diagnostic"].pop("coverage")
        elif damage == "invalid":
            entry["diagnostic"]["coverage"]["connecting"]["issues"]["private"] = 1
        else:
            entry["other_scopes"]["all"]["complete"] = True
        provider._cache.write_text(json.dumps(cache))
        with pytest.raises(StopQuery):
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert post.call_count == 1


def test_older_shared_completeness_cache_remains_separate(tmp_path, post):
    post.return_value = response([direct()])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(TASK, DAY, "Ct", NOW)
        cache = json.loads(provider._cache.read_text())
        key, = cache["entries"]
        old_key = key.replace("scoped-v3", "scoped-v2")
        cache["entries"][old_key] = cache["entries"].pop(key)
        cache["entries"][old_key]["diagnostic"].pop("coverage")
        provider._cache.write_text(json.dumps(cache))
        assert not provider.fetch(TASK, DAY, "Ct", NOW)["diagnostic"]["cached"]
        assert post.call_count == 2
        assert old_key in json.loads(provider._cache.read_text())["entries"]


def test_damaged_connecting_cannot_claim_failure_belongs_to_absent_stopover(active):
    counts = evidence()
    counts["connecting"].update(issues={}, affected_routes=0, affected_offers=0)
    siblings = others(383400)
    siblings["all"]["complete"] = False
    with pytest.raises(ValueError):
        record(active, diagnostic=dict(cached=False, coverage=counts), other_scopes=siblings)


@pytest.mark.parametrize("issue,offers", [("price", 0), ("price", 1), ("currency", 1)])
def test_only_possible_stopovers_can_account_for_extra_failures(issue, offers):
    counts = evidence()
    counts["connecting"].update(issues={}, affected_routes=0, affected_offers=0)
    counts["all"].update(routes=3, offers=3 + offers, affected_offers=offers, issues={issue: 1})
    DetailDiagnostic(cached=False, coverage=counts)
    counts["all"]["issues"][issue] += 1
    with pytest.raises(ValueError):
        DetailDiagnostic(cached=False, coverage=counts)


@pytest.mark.parametrize("direct_only", [False, True])
@pytest.mark.parametrize("status,price", [("price", 100), ("sold_out", None)])
def test_dedicated_legacy_cache_cannot_restore_unchecked_results(tmp_path, post, direct_only, status, price):
    task = TASK.model_copy(update={"retain_connecting": False, "direct_only": direct_only})
    old_key = f"BKI>TPE|{DAY}|Ct" + ("|direct" if direct_only else "")
    old = dict(observed_at=NOW.isoformat(), status=status, complete=True, price_minor=price)
    post.return_value = response([direct()])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider._cache.write_text(json.dumps({"entries": {old_key: old}}))
        fresh = provider.fetch(task, DAY, "Ct", NOW)
        assert fresh["price_minor"] == 408200 and fresh["requests"] == 1
        assert provider.fetch(task, DAY, "Ct", NOW) == test_detail.cached(fresh)
        entries = json.loads(provider._cache.read_text())["entries"]
        assert entries[old_key] == old and len(entries) == 2
        assert post.call_count == 1
