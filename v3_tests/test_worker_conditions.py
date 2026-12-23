"""End-to-end worker, SQLite and ledger tests with synthetic HTTP only."""

from datetime import date, timedelta
import json
from unittest.mock import Mock

import pytest
import requests

from backend import detail
from backend.contracts import TaskSpec
from backend.offers import comparison
from backend.store import Store, migrate
from backend.worker import Worker
import request_ledger
from v3_tests.test_conditions_http import reply
from v3_tests.test_detail import NOW, response
from v3_tests.test_fare_matching import expanded, offer, route
from v3_tests.test_worker_run import Channels


DAY = date(2030, 10, 12)


def setup(tmp_path, monkeypatch, *, days=1, enabled=True):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr(detail.time, "sleep", Mock())
    http = Mock()
    monkeypatch.setattr(requests, "post", http)
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    spec = TaskSpec(
        name="sample", origin="AAA", destination="BBB", direct_only=True,
        start_date=DAY, end_date=DAY + timedelta(days=days - 1),
        enrich_conditions=enabled,
    )
    task = worker.store.create_task(spec, NOW)

    def run():
        worker.store.enqueue(task["id"], NOW)
        return worker.run_one(worker.store.claim(NOW))

    return worker, http, run


def result(data):
    return reply(json.dumps({"head": {"code": 0}, "data": data}).encode())


def listings(rows, day=DAY):
    a, b, c, d = rows
    routes = [route("AB1", a, c), route("AB1", b, d)]
    for flight in routes:
        flight.update(departureTime=f"{day}T14:00", arrivalTime=f"{day}T16:00")
    return [response([flight]) for flight in routes]


def prices(rows, kg=15):
    a, b, c, d = rows
    return result([expanded(d), expanded(c, f"成人{kg}KG"), expanded(b), expanded(a)])


def ranked(worker, run, day=DAY):
    return comparison(Store(worker.store.path), run["task_id"], run["id"], day)["offers"]


def check_count(tmp_path, http, run, count):
    assert http.call_count == run["requests"] == count
    assert json.loads((tmp_path / request_ledger.LEDGER_FILENAME).read_text())["used"] == count


def test_top_three_persist_without_handles_or_replaying_cache(tmp_path, monkeypatch, capsys):
    worker, http, run = setup(tmp_path, monkeypatch)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    http.side_effect = [
        *listings(rows), prices(rows),
        result({"rebookTag": "TWD30起"}), result({"rebookTag": "TWD20起"}),
        prices(rows), result(None),
    ]
    done = run()
    assert done["status"] == "succeeded" and done["planned"] == done["completed"] == 2
    check_count(tmp_path, http, done, 7)
    assert [call.args[0].split("/")[-1] for call in http.call_args_list] == [
        "list", "list", "prices", "penalties", "penalties", "prices", "penalties",
    ]
    a, b, c = ranked(worker, done)
    assert [(o["source"], o["price_minor"]) for o in (a, b, c)] == [
        ("Ct", 10000), ("EzTravel", 15000), ("Ct", 17000),
    ]
    assert a["change_fee_minor"] == 3000 and not a["checked_baggage"]
    assert b["refundable"] is False and "change_fee_minor" not in b
    assert c["baggage_kg"] == 15 and c["change_fee_minor"] == 2000
    cached = run()
    assert cached["status"] == "succeeded" and cached["requests"] == 0
    assert http.call_count == 7
    persisted = str(capsys.readouterr()).encode() + b"".join(
        file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()
    )
    for item in rows:
        for field in ("remarkId", "routeSearchToken"):
            assert item[field].encode() not in persisted
    for call in http.call_args_list:
        for field in ("clientid", "transactionid"):
            assert call.kwargs["headers"][field].encode() not in persisted


def test_no_conditions_by_default(tmp_path, monkeypatch):
    worker, http, run = setup(tmp_path, monkeypatch, enabled=False)
    http.side_effect = listings([offer(n) for n in (100, 150, 170, 200)])
    done = run()
    assert len(ranked(worker, done)) == 3
    check_count(tmp_path, http, done, 2)


@pytest.mark.parametrize("days", [1, 2])
@pytest.mark.parametrize("reason", ["rate_limited", "budget"])
def test_stop_preserves_known_terms(tmp_path, monkeypatch, days, reason, capsys):
    worker, http, run = setup(tmp_path, monkeypatch, days=days)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    replies = [*listings(rows), prices(rows), result({"rebookTag": "TWD30起"})]
    if reason == "budget":
        # Leave two supplements beyond the basic lists for all dates.
        expected = 2 * days + 2
        monkeypatch.setattr(request_ledger, "DAILY_REQUEST_BUDGET", expected)
        if days == 2:
            replies.extend(listings(rows, DAY + timedelta(days=1)))
    else:
        expected = 5
        replies.append(reply(status=429))
    http.side_effect = replies
    done = run()
    check_count(tmp_path, http, done, expected)
    if reason == "budget" and days == 2:
        assert done["completed"] == 4 and done["status"] == "succeeded"
        assert len(ranked(worker, done, DAY + timedelta(days=1))) == 3
    elif days == 1:
        assert done["completed"] == 2
        assert done["status"] == "succeeded"
        assert reason in capsys.readouterr().err
    else:
        assert done["completed"] == 2
        assert done["status"] == "partial" and done["error"] == reason
    a, b, c = ranked(worker, done)
    assert a["change_fee_minor"] == 3000
    assert "refundable" not in b and c["baggage_kg"] == 15
    assert all("change_fee_minor" not in o for o in (b, c))


