"""Supplementary lookups use the same live guards, pacing and durable budget."""

import json
from unittest.mock import Mock

import pytest
import requests

from backend import detail
from backend.detail import DetailProvider, StopQuery
import request_ledger
from v3_tests.test_detail import DAY, NOW, STATE, TASK, response
from v3_tests.test_catalog_worker import worker as worker, http as http


def reply(content=b'{"head":{"code":0},"data":[{}]}', status=200):
    return Mock(
        status_code=status, headers={"Retry-After": "50"},
        iter_content=Mock(return_value=[content]),
    )


@pytest.fixture
def active(tmp_path, monkeypatch):
    post = Mock(return_value=response())
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(detail.time, "sleep", Mock())
    with DetailProvider(tmp_path, allow_live=True) as provider:
        provider.fetch(TASK, DAY, "Ct", NOW)
        post.reset_mock()
        yield provider, post


def test_pacing_headers_budget_and_ephemeral_data(active, tmp_path, capsys):
    provider, post = active
    post.side_effect = [reply(), reply(b'{"head":{"code":0},"data":null}')]
    assert provider.post("prices", {"dummy": "private-marker"}) == [{}]
    assert provider.post("penalties", {}) is None
    assert detail.time.sleep.call_count == 2
    assert provider.extra_requests == 2
    assert json.loads((tmp_path / request_ledger.LEDGER_FILENAME).read_text())["used"] == 3
    ids = set()
    for call, endpoint in zip(post.call_args_list, ("prices", "penalties")):
        assert call.args == ("https://flight.eztravel.com.tw/apiv2/flight/" + endpoint,)
        args = call.kwargs
        assert args["stream"] and not args["allow_redirects"]
        assert 0 < args["timeout"] <= detail.scraper.API_TIMEOUT
        head, headers = args["json"]["head"], args["headers"]
        assert head["appid"] == headers["appid"] == "10101"
        assert head["clientID"] == headers["clientid"]
        assert head["transactionID"] == headers["transactionid"]
        ids.add(head["transactionID"])
    assert len(ids) == 2
    for path in tmp_path.iterdir():
        assert b"private-marker" not in path.read_bytes()
    assert "private-marker" not in str(capsys.readouterr())


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_stop_before_body_and_survives_restart(active, tmp_path, status):
    provider, post = active
    res = reply(status=status)
    post.return_value = res
    with pytest.raises(StopQuery, match="rate_limited") as exc:
        provider.post("prices", {})
    assert exc.value.requests == provider.extra_requests == 1
    res.iter_content.assert_not_called()
    res.close.assert_called_once()
    with pytest.raises(StopQuery, match="rate_limited"):
        provider.post("penalties", {})
    with pytest.raises(StopQuery, match="rate_limited"):
        detail._check_cooldown(json.loads((tmp_path / STATE).read_text()))
    assert post.call_count == 1


def test_failed_requests_and_size_cap_are_optional(active, monkeypatch):
    provider, post = active
    monkeypatch.setattr(detail, "MAX_CONDITION_BYTES", 40)
    redirected = reply(status=302)
    post.side_effect = [
        reply(b'{"head":{"code":0},"data":[{}]}' + b' ' * 50),
        requests.Timeout("sensitive"), reply(b'invalid'), redirected,
        reply(b'{"head":{"code":false},"data":[{}]}'),
        reply(b'{"head":{"code":1,"code":0},"data":{}}'),
        reply(b'{"head":{"code":0},"data":[NaN]}'), reply(),
    ]
    for _ in range(7):
        assert provider.post("prices", {}) is None
    assert provider.post("penalties", {}) == [{}]
    redirected.iter_content.assert_not_called()
    assert provider.extra_requests == 8


def test_budget_preflight_and_endpoint_scope(active, monkeypatch):
    provider, post = active
    with pytest.raises(StopQuery, match="config"):
        provider.post("https://other.invalid", {})
    monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", 1)
    with pytest.raises(StopQuery, match="budget"):
        provider.post("prices", {})
    assert provider.extra_requests == 0
    post.assert_not_called()


