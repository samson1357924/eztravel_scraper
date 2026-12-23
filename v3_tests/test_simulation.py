"""Compare draft replay with real evaluations in isolated temporary stores."""

from contextlib import closing
import socket
import sqlite3

import pytest
from sqlalchemy import event

from backend import simulation
from backend.contracts import TaskSpec
from v3_tests import test_alerts, test_best_fare, test_scoped_best
from v3_tests.test_alerts import NOW, HOUR, task
from v3_tests.test_best_rule_engine import configure
from v3_tests.test_source_rule_engine import collect

store = test_alerts.store
series = test_best_fare.series


def replay(store, key, start=NOW, end=None, **draft):
    saved = store.get_task(key)
    spec = TaskSpec.model_validate(saved["spec"] | draft)
    return simulation.simulate(store, key, saved["version"], spec, start, end or start + 24 * HOUR)


def compare(result, batches):
    expected = [
        (item["run_id"], item["rule"], item["payload"]["baseline_minor"])
        for batch in batches for item in batch
    ]
    assert result["run_count"] == len(batches)
    assert result["hit_count"] == len(expected) > 0
    assert not result["truncated"]
    assert [
        (row["run_id"], ",".join(sorted(row["reasons"])), row["baseline_minor"])
        for row in result["rows"] if row["reasons"]
    ] == expected


@pytest.mark.parametrize("options,amounts", [
    (dict(rules={"mode": "and"}, relative_drop_pct=10, target_price_minor=500000,
          rearm_pct=10, cooldown_minutes=180),
     [490000, 600000, 500000, 600000, 500000, 600000, 500000]),
    (dict(rules={"mode": "or", "baseline": "notified", "low_drop_minor": 10000},
          notify_first=True, history_low=True, min_drop_minor=10000),
     [650000, 649900, 640000, 639900, 629900]),
    (dict(rules={"summary_time": "23:00"}, daily_summary=True,
          target_price_minor=500000, cooldown_minutes=240), [500000, 490000, 480000]),
    (dict(target_price_minor=500000, history_low=True), [600000, 500000, 500000, 490000]),
])
def test_source_parity(store, options, amounts):
    key = task(store, sources=("EzTravel",), **options)
    batches = [collect(store, key, hour, amount) for hour, amount in enumerate(amounts)]
    result = replay(store, key)
    compare(result, batches)
    if "relative_drop_pct" in options:
        assert "and_incomplete" in result["rows"][0]["suppressed"]
        assert "cooldown" in result["rows"][4]["suppressed"]
        assert "rearm" in result["rows"][-1]["reasons"]


def test_observation_exception(series):
    start = test_best_fare.NOW
    db, key, run = configure(
        series, observe=True, observe_until=start + 5 * HOUR, target_price_minor=600000,
        rules=dict(observation_min_samples=2, observation_drop_pct=10,
                   observation_target_minor=550000),
    )
    batches = [run(0, 650000, 660000), run(1, 660000, 650000),
               run(2, 560000, 620000), run(3, 550000, 620000)]
    result = replay(db, key, start)
    compare(result, batches)
    assert any("observation" in row["suppressed"] for row in result["rows"])


def test_automatic_observation_restarts_at_simulation_start(series):
    db, key, run = configure(series, observe=True, notify_first=True, history_low=True)
    # The saved task's three-day observation period has already ended.
    start = test_best_fare.NOW + 96 * HOUR
    events = run(97, 650000, 660000)
    assert len(events) == 1
    automatic = replay(db, key, start)
    assert automatic["hit_count"] == 0
    assert any("observation" in row["suppressed"] for row in automatic["rows"])
    compare(replay(db, key, start, observe_until=start + HOUR), [events])
    assert replay(db, key, start, observe_until=start + 2 * HOUR)["hit_count"] == 0
    # Exactly three days after start, but one hour short of three days since the first quote.
    run(168, 640000, 660000)
    boundary = replay(db, key, start, start + 73 * HOUR)
    assert [row["price_minor"] for row in boundary["rows"] if row["reasons"]] == [640000]


def test_cross_source_low_excludes_partial_run(series):
    db, key, run = configure(series, history_low=True, rules=dict(low_drop_minor=10000))
    batches = [run(0, 650000, 660000), run(1, 600000, status="partial"),
               run(2, 649900, 660000), run(3, 650000, 639900)]
    result = replay(db, key, test_best_fare.NOW)
    compare(result, batches)
    assert any("incomplete" in row["suppressed"] for row in result["rows"])
    winner, = [row for row in result["rows"] if row["reasons"]]
    assert (winner["source"], winner["price_minor"]) == ("EzTravel", 639900)


