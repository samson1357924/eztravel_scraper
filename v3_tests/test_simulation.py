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


@pytest.mark.parametrize("status", ["failed", "scope_gap", "partial", "empty"])
def test_complete_alternate_scope_survives_selected_failure(store, status):
    from backend.schema import price_observations, runs

    s = test_scoped_best
    key = store.create_task(s.spec(rules={}), s.NOW)["id"]
    rid, _ = s.record(store, key, 0, 200000, None)
    # Only the selected direct fare failed. Vary the original settlement
    # while keeping the same independently complete connecting projection.
    with store.write() as conn:
        conn.execute(runs.update().where(runs.c.id == rid).values(status=status))
        if status == "empty":
            # Historical sold-out direct projection alongside a connecting fare.
            conn.execute(price_observations.update().where(
                price_observations.c.run_id == rid, price_observations.c.selected,
            ).values(status="sold_out", complete=True))
    if status == "empty":
        assert replay(store, key, s.NOW)["rows"][0]["suppressed"] == ["sold_out"]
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


@pytest.mark.parametrize("days,sources", [(1, ("Ct", "EzTravel")), (2, ("EzTravel",))])
def test_partial_coverage_is_complete_for_narrower_best_fare_draft(store, days, sources):
    settings = dict(rules={}, notify_first=True, history_low=True)
    key = task(store, days=days, sources=sources, best_fare=days == 1, **settings)
    draft = dict(sources=("EzTravel",), end_date=test_alerts.DAY, best_fare=True)
    control = task(store, sources=("EzTravel",), best_fare=True, **settings)
    batches = []
    for hour, amount in enumerate([500000, 600000, 450000]):
        collect(store, key, hour, amount)
        batches.extend(collect(store, control, hour, amount))
    if days == 1:
        assert replay(store, key)["hit_count"] == 0
    result = replay(store, key, **draft)
    assert result["hit_count"] == len(batches) == 2
    assert [(r["reasons"], r["baseline_minor"]) for r in result["rows"] if r["reasons"]] == [
        (event["payload"]["reasons"], event["payload"]["baseline_minor"]) for event in batches
    ] == [(["first"], None), (["history_low"], 500000)]


def test_narrowed_best_fare_still_requires_complete_and_eligible_slot(store):
    key = task(store, best_fare=True, rules={}, notify_first=True)
    collect(store, key, 0, 500000, complete=False)
    test_alerts.collect(store, key, 1, 400000, status="cancelled")
    collect(store, key, 2, 300000, source="Ct")
    result = replay(store, key, sources=("EzTravel",))
    assert not result["hit_count"]
    assert [row["suppressed"] for row in result["rows"]] == [
        ["incomplete"], ["cancelled"], ["uncollected"]
    ]


@pytest.mark.parametrize("damaged", [b"", b"\xff", b"a" * 129])
def test_bad_run_id_is_flagged_without_hiding_following_round(store, damaged):
    key = task(store, sources=("EzTravel",), rules={}, notify_first=True)
    first, = collect(store, key, 0, 490000)
    assert not collect(store, key, 1, 510000)
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute("UPDATE runs SET id=CAST(? AS TEXT) WHERE id=?", (damaged, first["run_id"]))
    result = replay(store, key)
    assert result["run_count"] == 2 and not result["truncated"]
    invalid, valid = result["rows"]
    assert invalid["suppressed"] == ["invalid"] and invalid["run_id"].startswith("invalid-")
    assert valid["reasons"] == ["first"] and valid["price_minor"] == 510000


