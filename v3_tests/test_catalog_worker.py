"""Real worker, isolated SQLite and ledger, synthetic list responses only."""

from datetime import datetime, timedelta
import json
from unittest.mock import Mock

import pytest
import requests

import scraper
from backend import detail
from backend.history import calendar_rows
from backend.offers import comparison
from backend.services import MonitorService
from backend.store import migrate
from backend.worker import Worker
from v3_tests import test_transient_cache
from v3_tests.test_catalog_store import stored
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_scoped_collection import connecting, direct
from v3_tests.test_scoped_round import task_spec
from v3_tests.test_transient_cache import used
from v3_tests.test_worker_run import Channels

http = test_transient_cache.http


@pytest.fixture
def worker(tmp_path, monkeypatch, http):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setenv("EZTRAVEL_FARE_CATALOG", "1")
    return Worker(tmp_path, channels=Channels(), now=lambda: NOW)


def run(worker, key, elapsed=0):
    now = NOW + timedelta(seconds=elapsed)
    worker.now = lambda: now
    worker.store.enqueue(key, now)
    return worker.run_one(worker.store.claim(now))


def task(worker, **options):
    return worker.store.create_task(task_spec(sources=("Ct",), **options), NOW)["id"]


@pytest.mark.parametrize("scoped", [False, True])
def test_one_catalog_per_source_restart_and_no_extra_matching(worker, scoped, http, tmp_path):
    spec = task_spec(retain_connecting=scoped, direct_only=scoped, enrichment="manual", interval_minutes=5)
    key = worker.store.create_task(spec, NOW)["id"]
    http.side_effect = [response([direct(), connecting(0)]) for _ in range(4)]
    worker._fares.remember = Mock(wraps=worker._fares.remember)
    fresh = run(worker, key)
    assert fresh["status"] == "succeeded" and fresh["requests"] == 2
    pending = worker._fares.remember.call_args.args[-1]
    assert set(pending) == set(spec.sources)
    assert all("catalog" not in row and len(row["offers"]) == 3 for row in pending.values())

    restarted = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    hit = run(restarted, key, 299)
    assert hit["status"] == "succeeded" and hit["requests"] == 0
    assert http.call_count == used(tmp_path) == 2
    headers, entries = stored(restarted.store)
    assert [row["offer_count"] for row in headers] == [5] * 4
    assert len(entries) == 20
    assert {json.loads(row["payload"])["source"] for row in entries} == {"Ct", "EzTravel"}
    assert "private" not in str(entries)
    for path in tmp_path.glob(".scraper_state.json.detail*"):
        assert "private" not in path.read_text()
    summaries = restarted.store.list_prices(key)
    assert {row["id"] for row in summaries} == {row["observation_id"] for row in headers}
    assert {row["diagnostic"]["cached"] for row in summaries} == {False, True}
    assert all(len(row["offers"]) == 3 and "catalog" not in row for row in summaries)
    assert {row["price_minor"] for row in summaries} == {408200 if scoped else 383400}
    assert run(restarted, key, 300)["requests"] == 2
    assert http.call_count == used(tmp_path) == 4
    assert all(call.args[0].endswith("/list") for call in http.call_args_list)


def test_disabled_and_legacy_cache_do_not_backfill(worker, http, tmp_path, monkeypatch):
    key = task(worker, enrichment="never")
    monkeypatch.delenv("EZTRAVEL_FARE_CATALOG")
    disabled = Worker(tmp_path, channels=Channels())
    http.return_value = response([direct()])
    query = Mock(wraps=scraper.query_detail)
    monkeypatch.setattr(scraper, "query_detail", query)
    assert run(disabled, key)["requests"] == 1
    assert "collect_catalog" not in query.call_args.kwargs
    assert not (tmp_path / ".scraper_state.json.detail.catalog").exists()
    assert run(worker, key)["requests"] == 0
    assert stored(worker.store) == ([], [])
    assert run(worker, key, 900)["requests"] == 1
    assert query.call_args.kwargs["collect_catalog"] is True
    assert run(disabled, key, 901)["requests"] == 0
    assert len(stored(worker.store)[0]) == 1
    assert http.call_count == used(tmp_path) == 2