def test_draft_is_read_only_and_isolated(store, monkeypatch):
    key = task(store, sources=("EzTravel",), rules={}, target_price_minor=100000)
    other = task(store, sources=("EzTravel",), rules={}, notify_first=True)
    collect(store, other, 0, 400000)
    assert not collect(store, key, 1, 500000)
    assert not collect(store, key, 2, 450000)

    def reject(*args, **kwargs):
        pytest.fail("unexpected external I/O")

    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket, "getaddrinfo", reject)

    @event.listens_for(store.engine, "before_cursor_execute")
    def check_sql(conn, cursor, statement, parameters, context, executemany):
        assert statement.strip().split()[0].upper() in {"SELECT", "PRAGMA", "BEGIN", "WITH"}

    with closing(sqlite3.connect(store.path)) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()
        result = replay(store, key, NOW + HOUR, NOW + 2 * HOUR, notify_first=True)
        assert replay(store, key, NOW + HOUR, NOW + 2 * HOUR, notify_first=True) == result
        assert before == observer.execute("PRAGMA data_version").fetchone()
    assert result["run_count"] == result["hit_count"] == 1
    row, = result["rows"]
    assert row["price_minor"] == 500000 and row["reasons"] == ["first"]
    assert row["baseline_minor"] is None
    assert "never echo" not in str(result)


def test_unusable_observations(store):
    key = task(store, sources=("EzTravel",), rules={}, target_price_minor=600000,
               alert_ttl_minutes=30)
    test_alerts.collect(store, key, 0, 450000, status="cancelled")
    test_alerts.collect(store, key, 1, "sold_out", status="empty")
    collect(store, key, 2, 450000, observed=NOW + HOUR)
    now = NOW + 3 * HOUR
    rid = store.enqueue(key, now)["id"]
    assert store.claim(now)["id"] == rid
    store.record_price(rid, test_alerts.DAY, "EzTravel", NOW - HOUR, "price", 400000,
                       diagnostic={"cached": True})
    store.finish(rid, "succeeded", now, completed=1)
    result = replay(store, key)
    assert result["hit_count"] == 0
    assert result["run_count"] == 4
    codes = {code for row in result["rows"] for code in row["suppressed"]}
    assert {"cancelled", "expired", "cached"} <= codes
    assert replay(store, key, sources=("Ct",))["hit_count"] == 0


def test_truncation_replays_earliest_prefix(store, monkeypatch):
    key = task(store, sources=("EzTravel",), rules={}, history_low=True)
    monkeypatch.setattr(simulation, "MAX_RUNS", 2)
    for hour, amount in enumerate([650000, 600000]):
        collect(store, key, hour, amount)
    before = replay(store, key)
    assert not before["truncated"]
    collect(store, key, 2, 400000)
    after = replay(store, key)
    assert after["truncated"]
    assert after["rows"] == before["rows"]
    assert after["hit_count"] == before["hit_count"] == 1


def test_unsaved_dedupe_switch(store):
    key = task(store, sources=("EzTravel",), rules={}, target_price_minor=500000)
    batches = [collect(store, key, hour, 500000) for hour in range(2)]
    result = replay(store, key)
    compare(result, batches)
    assert "duplicate" in result["rows"][1]["suppressed"]
    assert replay(store, key, rules={"dedupe": False})["hit_count"] == 2


def test_observation_mean_has_no_lookahead(series):
    start = test_best_fare.NOW
    db, key, run = configure(
        series, observe=True, observe_until=start + 2 * HOUR,
        min_drop_minor=50000, rules=dict(baseline="observation_mean"),
    )
    batches = [run(0, 650000, 660000), run(1, 800000, 750000),
               run(2, 655000, 660000), run(3, 650000, 660000)]
    result = replay(db, key, start)
    compare(result, batches)
    run(4, 100000, 200000)
    assert replay(db, key, start, start + 4 * HOUR) == result


def test_draft_selects_retained_connecting_quote(store):
    start = test_scoped_best.NOW
    key = store.create_task(test_scoped_best.spec(rules={}), start)["id"]
    test_scoped_best.record(store, key, 0, 200000, direct=408200)
    result = replay(store, key, start, direct_only=False, connecting_only=True)
    row, = result["rows"]
    assert row["reasons"] == ["first"] and row["price_minor"] == 200000
    assert replay(store, key, start)["rows"][0]["price_minor"] == 408200