@pytest.mark.parametrize("bad_day", [b"invalid", b"\xff", b"20270302"])
def test_bad_departure_preserves_other_days_and_their_history(store, bad_day):
    day = test_alerts.DAY
    key = task(store, days=2, sources=("EzTravel",), rules={}, notify_first=True)
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    for offset in range(2):
        store.record_price(rid, day + offset * 24 * HOUR, "EzTravel", NOW, "price", 500000)
    store.finish(rid, "succeeded", NOW, completed=2)
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute(
            "UPDATE price_observations SET departure_date=CAST(? AS TEXT) "
            "WHERE run_id=? AND departure_date<>?", (bad_day, rid, day.isoformat()),
        )
    first = test_alerts.evaluate_run(store, rid, NOW, ["line"])
    store.evaluation_complete(rid)
    later = collect(store, key, 1, 500000, 501000)
    result = replay(store, key)
    compare(result, [first, later])
    valid, invalid, repeated, new_day = result["rows"]
    assert valid["reasons"] == new_day["reasons"] == ["first"]
    assert not repeated["reasons"]
    assert invalid["suppressed"] == ["invalid"] and invalid["price_minor"] is None

    ranged = replay(store, key, range_lowest=True, daily_summary=True)
    assert ranged["rows"][0]["reasons"] == ["first"]
    assert "incomplete_coverage" in ranged["rows"][0]["suppressed"]
    narrow = replay(store, key, best_fare=True, end_date=day)
    assert narrow["hit_count"] == 1 and narrow["rows"][0]["reasons"] == ["first"]
    assert not narrow["rows"][1]["reasons"]
    expanded = replay(store, key, end_date=day + 48 * HOUR)
    assert expanded["rows"][2]["suppressed"] == ["uncollected"]


def test_invalid_slot_cannot_supply_cross_source_coverage(store):
    key = task(store, rules={}, notify_first=True)
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    for source in ("Ct", "EzTravel"):
        store.record_price(rid, test_alerts.DAY, source, NOW, "price", 500000)
    store.finish(rid, "succeeded", NOW, completed=2)
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute(
            "UPDATE price_observations SET observed_at='invalid' WHERE run_id=? AND source='Ct'",
            (rid,),
        )
    bad, good = replay(store, key)["rows"]
    assert bad["suppressed"] == ["invalid"] and not bad["reasons"]
    assert good["reasons"] == ["first"]
    result = replay(store, key, best_fare=True)
    assert result["hit_count"] == 0
    assert [row["suppressed"] for row in result["rows"]] == [["invalid"], ["incomplete"]]


@pytest.mark.parametrize("stop_source,missing", [
    ("EzTravel", False), ("Ct", False), (None, False), ("EzTravel", True),
])
def test_worker_failed_direct_round_requires_complete_alternate_and_excluded_stop(
    store, stop_source, missing,
):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from backend.detail import StopQuery
    from backend.worker import Worker
    from v3_tests.test_itinerary import via
    from v3_tests.test_scope_record import projection

    now = test_scoped_best.NOW
    spec = test_scoped_best.spec(rules={}).model_copy(update={"sources": ("Ct", "EzTravel")})
    key = store.create_task(spec, now)["id"]
    gap = dict(status="scope_gap", complete=False)
    connecting = gap if missing else projection(via(), 200000)

    class Provider:
        def fetch(self, spec, day, source, when):
            if source == "EzTravel":
                raise StopQuery(
                    "rate_limited", requests=1, detail="http_429", source=stop_source, origin="response"
                )
            return dict(
                **gap, observed_at=when, requests=1,
                other_scopes={"connecting": connecting, "all": connecting},
            )

    channels = Mock()
    worker = Worker(
        store.path.parent, provider_factory=lambda *_args, **_kwargs: nullcontext(Provider()),
        now=lambda: now, channels=channels,
    )
    store.enqueue(key, now)
    run = worker.run_one(store.claim(now))
    assert run["status"] == "failed" and run["error"] == "rate_limited"
    assert (run["completed"], run["planned"], run["requests"]) == (1, 2, 2)
    assert run["stop_origin"] == "response" and run["stop_source"] == stop_source
    assert not channels.mock_calls
    assert not replay(store, key, now, sources=("Ct",))["hit_count"]
    assert not replay(store, key, now, direct_only=False, connecting_only=True)["hit_count"]
    draft = dict(sources=("Ct",), direct_only=False, connecting_only=True)
    result = replay(store, key, now, **draft)
    if missing or stop_source != "EzTravel":
        assert not result["hit_count"]
        return

    # Compare with a complete same-draft run using the identical projection.
    control = store.create_task(spec.model_copy(update=draft), now)["id"]
    rid = store.enqueue(control, now)["id"]
    assert store.claim(now)["id"] == rid
    store.record_price(
        rid, spec.start_date, "Ct", now, **connecting, other_scopes={"direct": gap, "all": connecting}
    )
    store.finish(rid, "succeeded", now, completed=1)
    event, = test_alerts.evaluate_run(store, rid, now, ["line"])
    winner, = result["rows"]
    assert winner["price_minor"] == event["payload"]["price_minor"] == 200000
    assert winner["reasons"] == event["payload"]["reasons"] == ["first"]


