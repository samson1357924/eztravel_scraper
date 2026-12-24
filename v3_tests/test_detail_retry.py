"""Bounded list retries with a simulated clock, HTTP and notification recipient."""

from datetime import datetime, timedelta
import json
import time
from unittest.mock import Mock

import pytest
import requests

import request_ledger
import state_util
from backend.contracts import TaskSpec
from backend.detail import DetailProvider, StopQuery
from backend.store import migrate
from backend.worker import Worker
from v3_tests.test_detail import NOW, STATE, response
from v3_tests.test_transient_cache import used
from v3_tests.test_worker_conditions import DAY, listings, offer, prices


def fare():
    return response([{"prices": [{"price": 123}]}])


@pytest.fixture
def trial(tmp_path, monkeypatch):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    elapsed = 0

    def now():
        return NOW + timedelta(seconds=elapsed)

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(time, "sleep", advance)
    monkeypatch.setattr(time, "time", lambda: now().timestamp())
    localtime = time.localtime
    monkeypatch.setattr(time, "localtime", lambda ts=None: localtime(time.time() if ts is None else ts))
    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    channels = Mock()
    channels.enabled.return_value = ["telegram"]
    worker = Worker(tmp_path, now=now, channels=channels)
    store = worker.store

    def setup(*, enabled=True, sources=("Ct",), days=1, **kwargs):
        spec = TaskSpec(
            name="offline", origin="AAA", destination="BBB", sources=sources,
            start_date=DAY, end_date=DAY + timedelta(days=days - 1), enabled=False,
            **({"retry_timeouts": True} if enabled else {}), **kwargs,
        )
        key = store.create_task(spec, now())["id"]

        def run(*responses):
            post.side_effect = responses
            before = post.call_count
            store.enqueue(key, now())
            result = worker.run_one(store.claim(now()))
            assert result["requests"] == post.call_count - before
            assert used(tmp_path) == post.call_count
            rows = store.list_prices(key, run_id=result["id"])
            assert result["completed"] == len(rows)
            return result, {row["source"]: row for row in rows}

        return run

    return worker, post, setup


@pytest.mark.parametrize("timeout", [requests.ConnectTimeout, requests.ReadTimeout])
def test_success_one_observation_alert_and_cache(trial, timeout):
    worker, post, setup = trial
    run = setup(best_fare=True, history_low=True, notify_first=True)
    done, rows = run(timeout(), fare())
    assert done["status"] == "succeeded" and done["requests"] == 2
    assert done["planned"] == done["completed"] == 1
    retry = rows["Ct"]
    assert retry["price_minor"] == 12300
    assert datetime.fromisoformat(retry["observed_at"]) == NOW + timedelta(seconds=2)
    info = retry["diagnostic"]
    assert info["retry_count"] == 1 and info["http_status"] == 200
    assert not info.get("reason") and not info["cached"]
    assert datetime.fromisoformat(info["cache_expires_at"]) == worker.now() + timedelta(minutes=15)
    cached, rows = run()
    assert cached["requests"] == 0 and post.call_count == 2
    assert rows["Ct"]["diagnostic"] == dict(info, cached=True)
    events = worker.store.list_events(done["task_id"], include_deliveries=True)
    assert len(events) == len(events[0]["deliveries"]) == 1
    assert events[0]["deliveries"][0]["channel"] == "telegram"


def test_second_timeout_final_reason_and_expiry(trial):
    worker, _, setup = trial
    run = setup(sources=("Ct", "EzTravel"))
    done, rows = run(requests.ConnectTimeout(), requests.ReadTimeout(), fare())
    assert done["status"] == "partial" and done["requests"] == 3
    assert rows["EzTravel"]["price_minor"] == 12300
    info = rows["Ct"]["diagnostic"]
    assert info["reason"] == "read_timeout" and info["retry_count"] == 1
    expiry = datetime.fromisoformat(info["cache_expires_at"])
    assert expiry == NOW + timedelta(seconds=62)
    assert run()[0]["requests"] == 0
    time.sleep((expiry - worker.now()).total_seconds())
    assert run(fare())[0]["requests"] == 1


