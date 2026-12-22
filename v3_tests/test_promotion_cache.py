"""Promotion boundaries with synthetic detail responses and a temporary ledger."""

from datetime import timedelta

from backend.detail import DetailProvider
from v3_tests import test_transient_cache
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_interval_cache import expiry
from v3_tests.test_scoped_round import task_spec

http = test_transient_cache.http
START = NOW + timedelta(minutes=5)
END = START + timedelta(minutes=5)


def promoted():
    return task_spec(interval_minutes=60, promotion=dict(
        start_at=START, end_at=END, timezone="Asia/Taipei", interval_minutes=5,
    ))


def test_reader_refreshes_at_start_and_reuses_at_end(tmp_path, http):
    http.side_effect = [response(), response()]
    spec = promoted()
    with DetailProvider(tmp_path, allow_live=True) as provider:
        first = provider.fetch(spec, DAY, "Ct", NOW)
        assert expiry(first) == NOW + timedelta(minutes=15)
        assert provider.fetch(spec, DAY, "Ct", START - timedelta(microseconds=1))["requests"] == 0
    with DetailProvider(tmp_path, allow_live=True) as provider:
        new = provider.fetch(spec, DAY, "Ct", START)
        assert new["requests"] == 1 and expiry(new) == END
        hit = provider.fetch(spec, DAY, "Ct", END)
        assert hit["requests"] == 0 and expiry(hit) == START + timedelta(minutes=15)
    assert http.call_count == test_transient_cache.used(tmp_path) == 2


def test_promotion_preserves_error_backoff(tmp_path, http):
    http.return_value = response(status=500)
    spec = promoted()
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", NOW)["status"] == "error"
        assert provider.fetch(spec, DAY, "Ct", START)["requests"] == 0
    assert http.call_count == test_transient_cache.used(tmp_path) == 1


def test_response_completing_at_end_reports_normal_ttl(tmp_path, http):
    http.return_value = response()
    observed = END - timedelta(seconds=1)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.now = lambda: END
        row = provider.fetch(promoted(), DAY, "Ct", observed)
    assert expiry(row) == observed + timedelta(minutes=15)


def test_delayed_response_entering_window_gets_full_minimum_reuse(tmp_path, http):
    # A successful result completed just as a faster window opened. Even
    # when its request started 5 minutes ago, it stays fresh for 60 seconds.
    http.side_effect = [response(), response()]
    spec = promoted()
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.now = lambda: START
        first = provider.fetch(spec, DAY, "Ct", NOW)
        assert expiry(first) == START + timedelta(seconds=60)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", START + timedelta(seconds=59))["requests"] == 0
        assert provider.fetch(spec, DAY, "Ct", START + timedelta(seconds=60))["requests"] == 1
    assert http.call_count == test_transient_cache.used(tmp_path) == 2