@pytest.mark.parametrize(
    "requests, detail", [(-1, "http_429"), (0, "http_429"), (1, "access_page")]
)
def test_invalid_detail_stop_cannot_prove_excluded_source(store, requests, detail):
    key = task(store, best_fare=True, rules={}, notify_first=True)
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    store.record_price(rid, test_alerts.DAY, "Ct", NOW, "price", 500000)
    store.finish(
        rid, "partial", NOW, completed=1, requests=1, error="rate_limited",
        stop_detail="http_429", stop_source="EzTravel", stop_origin="response",
    )
    assert replay(store, key, sources=("Ct",))["hit_count"] == 1
    # Simulate damaged historical storage, outside the normal writer contract.
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute(
            "UPDATE runs SET requests=?, stop_detail=? WHERE id=?",
            (requests, detail, rid),
        )
    assert not replay(store, key, sources=("Ct",))["hit_count"]


@pytest.mark.parametrize("all_expired", [False, True])
def test_failed_alternate_filters_ttl_per_day_without_granting_coverage(store, all_expired):
    from contextlib import nullcontext
    from datetime import date, datetime, timedelta
    from unittest.mock import Mock

    from backend.detail import StopQuery
    from backend.worker import Worker
    from v3_tests.test_itinerary import via
    from v3_tests.test_scope_record import DAY, NOW, projection

    second = DAY + timedelta(days=1)
    spec = TaskSpec(
        name="TTL", origin="BKI", destination="TPE", start_date=DAY, end_date=second,
        direct_only=True, retain_connecting=True, sources=("Ct", "EzTravel"),
        notify_first=True, target_price_minor=500000, alert_ttl_minutes=1, rules={"mode": "or"},
    )
    key = store.create_task(spec, NOW)["id"]
    gap = dict(status="scope_gap", complete=False)
    clock = NOW
    elapsed = timedelta(seconds=90)

    class Provider:
        def fetch(self, spec, day, source, when):
            nonlocal clock
            if day == second and source == "EzTravel":
                if all_expired:
                    clock += elapsed
                raise StopQuery(
                    "rate_limited", requests=1, detail="http_429", source=source, origin="response"
                )
            fare = projection(via(), 200000)
            offer, = fare["offers"]
            offer["source"] = source
            for leg in offer["itinerary"]["legs"]:
                for field in ("departure", "arrival"):
                    leg[field] = (datetime.fromisoformat(leg[field]) + (day - DAY)).isoformat()
            if day == DAY and source == "Ct":
                clock += elapsed
            return dict(
                **gap, observed_at=when, requests=1,
                other_scopes={"connecting": fare, "all": fare},
            )

    channels = Mock()
    worker = Worker(
        store.path.parent, provider_factory=lambda *_args, **_kwargs: nullcontext(Provider()),
        now=lambda: clock, channels=channels,
    )
    store.enqueue(key, NOW)
    run = worker.run_one(store.claim(NOW))
    assert (run["status"], run["error"], run["stop_source"]) == ("failed", "rate_limited", "EzTravel")
    assert (run["completed"], run["planned"], run["requests"]) == (3, 4, 4)
    assert datetime.fromisoformat(run["finished_at"]) == clock
    assert not channels.mock_calls
    retained = store.list_prices(key, source="Ct", scope="connecting")
    assert {datetime.fromisoformat(row["observed_at"]) for row in retained} == {NOW, NOW + elapsed}
    assert all(row["complete"] and not row["selected"] for row in retained)

    draft = dict(sources=("Ct",), direct_only=False, connecting_only=True)
    end = clock + timedelta(seconds=1)
    # A stale observation never qualifies for a single-day best-fare decision.
    assert not replay(store, key, NOW, end, **draft, end_date=DAY, best_fare=True)["hit_count"]
    assert replay(store, key, NOW, end, **draft, start_date=second, best_fare=True)["hit_count"] == (
        0 if all_expired else 1
    )

    coverage = dict(range_lowest=True, daily_summary=True)
    require_all = dict(coverage, rules={"mode": "and"})
    # Extending the TTL makes the original two-day coverage usable again.
    complete = replay(store, key, NOW, end, **draft, **require_all, alert_ttl_minutes=5)
    assert complete["hit_count"] == 1
    assert set(complete["rows"][0]["reasons"]) == {"first", "target", "range_lowest", "summary"}

    for options in ({}, coverage, require_all):
        # Run the formal evaluator against the exact retained prices and times.
        control_spec = TaskSpec.model_validate(spec.model_dump() | draft | options)
        control = store.create_task(control_spec, NOW)["id"]
        rid = store.enqueue(control, NOW)["id"]
        assert store.claim(NOW)["id"] == rid
        for row in retained:
            fare = {field: row[field] for field in ("status", "complete", "price_minor", "offers")}
            store.record_price(
                rid, date.fromisoformat(row["departure_date"]), "Ct",
                datetime.fromisoformat(row["observed_at"]), **fare,
                other_scopes={"direct": gap, "all": fare},
            )
        store.finish(rid, "succeeded", clock, completed=2, requests=2)
        events = test_alerts.evaluate_run(store, rid, clock, ["line"])
        store.evaluation_complete(rid)
        result = replay(store, key, NOW, end, **draft, **options)
        expected = int(not all_expired and options != require_all)
        assert result["hit_count"] == len(events) == expected
        stale, later = result["rows"]
        assert stale["suppressed"] == ["expired"] and not stale["reasons"]
        if all_expired:
            assert later["suppressed"] == ["expired"] and not later["reasons"]
            continue
        if options:
            assert "incomplete_coverage" in later["suppressed"]
        if expected:
            payload = events[0]["payload"]
            assert later["departure_date"] == payload["departure_date"] == second.isoformat()
            assert later["price_minor"] == payload["price_minor"] == 200000
            assert later["reasons"] == payload["reasons"] == ["first", "target"]
        else:
            assert "and_incomplete" in later["suppressed"]


