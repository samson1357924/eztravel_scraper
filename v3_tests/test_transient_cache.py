"""Cross-run expiry and request guards with fake HTTP and controlled clocks."""

from datetime import datetime, timedelta
import json
from unittest.mock import Mock

import pytest
import requests

from backend import detail
from backend.detail import DetailProvider, StopQuery
import request_ledger
from v3_tests.test_detail import DAY, NOW, TASK, cached, response


def used(tmp_path):
    return request_ledger.read_used(
        tmp_path / request_ledger.LEDGER_FILENAME, today=request_ledger.local_today_str(NOW.timestamp())
    )


@pytest.fixture
def http(monkeypatch):
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(detail.time, "sleep", Mock())
    monkeypatch.setattr(detail.time, "time", lambda: NOW.timestamp())
    return post


@pytest.mark.parametrize("failure", [requests.ConnectTimeout, requests.ReadTimeout])
@pytest.mark.parametrize("elapsed", [60, 61])
def test_retryable_entry_expiry_across_tasks_and_restart(tmp_path, http, failure, elapsed):
    http.side_effect = [
        failure(), response([{"prices": [{"price": 80}]}]), response(), response(), response(),
        response([{"prices": [{"price": 90}]}]),
    ]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        failed = provider.fetch(TASK, DAY, "Ct", NOW)
        other = provider.fetch(TASK, DAY, "EzTravel", NOW)
    assert failed["status"] == "error"
    assert datetime.fromisoformat(failed["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=1)
    shared = TASK.model_copy(update={"name": "B"})
    before = NOW + timedelta(seconds=59, milliseconds=999)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(shared, DAY, "Ct", before) == cached(failed)
        assert http.call_count == used(tmp_path) == 2
        for spec, day in (
            (shared.model_copy(update={"direct_only": True}), DAY),
            (shared.model_copy(update={"origin": "NRT"}), DAY),
            (shared, DAY + timedelta(days=1)),
        ):
            assert provider.fetch(spec, day, "Ct", before)["requests"] == 1
    after = NOW + timedelta(seconds=elapsed)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        fresh = provider.fetch(shared, DAY, "Ct", after)
        assert fresh["price_minor"] == 9000 and fresh["requests"] == 1
        assert fresh["observed_at"] == after
        assert provider.fetch(shared, DAY, "EzTravel", after) == cached(other)
        assert provider.fetch(TASK, DAY, "Ct", after + timedelta(minutes=5)) == cached(fresh)
    assert http.call_count == used(tmp_path) == 6
    assert detail.time.sleep.call_count == 5


@pytest.mark.parametrize("first", [
    requests.ConnectionError(), requests.Timeout(), response(status=502),
    response(), response([{}]), response([{"prices": [{"price": 90}]}]),
    response([{}, {"prices": [{"price": 90}]}]),
])
def test_unlisted_outcomes_keep_original_ttl(tmp_path, http, first):
    http.side_effect = [first, response()]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=15)
        assert provider.fetch(TASK, DAY, "Ct", NOW + timedelta(seconds=899)) == cached(row)
        assert provider.fetch(TASK, DAY, "Ct", NOW + timedelta(minutes=15))["requests"] == 1
    assert http.call_count == 2


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_global_stop_precedes_both_cache_hits_and_expiration(tmp_path, http, status, monkeypatch):
    http.side_effect = [requests.ReadTimeout(), response(status=status, retry="300")]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(TASK, DAY, "Ct", NOW)
        with pytest.raises(StopQuery, match="rate_limited"):
            provider.fetch(TASK, DAY, "EzTravel", NOW)
    for seconds in (30, 61):
        later = NOW + timedelta(seconds=seconds)
        monkeypatch.setattr(detail.time, "time", later.timestamp)
        with DetailProvider(tmp_path, allow_live=True) as provider:
            with pytest.raises(StopQuery, match="rate_limited"):
                provider.fetch(TASK, DAY, "Ct", later)
    assert http.call_count == used(tmp_path) == 2


def test_expired_timeout_cannot_bypass_budget(tmp_path, http, monkeypatch):
    http.side_effect = requests.ConnectTimeout()
    monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", 1)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(TASK, DAY, "Ct", NOW)
        with pytest.raises(StopQuery, match="budget"):
            provider.fetch(TASK, DAY, "Ct", NOW + timedelta(minutes=1))
    assert http.call_count == used(tmp_path) == 1


def save_timeout(tmp_path, **facts):
    entry = dict(
        observed_at=NOW.isoformat(), price_minor=None, status="error", complete=False,
        diagnostic=dict(cached=False, reason="read_timeout") | facts,
    )
    (tmp_path / ".scraper_state.json.detail").write_text(
        json.dumps({"entries": {f"SPK>TPE|{DAY}|Ct": entry}})
    )


@pytest.mark.parametrize("expiry", ["broken", "2030-01-01T00:00:00", "2040-01-01T00:00:00Z"])
def test_stored_expiry_never_overrides_request_evidence(tmp_path, http, expiry):
    save_timeout(tmp_path, http_status=200, duration_ms=30000, cache_expires_at=expiry)
    http.return_value = response()
    with DetailProvider(tmp_path, allow_live=True) as provider:
        hit = provider.fetch(TASK, DAY, "Ct", NOW + timedelta(seconds=59))
        assert hit["requests"] == 0 and hit["observed_at"] == NOW
        assert hit["diagnostic"] == dict(
            cached=True, reason="read_timeout", http_status=200, duration_ms=30000,
            cache_expires_at="2030-01-01T00:01:00Z",
        )
        assert provider.fetch(TASK, DAY, "Ct", NOW + timedelta(seconds=60))["requests"] == 1
    assert http.call_count == used(tmp_path) == 1


@pytest.mark.parametrize("facts", [
    dict(reason="connect_timeout", http_status=200),
    dict(http_status=404), dict(http_status=503), dict(duration_ms=-1),
])
def test_inconsistent_timeout_metadata_cannot_shorten_ttl(tmp_path, http, facts):
    save_timeout(tmp_path, cache_expires_at=NOW.isoformat(), **facts)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW + timedelta(minutes=14))
    assert row["diagnostic"] == dict(cached=True, cache_expires_at="2030-01-01T00:15:00Z")
    http.assert_not_called()


