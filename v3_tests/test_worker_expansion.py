"""Real isolated worker and ledger, synthetic supplier exchanges."""
from datetime import timedelta
import json

import pytest

from backend.worker import Worker
from v3_tests.test_catalog_worker import worker as worker, http as http, run, task
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_fare_matching import expanded, offer
from v3_tests.test_scoped_collection import direct
from v3_tests.test_transient_cache import used


def reply(data):
    result = response()
    result.iter_content.return_value = [json.dumps(dict(head=dict(code=0), data=data)).encode()]
    return result


@pytest.mark.parametrize("policy", ["always", "manual", "notify"])
def test_shared(worker, http, tmp_path, policy):
    key = task(worker, enrichment=policy)
    price = offer(4000)
    http.side_effect = [response([dict(direct(), prices=[price])]), reply([expanded(price)]), reply(None)]
    rid = run(worker, key)["id"]
    options = dict(version=1, source="Ct", ordinal=0)
    if policy != "always":
        assert http.call_count == 1
        result, count = worker.expand(key, rid, DAY, **options)
        assert count == 2 and result["total"] == 1
        kwargs = dict(version=1) if policy == "manual" else dict(guard=lambda: True)
        assert worker.supplement(key, rid, DAY, **kwargs)[1] == 0
    result, count = worker.expand(key, rid, DAY, **options)
    assert count == 0 and result["quotes"][0]["status"] == "verified"
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 3
    assert worker.store.list_prices(key)[0]["offers"][0]["checked_baggage"] is False
    restarted = Worker(tmp_path, channels=worker.channels, now=lambda: NOW)
    assert restarted.expand(key, rid, DAY, **options) == (None, 0)
    worker.now = lambda: NOW + timedelta(minutes=15)
    assert worker.expand(key, rid, DAY, **options) == (None, 0)
    assert http.call_count == 3


def test_shared_across_sources_stop_and_guard(worker, http, tmp_path):
    from v3_tests.test_scoped_round import task_spec

    key = worker.store.create_task(task_spec(enrichment="manual"), NOW)["id"]
    a, b = offer(4200), offer(4300)
    http.side_effect = [
        response([dict(direct(), prices=[a])]), response([dict(direct(), prices=[b])]),
        reply([expanded(a), expanded(b)]), reply(None), response(status=429),
    ]
    rid = run(worker, key)["id"]
    options = dict(version=1, source="Ct", ordinal=0)
    assert worker.expand(key, rid, DAY, **options, guard=lambda: False) == (None, 0)
    assert worker.expand(key, rid, DAY, **dict(options, version=2)) == (None, 0)
    result, count = worker.expand(key, rid, DAY, **options)
    assert count == 3 and result["status"] == "partial"
    assert result["quotes"][1]["offer"]["checked_baggage"] is False
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 5
    payload = http.call_args_list[2].kwargs["json"]["data"]
    assert payload["ctripToken"] == a["routeSearchToken"]
    assert payload["eztravelToken"] == b["routeSearchToken"]
    assert "resourceType" not in payload


def test_cached_sibling_and_eviction(worker, http):
    key = task(worker, enrichment="manual")
    http.return_value = response([dict(direct(), prices=[offer(4000)])])
    first = run(worker, key)
    hit = run(worker, key, 1)
    options = dict(version=1, source="Ct", ordinal=0)
    assert worker.expand(key, hit["id"], DAY, **options) == (None, 0)
    worker._expansions.MAX_BYTES = 1
    assert worker.expand(key, first["id"], DAY, **options) == (None, 0)
    assert http.call_count == 1


@pytest.mark.parametrize("supplement", [False, True])
def test_repeated_id_revokes_saved_result(worker, http, tmp_path, supplement):
    from backend import expansion_jobs as jobs

    key = task(worker, enrichment="manual")
    a, b = offer(4200), offer(4300)
    first = dict(direct(), prices=[a])
    second = dict(direct(), prices=[b])
    second["sectors"][0]["flightNo"] = "XX5678"
    http.side_effect = [
        response([first, second]), reply([expanded(a)]), reply(None), reply([expanded(a)]),
    ]
    rid = run(worker, key)["id"]
    args = (tmp_path, key, rid, DAY.isoformat(), 1, "Ct", 0, 0, NOW)
    jobs.enqueue(*args)
    job = jobs.claim(tmp_path, NOW)
    result, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0)
    assert result["quotes"][0]["status"] == "verified"
    jobs.finish(tmp_path, job, "complete", count, NOW, result)
    assert jobs.lookup(*args)["result"]
    if supplement:
        assert worker.supplement(key, rid, DAY, version=1)[1] == 1
        assert worker.store.list_prices(key)[0]["offers"][0]["condition_status"] == "unmatched"
    else:
        result, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=1)
        assert count == 1 and result["quotes"][0]["status"] == "ambiguous"
    saved = jobs.lookup(*args)
    assert saved["status"] == "unavailable" and saved["result"] is None and saved["requests"] == 2
    assert http.call_count == used(tmp_path) == worker.store.get_run(rid)["requests"] == 4


