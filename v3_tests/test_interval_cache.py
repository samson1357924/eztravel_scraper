"""Interval-aware detail reuse with synthetic HTTP, clock and local ledger."""

from datetime import datetime, timedelta
import json
import time

import pytest
import requests

from backend.detail import DetailProvider, StopQuery
from backend.worker import Worker
from v3_tests import test_detail_retry, test_transient_cache
from v3_tests.test_detail import DAY, NOW, STATE, TASK, cached, response
from v3_tests.test_scoped_round import listing, task_spec

trial = test_detail_retry.trial
http = test_transient_cache.http


def expiry(row):
    return datetime.fromisoformat(row["diagnostic"]["cache_expires_at"])


@pytest.mark.parametrize("minutes", [5, 8, 15, 60])
def test_reader_interval_controls_shared_freshness(tmp_path, http, minutes):
    http.side_effect = [test_detail_retry.fare(), response(), response()]
    reader = task_spec(interval_minutes=minutes)
    slow = reader.model_copy(update={"interval_minutes": 60})
    with DetailProvider(tmp_path, allow_live=True) as provider:
        first = provider.fetch(slow, DAY, "Ct", NOW)
        assert first["status"] == "price" and expiry(first) == NOW + timedelta(minutes=15)
        other = provider.fetch(slow, DAY, "EzTravel", NOW)
    due = NOW + timedelta(minutes=min(minutes, 15))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        hit = provider.fetch(reader, DAY, "Ct", due - timedelta(microseconds=1))
        assert hit["requests"] == 0 and hit["observed_at"] == NOW
        assert hit["diagnostic"]["cached"] and expiry(hit) == due
        new = provider.fetch(reader, DAY, "Ct", due)
        assert new["requests"] == 1 and new["status"] == "sold_out"
        assert not new["diagnostic"]["cached"] and expiry(new) == due + (due - NOW)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        if minutes < 15:
            assert provider.fetch(slow, DAY, "EzTravel", due) == cached(other)
        later = due + timedelta(minutes=6)
        shared = provider.fetch(slow, DAY, "Ct", later)
        assert shared["requests"] == 0 and shared["observed_at"] == due
        assert expiry(shared) == due + timedelta(minutes=15)
    assert http.call_count == test_transient_cache.used(tmp_path) == 3


@pytest.mark.parametrize("minutes", [5, 15])
def test_restart_and_faster_second_round_refresh_both_sources(tmp_path, trial, minutes):
    worker, post, _ = trial
    spec = task_spec(interval_minutes=minutes)
    key = worker.store.create_task(spec, NOW)["id"]
    worker.store.enqueue_due(NOW)
    time.sleep(9)  # Simulate an earlier task occupying the only worker.

    def reply(*args, **kwargs):
        if post.call_count == 1:
            time.sleep(18)
        return response()

    post.side_effect = reply

    def collect():
        done = worker.run_one(worker.store.claim(worker.now()))
        rows = worker.store.list_prices(key, run_id=done["id"])
        assert done["completed"] == len(rows) == 2
        return {row["source"]: row for row in rows}

    first = collect()
    due = NOW + timedelta(minutes=minutes)
    assert datetime.fromisoformat(first["Ct"]["observed_at"]) == NOW + timedelta(seconds=9)
    assert datetime.fromisoformat(first["EzTravel"]["observed_at"]) == NOW + timedelta(seconds=27)
    assert all(expiry(row) == due for row in first.values())
    worker = Worker(tmp_path, now=worker.now, channels=worker.channels)
    time.sleep((due - worker.now()).total_seconds() - 1)
    worker.store.enqueue(key, worker.now())
    for source, row in collect().items():
        assert row["diagnostic"]["cached"] and expiry(row) == due
        assert row["observed_at"] == first[source]["observed_at"]
    assert post.call_count == 2
    time.sleep(1)
    worker.store.enqueue_due(worker.now())
    assert all(not row["diagnostic"]["cached"] for row in collect().values())
    assert post.call_count == test_transient_cache.used(tmp_path) == 4


