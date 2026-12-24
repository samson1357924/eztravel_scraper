"""Exercise the real detail parser and ledger with offline HTTP responses."""

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
from unittest.mock import Mock

import pytest
import requests
import requests.adapters

from backend.contracts import TaskSpec
from backend import detail
from backend.detail import DetailProvider, StopQuery
import request_ledger
import sanitize_util
import scraper
import state_util

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
DAY = NOW.date()
TASK = TaskSpec(name="A", origin="SPK", destination="TPE", rolling_days=2)
STATE = ".scraper_state.json"


def cached(row):
    return dict(row, requests=0, diagnostic=dict(row["diagnostic"], cached=True))


def response(routings=None, *, status=200, retry="300"):
    return Mock(
        status_code=status,
        headers={"Retry-After": retry},
        text="",
        json=Mock(return_value={"head": {"code": 0}, "data": {"routings": routings}}),
    )


@pytest.fixture
def post(monkeypatch):
    post = Mock(return_value=response())
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(detail.time, "sleep", Mock())
    return post


def test_off_by_default_and_exclusive_lock(tmp_path, post):
    with DetailProvider(tmp_path) as provider:
        assert state_util.try_acquire_lock(tmp_path / STATE) is None
        with pytest.raises(StopQuery, match="config"):
            provider.fetch(TASK, DAY, "Ct", NOW)
        with pytest.raises(StopQuery, match="provider"), DetailProvider(tmp_path):
            pytest.fail("acquired the same lock twice")
    with DetailProvider(tmp_path, allow_live=True) as live:
        with pytest.raises(StopQuery, match="config"):
            live.fetch(TASK, DAY, "Other", NOW)
        with pytest.raises(StopQuery, match="config"):
            live.fetch(TASK.model_copy(update={"mode": "calendar"}), DAY, "Ct", NOW)
    with pytest.raises(StopQuery, match="provider"):
        live.fetch(TASK, DAY, "Ct", NOW)
    post.assert_not_called()
    assert not (tmp_path / request_ledger.LEDGER_FILENAME).exists()


def test_no_config_even_during_diagnostics(tmp_path, post, monkeypatch):
    monkeypatch.setitem(sys.modules, "config", None)
    monkeypatch.setenv("EZTRAVEL_DATA_DIR", "invalid")
    monkeypatch.setattr(sanitize_util, "get_config", lambda: pytest.fail("config read"))
    post.side_effect = requests.Timeout("hidden")
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["status"] == "error"
    assert "hidden" not in str(row)
    assert sys.modules["config"] is None


@pytest.mark.parametrize(
    "routings,status,price,complete",
    [
        (None, "sold_out", None, True),
        ([{"prices": []}, {}], "error", None, False),
        (
            [{"prices": [{"price": "NT$4,012.13"}, {"price": 5000}]}],
            "price",
            401213,
            True,
        ),
        ([{}, {"prices": [{"price": 20}, {"price": "invalid"}]}], "price", 2000, False),
        ([{"prices": [{"price": 100, "currency": "USD"}]}], "error", None, False),
        ([{"prices": [{"price": "12.345"}]}], "error", None, False),
    ],
)
def test_legacy_parser(tmp_path, post, routings, status, price, complete):
    post.return_value = response(routings)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
        if price is not None:
            amounts = [401213, 500000] if complete else [2000]
            assert row.pop("offers") == [
                {"source": "Ct", "price_minor": value} for value in amounts
            ]
        diagnostic = row.pop("diagnostic")
        assert diagnostic["cached"] is False
        assert diagnostic["http_status"] == 200
        assert diagnostic["duration_ms"] >= 0
        assert row == dict(
            status=status,
            price_minor=price,
            complete=complete,
            verified=False,
            observed_at=NOW,
            requests=1,
        )
    assert post.call_count == 1


@pytest.mark.parametrize(
    "invalid,valid,expected",
    [
        ("12.345", "13.00", 1300),
        ("12.345", "11.00", 1100),
        ("12.340000000000000001", "13.00", 1300),
        ('"NT$12.340000000000000001"', '"TWD 13.00"', 1300),
        ("92233720368547758.08", "92233720368547758.07", 2**63 - 1),
    ],
)
def test_validate_each_detail_price_before_minimum(
    tmp_path, post, invalid, valid, expected
):
    body = (
        '{"head":{"code":0},"data":{"routings":[{"prices":['
        f'{{"price":{invalid}}},{{"price":{valid}}}'
        "]}]}}"
    )
    post.return_value.json.side_effect = lambda **kwargs: json.loads(body, **kwargs)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    assert row["status"] == "price"
    assert row["price_minor"] == expected
    assert row["complete"] is False


def test_legacy_detail_keeps_float_prices(post):
    post.return_value = response([{"prices": [{"price": 12.345}, {"price": 13.00}]}])
    result = scraper.query_detail(DAY, "Ct", origin="SPK", destination="TPE")
    assert result == (True, 12.345, None)
    assert type(result[1]) is float and not result.causes
    post.return_value.json.assert_called_once_with()


RESEARCH_DAY = date(2027, 3, 31)