def test_legacy_direct_day_keeps_original_join(tmp_path, monkeypatch):
    from v3_tests.test_worker_conditions import setup, listings, prices, ranked, result

    monkeypatch.setenv("EZTRAVEL_FARE_CATALOG", "1")
    worker, http, execute = setup(tmp_path, monkeypatch)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    http.side_effect = [*listings(rows), prices(rows), result(None), result(None), prices(rows), result(None)]
    done = execute()
    assert http.call_count == done["requests"] == 7
    assert all(row["checked_baggage"] is not None for row in ranked(worker, done))


def test_evicted_pending_fares_still_uses_retained_expansion(worker, http):
    key = task(worker, enrichment="notify")
    price = offer(4000)
    http.side_effect = [
        response([dict(direct(), prices=[price])]),
        reply([expanded(price)]), reply(None),
    ]
    rid = run(worker, key)["id"]
    # Simulate independent eviction of PendingFares placeholder while PendingExpansions remains.
    worker._fares._days.clear()
    status, count = worker.supplement(key, rid, DAY, guard=lambda: True)
    assert status in ("partial", "complete") and count == 2
    assert http.call_count == 3
    assert worker.store.list_prices(key)[0]["offers"][0]["checked_baggage"] is False
    # Consume-once: second call sends nothing.
    assert worker.supplement(key, rid, DAY, guard=lambda: True)[1] == 0
    assert http.call_count == 3


def test_durable_revocation_survives_db_failure_and_restart(worker, http, tmp_path, monkeypatch):
    import sqlite3
    from unittest.mock import Mock
    from backend import expansion_jobs as jobs
    from backend.alerts import deliver_due, evaluate_run
    from backend.catalog_retention import _original_offers
    from v3_tests.test_catalog_store import stored
    from backend.services import MonitorService

    key = task(worker, enrichment="manual", notify_first=True, target_price_minor=500000)
    a, a2, a3, b = offer(4200), offer(4210), offer(4220), offer(4300)
    first = dict(direct(), prices=[a, a2, a3])
    second = dict(direct(), prices=[b])
    second["sectors"][0]["flightNo"] = "XX5678"
    http.side_effect = [
        response([first, second]), reply([expanded(a)]), reply(None), reply([expanded(a)]),
    ]
    rid = run(worker, key)["id"]
    args = (tmp_path, key, rid, DAY.isoformat(), 1, "Ct", 0, 0, NOW)
    jobs.enqueue(*args)
    job = jobs.claim(tmp_path, NOW)
    result, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0)
    jobs.finish(tmp_path, job, "complete", count, NOW, result)
    # Persist offer enrichment in SQLite via supplement (all top-3 are in first segment).
    original = worker.store.list_prices(key)[0]["offers"]
    proof = stored(worker.store)[0][0]["summary_proof"]
    worker.supplement(key, rid, DAY, version=1)
    assert worker.store.list_prices(key)[0]["offers"][0]["checked_baggage"] is False

    # Fail DB revocation on the first try; tombstone must persist cleanly without supplier handles.
    orig_revoke = worker.store.revoke_enrichment
    monkeypatch.setattr(worker.store, "revoke_enrichment", Mock(side_effect=sqlite3.OperationalError("locked")))
    worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=3)
    tombstone = tmp_path / ".pending-revocations.json"
    assert tombstone.exists()
    assert (tombstone.stat().st_mode & 0o777) == 0o600
    text = tombstone.read_text()
    assert a["remarkId"] not in text and a["routeSearchToken"] not in text
    worker._flush_revocations()
    entry, = jobs.list_revocations(tmp_path)
    assert entry["db_pending"] and not entry["mailbox_pending"]
    assert worker.supplement(key, rid, DAY, version=1) == ("unavailable", 0)
    service = MonitorService(tmp_path)
    for row in (
        worker.store.list_prices(key)[0],
        service.prices(key, DAY, DAY, None, 50, 0)[0],
        service.calendar(key, DAY, DAY)[0],
        service.offers(key, rid, DAY),
    ):
        winner, sibling, _ = row["offers"]
        assert winner["price_minor"] == 420000
        assert winner.get("checked_baggage") is winner.get("refundable") is None
        assert sibling["condition_status"] == "unmatched"

    evaluate_run(worker.store, rid, NOW, ["line", "telegram"])
    sent = {}
    deliver_due(worker.store, NOW, lambda channel, body: sent.setdefault(channel, body) and True)
    assert set(sent) == {"line", "telegram"}
    for message in sent.values():
        assert "4,200" in message and "退票未知" in message
        assert "不可退票" not in message and "無免費託運" not in message
    # Simulated restart with fresh Worker retries pending revocation without re-sending supplier requests.
    monkeypatch.setattr(worker.store, "revoke_enrichment", orig_revoke)
    restarted = Worker(tmp_path, channels=worker.channels, now=lambda: NOW)
    restarted._flush_revocations()
    assert not tombstone.exists()
    recovered = worker.store.list_prices(key)[0]["offers"]
    assert recovered[0] == original[0]
    assert stored(worker.store)[0][0]["summary_proof"] == proof
    assert _original_offers(proof, recovered) == original
    assert jobs.lookup(*args)["result"] is None
    assert http.call_count == 4


