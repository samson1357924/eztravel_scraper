"""One volatile prices identity space, including rejected replies and flat routes."""
import json
from unittest.mock import Mock

import pytest

from backend import expansion, expansion_jobs as jobs
from backend.expansion import Expansion
from v3_tests.test_catalog_store import stored
from v3_tests.test_catalog_worker import worker as worker, http as http, run, task
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_expansion import capture
from v3_tests.test_fare_matching import expanded, offer, route
from v3_tests.test_itinerary import nonstop, via
from v3_tests.test_worker_expansion import reply


@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("position", [0, 500, "bytes", "unscannable", "invalid"])
def test_rejected_prices_block_future_identity(monkeypatch, prior, position):
    cache = Expansion()
    a, b, c = offer(100), offer(120), offer(150)
    first, = capture(cache, "Ct", a)
    second, = capture(cache, "Ct", b, sectors=via())
    other, = capture(cache, "Ct", c, sectors=[dict(nonstop(), flightNo="XX2345")])
    if prior:
        assert cache.detail(other, Mock(return_value=[expanded(c)]), penalties=False)
    if position == "bytes":
        rejected = [dict(expanded(b), padding="x" * expansion.MAX_BYTES)]
    elif position == "unscannable":
        monkeypatch.setattr(expansion, "_MAX_SCAN_ITEMS", 500)
        rejected = [{}] * 500 + [expanded(b)]
    elif position == "invalid":
        rejected = {"unexpected": [expanded(b)]}
    else:
        rejected = [{"remarkId": f"filler-{i}"} for i in range(501)]
        rejected[position] = expanded(b)
    post = Mock(side_effect=[rejected, [expanded(b, "成人20KG")], None])
    assert cache.expand(first, post)["status"] == "failed"
    assert cache.detail(second, post) is None
    if position in (0, 500, "bytes"):
        assert cache.expand(second, post)["candidates"][0]["status"] == "ambiguous"
        assert post.call_count == 2
    else:
        assert post.call_count == 1
    assert not any(call.args[0] == "penalties" for call in post.call_args_list)
    assert cache.retained_bytes <= expansion.MAX_BYTES
    if prior:
        assert cache.revoked == (position in ("unscannable", "invalid"))
    cache.clear()
    fresh, = capture(cache, "Ct", b)
    assert cache.detail(fresh, Mock(return_value=[expanded(b)]), penalties=False)


def flat_route(item):
    return dict(route("AB1", item), departureTime=f"{DAY}T14:00", arrivalTime=f"{DAY}T16:00",
                departureAirportCode="BKI", arrivalAirportCode="TPE")


@pytest.mark.parametrize("policy", ["always", "manual", "never"])
@pytest.mark.parametrize("collision", [None, "sector", "flat"])
def test_mixed_identity_before_final_projection(worker, http, tmp_path, policy, collision):
    key = task(worker, enrichment=policy, direct_only=True, notify_baggage=policy == "never")
    a, b = offer(100), offer(150)
    sector = [expanded(b, "成人20KG")]
    flat = [expanded(a)]
    if collision == "sector":
        flat.append(expanded(b))
    elif collision == "flat":
        sector.append(expanded(a))
    answers = [response([flat_route(a), dict(sectors=[nonstop()], prices=[b])]), reply(sector)]
    if policy != "never":
        answers.append(reply(None))
    answers.append(reply(flat))
    if policy != "never" and collision != "flat":
        answers.append(reply(None))
    http.side_effect = answers
    rid = run(worker, key)["id"]
    if policy == "manual":
        args = (tmp_path, key, rid, DAY.isoformat(), 1, "Ct", 1, 0, NOW)
        jobs.enqueue(*args)
        job = jobs.claim(tmp_path, NOW)
        # A flat row makes public catalog coverage partial. Simulate an
        # earlier completed page without relaxing the full-catalog API gate.
        cache = worker._expansions._days[key, rid, 1, DAY]
        projection = json.loads(stored(worker.store)[1][1]["payload"])
        page = cache.expand(projection, Mock(side_effect=[sector, None]))
        http.side_effect = answers[3:]
        assert page["quotes"][0]["status"] == "verified"
        jobs.finish(tmp_path, job, "complete", 2, NOW, page)
        worker.supplement(key, rid, DAY, version=1)
        assert (jobs.lookup(*args)["result"] is None) == (collision == "sector")
    elif policy == "never":
        worker.supplement(key, rid, DAY, guard=lambda: True)
    flat_saved, sector_saved = worker.store.list_prices(key)[0]["offers"]
    if collision == "sector":
        assert sector_saved["condition_status"] == "unmatched"
        assert not {"checked_baggage", "baggage_kg", "refundable"} & sector_saved.keys()
    else:
        assert sector_saved["baggage_kg"] == 20
    if collision == "flat":
        assert flat_saved["condition_status"] == "unmatched"
        assert not {"checked_baggage", "refundable"} & flat_saved.keys()
    else:
        assert flat_saved["checked_baggage"] is False
    assert http.call_count == len(answers) - (2 if policy == "manual" else 0)