def test_member_fare_research_offline_synthetic_verification(monkeypatch):
    """Reproduce the offline check recorded in docs/member-fare-research.md.

    The queued mock is the only transport: an unexpected request fails, and
    requests.adapters.HTTPAdapter.send is blocked and asserted uncalled as a
    safeguard against bypassing requests.post via a Session or adapter.
    """
    replies = []
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        assert replies, "unexpected request: the offline test has no transport"
        return replies.pop(0)

    adapter_send = Mock(side_effect=AssertionError("real network is not available"))
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", adapter_send)

    def assert_last_request(source):
        url, kwargs = calls[-1]
        assert url == "https://flight.eztravel.com.tw/apiv2/flight/list"
        data = kwargs["json"]["data"]
        assert data["fromCityCode"] == "SPK" and data["toCityCode"] == "TPE"
        assert data["outboundDate"] == "31/03/2027"
        assert data["isDirectFlight"] is True
        assert data["resourceType"] == source

    def verified(source, prices, minimum):
        replies.append(response([
            {"isDirectFlight": True, "prices": [{"price": price} for price in prices]},
        ]))
        result = scraper.query_detail(
            RESEARCH_DAY, source, origin="SPK", destination="TPE", direct_only=True,
        )
        assert result == (True, minimum, None)
        assert type(result[1]) is float and not result.causes
        assert_last_request(source)

    verified("Ct", (5000, 4321), 4321)
    verified("EzTravel", (4567, 6000), 4567)

    replies.append(response([{"prices": [{"price": 4321}]}]))
    rejected = scraper.query_detail(
        RESEARCH_DAY, "Ct", origin="SPK", destination="TPE", direct_only=True,
    )
    assert rejected == (False, None, "無法驗證直飛條件")
    assert rejected.causes == frozenset({"routing_structure"})
    assert_last_request("Ct")

    verified("Ct", (4321,), 4321)

    assert len(calls) == 4 and not replies
    adapter_send.assert_not_called()


def test_cache_scope_expiry_and_pacing(tmp_path, post):
    with DetailProvider(tmp_path, allow_live=True) as provider:
        original = provider.fetch(TASK, DAY, "Ct", NOW)
    overlap = TASK.model_copy(update={"name": "B"})
    later = NOW + timedelta(seconds=20)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(overlap, DAY, "Ct", later) == cached(original)
        provider.fetch(overlap, DAY, "EzTravel", later)
        provider.fetch(overlap.model_copy(update={"origin": "NRT"}), DAY, "Ct", later)
        provider.fetch(overlap, DAY, "Ct", NOW + detail.CACHE_TTL)
    payloads = [call.kwargs["json"]["data"] for call in post.call_args_list]
    assert [(p["fromCityCode"], p["resourceType"]) for p in payloads] == [
        ("SPK", "Ct"),
        ("SPK", "EzTravel"),
        ("NRT", "Ct"),
        ("SPK", "Ct"),
    ]
    assert detail.time.sleep.call_count == 3
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 4


def test_reject_redirect(tmp_path, post):
    post.return_value = response(status=302)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(TASK, DAY, "Ct", NOW)["status"] == "error"
    assert post.call_count == 1
    assert post.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "status,retry,block",
    [
        (401, "0", True),
        (403, "5", True),
        (429, "7200", False),
        (503, "bad", False),
        (429, "9999999999", True),
    ],
)
def test_durable_stop(tmp_path, post, status, retry, block):
    path = tmp_path / STATE
    path.write_text('{"notified":{"existing":7}}')
    post.return_value = response(status=status, retry=retry)
    for count in (1, 0):
        with DetailProvider(tmp_path, allow_live=True) as provider:
            with pytest.raises(StopQuery, match="rate_limited") as stop:
                provider.fetch(TASK, DAY, "Ct", NOW)
            assert stop.value.requests == count
            with pytest.raises(StopQuery, match="rate_limited") as stop:
                provider.fetch(TASK, DAY, "EzTravel", NOW)
            assert stop.value.requests == 0
    assert post.call_count == 1
    post.return_value.json.assert_not_called()
    state = json.loads(path.read_text())
    assert state["notified"] == {"existing": 7}
    assert ("request_blocked" in state) is block
    if not block:
        assert state["rate_limit_until"] - state["rate_limit_issued_at"] == (
            7200 if retry == "7200" else 300
        )
        assert state["rate_limit_extended"] is (retry == "7200")
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1


