"""Synthetic list responses exercise run settlement, history and warning gates."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
import requests

from backend.database import Conflict
from backend.offers import comparison
from backend.store import migrate
from backend.worker import Worker
from v3_tests import test_detail
from v3_tests.test_detail import DAY, NOW, response
from v3_tests.test_itinerary import leg
from v3_tests.test_scoped_round import listing, task_spec
from v3_tests.test_worker_run import Channels

post = test_detail.post


@pytest.fixture
def worker(tmp_path, monkeypatch, post):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    channels = Mock(spec=Channels, enabled=Mock(return_value=["telegram"]))
    channels.warn_failure = Mock()
    channels.warn_partial = Mock()
    result = Worker(tmp_path, channels=channels, now=lambda: NOW)
    result.partial_warning_threshold = 1
    return result


def run(worker, spec):
    store = worker.store
    key = store.create_task(spec, NOW)["id"]
    store.enqueue(key, NOW)
    done = worker.run_one(store.claim(NOW))
    worker._warn(done)
    assert store.get_run(done["id"])["status"] == done["status"]
    assert not store.unfinished_evaluations(task_id=key)
    return key, done


@pytest.mark.parametrize("best", [False, True])
def test_other_source_can_alert_individually_but_not_cross_source(worker, post, best):
    store = worker.store
    spec = task_spec(retain_connecting=True, direct_only=True, best_fare=best,
                     history_low=True, notify_first=True, target_price_minor=None if best else 500000)
    post.side_effect = [response([]), listing()]
    key, done = run(worker, spec)
    assert done["status"] == "scope_gap" and done["error"] is None
    assert done["completed"] == done["requests"] == 2
    assert store.partial_streak(key, 1) == 0
    worker.channels.warn_failure.assert_not_called()
    worker.channels.warn_partial.assert_not_called()
    gap, = store.list_prices(key, source="Ct", audit=True)
    assert gap["status"] == "scope_gap" and gap["price_minor"] is None
    assert not gap["complete"] and not gap["comparison_eligible"]
    price, = store.list_prices(key, source="EzTravel", audit=True)
    assert price["comparison_eligible"]
    coverage = comparison(store, key, done["id"], DAY)
    assert not coverage["complete"] and coverage["covered_sources"] == ["EzTravel"]
    assert len(store.list_events(key)) == (0 if best else 1)
    with pytest.raises(Conflict, match="complete price"):
        store.queue_event(gap["id"], ["first"], ["telegram"], NOW)
    if best:
        with pytest.raises(Conflict, match="cross-source"):
            store.queue_event(price["id"], ["first"], ["telegram"], NOW)


def test_gap_only_affects_its_day_but_prevents_range_lowest(worker, post):
    tomorrow = DAY + timedelta(days=1)
    spec = task_spec(retain_connecting=True, direct_only=True, range_lowest=True,
                     notify_first=True, target_price_minor=500000).model_copy(update={"end_date": tomorrow})
    flight = leg("BKI", "TPE", "2030-01-02 12:00", "2030-01-02 15:00")
    post.side_effect = [
        listing(), listing(), response([]), response([dict(sectors=[flight], prices=[{"price": 6000}])]),
    ]
    key, done = run(worker, spec)
    assert done["status"] == "scope_gap"
    assert comparison(worker.store, key, done["id"], DAY)["complete"]
    assert not comparison(worker.store, key, done["id"], tomorrow)["complete"]
    events = worker.store.list_events(key)
    assert len(events) == 2
    assert {event["payload"]["departure_date"] for event in events} == {DAY.isoformat()}
    assert {event["payload"]["source"]: set(event["payload"]["reasons"]) for event in events} == {
        "Ct": {"first", "target"},
        "EzTravel": {"first", "target", "range_lowest"},
    }


@pytest.mark.parametrize("failure", [False, True])
def test_gaps_alone_do_not_warn_but_timeout_still_does(worker, post, failure):
    post.side_effect = [response([]), requests.ReadTimeout() if failure else response([])]
    key, done = run(worker, task_spec(retain_connecting=True, direct_only=True,
                                      history_low=True, notify_first=True))
    assert done["status"] == ("failed" if failure else "scope_gap")
    assert done["requests"] == 2
    assert worker.channels.warn_failure.call_count == int(failure)
    worker.channels.warn_partial.assert_not_called()
    assert not worker.store.list_events(key)


@pytest.mark.parametrize("retained,complete", [(False, False), (True, True)])
def test_reject_unscoped_or_complete_gap(worker, retained, complete):
    store = worker.store
    key = store.create_task(task_spec(retain_connecting=retained), NOW)["id"]
    store.enqueue(key, NOW)
    rid = store.claim(NOW)["id"]
    with pytest.raises(ValueError, match="scope gap"):
        store.record_price(rid, DAY, "Ct", NOW, status="scope_gap", complete=complete)