def test_deadline_after_response(active):
    provider, post = active
    def late(*args, **kwargs):
        provider.deadline = 0
        return reply()
    post.side_effect = late
    with pytest.raises(StopQuery, match="timeout"):
        provider.post("prices", {})
    assert provider.extra_requests == 1
    assert "request_blocked" not in json.loads(provider._state.read_text())


def test_post_requires_lock_and_live_context(tmp_path):
    provider = DetailProvider(tmp_path)
    with pytest.raises(StopQuery, match="provider"):
        provider.post("prices", {})
    with provider, pytest.raises(StopQuery, match="config"):
        provider.post("prices", {})


def test_invalid_decimal_does_not_strand_guard(active):
    provider, post = active
    post.side_effect = [reply(b'{"data":1e99999999999999999999999}'), reply()]
    assert provider.post("prices", {}) is None
    assert "request_blocked" not in json.loads(provider._state.read_text())
    assert provider.post("prices", {}) == [{}]


@pytest.mark.parametrize("stage", ["reserve", "prepare"])
@pytest.mark.parametrize("endpoint", ["list", "prices"])
def test_cancel_guard_and_post_checkpoints(active, monkeypatch, stage, endpoint):
    provider, post = active
    module, name = (
        (detail, "_reserve_request") if stage == "reserve" else (detail.scraper, "generate_ids")
    )
    original = getattr(module, name)

    def cancel(*args, **kwargs):
        value = original(*args, **kwargs)
        provider.cancelled = lambda: True
        return value

    monkeypatch.setattr(module, name, cancel)
    with pytest.raises(StopQuery, match="cancelled") as stop:
        if endpoint == "list":
            provider.fetch(TASK, DAY, "EzTravel", NOW)
        else:
            provider.post(endpoint, {})
    assert stop.value.requests == provider.extra_requests == 0
    post.assert_not_called()
    assert "request_blocked" not in json.loads(provider._state.read_text())
    # Never refund a durable charge made before cancellation.
    assert request_ledger.read_used(provider._ledger) == 1 + int(stage == "prepare")


@pytest.mark.parametrize("failure", ["prepare", "unexpected", "clamped_timeout"])
def test_recoverable_errors_release_guard_and_keep_pacing(active, monkeypatch, failure):
    provider, post = active
    if failure == "prepare":
        monkeypatch.setattr(detail.scraper, "generate_ids", Mock(side_effect=RuntimeError()))
    elif failure == "unexpected":
        post.side_effect = RuntimeError("private-marker")
    else:
        provider.deadline = detail.time.monotonic() + 10
        post.side_effect = requests.ReadTimeout()
    reason = "timeout" if failure == "clamped_timeout" else "provider"
    before = detail.time.time()
    with pytest.raises(StopQuery, match=reason) as stop:
        provider.post("prices", {})
    assert post.call_count == stop.value.requests == provider.extra_requests == int(failure != "prepare")
    assert "request_blocked" not in json.loads(provider._state.read_text())
    if post.called:
        assert json.loads(provider._cache.read_text())["last_response_at"] >= before


def test_supplementary_pacing_write_failure_stays_blocked(active, monkeypatch):
    provider, post = active
    write = detail.state_util.atomic_write_json

    def fail_cache(target, data, **kwargs):
        if target == provider._cache:
            raise OSError("disk full")
        return write(target, data, **kwargs)

    monkeypatch.setattr(detail.state_util, "atomic_write_json", fail_cache)
    post.return_value = reply()
    with pytest.raises(StopQuery, match="provider") as stop:
        provider.post("prices", {})
    assert stop.value.requests == provider.extra_requests == 1
    assert json.loads(provider._state.read_text())["request_blocked"] == "detail_in_flight"


def test_matched_post_separates_null_from_http_failure(active):
    from backend.fare_matching import REQUEST_FAILED

    provider, post = active
    post.side_effect = [reply(b'{"head":{"code":0},"data":null}'), reply(status=500), reply(b'invalid')]
    assert provider.post_matched("penalties", {}) is None
    assert provider.post_matched("penalties", {}) is REQUEST_FAILED
    assert provider.post_matched("prices", {}) is REQUEST_FAILED