def test_cli_shares_lock_budget_cooldown(tmp_path, post, monkeypatch):
    monkeypatch.setenv("EZTRAVEL_DATA_DIR", str(tmp_path))
    assert scraper._state_path() == str(tmp_path / STATE)
    # The worker records False for a normal (non-extended) cooldown.
    valid = scraper._active_cooldown_state_unverifiable
    state = {
        "rate_limit_until": 400,
        "rate_limit_issued_at": 100,
        "rate_limit_extended": False,
    }
    assert not valid(state, 399)
    assert not valid(state, 401)
    assert valid(dict(state, rate_limit_until=8000), 399)
    ledger = scraper._request_ledger_path()
    monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", 1)
    request_ledger.record_attempt(ledger)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert scraper._acquire_run_lock() == (
            None,
            scraper.EXIT_SKIPPED_ALREADY_RUNNING,
        )
        with pytest.raises(StopQuery, match="budget") as stop:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert stop.value.requests == 0
    (tmp_path / STATE).write_text(json.dumps({"rate_limit_until": time.time() + 300}))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="rate_limited"):
            provider.fetch(TASK, DAY, "Ct", NOW)
    post.assert_not_called()
    monkeypatch.setenv("EZTRAVEL_DATA_DIR", "relative")
    with pytest.raises(scraper.ConfigError, match="EZTRAVEL_DATA_DIR"):
        scraper.load_cli_settings()
    assert scraper.main() == scraper.EXIT_CONFIG_ERROR


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b'{"version":2,"date_local":"2025-01-01","used":0}',
        b'{"version":1,"date_local":"2025-01-01","used":800,"used":0}',
    ],
)
def test_invalid_ledger_blocks_worker_without_reset(tmp_path, post, monkeypatch, raw):
    from backend.store import migrate
    from backend.worker import Worker

    path = tmp_path / request_ledger.LEDGER_FILENAME
    path.write_bytes(raw)
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    worker = Worker(tmp_path, now=lambda: NOW)
    worker.store.create_task(TASK, NOW)
    result = worker.tick()
    assert result["status"] == "failed" and result["error"] == "provider"
    assert result["requests"] == 0 and result["completed"] == 0
    assert path.read_bytes() == raw
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())
    post.assert_not_called()


def test_clock_rollback_ledger_is_provider_not_budget(tmp_path, post, monkeypatch):
    from backend.store import migrate
    from backend.worker import Worker

    # date_local is tomorrow (local), with no history entry for today: usage
    # for today cannot be verified, so this is not a normal budget stop.
    monkeypatch.setattr(request_ledger, "local_today_str", lambda now_ts=None: DAY.isoformat())
    future = (DAY + timedelta(days=1)).isoformat()
    raw = json.dumps(
        {"version": 1, "date_local": future, "used": 0}
    ).encode()
    path = tmp_path / request_ledger.LEDGER_FILENAME
    path.write_bytes(raw)
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    worker = Worker(tmp_path, now=lambda: NOW)
    worker.store.create_task(TASK, NOW)
    result = worker.tick()
    assert result["status"] == "failed" and result["error"] == "provider"
    assert result["requests"] == 0 and result["completed"] == 0
    assert path.read_bytes() == raw
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())
    post.assert_not_called()


def test_cooldown_expiry_and_failed_budget_write(tmp_path, post, monkeypatch):
    path = tmp_path / STATE
    path.write_text(json.dumps({"rate_limit_until": time.time() - 1}))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(TASK, DAY, "Ct", NOW)["status"] == "sold_out"
    monkeypatch.setattr(
        request_ledger, "record_attempt", Mock(side_effect=OSError("hidden"))
    )
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="provider") as stop:
            provider.fetch(TASK, DAY, "EzTravel", NOW)
        assert stop.value.requests == 0
    assert post.call_count == 1


def test_bad_cache_does_not_supply_a_fare(tmp_path, post):
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(TASK, DAY, "Ct", NOW)
    path = tmp_path / ".scraper_state.json.detail"
    cache = json.loads(path.read_text())
    entry = next(iter(cache["entries"].values()))
    entry.update(status="price", price_minor=True, verified=True)
    path.write_text(json.dumps(cache))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="provider"):
            provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 1


@pytest.mark.parametrize("status", [403, 429])
def test_failed_cooldown_write_blocks_worker_and_cli(
    tmp_path, post, monkeypatch, status
):
    path = tmp_path / STATE
    path.write_text('{"notified":{"existing":7}}')
    write = state_util.atomic_write_json

    def fail_cooldown(target, data, **kwargs):
        if Path(target) == path and "rate_limit_until" in data:
            raise OSError("disk full")
        return write(target, data, **kwargs)

    post.return_value = response(status=status)
    with monkeypatch.context() as patch:
        patch.setattr(state_util, "atomic_write_json", fail_cooldown)
        with DetailProvider(tmp_path, allow_live=True) as provider:
            with pytest.raises(StopQuery, match="provider") as exc:
                provider.fetch(TASK, DAY, "Ct", NOW)
            assert exc.value.requests == 1
    assert json.loads(path.read_text()) == {
        "notified": {"existing": 7},
        "request_blocked": "detail_in_flight",
    }
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="rate_limited") as exc:
            provider.fetch(TASK, DAY, "EzTravel", NOW)
        assert exc.value.requests == 0
    monkeypatch.setenv("EZTRAVEL_DATA_DIR", str(tmp_path))
    tomorrow = (datetime.now() + timedelta(days=1)).date().isoformat()
    assert scraper._run_scraper_core(tomorrow, tomorrow) == (
        [],
        scraper.EXIT_RATE_LIMITED_INCOMPLETE,
    )
    assert post.call_count == 1
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1


