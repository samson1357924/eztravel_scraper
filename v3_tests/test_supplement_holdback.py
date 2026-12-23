"""Optional conditions must leave room for all remaining basic list calls."""

from datetime import timedelta

import pytest

import request_ledger
from backend.contracts import TaskSpec
from v3_tests.test_detail_retry import trial as trial
from v3_tests.test_transient_cache import used
from v3_tests.test_worker_conditions import DAY, check_count, listings, offer, prices, result


@pytest.mark.parametrize("retry_timeouts", [False, True])
@pytest.mark.parametrize("spare", [0, 1, 2, 6])
def test_always_protects_remaining_lists(trial, tmp_path, retry_timeouts, spare):
    worker, http, _ = trial
    ledger = tmp_path / request_ledger.LEDGER_FILENAME
    policy = request_ledger.update_policy(
        ledger, version=request_ledger.read_policy(ledger)["version"],
        daily_limit=5 + spare, warning_percent=80, reserve_percent=20 if spare < 6 else 10,
    )
    assert request_ledger.general_limit(policy) == 4 + spare
    tomorrow = DAY + timedelta(days=1)
    spec = TaskSpec(
        name="two dates", origin="AAA", destination="BBB", sources=("Ct", "EzTravel"),
        start_date=DAY, end_date=tomorrow, direct_only=True, enabled=False,
        enrichment="always", retry_timeouts=retry_timeouts,
    )
    task = worker.store.create_task(spec, worker.now())
    items = [offer(n) for n in (100, 150, 170, 200)]
    lists = iter([*listings(items), *listings(items, tomorrow)])

    def respond(url, **kwargs):
        if url.endswith("/list"):
            return next(lists)
        if url.endswith("/prices"):
            return prices(items)
        return result({"rebookTag": "TWD30起"})

    http.side_effect = respond
    worker.store.enqueue(task["id"], worker.now())
    done = worker.run_one(worker.store.claim(worker.now()))
    check_count(tmp_path, http, done, 4 + spare)
    supplements = ["prices", "penalties", "penalties", "prices", "penalties"]
    assert [call.args[0].split("/")[-1] for call in http.call_args_list] == (
        ["list", "list"] + supplements[:spare] + ["list", "list"] + supplements[:max(0, spare - 5)]
    )
    assert done["status"] == "succeeded" and done["completed"] == done["planned"] == 4
    rows = worker.store.list_prices(task["id"], run_id=done["id"])
    assert len(rows) == 4 and all(row["status"] == "price" for row in rows)


def test_rotated_run_finishes_split_date_from_cache(trial, tmp_path):
    worker, http, _ = trial
    ledger = tmp_path / request_ledger.LEDGER_FILENAME
    days = [DAY + timedelta(days=n) for n in range(3)]
    spec = TaskSpec(
        name="rotated", origin="AAA", destination="BBB", sources=("Ct", "EzTravel"),
        start_date=DAY, end_date=days[-1], direct_only=True, enabled=False,
        enrichment="always", retry_timeouts=False,
    )
    key = worker.store.create_task(spec, worker.now())["id"]
    items = [offer(n) for n in (100, 150, 170, 200)]
    http.side_effect = [reply for day in days for reply in listings(items, day)]

    def run(limit):
        request_ledger.update_policy(
            ledger, version=request_ledger.read_policy(ledger)["version"],
            daily_limit=limit, warning_percent=80, reserve_percent=0,
        )
        worker.store.enqueue(key, worker.now())
        return worker.run_one(worker.store.claim(worker.now()))

    # Exhaust the first round after Ct. The cursor moves to EzTravel and
    # the original Ct observation becomes the last (cached) pair next round.
    first = run(1)
    assert first["error"] == "budget" and first["completed"] == 1
    assert worker.store.detail_cursor(key, 1) == 1
    done = run(6)
    assert done["status"] == "succeeded" and done["completed"] == 6
    assert done["requests"] == 5 and http.call_count == used(tmp_path) == 6
    assert all(call.args[0].endswith("/list") for call in http.call_args_list)
    queries = [call.kwargs["json"]["data"] for call in http.call_args_list]
    assert [(q["outboundDate"], q["resourceType"]) for q in queries] == [
        (day.strftime("%d/%m/%Y"), source) for day in days for source in spec.sources
    ]
    rows = worker.store.list_prices(key, run_id=done["id"])
    cached, = [row for row in rows if row["diagnostic"]["cached"]]
    assert cached["source"] == "Ct"