def test_one_retry_across_both_sources(trial):
    _, _, setup = trial
    done, rows = setup(sources=("Ct", "EzTravel"))(
        requests.ReadTimeout(), fare(), requests.ConnectTimeout()
    )
    assert done["status"] == "partial" and done["requests"] == 3
    assert rows["Ct"]["diagnostic"]["retry_count"] == 1
    assert rows["EzTravel"]["diagnostic"]["reason"] == "connect_timeout"
    assert not rows["EzTravel"]["diagnostic"].get("retry_count")


def test_disabled_by_default_and_cached_timeout_not_retried(trial):
    _, _, setup = trial
    done, _ = setup(enabled=False)(requests.ReadTimeout())
    assert done["status"] == "failed" and done["requests"] == 1
    done, rows = setup()()
    assert done["requests"] == 0 and rows["Ct"]["diagnostic"]["cached"]


@pytest.mark.parametrize("failure", [
    requests.ConnectionError(), requests.Timeout(), response(status=502),
    response(status=401), response(status=403), response(status=429), response(status=503),
    response(), response([{}]), response([{}, {"prices": [{"price": 10}]}]),
])
def test_no_retry_without_explicit_timeout(trial, failure):
    _, _, setup = trial
    done, _ = setup()(failure)
    assert done["requests"] == 1


@pytest.mark.parametrize("endpoint", ["prices", "penalties"])
def test_supplementary_timeouts_do_not_retry(trial, endpoint):
    _, post, setup = trial
    items = [offer(n) for n in (100, 150, 170, 200)]
    run = setup(enrich_conditions=True, direct_only=True)
    replies = [listings(items)[0]]
    if endpoint == "penalties":
        replies.append(prices(items))
    done, rows = run(*replies, requests.ReadTimeout(), requests.ReadTimeout())
    assert done["status"] == "succeeded" and rows["Ct"]["price_minor"] == 10000
    assert [call.args[0].split("/")[-1] for call in post.call_args_list] == (
        ["list", "prices"] if endpoint == "prices" else ["list", "prices", "penalties", "penalties"]
    )


def test_retry_rate_limit_preserves_previous_source_and_stops(trial, tmp_path, capsys):
    worker, _, setup = trial
    done, rows = setup(sources=("Ct", "EzTravel"))(
        fare(), requests.ReadTimeout(), response(status=429)
    )
    assert done["error"] == "rate_limited" and done["requests"] == 3
    records = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    stopped, = [r for r in records if r["event"] == "detail_retry_stopped"]
    assert stopped["run_id"] == done["id"] and stopped["retry_count"] == 1
    assert stopped["error"] == "rate_limited"
    assert done["status"] == "partial" and rows["Ct"]["price_minor"] == 12300
    with DetailProvider(tmp_path, allow_live=True) as provider, pytest.raises(StopQuery, match="rate_limited"):
        provider.fetch(TaskSpec.model_validate(done["snapshot"]), DAY, "Ct", worker.now())


@pytest.mark.parametrize("limit", ["budget", "deadline"])
def test_preserve_capacity_for_remaining_source(trial, monkeypatch, limit):
    worker, _, setup = trial
    if limit == "budget":
        monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", 2)
    else:
        worker.timeout = 61
    done, rows = setup(sources=("Ct", "EzTravel"))(requests.ReadTimeout(), fare())
    assert done["status"] == "partial" and done["requests"] == 2
    assert rows["EzTravel"]["price_minor"] == 12300
    assert not rows["Ct"]["diagnostic"].get("retry_count")