def test_guard_write_failure_no_attempt(tmp_path, post, monkeypatch):
    monkeypatch.setattr(state_util, "atomic_write_json", Mock(side_effect=OSError()))
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="provider") as exc:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert exc.value.requests == 0
    post.assert_not_called()
    assert not (tmp_path / request_ledger.LEDGER_FILENAME).exists()


def test_interrupted_query_keeps_guard(tmp_path, post):
    post.side_effect = KeyboardInterrupt
    with (
        pytest.raises(KeyboardInterrupt),
        DetailProvider(tmp_path, allow_live=True) as provider,
    ):
        provider.fetch(TASK, DAY, "Ct", NOW)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="rate_limited"):
            provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_count == 1


@pytest.mark.parametrize(
    "state",
    [
        {"rate_limit_until": float("nan")},
        {"rate_limit_until": float("inf")},
        {"rate_limit_issued_at": 1},
        {"rate_limit_extended": True},
        {"rate_limit_until": 1, "rate_limit_extended": False},
        {
            "rate_limit_until": 2,
            "rate_limit_issued_at": 1,
            "rate_limit_extended": "false",
        },
        {"rate_limit_until": 2, "rate_limit_issued_at": 1, "rate_limit_extended": True},
        {"rate_limit_until": 7201, "rate_limit_issued_at": 1},
        {"rate_limit_until": 1, "rate_limit_issued_at": 2},
    ],
)
def test_invalid_cooldown_blocks_requests(tmp_path, post, state):
    from backend.services import _request_status

    (tmp_path / STATE).write_text(json.dumps(state))
    assert _request_status(tmp_path, NOW)["blocked"]
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="rate_limited|provider") as exc:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert exc.value.requests == 0
    post.assert_not_called()


def test_failed_response_cache_write_preserves_guard_after_restart(
    tmp_path, post, monkeypatch
):
    write = state_util.atomic_write_json
    cache_path = tmp_path / ".scraper_state.json.detail"

    def fail_cache(target, data, **kwargs):
        if Path(target) == cache_path:
            raise OSError("disk full")
        return write(target, data, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(state_util, "atomic_write_json", fail_cache)
        with DetailProvider(tmp_path, allow_live=True) as provider:
            with pytest.raises(StopQuery, match="provider") as exc:
                provider.fetch(TASK, DAY, "Ct", NOW)
            assert exc.value.requests == 1
    assert (
        json.loads((tmp_path / STATE).read_text())["request_blocked"]
        == "detail_in_flight"
    )
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="rate_limited") as exc:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert exc.value.requests == 0
    assert post.call_count == 1


@pytest.mark.parametrize("target", ["guard", "ledger"])
def test_directory_sync_failure_blocks_http(tmp_path, post, monkeypatch, target):
    import os
    import stat

    ledger = tmp_path / request_ledger.LEDGER_FILENAME
    sync = os.fsync
    failed = False

    def fail_directory(fd):
        nonlocal failed
        if not failed and stat.S_ISDIR(os.fstat(fd).st_mode):
            if target == "guard" or ledger.exists():
                failed = True
                raise OSError("sync failed")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        with pytest.raises(StopQuery, match="provider") as stop:
            provider.fetch(TASK, DAY, "Ct", NOW)
    assert failed and stop.value.requests == 0
    post.assert_not_called()
    state = json.loads((tmp_path / STATE).read_text())
    if target == "guard":
        assert not ledger.exists()
        assert state["request_blocked"] == "detail_in_flight"
    else:
        assert json.loads(ledger.read_text())["used"] == 1
        assert "request_blocked" not in state


def test_detail_price_is_exact_under_low_precision(tmp_path, post):
    from decimal import localcontext

    post.return_value = response([{"prices": [{"price": "NT$4,012.13"}]}])
    with localcontext(prec=2), DetailProvider(tmp_path, allow_live=True) as provider:
        assert provider.fetch(TASK, DAY, "Ct", NOW)["price_minor"] == 401213


def test_partial_result_survives_broken_output(tmp_path, post, monkeypatch):
    post.return_value = response([{}, {"prices": [{"price": 20}]}])
    output = Mock(side_effect=BrokenPipeError)
    monkeypatch.setattr(scraper, "print", output, raising=False)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK, DAY, "Ct", NOW)
    output.assert_called_once()
    assert row["price_minor"] == 2000 and not row["complete"]
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())


@pytest.mark.parametrize("remaining,expected", [(4, 2), (80, 30)])
def test_timeout_uses_budget_at_post_without_changing_cli(
    tmp_path, post, monkeypatch, remaining, expected
):
    clock = Mock(return_value=0)
    monkeypatch.setattr(detail.time, "monotonic", clock)
    generate = scraper.generate_ids

    def prepare():
        clock.return_value = 100 - remaining
        return generate()

    monkeypatch.setattr(scraper, "generate_ids", prepare)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.deadline = 100
        provider.fetch(TASK, DAY, "Ct", NOW)
    assert post.call_args.kwargs["timeout"] == expected
    scraper.query_detail(DAY, "Ct", origin="SPK", destination="TPE")
    assert post.call_args.kwargs["timeout"] == scraper.API_TIMEOUT == 30