@pytest.mark.parametrize("collision", ["stored", "extra"])
def test_legacy_prices_precede_explicit_sector_expansion(worker, http, collision):
    key = task(worker, enrichment="always", direct_only=True)
    a, b, c, d = (offer(n) for n in (100, 110, 120, 150))
    listing = flat_route(a)
    listing["prices"] = [a, b, c]
    prices = [expanded(a), expanded(b), expanded(c)]
    sector = [expanded(d)]
    if collision == "stored":
        sector.append(expanded(a))
    else:
        prices.append(expanded(d))
    http.side_effect = [response([listing, dict(sectors=[nonstop()], prices=[d])]), reply(prices),
                        reply(None), reply(None), reply(None)]
    rid = run(worker, key)["id"]
    assert worker.store.list_prices(key)[0]["offers"][0]["checked_baggage"] is False
    cache = worker._expansions._days[key, rid, 1, DAY]
    projection = json.loads(stored(worker.store)[1][3]["payload"])
    post = Mock(side_effect=[sector, None])
    page = cache.expand(projection, post)
    worker._finish_expansion(cache, key, rid, DAY, 1, post.call_count)
    assert post.call_count == (2 if collision == "stored" else 1)
    assert page["quotes"][0]["status"] == ("verified" if collision == "stored" else "ambiguous")
    saved = worker.store.list_prices(key)[0]["offers"]
    assert ("checked_baggage" in saved[0]) == (collision != "stored")
    assert saved[1]["checked_baggage"] is False
    assert http.call_count == 5


def test_rejected_identity_storage_exhaustion_blocks_all_joins(monkeypatch):
    cache = Expansion()
    a, b, c = offer(100), offer(120), offer(150)
    first, = capture(cache, "Ct", a)
    second, = capture(cache, "Ct", b, sectors=via())
    third, = capture(cache, "Ct", c, sectors=[dict(nonstop(), flightNo="XX2345")])
    post = Mock(side_effect=[[expanded(a)], [{"remarkId": str(n)} for n in range(501)]])
    assert cache.detail(first, post, penalties=False)
    monkeypatch.setattr(expansion, "MAX_BYTES", cache.retained_bytes + 300)
    assert cache.expand(second, post)["status"] == "failed"
    assert cache.detail(first, post) is cache.detail(third, post) is None
    assert cache.revoked and cache.retained_bytes <= expansion.MAX_BYTES
    assert post.call_count == 2


