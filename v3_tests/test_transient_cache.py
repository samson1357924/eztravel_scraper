"""Cross-run expiry and request guards with fake HTTP and controlled clocks."""

from datetime import datetime, timedelta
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


@pytest.mark.parametrize("reason,status", [
    ("connect_timeout", 200), ("read_timeout", 404), ("read_timeout", 503),
])
def test_inconsistent_timeout_metadata_cannot_shorten_ttl(tmp_path, http, reason, status):
    import json

    entry = dict(
        observed_at=NOW.isoformat(), price_minor=None, status="error", complete=False,
        diagnostic=dict(cached=False, reason=reason, http_status=status, cache_expires_at=NOW.isoformat()),
    )
    (tmp_path / ".scraper_state.json.detail").write_text(
        json.dumps({"entries": {f"SPK>TPE|{DAY}|Ct": entry}})
    )
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW + timedelta(minutes=14))
    assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=15)
    http.assert_not_called()