@pytest.mark.parametrize(
    "fare_scope,direct_only",
    [(None, True), ("all", False)],
    ids=["dedicated", "scoped"],
)
def test_route_price_traversal_deadline_without_catalog(
    post, monkeypatch, fare_scope, direct_only,
):
    from v3_tests.test_itinerary import nonstop

    first = dict(sectors=[nonstop()], prices=[{"price": 500}])
    second_route = dict(nonstop(), flightNo="XX1235")
    second = dict(sectors=[second_route], prices=[{"price": 400}])
    post.return_value = response([
        first, second,
    ])
    clock = Mock(side_effect=[0, 0, 0, 1])
    monkeypatch.setattr(scraper.time, "monotonic", clock)

    result = scraper.query_detail(
        DAY, "Ct", origin="BKI", destination="TPE", to_minor=lambda price: int(price * 100),
        direct_only=direct_only, fare_scope=fare_scope, deadline=1, collect_catalog=False,
    )

    assert result.deadline_timed_out
    assert result == (False, None, "工作已逾時")
    assert result.offers is None
    assert clock.call_count == 4


def test_scoped_final_price_crossing_deadline_discards_ranking_without_catalog(post, monkeypatch):
    from v3_tests.test_itinerary import nonstop

    post.return_value = response([dict(sectors=[nonstop()], prices=[{"price": 500}])])
    clock = Mock(return_value=0)
    monkeypatch.setattr(scraper.time, "monotonic", clock)
    checks_before_expiring = []

    def to_minor(price):
        checks_before_expiring.append(clock.call_count)
        clock.return_value = 1
        return int(price * 100)

    result = scraper.query_detail(
        DAY, "Ct", origin="BKI", destination="TPE", to_minor=to_minor,
        fare_scope="all", deadline=1, collect_catalog=False,
    )

    assert len(checks_before_expiring) == 1 and checks_before_expiring[0] >= 2
    assert result.deadline_timed_out
    assert result == (False, None, "工作已逾時")
    assert result.offers is None


@pytest.mark.parametrize(
    "stage,charged",
    [
        ("expired", 0),
        ("pacing", 0),
        ("guard", 0),
        ("ledger", 1),
        ("preparation", 1),
    ],
)
def test_deadline_before_post_stops_and_releases_guard(
    tmp_path, post, monkeypatch, stage, charged
):
    clock = Mock(return_value=90)
    monkeypatch.setattr(detail.time, "monotonic", clock)
    if stage == "expired":
        clock.return_value = 100
    elif stage == "pacing":
        monkeypatch.setattr(detail.time, "time", lambda: 1000)
        (tmp_path / (STATE + ".detail")).write_text('{"last_response_at":1000}')
        detail.time.sleep.side_effect = lambda delay: setattr(
            clock, "return_value", 100
        )
    else:
        module, name = {
            "guard": (detail, "_reserve_request"),
            "ledger": (request_ledger, "record_attempt"),
            "preparation": (scraper, "generate_ids"),
        }[stage]
        original = getattr(module, name)

        def expire(*args, **kwargs):
            result = original(*args, **kwargs)
            clock.return_value = 100
            return result

        monkeypatch.setattr(module, name, expire)

    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.deadline = 100
        with pytest.raises(StopQuery, match="timeout") as stop:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert stop.value.requests == 0
        with pytest.raises(StopQuery, match="timeout") as stopped:
            provider.fetch(TASK, DAY, "EzTravel", NOW)
        assert stopped.value.requests == 0
    post.assert_not_called()
    assert (
        request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == charged
    )
    if stage == "pacing":
        detail.time.sleep.assert_called_once_with(1)
    if stage in ("expired", "pacing"):
        assert not (tmp_path / STATE).exists()
    else:
        assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())


@pytest.mark.parametrize(
    "status,reason", [(200, "timeout"), (502, "timeout"), (429, "rate_limited"), (403, "rate_limited")]
)
def test_late_response_keeps_pacing_or_cooldown(
    tmp_path, post, monkeypatch, status, reason
):
    clock = Mock(return_value=90)
    monkeypatch.setattr(detail.time, "monotonic", clock)

    late = response([{"prices": [{"price": 999}]}], status=status)

    def send(*args, **kwargs):
        clock.return_value = 101
        return late

    post.side_effect = send
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.deadline = 100
        with pytest.raises(StopQuery, match=reason) as stop:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert stop.value.requests == 1
    state = json.loads((tmp_path / STATE).read_text())
    late.json.assert_not_called()
    late.close.assert_called_once()
    if status == 403:
        assert state["request_blocked"] == "http_403"
    elif status == 429:
        assert state["rate_limit_until"] > state["rate_limit_issued_at"]
    else:
        cache = json.loads((tmp_path / (STATE + ".detail")).read_text())
        assert cache["last_response_at"] > 0 and cache["entries"] == {}
    assert post.call_count == 1


def test_deadline_too_short_for_pacing(tmp_path, post, monkeypatch):
    monkeypatch.setattr(detail.time, "time", lambda: 1000)
    monkeypatch.setattr(detail.time, "monotonic", lambda: 0)
    (tmp_path / (STATE + ".detail")).write_text('{"last_response_at":1000}')
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.deadline = 0.5
        with pytest.raises(StopQuery, match="timeout"):
            provider.fetch(TASK, DAY, "Ct", NOW)
    detail.time.sleep.assert_not_called()
    post.assert_not_called()
    assert not (tmp_path / request_ledger.LEDGER_FILENAME).exists()