def test_cached_quote_uses_original_timestamp(store):
    key = task(store, sources=("EzTravel",), rules={"dedupe": False}, target_price_minor=500000)
    batches = []
    for minutes in (1, 2):
        now = NOW + minutes * test_alerts.MINUTE
        rid = store.enqueue(key, now)["id"]
        assert store.claim(now)["id"] == rid
        store.record_price(rid, test_alerts.DAY, "EzTravel", NOW, "price", 400000,
                           diagnostic={"cached": True})
        store.finish(rid, "succeeded", now, completed=1)
        batches.append(test_alerts.evaluate_run(store, rid, now, ["line"]))
        store.evaluation_complete(rid)
    result = replay(store, key)
    compare(result, batches)
    assert result["hit_count"] == 1
    assert "cached" in result["rows"][1]["suppressed"]


def test_hit_does_not_drop_independent_suppressions(store):
    # A summary hit during cooldown keeps cooldown context; no contradictory no_match.
    key = task(store, sources=("EzTravel",), rules={"summary_time": "23:00"},
               daily_summary=True, target_price_minor=500000, cooldown_minutes=240)
    for hour, amount in enumerate([500000, 490000, 480000]):
        collect(store, key, hour, amount)
    result = replay(store, key)
    hits = [row for row in result["rows"] if row["reasons"]]
    assert hits
    assert not any("no_match" in row["suppressed"] for row in hits)
    summary_hits = [row for row in hits if "summary" in row["reasons"]]
    assert any("cooldown" in row["suppressed"] for row in summary_hits)


def test_empty_history_and_interval_limits(store):
    key = task(store, rules={}, notify_first=True)
    assert replay(store, key) == dict(run_count=0, hit_count=0, truncated=False, rows=[])
    for end in (NOW, NOW - HOUR, NOW + 366 * 24 * HOUR + HOUR):
        with pytest.raises(ValueError):
            replay(store, key, end=end)


def test_clock_rollback_preserves_earlier_hits(store, monkeypatch):
    key = task(store, sources=("EzTravel",), rules={}, notify_first=True)
    collect(store, key, 2, 400000)  # causal first, later finished_at
    collect(store, key, 1, 500000)  # causal second, clock rolled back
    result = replay(store, key)
    # Causal order: first-collected run is replayed first despite later finished_at.
    assert [row["price_minor"] for row in result["rows"]] == [400000, 500000]
    assert result["rows"][0]["reasons"] == ["first"]
    # The later-collected rolled-back run must not become baseline before it existed.
    assert result["rows"][1]["reasons"] == []
    # A finished_at window containing only the rolled-back run replays that run alone.
    rolled_back_only = replay(store, key, end=NOW + 2 * HOUR)
    assert [row["price_minor"] for row in rolled_back_only["rows"]] == [500000]
    assert rolled_back_only["rows"][0]["reasons"] == ["first"]
    monkeypatch.setattr(simulation, "MAX_RUNS", 1)
    truncated = replay(store, key)
    assert truncated["truncated"]
    assert truncated["rows"] == result["rows"][:1]


@pytest.mark.parametrize("status", ["failed", "scope_gap", "partial"])
def test_complete_alternate_scope_survives_selected_failure(store, status):
    from backend.schema import runs

    s = test_scoped_best
    key = store.create_task(s.spec(rules={}), s.NOW)["id"]
    rid, _ = s.record(store, key, 0, 200000, None)
    # Only the selected direct fare failed. Vary the original settlement
    # while keeping the same independently complete connecting projection.
    with store.write() as conn:
        conn.execute(runs.update().where(runs.c.id == rid).values(status=status))
    s.record(store, key, 1, 250000)
    s.record(store, key, 2, 190000)
    result = replay(store, key, s.NOW, direct_only=False, connecting_only=True)
    first, higher, lower = result["rows"]
    assert first["price_minor"] == 200000 and first["reasons"] == ["first"]
    assert not higher["reasons"]
    assert lower["reasons"] == ["history_low"]
    assert lower["baseline_minor"] == 200000