@pytest.mark.parametrize("damage", ["missing", "invalid", "oversize", "tail", "winner", "sibling"])
def test_damaged_catalog_keeps_checked_summary(worker, http, tmp_path, damage):
    key = task(worker, retain_connecting=True, direct_only=True)
    http.return_value = response([direct(), connecting(0)])
    assert run(worker, key)["requests"] == 1
    path = tmp_path / ".scraper_state.json.detail.catalog"
    if damage == "missing":
        path.unlink()
    elif damage == "invalid":
        path.write_text("{")
    elif damage == "oversize":
        path.write_text(" " * detail.MAX_CATALOG_CACHE_BYTES + "{}")
    else:
        cache_path = tmp_path / ".scraper_state.json.detail"
        cache = json.loads(cache_path.read_text())
        (name, summary), = cache["entries"].items()
        digest = summary["catalog_digest"]
        catalog = json.loads(path.read_text())[digest]
        if damage == "tail":
            # Even an otherwise valid candidate below the top three is bound
            # to the original summary by the cache digest.
            catalog["offers"][-1]["price_minor"] += 1
        else:
            # Exercise projection checks independently of checksum protection.
            catalog["offers"][0 if damage == "sibling" else 1]["price_minor"] -= 10
            digest = summary["catalog_digest"] = detail._catalog_digest(name, summary, catalog)
            cache_path.write_text(json.dumps(cache))
        path.write_text(json.dumps({digest: catalog}))
    hit = run(worker, key, 30)
    assert hit["requests"] == 0 and hit["status"] == "succeeded"
    row, = worker.store.list_prices(key, run_id=hit["id"])
    assert row["price_minor"] == 408200 and row["diagnostic"]["cached"]
    assert len(stored(worker.store)[0]) == http.call_count == used(tmp_path) == 1


def test_cache_budget_evicts_only_catalogs_and_keeps_partial_backoff(worker, http, tmp_path, monkeypatch):
    key = worker.store.create_task(task_spec(retain_connecting=True), NOW)["id"]
    partial = response([direct()])
    partial.json.return_value["data"]["hasMore"] = True
    http.side_effect = [partial, response([direct()]), partial]
    monkeypatch.setattr(detail, "MAX_CATALOG_CACHE_BYTES", 3000)
    assert run(worker, key)["status"] == "partial"
    path = tmp_path / ".scraper_state.json.detail.catalog"
    assert path.stat().st_size <= detail.MAX_CATALOG_CACHE_BYTES
    assert len(json.loads(path.read_text())) == 1
    cache_path = tmp_path / ".scraper_state.json.detail"
    before = json.loads(cache_path.read_text())
    assert len(before["entries"]) == 2 and before["last_response_at"] == NOW.timestamp()
    assert len(before["partial_since"]) == 1
    hit = run(worker, key, 119)
    assert hit["requests"] == 0 and hit["status"] == "partial"
    assert json.loads(cache_path.read_text()) == before
    headers, _ = stored(worker.store)
    assert len(headers) == 3 and sum(row["truncated"] for row in headers) == 1
    assert run(worker, key, 120)["requests"] == 1
    assert run(worker, key, 240)["requests"] == 0
    assert http.call_count == used(tmp_path) == 3


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("case", ["scoped_cap", "dedicated_cap", "missing_arrival", "clock_only"])
def test_catalog_preserves_summary_history_comparison_and_alerts(
    worker, http, tmp_path, monkeypatch, case, enabled,
):
    worker.collect_catalog = enabled
    monkeypatch.setattr(Channels, "enabled", lambda self: ["telegram"])
    scoped = case == "scoped_cap"
    capped = case.endswith("_cap")
    spec = task_spec(
        interval_minutes=5, notify_first=True, rules={}, retain_connecting=scoped,
        direct_only=scoped or case == "missing_arrival", enrichment="manual",
    )
    key = worker.store.create_task(spec, NOW)["id"]
    route = direct()
    if case == "missing_arrival":
        del route["sectors"][0]["toTime"]
    if case == "clock_only":
        del route["sectors"]
        route.update(departureTime="12:34", arrivalTime="16:34")
    if capped:
        route["prices"].extend(dict(price=7000 + i) for i in range(497))
    http.return_value = response([route])
    for elapsed, attempts in [(0, 2), (299, 0)]:
        done = run(worker, key, elapsed)
        assert done["status"] == "succeeded" and done["requests"] == attempts
        result = comparison(worker.store, key, done["id"], DAY)
        assert result["complete"] and result["covered_sources"] == ["Ct", "EzTravel"]
        assert [o["price_minor"] for o in result["offers"]] == [408200] * 3
        summaries = [row for row in worker.store.list_prices(key, audit=True) if row["run_id"] == done["id"]]
        assert len(summaries) == 2
        for row in summaries:
            assert row["price_minor"] == 408200 and row["complete"]
            assert row["comparison_eligible"] is bool(attempts)
            assert [item.get("refundable") for item in row["offers"]] == [True, False, None]
            assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=5)
        if scoped:
            gaps = worker.store.list_prices(key, run_id=done["id"], scope="connecting")
            assert [row["status"] for row in gaps] == ["scope_gap"] * 2
    assert [row["low_minor"] for row in calendar_rows(worker.store, key, DAY, DAY)] == [408200] * 2
    assert sorted(e["payload"]["source"] for e in worker.store.list_events(key)) == ["Ct", "EzTravel"]
    assert used(tmp_path) == http.call_count == 2
    headers, entries = stored(worker.store)
    if enabled:
        page = MonitorService(tmp_path).fare_catalog(key, done["id"], DAY)
        expected = "truncated" if capped else "partial"
        assert [item["status"] for item in page["sources"]] == [expected, expected]
        assert len(headers) == 4 and all(h["truncated"] is capped for h in headers)
        assert len(entries) == 4 * (500 if capped else 4)
        if not capped:
            assert {row["kind"] for row in entries} == {"unknown"}
    else:
        assert not headers and not entries