def test_expired_alternate_advances_best_fare_watermark_across_clock_rollback(store):
    from contextlib import nullcontext
    from datetime import datetime, timedelta
    from unittest.mock import Mock

    from backend.best_fare import samples
    from backend.detail import StopQuery
    from backend.worker import Worker
    from v3_tests.test_itinerary import via
    from v3_tests.test_scope_record import DAY, NOW, projection

    spec = test_scoped_best.spec(
        rules={}, target_price_minor=500000, alert_ttl_minutes=1,
    ).model_copy(update={"sources": ("Ct", "EzTravel")})
    key = store.create_task(spec, NOW)["id"]
    gap = dict(status="scope_gap", complete=False)
    clock = NOW
    stop = NOW + timedelta(seconds=5)
    late = NOW + timedelta(seconds=90)
    corrected = NOW + timedelta(seconds=30)

    class Provider:
        def fetch(self, spec, day, source, when):
            nonlocal clock
            if when == stop:
                assert source == "EzTravel"
                clock = late
                raise StopQuery(
                    "rate_limited", requests=1, detail="http_429", source=source, origin="response"
                )
            if when == NOW:
                assert source == "Ct"
                clock = stop
            cached = source == "Ct" and when == corrected
            fare = projection(via(), 200000)
            fare["offers"][0]["source"] = source
            return dict(
                **gap, observed_at=NOW if cached else when, requests=0 if cached else 1,
                diagnostic={"cached": cached}, other_scopes={"connecting": fare, "all": fare},
            )

    channels = Mock()
    channels.enabled.return_value = []
    worker = Worker(
        store.path.parent, provider_factory=lambda *_args, **_kwargs: nullcontext(Provider()),
        now=lambda: clock, channels=channels,
    )
    store.enqueue(key, NOW)
    first = worker.run_one(store.claim(NOW))
    assert (first["status"], first["stop_source"], first["completed"]) == ("failed", "EzTravel", 1)
    assert datetime.fromisoformat(first["finished_at"]) == late
    clock = corrected
    store.enqueue(key, clock)
    second = worker.run_one(store.claim(clock))
    assert (second["status"], second["error"], second["requests"]) == ("scope_gap", None, 1)
    assert datetime.fromisoformat(second["finished_at"]) == corrected
    cached, = store.list_prices(key, source="Ct", run_id=second["id"])
    assert cached["diagnostic"]["cached"] is True
    channels.send.assert_not_called()

    # The formal evaluator advances the source watermark before checking TTL.
    draft = dict(sources=("Ct",), direct_only=False, connecting_only=True)
    control_spec = spec.model_copy(update=draft)
    control = store.create_task(control_spec, NOW)["id"]
    for run, started, finished in ((first, NOW, late), (second, corrected, corrected)):
        row, = store.list_prices(key, source="Ct", scope="connecting", run_id=run["id"])
        assert datetime.fromisoformat(row["observed_at"]) == NOW
        assert row["complete"] and row["price_minor"] == 200000
        fare = {field: row[field] for field in ("status", "complete", "price_minor", "offers")}
        rid = store.enqueue(control, started)["id"]
        assert store.claim(started)["id"] == rid
        store.record_price(
            rid, DAY, "Ct", NOW, **fare, diagnostic={"cached": run is second},
            other_scopes={"direct": gap, "all": fare},
        )
        store.finish(rid, "succeeded", finished, completed=1, requests=int(run is first))
        assert not test_alerts.evaluate_run(store, rid, finished, ["line"])
        store.evaluation_complete(rid)
    assert not list(samples(store, control, control_spec))
    # The cached observation would be eligible if the first run were outside the interval.
    assert replay(store, key, NOW, late, **draft)["hit_count"] == 1
    result = replay(store, key, NOW, **draft)
    assert not result["hit_count"]
    stale, reused = result["rows"]
    assert stale["suppressed"] == ["expired"]
    assert reused["run_id"] == second["id"] and not reused["reasons"]