@pytest.mark.parametrize("guard", ["cancel", "cooldown", "deadline"])
def test_guard_during_delay(trial, tmp_path, monkeypatch, guard):
    worker, _, setup = trial
    advance = time.sleep

    def interrupt(seconds):
        cache = json.loads((tmp_path / (STATE + ".detail")).read_text())
        assert not cache.get("entries")
        if guard == "cancel":
            worker.stop.set()
        elif guard == "cooldown":
            (tmp_path / STATE).write_text(json.dumps({"request_blocked": "http_403"}))
        advance(310 if guard == "deadline" else seconds)

    monkeypatch.setattr(time, "sleep", interrupt)
    done, _ = setup()(requests.ConnectTimeout())
    assert done["requests"] == 1
    if guard == "cancel":
        assert done["status"] == "cancelled"
    else:
        assert done["error"] == ("rate_limited" if guard == "cooldown" else "timeout")


def test_budget_change_during_delay_retains_initial_failure(trial, monkeypatch):
    _, _, setup = trial
    advance = time.sleep

    def exhaust(seconds):
        advance(seconds)
        monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", 1)

    monkeypatch.setattr(time, "sleep", exhaust)
    run = setup()
    done, rows = run(requests.ConnectTimeout())
    assert done["requests"] == done["completed"] == 1
    assert rows["Ct"]["diagnostic"]["reason"] == "connect_timeout"
    assert not rows["Ct"]["diagnostic"].get("retry_count")
    assert run()[0]["requests"] == 0


def test_cancel_between_retry_reservation_and_post(trial, tmp_path, monkeypatch):
    worker, http, setup = trial
    reserve = request_ledger.record_attempt

    def cancel(*args, **kwargs):
        result = reserve(*args, **kwargs)
        if used(tmp_path) == 2:
            worker.stop.set()
        return result

    monkeypatch.setattr(request_ledger, "record_attempt", cancel)
    setup()
    key = worker.store.list_tasks()[0]["id"]
    worker.store.enqueue(key, NOW)
    http.side_effect = requests.ReadTimeout()
    done = worker.run_one(worker.store.claim(NOW))
    assert done["status"] == "cancelled"
    assert done["requests"] == http.call_count == 1
    assert used(tmp_path) == 2  # No refund for a reservation already persisted.
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())


@pytest.mark.parametrize("stage", ["heartbeat", "ledger"])
def test_retry_loses_time_before_post(trial, tmp_path, monkeypatch, stage):
    worker, http, setup = trial
    # Two seconds of delay leave 62 seconds. A slow heartbeat or ledger sync
    # then consumes the margin for a full retry and the next source's spacing.
    worker.timeout = 64
    setup(sources=("Ct", "EzTravel"))
    key = worker.store.list_tasks()[0]["id"]
    worker.store.enqueue(key, NOW)
    http.side_effect = [requests.ReadTimeout(), fare()]
    target, method = (
        (worker, "_heartbeat") if stage == "heartbeat"
        else (request_ledger, "record_attempt")
    )
    original = getattr(target, method)

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        if worker.now() == NOW + timedelta(seconds=2):
            time.sleep(2)
        return result

    monkeypatch.setattr(target, method, slow)
    done = worker.run_one(worker.store.claim(NOW))
    assert done["status"] == "partial" and done["requests"] == http.call_count == 2
    assert used(tmp_path) == 2 + int(stage == "ledger")  # Never refund a synced reservation.
    rows = {row["source"]: row for row in worker.store.list_prices(key, run_id=done["id"])}
    assert rows["Ct"]["diagnostic"]["reason"] == "read_timeout"
    assert not rows["Ct"]["diagnostic"].get("retry_count")
    assert rows["EzTravel"]["price_minor"] == 12300


def test_retry_reservation_protects_later_source_under_ledger_lock(trial, tmp_path, monkeypatch):
    worker, http, setup = trial
    monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", 3)
    reserve = request_ledger.record_attempt

    def competing_request(*args, **kwargs):
        if used(tmp_path) == 1:
            reserve(*args)  # Another writer took the spare slot after the preflight.
        return reserve(*args, **kwargs)

    monkeypatch.setattr(request_ledger, "record_attempt", competing_request)
    setup(sources=("Ct", "EzTravel"))
    key = worker.store.list_tasks()[0]["id"]
    worker.store.enqueue(key, NOW)
    http.side_effect = [requests.ReadTimeout(), fare()]
    done = worker.run_one(worker.store.claim(NOW))
    assert done["requests"] == http.call_count == 2 and used(tmp_path) == 3
    assert done["completed"] == 2 and done["error"] is None
    rows = {row["source"]: row for row in worker.store.list_prices(key, run_id=done["id"])}
    assert rows["Ct"]["diagnostic"]["reason"] == "read_timeout"
    assert rows["EzTravel"]["price_minor"] == 12300