@pytest.mark.parametrize("minutes, manual, retry", [
    (5, False, False), (15, False, True), (5, True, False),
])
def test_minimum_reuse_starts_when_successful_response_finishes(tmp_path, trial, minutes, manual, retry):
    worker, post, _ = trial
    spec = task_spec(
        interval_minutes=minutes, sources=("Ct",), retry_timeouts=retry,
        direct_only=manual, retain_connecting=manual,
    )
    key = worker.store.create_task(spec, NOW)["id"]
    slow_spec = spec.model_copy(update={"name": "slow", "interval_minutes": 60, "enabled": False})
    slow = worker.store.create_task(slow_spec, NOW)["id"]
    if manual:
        worker.store.enqueue(key, NOW)
    else:
        worker.store.enqueue_due(NOW)
        time.sleep((minutes - 1) * 60)

    def reply(*args, **kwargs):
        if retry and post.call_count == 1:
            raise requests.ReadTimeout()
        if post.call_count == 1 + retry:
            with pytest.raises(StopQuery, match="provider"), DetailProvider(tmp_path, allow_live=True):
                pytest.fail("another provider acquired the in-flight round lock")
            time.sleep(245 if manual else 65)
        return test_detail_retry.fare() if retry else response([])

    def collect(task):
        run = worker.run_one(worker.store.claim(worker.now()))
        row, = worker.store.list_prices(task, run_id=run["id"])
        if spec.retain_connecting:
            sibling, = worker.store.list_prices(task, run_id=run["id"], scope="all")
            assert expiry(sibling) == expiry(row)
        return run["requests"], row

    post.side_effect = reply
    observed = worker.now() + timedelta(seconds=2 if retry else 0)
    count, first = collect(key)
    assert first["status"] == ("scope_gap" if manual else "price" if retry else "sold_out")
    assert count == 1 + retry and datetime.fromisoformat(first["observed_at"]) == observed
    due = worker.now() + timedelta(seconds=60)
    assert expiry(first) == due
    worker = Worker(tmp_path, now=worker.now, channels=worker.channels)
    time.sleep(59.999)
    for task, expected in [(slow, observed + timedelta(minutes=15)), (key, due)]:
        worker.store.enqueue(task, worker.now())
        count, hit = collect(task)
        assert count == 0 and hit["diagnostic"]["cached"]
        assert hit["observed_at"] == first["observed_at"] and expiry(hit) == expected
    time.sleep(0.001)
    assert worker.now() == due
    worker.store.enqueue(key, worker.now())
    assert collect(key)[0] == 1
    assert post.call_count == test_transient_cache.used(tmp_path) == 2 + retry


def test_late_queued_round_and_retry_keep_a_minute_of_deduplication(tmp_path, trial):
    worker, post, _ = trial
    spec = task_spec(interval_minutes=5, sources=("Ct",), retry_timeouts=True)
    key = worker.store.create_task(spec, NOW)["id"]
    worker.store.enqueue_due(NOW)
    time.sleep(290)
    post.side_effect = [requests.ReadTimeout(), response(), response()]
    run = worker.run_one(worker.store.claim(worker.now()))
    row, = worker.store.list_prices(key, run_id=run["id"])
    assert row["diagnostic"]["retry_count"] == 1
    assert expiry(row) == NOW + timedelta(seconds=352)
    time.sleep(8)
    worker.store.enqueue_due(worker.now())
    assert worker.run_one(worker.store.claim(worker.now()))["requests"] == 0
    time.sleep(52)
    worker.store.enqueue(key, worker.now())
    assert worker.run_one(worker.store.claim(worker.now()))["requests"] == 1
    assert post.call_count == test_transient_cache.used(tmp_path) == 3


@pytest.mark.parametrize("result, ttl", [
    (requests.ReadTimeout(), 60), (response(status=502), 900),
    (response([{}, {"prices": [{"price": 90}]}]), 900),
])
def test_delayed_errors_keep_observation_based_backoff(tmp_path, http, result, ttl):
    http.side_effect = [result, response()]
    spec = task_spec(interval_minutes=5)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.scheduled_at = NOW - timedelta(minutes=4)
        failed = provider.fetch(spec, DAY, "Ct", NOW)
    until = NOW + timedelta(seconds=ttl)
    assert expiry(failed) == until
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", until - timedelta(seconds=1)) == cached(failed)
        assert provider.fetch(spec, DAY, "Ct", until)["requests"] == 1
    assert http.call_count == 2


def test_fresh_quote_replaced_by_first_and_repeated_partials(tmp_path, http):
    spec = task_spec(interval_minutes=5, retain_connecting=True, direct_only=True)
    partial = listing()
    partial.json.return_value["data"]["hasMore"] = True
    http.side_effect = [listing(), partial, requests.ReadTimeout(), partial]
    for minute, until in [(0, 5), (5, 7), (7, 8), (8, 23)]:
        with DetailProvider(tmp_path, allow_live=True) as provider:
            row = provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=minute))
            assert row["requests"] == 1
            assert expiry(row) == NOW + timedelta(minutes=until)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=13)) == cached(row)
    assert http.call_count == test_transient_cache.used(tmp_path) == 4