def test_fresh_best_fare_cannot_win_against_expired_source(series):
    db, key, run = configure(series, notify_first=True)
    assert not run(1, 500000, 200000, offset=30)
    result = replay(db, key, test_best_fare.NOW)
    assert result["hit_count"] == 0
    stale, fresh = result["rows"]
    assert stale["suppressed"] == ["expired"]
    assert fresh["price_minor"] == 200000 and not fresh["reasons"]
    assert replay(db, key, test_best_fare.NOW, sources=("EzTravel",))["hit_count"] == 1


def _worker_retained_stop(
    store, spec, *, repeat=False, reuse=True, stop_source="EzTravel", stop_day=None,
):
    """Collect the same synthetic provider responses under either selected scope."""
    from contextlib import nullcontext
    from datetime import datetime, timedelta
    from unittest.mock import Mock

    from backend.detail import StopQuery
    from backend.worker import Worker
    from v3_tests.test_itinerary import via
    from v3_tests.test_scope_record import NOW, projection

    class Provider:
        def fetch(self, spec, day, source, when):
            if source == "EzTravel" and when == NOW and day == (stop_day or spec.start_date):
                raise StopQuery(
                    "rate_limited", requests=1, detail="http_429", source=stop_source, origin="response"
                )
            cached = reuse and source == "Ct" and when > NOW
            fare = projection(via(), 200000 if source == "Ct" else 250000)
            fare["offers"][0]["source"] = source
            for leg in fare["offers"][0]["itinerary"]["legs"]:
                for field in ("departure", "arrival"):
                    stamp = datetime.fromisoformat(leg[field]) + (day - spec.start_date)
                    leg[field] = stamp.isoformat()
            gap = dict(status="scope_gap", complete=False)
            scopes = {"direct": gap, "connecting": fare, "all": fare}
            full = dict(routes=1, offers=1, affected_routes=0, affected_offers=0, issues={})
            empty = dict(full, routes=0, offers=0, issues={"scope_gap": 1})
            coverage = {"direct": empty, "connecting": full, "all": full}
            return dict(
                **scopes.pop(spec.fare_scope), other_scopes=scopes,
                diagnostic={"cached": cached, "coverage": coverage},
                observed_at=NOW if cached else when, requests=0 if cached else 1,
            )

    channels = Mock()
    channels.enabled.return_value = ["line"]
    clock = NOW
    worker = Worker(
        store.path.parent, provider_factory=lambda *_args, **_kwargs: nullcontext(Provider()),
        now=lambda: clock, channels=channels,
    )
    key = store.create_task(spec, NOW)["id"]
    store.enqueue(key, clock)
    first = worker.run_one(store.claim(clock))
    assert first["status"] == ("failed" if spec.direct_only else "partial")
    assert first["stop_source"] == stop_source and first["error"] == "rate_limited"
    planned = ((spec.end_date - spec.start_date).days + 1) * len(spec.sources)
    completed = 1 + ((stop_day or spec.start_date) - spec.start_date).days * len(spec.sources)
    assert (first["completed"], first["planned"], first["requests"]) == (completed, planned, completed + 1)
    if repeat:
        clock += timedelta(minutes=1)
        store.enqueue(key, clock)
        second = worker.run_one(store.claim(clock))
        assert second["status"] == ("scope_gap" if spec.direct_only else "succeeded")
        assert (second["completed"], second["requests"]) == (2, 1 if reuse else 2)
        row, = store.list_prices(key, source="Ct", scope="connecting", run_id=second["id"])
        assert row["diagnostic"]["cached"] is reuse and row["complete"]
    channels.send.assert_not_called()
    assert not store.unfinished_evaluations(task_id=key)
    return key