@pytest.mark.parametrize("changes", [
    dict(complete=True), dict(price_minor=8000), dict(diagnostic=dict(cached=True, reason="read_timeout")),
])
def test_short_ttl_requires_original_incomplete_error_without_price(changes):
    row = dict(
        status="error", complete=False, price_minor=None,
        diagnostic=dict(cached=False, reason="read_timeout"),
    )
    assert detail._cache_policy(row | changes)[0] == detail.CACHE_TTL


@pytest.mark.parametrize("scoped", [False, True])
def test_partial_candidates_back_off_across_restart(tmp_path, http, scoped):
    from v3_tests.test_coverage_integration import listing
    from v3_tests.test_scoped_round import task_spec

    spec = task_spec(retain_connecting=scoped, direct_only=scoped, retry_timeouts=True)
    shared = spec.model_copy(update={"name": "other"})
    partial = listing("direct")
    partial.json.return_value["data"]["routings"][0]["prices"][-1]["price"] = None
    http.side_effect = [partial, listing("connecting"), partial, listing(None)]
    expiry = NOW + timedelta(minutes=2)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        first = provider.fetch(spec, DAY, "Ct", NOW)
        assert not first["complete"] and first["requests"] == 1
        assert datetime.fromisoformat(first["diagnostic"]["cache_expires_at"]) == expiry
        assert provider.fetch(shared, DAY, "Ct", expiry - timedelta(microseconds=1)) == cached(first)
        other = provider.fetch(spec, DAY, "EzTravel", expiry)
        assert other["complete"] is scoped
    with DetailProvider(tmp_path, allow_live=True) as provider:
        repeat = provider.fetch(shared, DAY, "Ct", expiry)
        assert repeat["observed_at"] == expiry and repeat["requests"] == 1
        end = expiry + timedelta(minutes=15)
        assert datetime.fromisoformat(repeat["diagnostic"]["cache_expires_at"]) == end
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", end - timedelta(microseconds=1)) == cached(repeat)
        assert provider.fetch(spec, DAY, "Ct", end)["complete"]
    assert http.call_count == used(tmp_path) == 4


def test_expired_timeout_does_not_count_as_first_partial(tmp_path, http):
    partial = response([{"prices": [{"price": 80}]}])
    partial.json.return_value["data"]["hasMore"] = True
    http.side_effect = [requests.ReadTimeout(), partial, partial]
    for minute, expiry in [(0, 1), (1, 3), (3, 18)]:
        with DetailProvider(tmp_path, allow_live=True) as provider:
            row = provider.fetch(TASK, DAY, "Ct", NOW + timedelta(minutes=minute))
            assert row["requests"] == 1 and not row["complete"]
            assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=expiry)
    assert http.call_count == used(tmp_path) == 3