def test_oversized_prices_revoke_persisted_matching_offer_and_page(worker, http, tmp_path):
    key = task(worker, enrichment="always", direct_only=True)
    a, b, c, d = (offer(n) for n in (100, 110, 120, 150))
    first = dict(sectors=[nonstop()], prices=[a, b, c])
    second = dict(sectors=[dict(nonstop(), flightNo="XX2345")], prices=[d])
    http.side_effect = [
        response([first, second]), reply([expanded(a), expanded(b), expanded(c)]),
        reply(None), reply(None), reply(None), reply([{}] * 500 + [expanded(a)]),
    ]
    rid = run(worker, key)["id"]
    args = (tmp_path, key, rid, DAY.isoformat(), 1, "Ct", 0, 0, NOW)
    jobs.enqueue(*args)
    job = jobs.claim(tmp_path, NOW)
    page, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0)
    assert page["quotes"][0]["status"] == "verified"
    jobs.finish(tmp_path, job, "complete", count, NOW, page)
    assert worker.store.list_prices(key)[0]["offers"][0]["checked_baggage"] is False
    rejected, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=3)
    assert rejected["status"] == "failed" and count == 1
    saved = worker.store.list_prices(key)[0]["offers"]
    assert "checked_baggage" not in saved[0]
    assert saved[1]["checked_baggage"] is False
    assert jobs.lookup(*args)["result"] is None
    assert http.call_count == 6


def test_flat_stop_after_prices_does_not_restore_colliding_sector_terms(worker, http):
    key = task(worker, enrichment="always", direct_only=True)
    a, b = offer(100), offer(150)
    http.side_effect = [
        response([flat_route(a), dict(sectors=[nonstop()], prices=[b])]),
        reply([expanded(b, "成人20KG")]), reply(None),
        reply([expanded(a), expanded(b)]), response(status=429),
    ]
    run(worker, key)
    flat, sector = worker.store.list_prices(key)[0]["offers"]
    assert flat["checked_baggage"] is False
    assert sector["condition_status"] == "unmatched" and "baggage_kg" not in sector
    assert http.call_count == 5


@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("collision", [None, "sector", "flat"])
@pytest.mark.parametrize("policy", ["always", "never"])
def test_summary_only_distinct_routes_reject_cross_identity(worker, http, catalog, collision, policy):
    worker.collect_catalog = catalog
    key = task(worker, enrichment=policy, direct_only=True, notify_baggage=policy == "never")
    a, b = offer(100), offer(150)
    extras = [offer(n + 200) for n in range(499)] if catalog else []
    listing = [flat_route(a), dict(sectors=[nonstop()], prices=[b, *extras])]
    flat = [expanded(a)]
    sector = [expanded(b, "成人20KG")]
    if collision == "sector":
        flat.append(expanded(b))
    elif collision == "flat":
        sector.append(expanded(a))
    answers = [response(listing), reply(flat)]
    if policy == "always":
        answers.append(reply(None))
    answers.append(reply(sector))
    if policy == "always" and collision != "sector":
        answers.append(reply(None))
    http.side_effect = answers
    rid = run(worker, key)["id"]
    if policy == "never":
        worker.supplement(key, rid, DAY, guard=lambda: True)
    flat_saved, sector_saved, *_ = worker.store.list_prices(key)[0]["offers"]
    for label, saved in (("flat", flat_saved), ("sector", sector_saved)):
        if collision == label:
            assert saved["condition_status"] == "unmatched"
            assert not {"checked_baggage", "baggage_kg", "refundable"} & saved.keys()
        elif label == "flat":
            assert saved["checked_baggage"] is False
        else:
            assert saved["baggage_kg"] == 20
    assert http.call_count == len(answers)


