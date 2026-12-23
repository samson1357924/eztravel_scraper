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


@pytest.mark.parametrize("rules,notify_first", [(None, False), (None, True), ({}, False)])
def test_summary_without_immediate_conditions_has_no_false_miss(store, rules, notify_first):
    key = task(store, sources=("EzTravel",), rules=rules, daily_summary=True, notify_first=notify_first)
    collect(store, key, 0, 500000)
    collect(store, key, 1, 501000)
    first, second = replay(store, key)["rows"]
    if rules is None and not notify_first:
        assert not first["reasons"] and first["suppressed"] == ["first_muted"]
        assert second["reasons"] == ["summary"]
    else:
        assert first["reasons"] == ["summary"] and first["suppressed"] == ["summary_only"]
    assert second["suppressed"] == ["summary_only"]


def test_legacy_history_low_miss_shows_previous_low(store):
    key = task(store, sources=("EzTravel",), history_low=True)
    for hour, value in enumerate((450000, 480000, 470000)):
        collect(store, key, hour, value)
    row = replay(store, key)["rows"][-1]
    assert row["suppressed"] == ["no_match"]
    assert row["comparison_minor"] == 450000


def test_real_summary_keeps_replayed_watermark(store):
    from v3_tests.test_alerts import NOW

    key = task(store, sources=("EzTravel",), daily_summary=True, alert_ttl_minutes=180,
               rules={"summary_time": "23:00"}, target_price_minor=600000)
    for hour in (0, 1):
        collect(store, key, hour, 500000, observed=NOW)
    row = replay(store, key)["rows"][-1]
    assert row["reasons"] == ["summary"]
    assert row["suppressed"] == ["replay"]


def test_configured_first_is_an_immediate_rule(store):
    key = task(store, sources=("EzTravel",), rules={}, daily_summary=True, notify_first=True)
    collect(store, key, 0, 500000)
    row, = replay(store, key)["rows"]
    assert row["reasons"] == ["first", "summary"] and not row["suppressed"]


def test_narrowed_source_keeps_complete_side_of_scope_gap(store):
    from v3_tests import test_scoped_best
    from v3_tests.test_itinerary import nonstop, via
    from v3_tests.test_scope_record import DAY, NOW, projection

    spec = test_scoped_best.spec(rules={}).model_copy(update={"sources": ("Ct", "EzTravel")})
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    gap = dict(status="scope_gap", complete=False)
    connecting = projection(via(), 200000)
    direct = projection([nonstop()], 408200)
    direct["offers"][0]["source"] = "EzTravel"
    store.record_price(rid, DAY, "Ct", NOW, **gap, other_scopes={"connecting": connecting, "all": connecting})
    store.record_price(rid, DAY, "EzTravel", NOW, **direct, other_scopes={"connecting": gap, "all": direct})
    store.finish(rid, "scope_gap", NOW, completed=2)
    assert not replay(store, key, NOW)["hit_count"]
    assert not replay(store, key, NOW, sources=("Ct",))["hit_count"]
    assert replay(store, key, NOW, sources=("EzTravel",))["hit_count"] == 1


def test_damaged_date_does_not_identify_multiple_missing_days(store):
    from contextlib import closing
    import sqlite3

    key = task(store, days=3, sources=("EzTravel",), rules={}, notify_first=True)
    collect(store, key, 0, 500000, 501000, 502000)
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute("DELETE FROM price_observations WHERE price_minor=501000")
        conn.execute("UPDATE price_observations SET departure_date='broken' WHERE price_minor=502000")
    first, second, third = replay(store, key)["rows"]
    assert first["reasons"] == ["first"]
    assert second["suppressed"] == third["suppressed"] == ["uncollected"]