def test_skipped_retry_cache_sync_crosses_deadline(trial, tmp_path, monkeypatch):
    worker, _, setup = trial
    worker.timeout = 61  # Enough for the first request, too little for a retry.
    path = tmp_path / (STATE + ".detail")
    write = state_util.atomic_write_json

    def slow_sync(target, payload, **kwargs):
        write(target, payload, **kwargs)
        if target == path and payload["entries"]:
            time.sleep(worker.timeout)

    monkeypatch.setattr(state_util, "atomic_write_json", slow_sync)
    done, rows = setup()(requests.ReadTimeout())
    assert done["error"] == "timeout" and done["requests"] == 1
    assert done["completed"] == 0 and not rows
    entry, = json.loads(path.read_text())["entries"].values()
    assert entry["diagnostic"]["reason"] == "read_timeout"
    assert not entry["diagnostic"].get("retry_count")


@pytest.mark.parametrize("spare", [0, 1])
def test_enrichment_leaves_budget_for_next_date_after_retry(trial, tmp_path, spare):
    worker, http, setup = trial
    ledger = tmp_path / request_ledger.LEDGER_FILENAME
    # One slot is reserved for notifications, another for the next list request.
    request_ledger.update_policy(
        ledger, version=request_ledger.read_policy(ledger)["version"],
        daily_limit=4 + spare, warning_percent=80, reserve_percent=25,
    )
    items = [offer(n) for n in (100, 150, 170, 200)]
    run = setup(days=2, direct_only=True, enrich_conditions=True)
    done, _ = run(
        requests.ReadTimeout(), listings(items)[0],
        *([prices(items)] if spare else []), response(),
    )
    assert [call.args[0].split("/")[-1] for call in http.call_args_list] == (
        ["list", "list"] + ["prices"] * spare + ["list"]
    )
    assert done["status"] == "succeeded" and done["completed"] == done["planned"] == 2
    assert done["error"] is None and done["requests"] == 3 + spare
    rows = worker.store.list_prices(done["task_id"], run_id=done["id"])
    assert {row["status"] for row in rows} == {"price", "sold_out"}
    first = next(row for row in rows if row["status"] == "price")
    assert first["diagnostic"]["retry_count"] == 1
    assert ("refundable" in first["offers"][0]) == bool(spare)


def test_reliability_counts_only_recorded_retries_when_second_run_hits_429(trial):
    from backend.reliability import summarize

    worker, post, setup = trial
    run = setup()
    first, _ = run(requests.ReadTimeout(), fare())
    time.sleep(901)  # Let the successful quote expire.
    second, rows = run(requests.ReadTimeout(), response(status=429))
    assert not rows and second["error"] == "rate_limited" and post.call_count == 4
    with worker.store.engine.connect() as conn:
        report = summarize(conn, first["task_id"], NOW, NOW + timedelta(days=1), DAY, "Ct", True)
    assert report.runs.total == 2 and report.runs.rate_limited == 1
    ct, = report.sources
    assert ct.observations == 1 and ct.attempts == 2
    assert ct.first_timeout.numerator == ct.first_timeout.denominator == 1
    assert ct.retry_recovery.numerator == ct.retry_recovery.denominator == 1