def test_timeout_then_guarded_list_is_not_requeried(worker, http, tmp_path):
    key = task(worker, retain_connecting=True, interval_minutes=5)
    route = direct()
    route["prices"] = [dict(price=i + 1) for i in range(501)]
    http.side_effect = [requests.ReadTimeout(), response([route])]
    assert run(worker, key)["status"] == "failed"
    assert run(worker, key, 59)["requests"] == 0
    assert stored(worker.store) == ([], [])
    fresh = run(worker, key, 60)
    assert fresh["status"] == "succeeded" and fresh["requests"] == 1
    hit = run(worker, key, 180)
    assert hit["status"] == "succeeded" and hit["requests"] == 0
    assert http.call_count == used(tmp_path) == 2
    headers, entries = stored(worker.store)
    assert len(headers) == 2 and len(entries) == 1000
    assert all(row["truncated"] for row in headers)
    row, = [r for r in worker.store.list_prices(key, audit=True) if r["run_id"] == hit["id"]]
    assert row["price_minor"] == 100 and row["complete"] and not row["comparison_eligible"]
    assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=6)


def test_oversized_list_preserves_error_cache_and_truncation(worker, http, tmp_path, monkeypatch):
    key = task(worker, retain_connecting=True)
    monkeypatch.setattr(scraper, "_MAX_LIST_ROUTES", 1)
    http.return_value = response([direct(), connecting(0)])
    for elapsed, attempts in [(0, 1), (120, 0)]:
        done = run(worker, key, elapsed)
        assert done["status"] == "failed" and done["requests"] == attempts
    headers, entries = stored(worker.store)
    assert len(headers) == 2 and not entries
    assert all(row["truncated"] and not row["offer_count"] for row in headers)
    assert http.call_count == used(tmp_path) == 1


@pytest.mark.parametrize("helper, attempts", [
    ("_restore_catalog", 0), ("_save_catalog", 1), ("_save_catalog", 2),
])
def test_catalog_io_exhausting_deadline_stops_last_pair(
    worker, http, tmp_path, monkeypatch, helper, attempts,
):
    today = detail.request_ledger.local_today_str(NOW.timestamp())
    monkeypatch.setattr(detail.request_ledger, "local_today_str", lambda now_ts=None: today)
    key = task(worker, retry_timeouts=attempts == 2)
    http.side_effect = ([requests.ReadTimeout()] if attempts == 2 else []) + [response([direct()])]
    if not attempts:
        assert run(worker, key)["requests"] == 1

    clock = Mock(return_value=0)
    monkeypatch.setattr(detail.time, "monotonic", clock)
    operation = getattr(detail, helper)

    def slow_io(*args):
        operation(*args)
        clock.return_value = worker.timeout

    monkeypatch.setattr(detail, helper, slow_io)
    done = run(worker, key)
    assert done["status"] == "failed" and done["error"] == "timeout"
    assert done["completed"] == 0 and done["requests"] == attempts
    assert not worker.store.list_prices(key, run_id=done["id"])
    assert http.call_count == used(tmp_path) == max(1, attempts)


@pytest.mark.parametrize("shared", [False, True])
def test_empty_paginated_list_reports_truncation_on_fresh_and_cached_runs(
    worker, http, tmp_path, shared,
):
    key = task(worker, retain_connecting=shared, direct_only=shared)
    service = MonitorService(tmp_path)
    http.return_value = response([])
    http.return_value.json.return_value["data"]["hasMore"] = True
    for elapsed, attempts in [(0, 1), (120, 0)]:
        done = run(worker, key, elapsed)
        assert done["status"] == "failed" and done["requests"] == attempts
        row, = worker.store.list_prices(key, run_id=done["id"])
        assert row["status"] == "error" and row["diagnostic"]["reason"] == "invalid_response"
        assert row["diagnostic"]["cached"] is (attempts == 0)
        page = service.fare_catalog(key, done["id"], DAY)
        source, = page["sources"]
        assert source["status"] == "truncated" and source["truncated"]
        assert page["total"] == source["offer_count"] == 0 and not page["offers"]
    assert http.call_count == used(tmp_path) == 1