def test_scoped_gap_rechecked_without_poisoning_other_scopes(tmp_path, http):
    spec = task_spec(interval_minutes=5, retain_connecting=True, direct_only=True)
    other = spec.model_copy(update={"direct_only": False, "interval_minutes": 60})
    http.side_effect = [response([]), listing(), listing()]
    due = NOW + timedelta(minutes=5)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        gap = provider.fetch(spec, DAY, "Ct", NOW)
        assert gap["status"] == "scope_gap" and expiry(gap) == due
        unrestricted = provider.fetch(other, DAY, "Ct", NOW)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", due)["status"] == "price"
        assert provider.fetch(other, DAY, "Ct", due) == cached(unrestricted)
    assert http.call_count == 3


def test_legacy_error_and_global_cooldown_precede_refresh(tmp_path, http):
    path = tmp_path / (STATE + ".detail")
    legacy = dict(status="error", complete=False, price_minor=None, observed_at=NOW.isoformat())
    path.write_text(json.dumps({"entries": {f"SPK>TPE|{DAY}|Ct": legacy}}))
    spec = TASK.model_copy(update={"interval_minutes": 5})
    http.side_effect = [response(), response(status=429, retry="600")]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(spec, DAY, "EzTravel", NOW)
        hit = provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=5))
        assert hit["requests"] == 0 and expiry(hit) == NOW + timedelta(minutes=15)
        with pytest.raises(StopQuery, match="rate_limited"):
            provider.fetch(spec, DAY + timedelta(days=1), "Ct", NOW + timedelta(minutes=5))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="rate_limited"):
            provider.fetch(spec, DAY, "EzTravel", NOW + timedelta(minutes=5))
    assert http.call_count == test_transient_cache.used(tmp_path) == 2


@pytest.mark.parametrize("minutes", [16, 60])
def test_long_intervals_ignore_queue_delay(tmp_path, http, minutes):
    http.return_value = response()
    spec = task_spec(interval_minutes=minutes)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.scheduled_at = NOW - timedelta(hours=1)
        row = provider.fetch(spec, DAY, "Ct", NOW)
        assert expiry(row) == NOW + timedelta(minutes=15)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=14)) == cached(row)
    assert http.call_count == 1


def test_invalid_scope_gap_stops_before_interval_refresh(tmp_path, http):
    http.return_value = response([])
    spec = task_spec(interval_minutes=5, retain_connecting=True, direct_only=True)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", NOW)["status"] == "scope_gap"
    path = tmp_path / (STATE + ".detail")
    cache = json.loads(path.read_text())
    entry, = cache["entries"].values()
    del entry["diagnostic"]["coverage"]
    path.write_text(json.dumps(cache))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="provider"):
            provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=5))
    assert http.call_count == 1


@pytest.mark.parametrize("stamp", ["invalid", "2029-12-31T23:56:00", "2030-01-01T01:00:00Z"])
def test_invalid_or_future_enqueue_time_falls_back_to_observed_at(tmp_path, http, stamp):
    http.return_value = response()
    spec = task_spec(interval_minutes=5)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        first = provider.fetch(spec, DAY, "Ct", NOW)
    path = tmp_path / (STATE + ".detail")
    cache = json.loads(path.read_text())
    entry, = cache["entries"].values()
    entry["scheduled_at"] = stamp
    entry["diagnostic"]["cache_expires_at"] = "2040-01-01T00:00:00Z"
    path.write_text(json.dumps(cache))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(seconds=299)) == cached(first)
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=5))["requests"] == 1
    assert http.call_count == 2


@pytest.mark.parametrize("stamp", [None, "invalid", "2030-01-01T00:04:59", "2030-01-01T00:06:00+00:00"])
def test_invalid_completion_cannot_extend_freshness(tmp_path, http, stamp):
    http.return_value = response()
    spec = task_spec(interval_minutes=5)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        first = provider.fetch(spec, DAY, "Ct", NOW)
    path = tmp_path / (STATE + ".detail")
    cache = json.loads(path.read_text())
    entry, = cache["entries"].values()
    if stamp is None:
        del entry["completed_at"]  # Pre-upgrade entry.
    else:
        entry["completed_at"] = stamp
    path.write_text(json.dumps(cache))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(seconds=299)) == cached(first)
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=5))["requests"] == 1
    assert http.call_count == 2


def test_minimum_reuse_cannot_extend_retention(tmp_path, http):
    http.return_value = response()
    spec = task_spec(interval_minutes=5)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.now = lambda: NOW + timedelta(seconds=899)
        first = provider.fetch(spec, DAY, "Ct", NOW)
        assert expiry(first) == NOW + timedelta(minutes=15)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(seconds=899)) == cached(first)
        assert provider.fetch(spec, DAY, "Ct", NOW + timedelta(minutes=15))["requests"] == 1
    assert http.call_count == 2