def test_mailbox_revocation_failure_blocks_stale_get_until_recovery(worker, http, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend import expansion_jobs as jobs

    key = task(worker, enrichment="manual")
    a, b = offer(4200), offer(4300)
    first = dict(direct(), prices=[a])
    second = dict(direct(), prices=[b])
    second["sectors"][0]["flightNo"] = "XX5678"
    http.side_effect = [
        response([first, second]), reply([expanded(a)]), reply(None), reply([expanded(a)]),
    ]
    rid = run(worker, key)["id"]
    args = (tmp_path, key, rid, DAY.isoformat(), 1, "Ct", 0, 0, NOW)
    jobs.enqueue(*args)
    job = jobs.claim(tmp_path, NOW)
    result, count = worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0)
    jobs.finish(tmp_path, job, "complete", count, NOW, result)

    orig_invalidate = jobs.invalidate_day
    monkeypatch.setattr(jobs, "invalidate_day", Mock(side_effect=OSError("disk busy")))
    worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=1)
    assert (tmp_path / ".pending-revocations.json").exists()
    # GET/lookup cannot return stale completed page even before mailbox recovery.
    stale = jobs.lookup(*args)
    assert stale["status"] == "unavailable" and stale["result"] is None

    monkeypatch.setattr(jobs, "invalidate_day", orig_invalidate)
    worker.tick()
    assert not (tmp_path / ".pending-revocations.json").exists()
    recovered = jobs.lookup(*args)
    assert recovered["status"] == "unavailable" and recovered["result"] is None
    assert http.call_count == 4


def test_enrich_day_calls_finish_expansion_on_conflict(worker, http, tmp_path):
    from backend import expansion_jobs as jobs

    key = task(worker, enrichment="always")
    a = offer(4200)
    b = offer(4300)
    first = dict(direct(), prices=[a])
    second = dict(direct(), prices=[dict(b, remarkId=a["remarkId"])])
    second["sectors"][0]["flightNo"] = "XX5678"
    http.side_effect = [
        response([first, second]),
        reply([expanded(a)]), reply(None), reply([dict(expanded(b), remarkId=a["remarkId"])]),
    ]
    # Run with direct invocation of _finish_expansion verified via tombstone cleared & no stale offer.
    called = []
    orig = worker._finish_expansion

    def spy(*args, **kwargs):
        called.append(args)
        return orig(*args, **kwargs)

    worker._finish_expansion = spy
    rid = run(worker, key)["id"]
    assert any(args[2] == rid and args[3] == DAY and args[5] == 0 for args in called)
    assert not (tmp_path / ".pending-revocations.json").exists()
    assert not jobs.list_revocations(tmp_path)