def test_retained_stop_keeps_independent_target_without_inventing_other_price(store):
    spec = test_scoped_best.spec(rules={}, target_price_minor=500000).model_copy(
        update=dict(sources=("Ct", "EzTravel"), best_fare=False, history_low=False)
    )
    draft = dict(direct_only=False, connecting_only=True)
    key = _worker_retained_stop(store, spec)
    control = _worker_retained_stop(store, spec.model_copy(update=draft))
    event, = store.list_events(control)
    result = replay(store, key, test_scoped_best.NOW, **draft)
    assert result["hit_count"] == 1
    known, missing = result["rows"]
    assert known["source"] == event["payload"]["source"] == "Ct"
    assert known["price_minor"] == event["payload"]["price_minor"] == 200000
    assert known["reasons"] == event["payload"]["reasons"] == ["first", "target"]
    assert missing["source"] == "EzTravel" and missing["price_minor"] is None
    assert not missing["reasons"] and not missing["hits"]
    assert not replay(store, key, test_scoped_best.NOW, **draft, best_fare=True)["hit_count"]
    assert not replay(store, key, test_scoped_best.NOW, **draft, sources=("EzTravel",))["hit_count"]


def test_retained_stop_does_not_supply_missing_date_to_and_or_summary(store):
    spec = TaskSpec(
        name="Coverage", origin="BKI", destination="TPE", sources=("Ct", "EzTravel"),
        start_date=test_scoped_best.DAY, end_date=test_scoped_best.DAY + 24 * HOUR,
        direct_only=True, retain_connecting=True, range_lowest=True, daily_summary=True,
        target_price_minor=500000, notify_first=True, rules={"mode": "and"},
    )
    draft = dict(direct_only=False, connecting_only=True)
    key = _worker_retained_stop(store, spec)
    control = _worker_retained_stop(store, spec.model_copy(update=draft))
    assert not store.list_events(control)
    result = replay(store, key, test_scoped_best.NOW, **draft)
    assert not result["hit_count"]
    known = result["rows"][0]
    assert known["hits"] == ["first", "target"]
    assert {"and_incomplete", "incomplete_coverage"} <= set(known["suppressed"])
    relaxed = replay(store, key, test_scoped_best.NOW, **draft, rules={"mode": "or"})
    assert relaxed["hit_count"] == 1 and relaxed["rows"][0]["reasons"] == ["first", "target"]