def test_expired_cache_read_cannot_supply_a_fare(tmp_path, post, monkeypatch):
    post.return_value = response([{"prices": [{"price": 999}]}])
    monkeypatch.setattr(detail.time, "monotonic", lambda: 100)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(TASK, DAY, "Ct", NOW)
        provider.deadline = 100
        with pytest.raises(StopQuery, match="timeout") as stop:
            provider.fetch(TASK, DAY, "Ct", NOW)
    assert stop.value.requests == 0
    post.assert_called_once()


@pytest.mark.parametrize("where", ["post", "json"])
@pytest.mark.parametrize("exc_kind", ["read_timeout", "builtin_timeout", "urllib3_wrapped"])
def test_clamped_timeout_stops_without_caching_error(
    tmp_path, post, monkeypatch, where, exc_kind
):
    import urllib3

    clock = Mock(return_value=100)
    monkeypatch.setattr(detail.time, "monotonic", clock)
    monkeypatch.setattr(scraper.time, "monotonic", clock)

    if exc_kind == "read_timeout":
        exc = requests.ReadTimeout("clamped")
    elif exc_kind == "builtin_timeout":
        exc = TimeoutError("clamped")
    else:
        exc = requests.ConnectionError(urllib3.exceptions.ReadTimeoutError(None, "", "clamped"))

    if where == "post":
        post.side_effect = exc
    else:
        resp = response([{"prices": [{"price": 999}]}])
        resp.json.side_effect = exc
        post.return_value = resp

    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.deadline = 103
        with pytest.raises(StopQuery, match="timeout") as stop:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert stop.value.requests == 1
        with pytest.raises(StopQuery, match="timeout") as subsequent:
            provider.fetch(TASK, DAY, "EzTravel", NOW)
        assert subsequent.value.requests == 0

    assert post.call_args.kwargs["timeout"] == 1.5
    cache = json.loads((tmp_path / (STATE + ".detail")).read_text())
    assert cache["entries"] == {}
    assert cache["last_response_at"] > 0
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    if where == "json":
        post.return_value.close.assert_called_once()


@pytest.mark.parametrize("where", ["post", "json"])
def test_unclamped_read_timeout_records_error(tmp_path, post, monkeypatch, where):
    clock = Mock(return_value=100)
    monkeypatch.setattr(detail.time, "monotonic", clock)
    monkeypatch.setattr(scraper.time, "monotonic", clock)
    if where == "post":
        post.side_effect = requests.ReadTimeout("upstream slow")
    else:
        resp = response([{"prices": [{"price": 999}]}])
        resp.json.side_effect = requests.ReadTimeout("body slow")
        post.return_value = resp

    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.deadline = 180
        row = provider.fetch(TASK, DAY, "Ct", NOW)

    assert post.call_args.kwargs["timeout"] == 30
    assert row["status"] == "error"
    assert row["complete"] is False
    assert row["price_minor"] is None
    assert row["requests"] == 1
    cache = json.loads((tmp_path / (STATE + ".detail")).read_text())
    assert len(cache["entries"]) == 1
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())


def test_body_read_crossing_deadline_discards_price_and_preserves_throttle(
    tmp_path, post, monkeypatch
):
    clock = Mock(return_value=100)
    monkeypatch.setattr(detail.time, "monotonic", clock)
    monkeypatch.setattr(scraper.time, "monotonic", clock)

    resp = response([{"prices": [{"price": 999}]}])

    def slow_json(**kwargs):
        clock.return_value = 181
        return {"head": {"code": 0}, "data": {"routings": [{"prices": [{"price": 999}]}]}}

    resp.json.side_effect = slow_json
    post.return_value = resp

    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.deadline = 180
        with pytest.raises(StopQuery, match="timeout") as stop:
            provider.fetch(TASK, DAY, "Ct", NOW)
        assert stop.value.requests == 1

    cache = json.loads((tmp_path / (STATE + ".detail")).read_text())
    assert cache["entries"] == {}
    assert cache["last_response_at"] > 0
    assert "request_blocked" not in json.loads((tmp_path / STATE).read_text())
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1


@pytest.mark.parametrize("reason", ["rate_limited", "budget"])
def test_worker_preserves_late_stop_reason(tmp_path, post, monkeypatch, reason):
    from backend.store import migrate
    from backend.worker import Worker

    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    worker = Worker(tmp_path, now=lambda: NOW, timeout=10)
    worker.store.create_task(TASK, NOW)
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(time, "monotonic", clock)

    def late_stop(*args, **kwargs):
        clock.return_value = 111.0
        if reason == "budget":
            raise request_ledger.BudgetExhausted(800, 800)
        return response(status=429)

    if reason == "budget":
        monkeypatch.setattr(request_ledger, "record_attempt", late_stop)
    else:
        post.side_effect = late_stop
    result = worker.tick()
    assert result["status"] == "failed" and result["error"] == reason
    assert result["requests"] == post.call_count == int(reason == "rate_limited")