@pytest.mark.parametrize("case", ["unreadable", "over_limit", "transport_failure"])
def test_summary_only_rejected_prices_preserve_only_safe_evidence(monkeypatch, case):
    from backend.fare_matching import FareMatching, REQUEST_FAILED
    from v3_tests.test_fare_matching import collect

    matching = FareMatching()
    a, b, c = offer(100), offer(110), offer(120)
    rows = {"Ct": collect(monkeypatch, matching, "Ct", route("AB1", a), route("AB2", b), route("AB3", c))}
    rejected = {
        "unreadable": object(),
        "over_limit": [expanded(b)] + [{}] * 499 + [expanded(a)],
        "transport_failure": REQUEST_FAILED,
    }[case]
    post = Mock(side_effect=[[expanded(a)], rejected, [expanded(c)]])
    matching.enrich(rows, post, penalties=False)
    first, second, third = rows["Ct"]["offers"]
    assert ("checked_baggage" in first) == (case == "transport_failure")
    assert "checked_baggage" not in second
    assert ("checked_baggage" in third) == (case != "unreadable")
    assert post.call_count == (2 if case == "unreadable" else 3)


@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("case", ["distinct", "shared", "conflict_before", "conflict_after", "duplicate", "amount", "terms", "terms_before", "format", "format_before"])
def test_mixed_day_same_flight_requires_consistent_source_replies(tmp_path, monkeypatch, catalog, case):
    from v3_tests.test_itinerary import leg
    from v3_tests.test_worker_conditions import DAY as day, ranked, result, setup

    monkeypatch.setenv("EZTRAVEL_FARE_CATALOG", "1" if catalog else "0")
    worker, http, execute = setup(tmp_path, monkeypatch)
    a, b, c = offer(100), offer(110), offer(200)
    if case == "shared":
        b["remarkId"] = a["remarkId"]

    def flight(item):
        return dict(route("AB1", item), departureTime=f"{day}T14:00", arrivalTime=f"{day}T16:00")

    sector = leg("AAA", "BBB", f"{day} 10:00:00", f"{day} 12:00:00",
                 flightNo="CD2", airlineCode="CD")
    first = dict(expanded(a), resourceType="Ct")
    second = dict(expanded(b, "成人20KG"), resourceType="EzTravel")
    ct = [first] if case == "shared" else [first, second]
    ez = [second] if case == "shared" else [first, second]
    if case == "conflict_before":
        ct[1] = dict(second, flightNo="ZZ9999")
    if case in ("format", "format_before"):
        detail = {"baggageFormats": [{
            "segmentNo": 1, "passengerType": "成人",
            "checkIn": {"text": "無免費託運行李" if case == "format_before" else "成人40KG"},
        }]}
        if case == "format_before":
            ct[1] = dict(second, farePenalties=detail)
        else:
            ez[0] = dict(first, farePenalties=detail)
    if case == "terms_before":
        ct[1] = dict(second, farePenalties={"baggageTag": "無免費託運行李"})
    if case == "conflict_after":
        ez[0] = dict(first, flightNo="ZZ9999")
    if case == "duplicate":
        ez.append(first)
    if case == "amount":
        ez[0] = dict(first, price=150)
    if case == "terms":
        ez[0] = dict(first, farePenalties={"baggageTag": "成人40KG"})
    legacy = [result(ct), result(None), result(ez)]
    block_second = case in ("conflict_before", "terms_before", "format_before")
    if not block_second:
        legacy.append(result(None))
    structured = [result([expanded(c)]), result(None)]
    http.side_effect = [
        response([flight(a), dict(sectors=[sector], prices=[c])]), response([flight(b)]),
        *(structured + legacy if catalog else legacy + structured),
    ]
    saved = ranked(worker, execute())
    block_first = case in ("conflict_after", "duplicate", "amount", "terms", "format")
    for idx, blocked in enumerate((block_first, block_second)):
        if blocked:
            assert saved[idx]["condition_status"] == "unmatched"
            assert not {"checked_baggage", "baggage_kg", "refundable"} & saved[idx].keys()
        elif idx == 0:
            assert saved[idx]["checked_baggage"] is False
        else:
            assert saved[idx]["baggage_kg"] == 20
    assert saved[2]["checked_baggage"] is False
    assert http.call_count == (7 if block_second else 8)