def test_narrowed_sources_promote_complete_subset(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]

    def run(hour, ct=None, ez=None):
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        completed = 0
        if ct is not None:
            store.record_price(rid, test_alerts.DAY, "Ct", t, "price", ct, complete=True)
            completed += 1
        if ez is not None:
            store.record_price(rid, test_alerts.DAY, "EzTravel", t, "price", ez, complete=True)
            completed += 1
        store.finish(rid, "partial", t, completed=completed)
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    # Original dual-source task: Ct missing each round, EzTravel complete.
    run(0, ez=650000)
    run(1, ez=600000)

    dual = replay(store, key)
    assert dual["hit_count"] == 0
    assert any("incomplete" in row["suppressed"] for row in dual["rows"])

    narrowed = replay(store, key, sources=("EzTravel",))
    single = task(store, sources=("EzTravel",), history_low=True,
                  rules=dict(low_drop_minor=10000))
    for hour, amount in enumerate([650000, 600000]):
        collect(store, single, hour, amount)
    expected = replay(store, single)
    assert narrowed["hit_count"] == expected["hit_count"] == 1
    pick = lambda rows: [(r["departure_date"], r["price_minor"], r["reasons"], r["baseline_minor"])
                         for r in rows if r["reasons"]]
    assert pick(narrowed["rows"]) == pick(expected["rows"])

def test_narrowed_sources_do_not_promote_missing_required_source(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]
    t = NOW + 2 * HOUR
    rid = store.enqueue(key, t)["id"]
    assert store.claim(t)["id"] == rid
    store.record_price(rid, test_alerts.DAY, "EzTravel", t, "price", 500000, complete=True)
    store.finish(rid, "partial", t, completed=1)
    test_alerts.evaluate_run(store, rid, t, ["telegram"])
    store.evaluation_complete(rid)

    narrowed = replay(store, key, sources=("Ct",))
    assert narrowed["hit_count"] == 0
    assert any("uncollected" in row["suppressed"] or "incomplete" in row["suppressed"] for row in narrowed["rows"])



def test_narrowed_sources_do_not_promote_dirty_partial(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]

    def run(hour, ct=None, ez=None):
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        completed = 0
        if ct is not None:
            store.record_price(rid, test_alerts.DAY, "Ct", t, "price", ct, complete=True)
            completed += 1
        if ez is not None:
            store.record_price(rid, test_alerts.DAY, "EzTravel", t, "price", ez, complete=True)
            completed += 1
        store.finish(rid, "partial", t, completed=completed)
        with store.write() as conn:
            conn.exec_driver_sql("UPDATE runs SET error='provider' WHERE id=?", (rid,))
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, ez=650000)
    run(1, ez=600000)

    narrowed = replay(store, key, sources=("EzTravel",))
    assert narrowed["hit_count"] == 0
    assert any(row["suppressed"] for row in narrowed["rows"])

def test_narrowed_sources_promote_excluded_source_stop(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]

    def run(hour, amount):
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        # Ct complete; EzTravel stopped (excluded in narrowed draft).
        store.record_price(rid, test_alerts.DAY, "Ct", t, "price", amount, complete=True)
        store.finish(
            rid, "partial", t, completed=1, requests=1, error="rate_limited",
            stop_detail="http_429", stop_source="EzTravel", stop_origin="response",
        )
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, 650000)
    run(1, 600000)

    narrowed = replay(store, key, sources=("Ct",))
    single = task(store, sources=("Ct",), history_low=True,
                  rules=dict(low_drop_minor=10000))
    for hour, amount in enumerate([650000, 600000]):
        collect(store, single, hour, amount, source="Ct")
    expected = replay(store, single)
    assert narrowed["hit_count"] == expected["hit_count"] == 1
    pick = lambda rows: [(r["departure_date"], r["price_minor"], r["reasons"], r["baseline_minor"])
                         for r in rows if r["reasons"]]
    assert pick(narrowed["rows"]) == pick(expected["rows"])


def test_narrowed_sources_do_not_promote_retained_source_error(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]

    def run(hour, amount):
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        # Ct complete; EzTravel missing. Stop is attributed to retained Ct
        # (contract-shaped) so promotion must fail closed.
        store.record_price(rid, test_alerts.DAY, "Ct", t, "price", amount, complete=True)
        store.finish(
            rid, "partial", t, completed=1, requests=1, error="rate_limited",
            stop_detail="http_429", stop_source="Ct", stop_origin="response",
        )
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, 650000)
    run(1, 600000)

    narrowed = replay(store, key, sources=("Ct",))
    assert narrowed["hit_count"] == 0
    assert not any(row["reasons"] for row in narrowed["rows"])