def test_shared_timeout_and_cache_are_visible_in_every_scope(trial, tmp_path):
    from backend.offers import comparison
    from backend.services import MonitorService

    worker, post, setup = trial
    run = setup(retain_connecting=True, direct_only=True)
    first, rows = run(requests.ConnectTimeout(), requests.ReadTimeout())
    facts = rows["Ct"]["diagnostic"]
    assert facts["reason"] == "read_timeout" and facts["retry_count"] == 1
    assert facts["cache_expires_at"] and not facts["cached"]
    cached, _ = run()
    assert cached["requests"] == 0 and post.call_count == 2
    key = first["task_id"]
    for result, hit in ((first, False), (cached, True)):
        for scope in ("all", "direct", "connecting"):
            row, = worker.store.list_prices(key, run_id=result["id"], scope=scope)
            assert row["diagnostic"] == dict(facts, cached=hit)
            detail = comparison(worker.store, key, result["id"], DAY, scope=scope)
            assert detail["source_status"] == {"Ct": "unavailable"}
    report = MonitorService(tmp_path).reliability(key, NOW, NOW + timedelta(minutes=1), None, None, None)
    source, = (item for item in report.sources if item.source == "Ct")
    assert source.fresh == source.cached == source.errors == 1
    assert source.attempts == 2


def test_lower_limit_below_usage_during_collection(trial, tmp_path):
    worker, http, setup = trial
    setup(days=3)
    ledger = tmp_path / request_ledger.LEDGER_FILENAME

    def respond(*args, **kwargs):
        if http.call_count == 2:
            request_ledger.update_policy(
                ledger, version=request_ledger.read_policy(ledger)["version"],
                daily_limit=1, warning_percent=80, reserve_percent=10,
            )
        return fare()

    http.side_effect = respond
    key = worker.store.list_tasks()[0]["id"]
    worker.store.enqueue(key, NOW)
    done = worker.run_one(worker.store.claim(NOW))
    assert done["status"] == "partial" and done["error"] == "budget"
    assert done["completed"] == done["requests"] == http.call_count == used(tmp_path) == 2
    assert len(worker.store.list_prices(key, run_id=done["id"])) == 2
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())


def test_jitter_retry_and_subsequent_source_share_pacing(trial, monkeypatch):
    import timing_policy

    worker, _, setup = trial
    monkeypatch.setattr(timing_policy, "request_delay",
                        lambda base, enabled, low, high: high if enabled else base)
    run = setup(sources=("Ct", "EzTravel"), request_jitter_enabled=True)
    done, rows = run(requests.ReadTimeout(), fare(), fare())
    assert done["requests"] == 3
    assert rows["Ct"]["diagnostic"]["retry_count"] == 1
    assert worker.now() == NOW + timedelta(seconds=4.5)


def test_retry_respects_longer_custom_floor(trial):
    worker, _, setup = trial
    run = setup(request_jitter_enabled=True, request_delay_min_seconds=5, request_delay_max_seconds=5)
    done, _ = run(requests.ReadTimeout(), fare())
    assert done["requests"] == 2
    assert worker.now() == NOW + timedelta(seconds=5)


@pytest.mark.parametrize("cancel", [False, True])
def test_maximum_jitter_checks_deadline_and_cancel_before_reserving(trial, tmp_path, monkeypatch, cancel):
    worker, http, setup = trial
    worker.timeout = 120 if cancel else 60
    run = setup(sources=("Ct", "EzTravel"), request_jitter_enabled=True,
                request_delay_min_seconds=60, request_delay_max_seconds=60)
    advance = time.sleep

    def stop_during_delay(seconds):
        advance(seconds)
        worker.stop.set()

    if cancel:
        monkeypatch.setattr(time, "sleep", stop_during_delay)
    done, _ = run(fare(), fare())
    assert done["requests"] == http.call_count == 1
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())
    assert worker.now() == NOW + timedelta(seconds=5 if cancel else 0)
    if cancel:
        assert done["status"] == "cancelled"
    else:
        assert done["error"] == "timeout"