def test_legacy_partial_entry_keeps_normal_expiry(tmp_path, http):
    http.return_value = response([{"prices": [{"price": 80}]}])
    http.return_value.json.return_value["data"]["hasMore"] = True
    with DetailProvider(tmp_path, allow_live=True) as provider:
        first = provider.fetch(TASK, DAY, "Ct", NOW)
        assert datetime.fromisoformat(first["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=2)
    path = tmp_path / ".scraper_state.json.detail"
    cache = json.loads(path.read_text())
    entry, = cache["entries"].values()
    del entry["short_incomplete"]
    path.write_text(json.dumps(cache))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        hit = provider.fetch(TASK, DAY, "Ct", NOW + timedelta(minutes=14))
        assert hit["requests"] == 0
        assert datetime.fromisoformat(hit["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=15)
    assert http.call_count == used(tmp_path) == 1


@pytest.mark.parametrize("second,ttl", [(180, 900), (900, 120)])
def test_partial_backoff_survives_timeout(tmp_path, http, second, ttl):
    partial = response([{"prices": [{"price": 80}]}])
    partial.json.return_value["data"]["hasMore"] = True
    http.side_effect = [partial, requests.ReadTimeout(), partial]
    for elapsed, duration in [(0, 120), (120, 60), (second, ttl)]:
        with DetailProvider(tmp_path, allow_live=True) as provider:
            at = NOW + timedelta(seconds=elapsed)
            row = provider.fetch(TASK, DAY, "Ct", at)
            assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == at + timedelta(seconds=duration)
    assert http.call_count == used(tmp_path) == 3


@pytest.mark.parametrize("first,retry,expires", [(899, 901, 1021), (901, 899, 1799)])
def test_retry_checks_partial_window_at_retry_time(tmp_path, http, monkeypatch, first, retry, expires):
    today = request_ledger.local_today_str(NOW.timestamp())
    monkeypatch.setattr(request_ledger, "local_today_str", lambda now_ts=None: today)
    partial = response([{"prices": [{"price": 80}]}])
    partial.json.return_value["data"]["hasMore"] = True
    http.side_effect = [partial, requests.ReadTimeout(), partial]
    spec = TASK.model_copy(update={"retry_timeouts": True})
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(spec, DAY, "Ct", NOW)
        provider.now = lambda: NOW + timedelta(seconds=retry)
        row = provider.fetch(spec, DAY, "Ct", NOW + timedelta(seconds=first))
        assert row["diagnostic"]["retry_count"] == 1
        assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(seconds=expires)


@pytest.mark.parametrize("scoped", [True, False])
@pytest.mark.parametrize("prices", [
    {"price": 88}, [{"price": 80}, None], [{"price": 80}, {"price": "USD 200"}],
    [{"price": "broken"}], [{"price": 80}, {"price": {}}],
    [{"price": 80}, {"price": "broken"}], [{"price": 80}, {"price": -1}],
    [{"price": 80}, {"price": "USD " + "1" * 130}],
])
def test_partial_requires_valid_offer_and_structure(tmp_path, http, scoped, prices):
    from v3_tests.test_coverage_integration import listing
    from v3_tests.test_scoped_round import task_spec

    spec = task_spec(retain_connecting=scoped, direct_only=scoped)
    http.return_value = listing(None)
    routes = http.return_value.json.return_value["data"]["routings"]
    routes[0]["prices"] = prices
    if not scoped:
        routes.pop()
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(spec, DAY, "Ct", NOW)
        assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=15)


@pytest.mark.parametrize("broken", [None, "direct"])
def test_unselected_malformed_prices_do_not_affect_ttl(tmp_path, http, broken):
    from v3_tests.test_coverage_integration import listing
    from v3_tests.test_scoped_round import task_spec

    spec = task_spec(retain_connecting=True, direct_only=True)
    http.return_value = listing(broken)
    if broken:
        http.return_value.json.return_value["data"]["routings"][0]["prices"][-1]["price"] = None
    http.return_value.json.return_value["data"]["routings"][1]["prices"] = {"price": 88}
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(spec, DAY, "Ct", NOW)
        assert row["complete"] is (broken is None)
        expected = NOW + timedelta(minutes=2 if broken else 15)
        assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == expected