def test_narrowed_sources_do_not_promote_unknown_global_error(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]

    def run(hour, amount):
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        store.record_price(rid, test_alerts.DAY, "Ct", t, "price", amount, complete=True)
        store.finish(rid, "partial", t, completed=1)
        with store.write() as conn:
            conn.exec_driver_sql(
                "UPDATE runs SET error='provider', stop_source=NULL WHERE id=?", (rid,)
            )
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, 650000)
    run(1, 600000)

    narrowed = replay(store, key, sources=("Ct",))
    assert narrowed["hit_count"] == 0


def test_narrowed_sources_do_not_promote_malformed_stop_contract(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]

    def run(hour, amount):
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        store.record_price(rid, test_alerts.DAY, "Ct", t, "price", amount, complete=True)
        store.finish(rid, "partial", t, completed=1)
        # Excluded source is named, but error/stop contract is inconsistent.
        with store.write() as conn:
            conn.exec_driver_sql(
                """
                UPDATE runs
                SET error='provider', stop_source='EzTravel',
                    stop_detail=NULL, stop_origin=NULL, requests=0
                WHERE id=?
                """,
                (rid,),
            )
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, 650000)
    run(1, 600000)

    narrowed = replay(store, key, sources=("Ct",))
    assert narrowed["hit_count"] == 0


def test_narrowed_sources_promote_excluded_source_stop_with_scope_switch(store):
    spec = test_scoped_best.spec().model_copy(update=dict(
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    day = spec.start_date
    key = store.create_task(spec, NOW)["id"]

    def run(hour, amount):
        from v3_tests.test_itinerary import nonstop, via
        from v3_tests.test_scope_record import projection
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        # Direct selected + connecting retained for Ct; EzTravel stopped (excluded).
        direct = projection([nonstop()], amount + 100000)
        connecting = projection(via(), amount)
        offers = sorted(
            (direct["offers"][0], connecting["offers"][0]),
            key=lambda item: item["price_minor"],
        )
        store.record_price(
            rid, day, "Ct", t, "price", amount + 100000,
            complete=True, offers=direct["offers"],
            other_scopes={
                "connecting": connecting,
                "all": dict(status="price", complete=True, price_minor=offers[0]["price_minor"], offers=offers),
            },
        )
        store.finish(
            rid, "partial", t, completed=1, requests=1, error="rate_limited",
            stop_detail="http_429", stop_source="EzTravel", stop_origin="response",
        )
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, 650000)
    run(1, 600000)

    narrowed = replay(store, key, sources=("Ct",), direct_only=False, connecting_only=True)
    single = store.create_task(
        spec.model_copy(update=dict(sources=("Ct",), direct_only=False, connecting_only=True)), NOW
    )["id"]
    for hour, amount in enumerate([650000, 600000]):
        from v3_tests.test_itinerary import nonstop, via
        from v3_tests.test_scope_record import projection
        t = NOW + hour * HOUR
        rid = store.enqueue(single, t)["id"]
        store.claim(t)
        connecting = projection(via(), amount)
        direct = projection([nonstop()], amount + 100000)
        offers = sorted(
            (direct["offers"][0], connecting["offers"][0]),
            key=lambda item: item["price_minor"],
        )
        store.record_price(
            rid, day, "Ct", t, "price", amount,
            complete=True, offers=connecting["offers"],
            other_scopes={
                "direct": direct,
                "all": dict(status="price", complete=True, price_minor=offers[0]["price_minor"], offers=offers),
            },
        )
        store.finish(rid, "succeeded", t, completed=1)
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)
    expected = replay(store, single)
    assert narrowed["hit_count"] == expected["hit_count"] == 1
    pick = lambda rows: [(r["departure_date"], r["price_minor"], r["reasons"], r["baseline_minor"])
                         for r in rows if r["reasons"]]
    assert pick(narrowed["rows"]) == pick(expected["rows"])


