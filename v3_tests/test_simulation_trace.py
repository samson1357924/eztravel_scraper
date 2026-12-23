"""Keep immediate rule explanations independent of notification payloads."""

import pytest

from v3_tests import test_best_fare
from v3_tests.test_alerts import task, HOUR, store as store
from v3_tests.test_best_fare import series as series
from v3_tests.test_best_rule_engine import configure
from v3_tests.test_simulation import replay
from v3_tests.test_source_rule_engine import collect


@pytest.mark.parametrize("notify_first,blocked", [(True, "cooldown"), (False, "first_muted")])
def test_legacy_suppression_keeps_matching_target(store, notify_first, blocked):
    key = task(store, sources=("EzTravel",), target_price_minor=500000,
               notify_first=notify_first, cooldown_minutes=240)
    if notify_first:
        assert collect(store, key, 0, 499000)
    assert not collect(store, key, 1, 490000)
    row = replay(store, key)["rows"][-1]
    assert row["hits"] == ["target"] and row["baseline_minor"] == 500000
    assert row["suppressed"] == [blocked] and not row["reasons"]


def test_observation_keeps_matching_target_without_queuing_summary(series):
    start = test_best_fare.NOW
    db, key, run = configure(series, observe=True, observe_until=start + 5 * HOUR,
                             target_price_minor=500000, daily_summary=True)
    assert not run(0, 490000, 520000)
    result = replay(db, key, start)
    winner, = [row for row in result["rows"] if row["source"] == "Ct"]
    assert winner["hits"] == ["target"] and winner["baseline_minor"] == 500000
    assert winner["suppressed"] == ["observation"] and result["hit_count"] == 0


@pytest.mark.parametrize("amount,blocked", [(490000, "cooldown"), (550000, "no_match")])
def test_summary_preserves_immediate_rule_baseline(store, amount, blocked):
    key = task(store, sources=("EzTravel",), target_price_minor=500000, daily_summary=True,
               rules={"summary_time": "23:00"}, cooldown_minutes=240)
    if blocked == "cooldown":
        assert collect(store, key, 0, 499000)
    summary, = collect(store, key, 1, amount)
    assert summary["rule"] == "summary" and summary["payload"]["baseline_minor"] is None
    row = replay(store, key)["rows"][-1]
    assert row["reasons"] == ["summary"] and blocked in row["suppressed"]
    assert row["baseline_minor"] is None
    assert row["comparison_minor"] == 500000


def test_legacy_best_fare_shows_first_and_low_during_observation(series):
    start = test_best_fare.NOW
    db, key, run = configure(series, observe=True, observe_until=start + 5 * HOUR,
                             rules=None, notify_first=True, history_low=True)
    assert not run(0, 490000, 520000)
    assert not run(1, 480000, 510000)
    result = replay(db, key, start)
    assert result["hit_count"] == 0
    first, low = [row for row in result["rows"] if row["suppressed"] == ["observation"]]
    assert first["hits"] == ["first"] and first["baseline_minor"] is None
    assert low["hits"] == ["history_low"] and low["baseline_minor"] == 490000