def test_cancel_between_supplementary_posts(tmp_path, monkeypatch):
    worker, http, run = setup(tmp_path, monkeypatch)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    replies = iter([*listings(rows), prices(rows)])

    def respond(url, **kwargs):
        if url.endswith("/prices"):
            worker.stop.set()
        return next(replies)

    http.side_effect = respond
    done = run()
    assert done["status"] == "cancelled"
    check_count(tmp_path, http, done, 3)


def test_independent_daily_contexts_when_cursor_splits_the_first_day(tmp_path, monkeypatch):
    worker, http, run = setup(tmp_path, monkeypatch, days=2)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    monkeypatch.setattr(worker.store, "detail_cursor", lambda *_: 1)
    ct, ez = listings(rows)
    http.side_effect = [
        ez, *listings(rows, DAY + timedelta(days=1)),
        prices(rows, 23), result(None), result(None), result(None),
        ct, prices(rows, 15), result(None), result(None), result(None),
    ]
    done = run()
    check_count(tmp_path, http, done, 12)
    assert ranked(worker, done)[2]["baggage_kg"] == 15
    assert ranked(worker, done, DAY + timedelta(days=1))[2]["baggage_kg"] == 23


def test_enrichment_cannot_rewrite_or_collapse_original_quotes(tmp_path, monkeypatch):
    worker, _, _ = setup(tmp_path, monkeypatch)
    store = worker.store
    key = store.list_tasks()[0]["id"]
    store.enqueue(key, NOW)
    rid = store.claim(NOW)["id"]
    a = dict(source="Ct", price_minor=10000)
    b = dict(a, refundable=False)
    store.record_price(rid, DAY, "Ct", NOW, "price", 10000, offers=[a, b])
    for invalid in ([b, b], [b, a], [a, dict(b, price_minor=11000)], [a, dict(b, overseas=True)]):
        store.enrich_offers(rid, DAY, "Ct", invalid)
        assert store.list_prices(key)[0]["offers"] == [a, b]


@pytest.mark.parametrize("action", ["stop", "cancel"])
@pytest.mark.parametrize("sent", [1, 2, 3])
def test_cancel_during_pacing_skips_next_charge_and_post(tmp_path, monkeypatch, action, sent):
    worker, http, _ = setup(tmp_path, monkeypatch)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    http.side_effect = [*listings(rows), prices(rows)]
    task = worker.store.list_tasks()[0]
    worker.store.enqueue(task["id"], NOW)
    run = worker.store.claim(NOW)

    def cancel_on_wait(delay):
        if http.call_count == sent:
            if action == "stop":
                worker.stop.set()
            else:
                worker.store.cancel(run["id"], NOW)

    detail.time.sleep.side_effect = cancel_on_wait
    done = worker.run_one(run)
    assert done["status"] == "cancelled"
    assert done["completed"] == min(sent, 2)
    check_count(tmp_path, http, done, sent)
    assert "request_blocked" not in json.loads((tmp_path / ".scraper_state.json").read_text())
    observations = worker.store.list_prices(task["id"])
    assert len(observations) == min(sent, 2)
    assert min(item["price_minor"] for item in observations) == 10000
    if sent == 3:
        assert {item["source"]: item["offers"][0].get("refundable") for item in observations} == {"Ct": False, "EzTravel": None}


@pytest.mark.parametrize("days", [1, 2])
def test_failed_save_preserves_stop_and_other_source(tmp_path, monkeypatch, capsys, days):
    worker, http, run = setup(tmp_path, monkeypatch, days=days)
    rows = [offer(n) for n in (100, 150, 170, 200)]
    http.side_effect = [*listings(rows), prices(rows), result(None), result(None), prices(rows), reply(status=429)]
    save = worker.store.enrich_offers

    def save_one(run_id, day, source, offers):
        if source == "Ct":
            raise OSError("private-marker")
        return save(run_id, day, source, offers)

    monkeypatch.setattr(worker.store, "enrich_offers", save_one)
    done = run()
    check_count(tmp_path, http, done, 7)
    if days == 1:
        assert done["status"] == "succeeded" and done["error"] is None
    else:
        assert done["status"] == "partial" and done["error"] == "rate_limited"
    a, b, c = ranked(worker, done)
    assert "refundable" not in a and "refundable" not in c
    assert b["refundable"] is False
    logs = capsys.readouterr().err
    assert "conditions_save_failed" in logs and "rate_limited" in logs
    assert "private-marker" not in logs


def test_deferred_batch_rolls_back_all_sources(tmp_path, monkeypatch):
    from backend.schema import runs

    worker, _, _ = setup(tmp_path, monkeypatch)
    store = worker.store
    task = store.list_tasks()[0]
    rid = store.enqueue(task["id"], NOW)["id"]

    def update_then_fail(conn, run_id, day, source, offers, *, deferred):
        if source == "EzTravel":
            raise OSError("injected")
        conn.execute(runs.update().where(runs.c.id == run_id).values(requests=42))

    monkeypatch.setattr(store, "_enrich_offers", update_then_fail)
    with pytest.raises(OSError, match="injected"):
        store.enrich_offers_batch(rid, DAY, {"Ct": [], "EzTravel": []}, deferred="manual")
    assert store.get_run(rid)["requests"] == 0