def test_symlink_parent_cannot_split_state_ledger_and_sync(tmp_path, monkeypatch, post):
    import os
    import stat
    from backend.worker import Worker

    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir(mode=0o700)
    b.mkdir(mode=0o700)
    (b / "sub").mkdir()
    (a / "current").symlink_to(b / "sub")
    root = a / "current" / ".."
    with pytest.raises(ValueError, match="data directory"):
        Worker(root)
    with pytest.raises(StopQuery, match="config"):
        DetailProvider(root, allow_live=True)
    post.assert_not_called()

    # Direct state utilities may also be used outside CLI and Worker.
    path = root / STATE
    synced = []
    sync = os.fsync

    def observe(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(os.path.samestat(os.fstat(fd), b.stat()))
        sync(fd)

    monkeypatch.setattr(os, "fsync", observe)
    state_util.atomic_write_json(path, {}, require_dir_sync=True)
    ledger = request_ledger.ledger_path_for_state_file(path)
    request_ledger.record_attempt(ledger)
    assert synced == [True, True]
    assert (b / STATE).is_file()
    assert request_ledger.read_used(b / request_ledger.LEDGER_FILENAME) == 1
    assert not (a / request_ledger.LEDGER_FILENAME).exists()


@pytest.mark.parametrize("threshold", [0, 1])
def test_ledger_failure_after_first_price_uses_partial_warning_policy(
    tmp_path, post, monkeypatch, threshold
):
    from backend.store import migrate
    from backend.worker import Worker

    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.delenv("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", raising=False)
    if threshold:
        monkeypatch.setenv("EZTRAVEL_PARTIAL_WARNING_THRESHOLD", str(threshold))
    channels = Mock()
    channels.enabled.return_value = []
    worker = Worker(tmp_path, now=lambda: NOW, channels=channels)
    worker.store.create_task(TASK, NOW)
    ledger = tmp_path / request_ledger.LEDGER_FILENAME

    def first_price(*args, **kwargs):
        ledger.write_bytes(b"broken")
        return response([{"prices": [{"price": 20}]}])

    post.side_effect = first_price
    result = worker.tick()
    assert result["status"] == "partial" and result["error"] == "provider"
    assert result["requests"] == result["completed"] == post.call_count == 1
    assert ledger.read_bytes() == b"broken"
    channels.warn_failure.assert_not_called()
    assert channels.warn_partial.call_count == threshold


def test_direct_winning_flight_and_cache_partition(tmp_path, post):
    direct = TASK.model_copy(update={"direct_only": True})
    post.return_value = response([
        {"isDirectFlight": False, "prices": [{"price": 500}]},
        {"stopCount": 0, "flightNo": "AB123", "prices": [{"price": 2200}]},
        {"isDirectFlight": True, "segments": [{
            "airlineCode": "AK", "flightNo": "AK123",
            "departureTime": "2030-01-01T08:15:00+08:00",
            "arrivalTime": "2030-01-01T10:30",
            "private": "not stored",
        }], "prices": [{"price": 2100}, {"price": 1900}]},
    ])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        any_fare = provider.fetch(TASK, DAY, "Ct", NOW)
        fare = provider.fetch(direct, DAY, "Ct", NOW)
        assert any_fare["price_minor"] == 50000
        assert "flight" not in any_fare
        assert fare["complete"] and fare["price_minor"] == 190000
        assert fare["flight"] == {
            "airline": "AK", "flight_number": "AK123",
            "departure": "2030-01-01T08:15:00+08:00", "arrival": "2030-01-01T10:30:00",
        }
        assert provider.fetch(direct, DAY, "Ct", NOW) == cached(fare)
        assert provider.fetch(TASK, DAY, "Ct", NOW) == cached(any_fare)
    assert [call.kwargs["json"]["data"]["isDirectFlight"] for call in post.call_args_list] == [False, True]


@pytest.mark.parametrize("fields", [
    {}, {"isDirectFlight": "true"}, {"stopCount": False}, {"stopCount": -1},
    {"isDirectFlight": True, "stopCount": 1},
    {"isDirectFlight": False, "stopCount": 0},
    {"isDirectFlight": True, "segments": [{}, {}]},
    {"isDirectFlight": True, "segments": [{"stopCount": 2}]},
    {"isDirectFlight": True, "segments": None},
    {"segments": [{}]}, {"isDirectFlight": False}, {"stopCount": 1},
])
def test_unconfirmed_direct_not_price_or_sold_out(tmp_path, post, fields):
    post.return_value = response([dict(fields, prices=[{"price": 500}])])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"direct_only": True}), DAY, "Ct", NOW)
    assert row["status"] == "error" and row["price_minor"] is None
    assert not row["complete"]


def test_flight_metadata_omits_invalid_and_never_borrows_from_other_fare(tmp_path, post):
    post.return_value = response([
        {"stopCount": 0, "airlineCode": "AK", "prices": [{"price": 7000}]},
        {"stopCount": 0, "airlineCode": "A\nK", "flightNo": "9"*500,
         "arrivalTime": "2030-02-30T12:45", "departureTime": "hidden",
         "prices": [{"price": 5000}]},
    ])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"direct_only": True}), DAY, "Ct", NOW)
    assert row["complete"] and row["price_minor"] == 500000
    assert "flight" not in row