def test_short_stream_reads_respect_supplement_deadline(active):
    provider, post = active
    response = requests.Response()
    response.status_code = 200
    response.raw = Mock()
    post.return_value = response

    def trickle(*args, **kwargs):
        provider.deadline = 0
        return b"{"

    response.raw.read1.side_effect = trickle
    with pytest.raises(StopQuery, match="timeout"):
        provider.post_matched("prices", {})
    response.raw.read1.assert_called_once()
    response.raw.close.assert_called_once()
    assert provider.extra_requests == 1
    assert "request_blocked" not in json.loads(provider._state.read_text())


@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("oversized_first", [False, True])
def test_oversized_prices_block_prior_and_future_matches(worker, http, monkeypatch, oversized_first, catalog):
    from v3_tests.test_catalog_worker import run, task
    from v3_tests.test_fare_matching import expanded, offer
    from v3_tests.test_itinerary import nonstop
    from v3_tests.test_worker_expansion import reply as prices_reply

    worker.collect_catalog = catalog
    monkeypatch.setattr(detail, "MAX_CONDITION_BYTES", 1024)
    key = task(worker, enrichment="always", direct_only=True)
    a, b = offer(100), offer(150)
    listing = response([
        dict(sectors=[dict(nonstop(), flightNo="XX1111")], prices=[a]),
        dict(sectors=[nonstop()], prices=[b]),
    ])
    # The conflicting ID is inside a body the provider must never finish reading.
    collision = b if oversized_first else a
    oversized = prices_reply([dict(expanded(collision), padding="x" * 1024)])
    normal = prices_reply([expanded(collision, "成人20KG")])
    http.side_effect = [
        listing, *([oversized, normal, prices_reply(None)] if oversized_first
                   else [normal, prices_reply(None), oversized]),
    ]
    run(worker, key)
    saved, = worker.store.list_prices(key)
    assert [o["price_minor"] for o in saved["offers"]] == [10000, 15000]
    assert all("baggage_kg" not in o and "refundable" not in o for o in saved["offers"])
    assert http.call_count == (2 if oversized_first else 4)
    oversized.close.assert_called_once()


def test_rejected_prices_marker_is_per_exchange(active, monkeypatch):
    from backend.fare_matching import REQUEST_FAILED

    provider, post = active
    monkeypatch.setattr(detail, "MAX_CONDITION_BYTES", 40)
    post.side_effect = [reply(b"x" * 41), reply(), reply(b"x" * 41), reply(status=502)]
    assert provider.post_matched("prices", {}) is detail.OVERSIZED_PRICES
    assert provider.post_matched("prices", {}) == [{}]
    assert provider.post_matched("penalties", {}) is REQUEST_FAILED
    assert provider.post_matched("prices", {}) is REQUEST_FAILED


@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("oversized", [False, True])
def test_timeout_after_prices_body_still_revokes_conflicting_terms(worker, http, monkeypatch, catalog, oversized):
    from v3_tests.test_catalog_worker import run, task
    from v3_tests.test_fare_matching import expanded, offer
    from v3_tests.test_itinerary import nonstop
    from v3_tests.test_worker_expansion import reply as prices_reply

    worker.collect_catalog = catalog
    monkeypatch.setattr(detail, "MAX_CONDITION_BYTES", 1024)
    finish = DetailProvider._finish_attempt

    def expire_after_body(provider, cache):
        finish(provider, cache)
        if http.call_count == 4:
            provider.deadline = 0

    monkeypatch.setattr(DetailProvider, "_finish_attempt", expire_after_body)
    key = task(worker, enrichment="always", direct_only=True)
    a, b = offer(100), offer(150)
    http.side_effect = [
        response([
            dict(sectors=[dict(nonstop(), flightNo="XX1111")], prices=[a]),
            dict(sectors=[nonstop()], prices=[b]),
        ]),
        prices_reply([expanded(a, "成人20KG")]), prices_reply(None),
        prices_reply([dict(expanded(a), padding="x" * (1024 if oversized else 0))]),
    ]
    run(worker, key)
    saved, = worker.store.list_prices(key)
    assert saved["price_minor"] == 10000
    assert "baggage_kg" not in saved["offers"][0]
    assert "refundable" not in saved["offers"][0]
    assert http.call_count == 4