@pytest.mark.parametrize("stop_source", [None, "Ct"])
def test_unknown_stop_cannot_recover_failed_alternate_as_partial(store, stop_source):
    spec = test_scoped_best.spec(rules={}, target_price_minor=500000).model_copy(
        update=dict(sources=("Ct", "EzTravel"), best_fare=False, history_low=False)
    )
    key = _worker_retained_stop(store, spec, stop_source=stop_source)
    result = replay(store, key, test_scoped_best.NOW, direct_only=False, connecting_only=True)
    assert not result["hit_count"]
    assert result["rows"][0]["suppressed"] == ["failed"]


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("stop_source", ["EzTravel", None])
def test_retained_stop_preserves_partial_best_fare_watermark_before_cached_round(
    store, legacy, stop_source,
):
    from backend.best_fare import samples

    spec = test_scoped_best.spec(
        rules=None if legacy else {}, target_price_minor=None if legacy else 500000,
        alert_ttl_minutes=60,
    ).model_copy(update={"sources": ("Ct", "EzTravel")})
    draft = dict(direct_only=False, connecting_only=True)
    key = _worker_retained_stop(store, spec, repeat=True, stop_source=stop_source)
    control_spec = spec.model_copy(update=draft)
    control = _worker_retained_stop(store, control_spec, repeat=True, stop_source=stop_source)
    assert not store.list_events(control)
    assert not list(samples(store, control, control_spec))
    result = replay(store, key, test_scoped_best.NOW, **draft)
    assert result["run_count"] == 2 and not result["hit_count"]
    assert all(not row["reasons"] for row in result["rows"])
    if stop_source is None:
        assert result["rows"][0]["suppressed"] == ["failed"]


def test_unknown_stop_does_not_block_a_later_fresh_best_fare(store):
    spec = test_scoped_best.spec(rules={}).model_copy(update={"sources": ("Ct", "EzTravel")})
    draft = dict(direct_only=False, connecting_only=True)
    opts = dict(repeat=True, reuse=False, stop_source=None)
    key = _worker_retained_stop(store, spec, **opts)
    control = _worker_retained_stop(store, spec.model_copy(update=draft), **opts)
    event, = store.list_events(control)
    result = replay(store, key, test_scoped_best.NOW, **draft)
    assert result["rows"][0]["suppressed"] == ["failed"]
    assert result["run_count"] == 2 and result["hit_count"] == 1
    hit, = [row for row in result["rows"] if row["reasons"]]
    assert hit["reasons"] == event["payload"]["reasons"] == ["first"]
    assert hit["source"] == event["payload"]["source"] == "Ct"


def test_retained_stop_preserves_earlier_day_from_stopped_source(store):
    start = test_scoped_best.DAY
    end = start + 24 * HOUR
    spec = TaskSpec(
        name="Earlier fare", origin="BKI", destination="TPE", sources=("Ct", "EzTravel"),
        start_date=start, end_date=end, direct_only=True, retain_connecting=True,
        target_price_minor=500000, notify_first=True, rules={},
    )
    draft = dict(direct_only=False, connecting_only=True)
    key = _worker_retained_stop(store, spec, stop_day=end)
    control = _worker_retained_stop(store, spec.model_copy(update=draft), stop_day=end)
    result = replay(store, key, test_scoped_best.NOW, **draft)
    expected = [event["payload"] for event in store.list_events(control)]
    assert result["hit_count"] == len(expected) == 3

    def event_key(row):
        return row["source"], row["departure_date"], row["price_minor"], row["reasons"]

    observed = [row for row in result["rows"] if row["reasons"]]
    assert sorted(map(event_key, observed)) == sorted(map(event_key, expected))
    ez = [row for row in result["rows"] if row["source"] == "EzTravel"]
    assert event_key(ez[0]) == ("EzTravel", start.isoformat(), 250000, ["first", "target"])
    assert ez[1]["price_minor"] is None and not ez[1]["reasons"]
    narrowed = replay(store, key, test_scoped_best.NOW, **draft, sources=("EzTravel",))
    assert narrowed["hit_count"] == 1 and event_key(narrowed["rows"][0]) == event_key(ez[0])