def test_narrowed_scope_switch_does_not_promote_retained_source_error(store):
    spec = test_scoped_best.spec().model_copy(update=dict(
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    day = spec.start_date
    key = store.create_task(spec, NOW)["id"]

    def run(hour, amount):
        from v3_tests.test_itinerary import nonstop, via
        from v3_tests.test_scope_record import projection
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        direct = projection([nonstop()], amount + 100000)
        connecting = projection(via(), amount)
        offers = sorted(
            (direct["offers"][0], connecting["offers"][0]),
            key=lambda item: item["price_minor"],
        )
        store.record_price(
            rid, day, "Ct", t, "price", amount + 100000,
            complete=True, offers=direct["offers"],
            other_scopes={
                "connecting": connecting,
                "all": dict(status="price", complete=True, price_minor=offers[0]["price_minor"], offers=offers),
            },
        )
        # Error attributed to retained source Ct - must not promote.
        store.finish(
            rid, "partial", t, completed=1, requests=1, error="rate_limited",
            stop_detail="http_429", stop_source="Ct", stop_origin="response",
        )
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, 650000)
    run(1, 600000)

    narrowed = replay(store, key, sources=("Ct",), direct_only=False, connecting_only=True)
    assert narrowed["hit_count"] == 0


def test_narrowed_sources_do_not_promote_incomplete_evidence(store):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct", "EzTravel"), history_low=True, notify_first=False,
        rules=dict(low_drop_minor=10000),
    ))
    key = store.create_task(spec, NOW)["id"]

    def run(hour, amount):
        t = NOW + hour * HOUR
        rid = store.enqueue(key, t)["id"]
        assert store.claim(t)["id"] == rid
        store.record_price(rid, test_alerts.DAY, "EzTravel", t, "price", amount, complete=False)
        store.finish(rid, "partial", t, completed=1)
        test_alerts.evaluate_run(store, rid, t, ["telegram"])
        store.evaluation_complete(rid)

    run(0, 650000)
    run(1, 600000)

    narrowed = replay(store, key, sources=("EzTravel",))
    assert narrowed["hit_count"] == 0
    assert any("incomplete" in row["suppressed"] for row in narrowed["rows"])


def test_target_hit_keeps_incomplete_coverage_suppression(store):
    from datetime import timedelta as _td
    spec = test_best_fare.SPEC.model_copy(update=dict(
        best_fare=False,
        start_date=test_alerts.DAY,
        end_date=test_alerts.DAY + _td(days=1),
        sources=("Ct",), target_price_minor=600000, range_lowest=True, rules={},
    ))
    key = store.create_task(spec, NOW)["id"]
    t = NOW + 2 * HOUR
    rid = store.enqueue(key, t)["id"]
    store.claim(t)
    # Only one of two required days collected; target hit still fires.
    store.record_price(rid, test_alerts.DAY, "Ct", t, "price", 500000, complete=True)
    store.finish(rid, "partial", t, completed=1)
    test_alerts.evaluate_run(store, rid, t, ["telegram"])
    store.evaluation_complete(rid)

    result = replay(store, key)
    hits = [row for row in result["rows"] if row["reasons"]]
    assert hits
    assert any("target" in row["reasons"] for row in hits)
    assert all("incomplete_coverage" in row["suppressed"] for row in hits)


def test_hit_keeps_replay_and_incomplete_coverage_suppressions(store, monkeypatch):
    spec = test_best_fare.SPEC.model_copy(update=dict(
        start_date=test_alerts.DAY, end_date=test_alerts.DAY,
        sources=("Ct",), target_price_minor=600000, rules={},
    ))
    key = store.create_task(spec, NOW)["id"]
    t = NOW + 2 * HOUR
    rid = store.enqueue(key, t)["id"]
    store.claim(t)
    store.record_price(rid, test_alerts.DAY, "Ct", t, "price", 500000, complete=True)
    store.finish(rid, "succeeded", t, completed=1)
    test_alerts.evaluate_run(store, rid, t, ["telegram"])
    store.evaluation_complete(rid)

    real = simulation.alerts.evaluate_run

    def fake(memory, run_id, now, channels, trace=None):
        events = real(memory, run_id, now, channels, trace=trace)
        for item in (trace or []):
            item.setdefault("suppressed", [])
            if "replay" not in item["suppressed"]:
                item["suppressed"].append("replay")
            if "incomplete_coverage" not in item["suppressed"]:
                item["suppressed"].append("incomplete_coverage")
        for payload in events:
            payload["reasons"] = list(dict.fromkeys([*payload.get("reasons", []), "summary", "target"]))
        return events

    monkeypatch.setattr(simulation.alerts, "evaluate_run", fake)
    result = replay(store, key)
    hits = [row for row in result["rows"] if row["reasons"]]
    assert hits
    assert all("replay" in row["suppressed"] for row in hits)
    assert all("incomplete_coverage" in row["suppressed"] for row in hits)
    assert all("no_match" not in row["suppressed"] for row in hits)