@pytest.mark.parametrize("status", [401, 403, 429, 503])
@pytest.mark.parametrize("endpoint,data,source", [
    ("penalties", {"resourceType": "Ct"}, "Ct"),
    ("penalties", {"resourceType": "EzTravel"}, "EzTravel"),
    ("penalties", {"resourceType": "ct"}, None),
    ("penalties", {"resourceType": ["Ct"]}, None),
    ("penalties", {}, None),
    ("prices", {"ctripToken": "private-marker"}, "Ct"),
    ("prices", {"eztravelToken": "private-marker"}, "EzTravel"),
    ("prices", {"ctripToken": "a", "eztravelToken": "b"}, None),
    ("prices", {}, None),
    ("prices", {"ctripToken": None}, None),
    ("prices", {"eztravelToken": ""}, None),
    ("prices", {"ctripToken": ["private-marker"]}, None),
    ("prices", {"ctripToken": "with whitespace"}, None),
])
def test_http_refusal_preserves_only_proven_condition_source(active, tmp_path, capsys, status, endpoint, data, source):
    provider, post = active
    res = reply(status=status)
    post.return_value = res
    with pytest.raises(StopQuery) as stopped:
        provider.post(endpoint, data)
    stop = stopped.value
    assert (stop.reason, stop.detail, stop.origin, stop.requests) == (
        "rate_limited", f"http_{status}", "response", 1,
    )
    assert json.loads(provider._state.read_text())["detail_stop"]["source"] == source
    assert stop.source == source
    assert provider.extra_requests == post.call_count == 1
    res.iter_content.assert_not_called()
    res.close.assert_called_once()
    with pytest.raises(StopQuery):
        provider.post(endpoint, data)
    assert post.call_count == 1
    assert "private-marker" not in repr(vars(stop))
    assert "private-marker" not in str(capsys.readouterr())
    for path in tmp_path.iterdir():
        if path.is_file():
            assert b"private-marker" not in path.read_bytes()


def test_condition_local_guard_has_no_inferred_source(active):
    provider, post = active
    detail.state_util.atomic_write_json(provider._state, {"request_blocked": "http_403"})
    with pytest.raises(StopQuery) as stopped:
        provider.post("prices", {"ctripToken": "private-marker"})
    assert stopped.value.origin == "local_guard"
    assert stopped.value.source is None
    assert stopped.value.requests == 0
    post.assert_not_called()


def test_condition_failed_cooldown_write_keeps_guard(active, monkeypatch, tmp_path, capsys):
    provider, post = active
    post.return_value = reply(status=429)
    monkeypatch.setattr(detail, "_save_cooldown", Mock(side_effect=OSError("private-marker")))
    with pytest.raises(StopQuery) as stopped:
        provider.post("penalties", {"resourceType": "Ct", "remarkid": "private-marker"})
    stop = stopped.value
    assert (stop.reason, stop.detail, stop.origin, stop.requests, stop.source) == (
        "provider", "http_429", "response", 1, "Ct",
    )
    assert json.loads(provider._state.read_text())["request_blocked"] == "detail_in_flight"
    assert post.call_count == 1
    with pytest.raises(StopQuery) as blocked:
        detail._check_cooldown(json.loads(provider._state.read_text()))
    assert blocked.value.origin == "local_guard" and blocked.value.source is None
    assert "private-marker" not in repr(vars(stop))
    assert "private-marker" not in str(capsys.readouterr())
    for path in tmp_path.iterdir():
        if path.is_file():
            assert b"private-marker" not in path.read_bytes()