@pytest.mark.parametrize("retry", [False, True])
def test_long_wait_checks_cancellation_and_heartbeats(trial, monkeypatch, retry):
    worker, http, setup = trial
    worker.timeout = 300
    sleeps, heartbeats = [], []
    advance = time.sleep
    heartbeat = worker._heartbeat

    def sleep(seconds):
        sleeps.append(seconds)
        advance(seconds)
        if sum(sleeps) >= 10:
            worker.stop.set()

    def beat(*args, **kwargs):
        heartbeats.append(worker.now())
        return heartbeat(*args, **kwargs)

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(worker, "_heartbeat", beat)
    run = setup(sources=("Ct", "EzTravel"), request_jitter_enabled=True,
                request_delay_min_seconds=60, request_delay_max_seconds=60)
    done, _ = run(requests.ReadTimeout() if retry else fare(), fare())
    assert done["status"] == "cancelled"
    assert done["requests"] == http.call_count == 1
    assert worker.now() == NOW + timedelta(seconds=10)
    assert sleeps == [5, 5]
    assert any(NOW < when <= NOW + timedelta(seconds=10) for when in heartbeats)


@pytest.mark.parametrize("retry", [False, True])
def test_long_wait_keeps_full_interval_and_heartbeats(trial, monkeypatch, retry):
    worker, http, setup = trial
    worker.timeout = 300
    sleeps, heartbeats = [], []
    advance = time.sleep
    heartbeat = worker._heartbeat

    def sleep(seconds):
        sleeps.append(seconds)
        advance(seconds)

    def beat(*args, **kwargs):
        heartbeats.append(worker.now())
        return heartbeat(*args, **kwargs)

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(worker, "_heartbeat", beat)
    run = setup(sources=("Ct",) if retry else ("Ct", "EzTravel"),
                request_jitter_enabled=True, request_delay_min_seconds=60,
                request_delay_max_seconds=60)
    done, _ = run(requests.ReadTimeout() if retry else fare(), fare())
    assert done["requests"] == http.call_count == 2
    assert worker.now() == NOW + timedelta(seconds=60)
    assert sleeps == [5] * 12
    assert len([when for when in heartbeats if NOW < when < worker.now()]) == 11


@pytest.mark.parametrize("cost", [1, 55, 58])
def test_long_wait_rechecks_deadline_after_slow_heartbeat(trial, monkeypatch, cost):
    worker, http, setup = trial
    worker.timeout = 63
    advance = time.sleep
    sleep_calls = []
    delayed = False
    heartbeat = worker._heartbeat

    def sleep(seconds):
        sleep_calls.append(seconds)
        advance(seconds)

    def slow_heartbeat(*args, **kwargs):
        nonlocal delayed
        if sleep_calls and not delayed and worker.now() < NOW + timedelta(seconds=60):
            delayed = cost != 1
            advance(cost)
        return heartbeat(*args, **kwargs)

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(worker, "_heartbeat", slow_heartbeat)
    run = setup(sources=("Ct", "EzTravel"), request_jitter_enabled=True,
                request_delay_min_seconds=60, request_delay_max_seconds=60)
    done, _ = run(fare(), fare())
    if cost == 58:
        assert done["error"] == "timeout"
        assert done["requests"] == http.call_count == 1
        assert sleep_calls == [5]
        assert worker.now() == NOW + timedelta(seconds=63)
    else:
        assert done["requests"] == http.call_count == 2
        assert sleep_calls == [5] * (10 if cost == 1 else 1)
        assert worker.now() == NOW + timedelta(seconds=60)


def test_clock_rollback_during_pacing_blocks_next_request(trial, monkeypatch):
    worker, http, setup = trial
    worker.timeout = 300
    advance = time.sleep
    original_time = time.time
    offset = 0

    def sleep(seconds):
        nonlocal offset
        advance(seconds)
        offset = -120

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(time, "time", lambda: original_time() + offset)
    run = setup(sources=("Ct", "EzTravel"), request_jitter_enabled=True,
                request_delay_min_seconds=60, request_delay_max_seconds=60)
    done, _ = run(fare(), fare())
    assert done["error"] == "rate_limited"
    assert done["requests"] == http.call_count == 1