def test_dual_source_per_source_winner_outside_top3_gets_baggage(worker, http, tmp_path):
    from backend.alerts import deliver_due, evaluate_run
    from v3_tests.test_scoped_round import task_spec

    spec = task_spec(
        enrichment="never", notify_baggage=True, notify_first=True,
        target_price_minor=25000, best_fare=False, sources=("Ct", "EzTravel"),
    )
    key = worker.store.create_task(spec, NOW)["id"]
    a1, a2, a3 = [offer(n) for n in (100, 110, 120)]
    b1 = offer(200)
    route_b = direct()
    route_b["sectors"][0]["flightNo"] = "ZZ9999"
    route_b["prices"] = [b1]
    http.side_effect = [
        response([dict(direct(), prices=[a1, a2, a3])]),
        response([route_b]),
        reply([expanded(a1, "無免費託運行李"), expanded(a2), expanded(a3)]),
        reply([dict(expanded(b1, "成人20KG"), flightNo="ZZ9999")]),
    ]
    rid = run(worker, key)["id"]
    evaluate_run(worker.store, rid, NOW, ["line"])
    sent = {}
    deliver_due(
        worker.store, NOW, lambda ch, text: sent.setdefault(ch + ":" + str(len(sent)), text) or True,
        supplement=worker.supplement, limit=1,
    )
    deliver_due(
        worker.store, NOW, lambda ch, text: sent.setdefault(ch + ":" + str(len(sent)), text) or True,
        supplement=worker.supplement, limit=1,
    )
    ez_msgs = [body for body in sent.values() if "EzTravel" in body]
    assert ez_msgs and "20 kg" in ez_msgs[0]
    ez_offers = [r for r in worker.store.list_prices(key) if r["source"] == "EzTravel"][0]["offers"]
    assert ez_offers[0]["baggage_kg"] == 20
    assert ez_offers[0]["checked_baggage"] is True


def test_day_expansion_enrich_guards_empty_attempted_and_preserves_statuses():
    from unittest.mock import Mock
    from backend.fare_matching import NO_REQUEST
    from backend.pending_expansions import DayExpansion
    from v3_tests.test_scoped_round import task_spec

    entry = DayExpansion(task_spec(sources=("Ct",)))
    # Empty attempted guard: error before appending must not be masked by IndexError.
    with pytest.raises(KeyError):
        entry.enrich({"Ct": {"offers": [{"source": "Ct"}]}}, Mock())

    a = offer(100)
    row = dict(source="Ct", price_minor=10000, itinerary=direct()["sectors"] and __import__(
        "v3_tests.test_itinerary", fromlist=["classify"]
    ).classify(direct()["sectors"]))
    seg = entry.route(dict(resourceType="Ct", date=str(DAY)), dict(prices=[a]),
                      eligible=True, itinerary=row["itinerary"])
    entry.capture(seg, row, a)
    entry.enrich({"Ct": {"offers": [row]}}, Mock(return_value=NO_REQUEST), penalties=False)
    assert row["condition_status"] == "skipped"


def test_mixed_flat_and_sector_day_preserves_flat_fallback(tmp_path, monkeypatch):
    from v3_tests.test_fare_matching import route
    from v3_tests.test_itinerary import leg
    from v3_tests.test_worker_conditions import DAY as COND_DAY, setup, ranked, result

    monkeypatch.setenv("EZTRAVEL_FARE_CATALOG", "1")
    worker, http, execute = setup(tmp_path, monkeypatch)
    flat_offer = offer(100)
    sector_offer = offer(150)
    flat_route = route("AB1", flat_offer)
    flat_route.update(departureTime=f"{COND_DAY}T14:00", arrivalTime=f"{COND_DAY}T16:00")
    sector = leg("AAA", "BBB", f"{COND_DAY} 10:00:00", f"{COND_DAY} 12:00:00",
                 flightNo="CD2", airlineCode="CD")
    sector_route = dict(sectors=[sector], prices=[sector_offer])
    sector_expanded = dict(
        expanded(sector_offer, "成人20KG"),
        flightNo="CD2", airlineCode="CD",
        departureAirportCode="AAA", arrivalAirportCode="BBB",
        departureCityCode="AAA", arrivalCityCode="BBB",
        goTime=f"{COND_DAY} 10:00:00", toTime=f"{COND_DAY} 12:00:00",
        departureDate=str(COND_DAY), arrivalDate=str(COND_DAY),
    )
    http.side_effect = [
        response([flat_route]),
        response([sector_route]),
        reply([sector_expanded]),
        result(None),
        reply([expanded(flat_offer, "無免費託運行李")]),
        result(None),
    ]
    done = execute()
    offers = ranked(worker, done)
    flat_saved = next(o for o in offers if o["source"] == "Ct")
    sector_saved = next(o for o in offers if o["source"] == "EzTravel")
    assert "itinerary" not in flat_saved and flat_saved["checked_baggage"] is False
    assert "itinerary" in sector_saved and sector_saved["baggage_kg"] == 20