def sector(**updates):
    return {
        "departureCityCode": TASK.origin, "arrivalCityCode": TASK.destination,
        "departureDate": DAY.isoformat(), "transitType": 0, "transferStayMinutes": 0,
        "stopList": [], "airlineCode": "XX", "flightNo": "XX1234",
        "goTime": "2030-01-01 19:10:00", "toTime": "2030-01-01 22:45:00",
        **updates,
    }


def test_direct_sector_low_and_labels(tmp_path, post):
    post.return_value = response([
        {"sectors": [sector(), sector()], "prices": [{"price": 1}]},
        {"sectors": [sector(stopList=[{}])], "prices": [{"price": 2}]},
        {"sectors": [sector(transferStayMinutes=20)], "prices": [{"price": 3}]},
        {"sectors": [sector(transitType=1)], "prices": [{"price": 4}]},
        {"departureDate": "1月1日", "sectors": [sector()], "prices": [{"price": 2000}]},
    ])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"direct_only": True}), DAY, "Ct", NOW)
    assert row["complete"] and row["price_minor"] == 200000
    assert row["flight"] == {
        "airline": "XX", "flight_number": "XX1234",
        "departure": "2030-01-01T19:10:00", "arrival": "2030-01-01T22:45:00",
    }


@pytest.mark.parametrize("fields", [
    {"departureCityCode": "XYZ"}, {"arrivalCityCode": "XYZ"},
    {"departureDate": "2030-01-02"}, {"goTime": "2030-01-02 19:10:00"},
    {"transitType": False}, {"stopList": None}, {"transferStayMinutes": "0"},
    {"stopCount": 1}, {"isDirectFlight": False},
])
def test_invalid_or_contradictory_sector(tmp_path, post, fields):
    post.return_value = response([
        {"sectors": [sector(**fields)], "prices": [{"price": 500}]},
        {"departureDate": "1月1日", "sectors": [sector()], "prices": [{"price": 2000}]},
    ])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"direct_only": True}), DAY, "Ct", NOW)
    assert row["status"] == "error" and row["price_minor"] is None
    assert not row["complete"]

def test_direct_header_date_mismatch(tmp_path, post):
    post.return_value = response([
        {"departureDate": "1月2日", "sectors": [sector()], "prices": [{"price": 1000}]},
    ])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"direct_only": True}), DAY, "Ct", NOW)
    assert row["status"] == "error" and not row["complete"]


@pytest.mark.parametrize("segment", [True, False])
@pytest.mark.parametrize("local_day", ["2030-01-01", "2030-01-02"])
def test_direct_fallback_departure_uses_local_day(tmp_path, post, segment, local_day):
    # Converting the departure to UTC would move it to the previous day.
    flight = {
        "flightNo": "XX100",
        "departureTime": f"{local_day}T00:30:00+08:00",
        "arrivalTime": "2030-01-02T01:30:00+08:00",
    }
    route = {"segments": [flight]} if segment else flight
    post.return_value = response([
        {"stopCount": 0, "flightNo": "XX200", "prices": [{"price": 2000}]},
        dict(route, isDirectFlight=True, prices=[{"price": 500}]),
    ])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(TASK.model_copy(update={"direct_only": True}), DAY, "Ct", NOW)
    if local_day == DAY.isoformat():
        assert row["complete"] and row["price_minor"] == 50000
        assert row["flight"]["flight_number"] == "XX100"
        assert row["flight"]["arrival"] == flight["arrivalTime"]
    else:
        assert row["status"] == "error" and row["price_minor"] is None
        assert not row["complete"] and "flight" not in row


@pytest.mark.parametrize("priced", [True, False])
def test_cache_ignores_unusable_flight_labels_and_continues(tmp_path, post, priced):
    if priced:
        post.return_value = response([{"prices": [{"price": 500}]}])
    with DetailProvider(tmp_path, allow_live=True) as provider:
        original = provider.fetch(TASK, DAY, "Ct", NOW)
        path = tmp_path / ".scraper_state.json.detail"
        cache = json.loads(path.read_text())
        entry = next(iter(cache["entries"].values()))
        entry["flight"] = {"flight_number": "XX\n100" if priced else "XX100"}
        path.write_text(json.dumps(cache))
        assert provider.fetch(TASK, DAY, "Ct", NOW) == cached(original)
        assert post.call_count == 1
        provider.fetch(TASK, DAY + timedelta(days=1), "Ct", NOW)
        assert post.call_count == 2


def test_reentered_provider_does_not_hold_old_run_budget(tmp_path, post, monkeypatch):
    monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", 1)
    provider = DetailProvider(tmp_path, allow_live=True)
    with provider:
        provider.remaining_pairs = 1  # An interrupted run still had a list to fetch.
    with provider:
        provider.prepare_conditions(TASK)
        provider.post_matched("prices", {})
    assert post.call_count == 1