def test_non_scoped_sector_stopover_and_direct_not_marked_legacy(worker, http, tmp_path):
    from v3_tests.test_itinerary import leg

    key = task(worker, enrichment="manual", direct_only=False)
    stopover_price, direct_price = offer(4100), offer(4200)
    stopover_sector = leg("AAA", "BBB", f"{DAY} 08:00:00", f"{DAY} 12:00:00",
                          flightNo="AB100", airlineCode="AB")
    stopover_sector["stopList"] = [{}]
    direct_sector = leg("AAA", "BBB", f"{DAY} 14:00:00", f"{DAY} 16:00:00",
                        flightNo="AB200", airlineCode="AB")
    http.side_effect = [
        response([
            dict(sectors=[stopover_sector], prices=[stopover_price]),
            dict(sectors=[direct_sector], prices=[direct_price]),
        ]),
    ]
    rid = run(worker, key)["id"]
    # Neither sector offer may be retained in legacy matching.
    assert not worker._fares._days
    # Evicting expansion must not fall back to legacy matching.enrich().
    worker._expansions._days.clear()
    status, count = worker.supplement(key, rid, DAY, version=1)
    assert count == 0 and status == "unavailable"
    assert http.call_count == 1


def test_revocation_dedup_overflow_and_clears_entry_flag(worker, http, tmp_path, monkeypatch):
    import sqlite3
    from unittest.mock import Mock
    from backend import expansion_jobs as jobs

    key = task(worker, enrichment="manual")
    rid = "b" * 32
    scope = (key, rid, DAY.isoformat(), 1)
    # No-op orig == enr pair is skipped from DB offers while mailbox_pending stays True.
    same = dict(source="Ct", price_minor=10000)
    jobs.record_revocation(tmp_path, *scope, [(same, same)])
    entry, = jobs.list_revocations(tmp_path)
    assert entry["mailbox_pending"] is True and entry["offers"] == [] and entry["db_pending"] is False
    jobs.ack_revocation(tmp_path, *scope, mailbox_gen=entry["mailbox_gen"])
    assert not (tmp_path / ".pending-revocations.json").exists()

    # Repeated _finish_expansion() calls with DB lock failure do not grow _mem_revocations.
    a = dict(source="Ct", price_minor=10000)
    b = dict(source="Ct", price_minor=10000, checked_baggage=True)
    fake_entry = type("E", (), {"revoked": True, "revoked_offers": [(a, b), (a, b), (a, a)]})()
    monkeypatch.setattr(worker.store, "revoke_enrichment", Mock(side_effect=sqlite3.OperationalError("locked")))
    monkeypatch.setattr(jobs, "record_revocation", Mock(side_effect=OSError("disk full")))
    worker._finish_expansion(fake_entry, key, rid, DAY, 1, 0)
    worker._finish_expansion(fake_entry, key, rid, DAY, 1, 0)
    assert len(worker._mem_revocations[scope]) == 1
    assert fake_entry.revoked is True

    # Once direct DB + mailbox succeed with no tombstone on disk, entry.revoked clears.
    monkeypatch.undo()
    monkeypatch.setattr(jobs, "record_revocation", Mock(side_effect=OSError("disk full")))
    monkeypatch.setattr(worker.store, "revoke_enrichment", Mock(return_value=None))
    worker._finish_expansion(fake_entry, key, rid, DAY, 1, 0)
    assert scope not in worker._mem_revocations
    assert fake_entry.revoked is False and fake_entry.revoked_offers == []


@pytest.mark.parametrize("kind", ["corrupt", "symlink"])
def test_unreadable_pending_revocations_fails_closed(worker, http, tmp_path, kind):
    key = task(worker, enrichment="manual")
    price = offer(4000)
    http.side_effect = [response([dict(direct(), prices=[price])])]
    rid = run(worker, key)["id"]
    path = tmp_path / ".pending-revocations.json"
    if kind == "corrupt":
        path.write_text("{corrupt")
    else:
        target = tmp_path / "elsewhere.json"
        target.write_text('{"revocations": []}')
        path.symlink_to(target)
    assert worker._expansion_state_verifiable() is False
    provider_spy = worker._provider
    called = []

    def spy(*args, **kwargs):
        called.append(True)
        return provider_spy(*args, **kwargs)

    worker._provider = spy
    assert worker.expand(key, rid, DAY, version=1, source="Ct", ordinal=0) == (None, 0)
    assert not called and http.call_count == 1
