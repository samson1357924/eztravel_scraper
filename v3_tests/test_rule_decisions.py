"""Offline decisions over synthetic fare series, without a store or delivery."""

from datetime import UTC, datetime, timedelta
from fractions import Fraction
from types import SimpleNamespace

import pytest

from backend.rules import RuleOptions, decide, observation_exception, summary_due


NOW = datetime(2030, 2, 1, 1, 30, tzinfo=UTC)  # 09:30 Taipei
HOUR = timedelta(hours=1)


def spec(**fields):
    defaults = dict(
        rules=RuleOptions(),
        timezone="Asia/Taipei",
        best_fare=False,
        observe=False,
        notify_first=False,
        history_low=False,
        min_drop_minor=None,
        relative_drop_pct=None,
        target_price_minor=None,
        range_lowest=False,
        daily_summary=False,
        rearm_pct=None,
        cooldown_minutes=0,
    )
    return SimpleNamespace(**(defaults | fields))


def evaluate(task, amount, **state):
    task.rules.validate_for(task)
    return decide(task, amount=amount, observed_at=NOW, **state)


def test_cross_source_minimum_drop_is_measured_from_strict_low():
    task = spec(
        best_fare=True, history_low=True, rules=RuleOptions(low_drop_minor=10_000)
    )
    prior = dict(previous=660_000, low=650_000)
    assert not evaluate(task, 649_900, **prior).reasons
    assert not evaluate(task, 640_001, **prior).reasons
    result = evaluate(task, 640_000, **prior)
    assert result.reasons == {"history_low"}
    assert result.baseline_minor == 650_000
    assert not evaluate(spec(history_low=True), 650_000, **prior).reasons


def test_first_is_a_condition_and_a_target_can_match_without_history():
    task = spec(notify_first=True, target_price_minor=600)
    assert evaluate(task, 600).reasons == {"target", "first"}
    assert evaluate(task, 601).reasons == {"first"}
    assert evaluate(task, 600, previous=650, low=650).reasons == {"target"}
    assert evaluate(spec(target_price_minor=600), 600).reasons == {"target"}
    assert not evaluate(spec(), 600).reasons


def test_and_and_or_preserve_individual_hits_even_for_shared_event_labels():
    state = dict(previous=1000, low=800)
    conditions = dict(min_drop_minor=200, relative_drop_pct=10)
    any_match = evaluate(spec(**conditions), 900, **state)
    assert any_match.reasons == {"relative_drop"}
    assert set(any_match.hits) == {"relative_drop_pct"}
    both = spec(**conditions, rules=RuleOptions(mode="and"))
    result = evaluate(both, 900, **state)
    assert not result.reasons and "and_incomplete" in result.suppressed
    assert set(result.hits) == {"relative_drop_pct"}
    passed = evaluate(both, 800, **state)
    assert set(passed.hits) == {"relative_drop_pct", "min_drop_minor"}
    assert passed.reasons == {"relative_drop"} and not passed.suppressed
    assert not evaluate(spec(**conditions), 901, **state).reasons


@pytest.mark.parametrize(
    "baseline,value",
    [
        ("previous", 1000),
        ("notified", 950),
        ("low", 800),
        ("observation_mean", 900),
    ],
)
def test_drop_baseline_is_explicit_and_never_falls_back(baseline, value):
    task = spec(
        min_drop_minor=100,
        rules=RuleOptions(baseline=baseline),
        observe=baseline == "observation_mean",
        best_fare=True,
    )
    values = dict(
        previous=1000,
        low=800,
        notified=950,
        notified_at=NOW - HOUR,
        observation_mean=900,
    )
    result = evaluate(task, value - 100, **values)
    assert result.reasons == {"relative_drop"} and result.baseline_minor == value
    assert not evaluate(task, value - 99, **values).reasons
    values[baseline] = None
    missing = evaluate(task, 500, **values)
    assert not missing.reasons and "missing_baseline" in missing.suppressed


def test_range_requires_coverage_and_can_combine_with_target():
    task = spec(
        target_price_minor=800, range_lowest=True, rules=RuleOptions(mode="and")
    )
    assert not evaluate(task, 800, is_lowest=False).reasons
    assert evaluate(task, 800, is_lowest=True).reasons == {"range_lowest", "target"}


def test_cooldown_and_rearm_at_exact_boundaries():
    task = spec(target_price_minor=1000, rearm_pct=10, cooldown_minutes=60)
    repeated = dict(
        previous=1100,
        low=1000,
        notified=1000,
        notified_at=NOW - HOUR,
        seen=True,
        generation=2,
    )
    blocked = evaluate(task, 1000, peak=1099, **repeated)
    assert not blocked.reasons and "duplicate" in blocked.suppressed
    allowed = evaluate(task, 1000, peak=1100, **repeated)
    assert allowed.generation == 3 and allowed.reasons == {"target", "rearm"}
    repeated["notified_at"] += timedelta(microseconds=1)
    early = evaluate(task, 1000, peak=1100, **repeated)
    assert not early.reasons and "cooldown" in early.suppressed


def test_disabling_dedupe_does_not_permit_replay_or_uncertain_events():
    task = spec(target_price_minor=800, rules=RuleOptions(dedupe=False))
    state = dict(previous=800, low=800, notified=800, seen=True, generation=1)
    ok = evaluate(task, 800, notified_at=NOW - HOUR, **state)
    assert ok.reasons == {"target"} and ok.generation == 2
    for delta in (timedelta(0), HOUR):
        replay = evaluate(task, 800, notified_at=NOW + delta, **state)
        assert not replay.reasons and "replay" in replay.suppressed
    uncertain = evaluate(task, 800, uncertain=True, notified_at=NOW - HOUR, **state)
    assert not uncertain.reasons and "uncertain" in uncertain.suppressed


def test_summary_uses_local_finish_time_independent_of_instant_rules():
    task = spec(daily_summary=True, rules=RuleOptions(summary_time="09:30"))
    assert not evaluate(task, 500).reasons
    assert not summary_due(task, NOW - timedelta(microseconds=1))
    assert summary_due(task, NOW)
    assert summary_due(task, NOW + HOUR)
    assert not summary_due(spec(), NOW)


def test_summary_stays_due_when_clocks_repeat_the_hour():
    task = spec(
        daily_summary=True, timezone="America/New_York", rules=RuleOptions(summary_time="01:30")
    )
    first = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert not summary_due(task, first - timedelta(seconds=1))
    assert summary_due(task, first)
    assert summary_due(task, first + timedelta(minutes=30))  # 01:00 EST after 01:30 EDT
    task.rules = RuleOptions(summary_time="02:00")
    assert not summary_due(task, first + timedelta(minutes=30))


def test_summary_becomes_due_when_clocks_skip_the_scheduled_time():
    task = spec(
        daily_summary=True, timezone="America/New_York", rules=RuleOptions(summary_time="02:30")
    )
    jump = datetime(2026, 3, 8, 7, tzinfo=UTC)
    assert not summary_due(task, jump - timedelta(seconds=1))  # 01:59:59 EST
    assert summary_due(task, jump)  # 03:00 EDT


def test_observation_exception_preserves_legacy_and_adds_custom_cap():
    legacy = spec(rules=None, best_fare=True, observe=True)
    assert not observation_exception(legacy, [1000] * 7, 800)
    assert observation_exception(legacy, [1000] * 8, 800)
    assert not observation_exception(legacy, [1000] * 8, 801)
    task = spec(
        best_fare=True,
        observe=True,
        rules=RuleOptions(
            observation_min_samples=3,
            observation_drop_pct=10,
            observation_target_minor=850,
        ),
    )
    assert not observation_exception(task, [1000] * 2, 800)
    assert not observation_exception(task, [1000] * 3, 851)
    assert observation_exception(task, [1000] * 3, 850)
    assert not observation_exception(task, [800, 1000, 1000], 800)
    assert not observation_exception(task, [900] * 3, 811)


@pytest.mark.parametrize(
    "options",
    [
        dict(summary_time="24:00"),
        dict(summary_time="9:00"),
        dict(summary_time="02:60"),
        dict(dedupe=1),
        dict(low_drop_minor=0),
        dict(observation_min_samples=1),
        dict(observation_drop_pct=101),
        dict(baseline="unknown"),
        dict(mode="xor"),
    ],
)
def test_invalid_options(options):
    with pytest.raises(ValueError):
        RuleOptions(**options)


@pytest.mark.parametrize(
    "options,fields",
    [
        (dict(mode="and"), dict(notify_first=True, history_low=True)),
        (dict(mode="and"), dict(notify_first=True, min_drop_minor=100)),
        (dict(dedupe=False), dict(rearm_pct=5)),
        (dict(low_drop_minor=100), {}),
        (dict(baseline="observation_mean"), dict(best_fare=True, min_drop_minor=100)),
        (dict(observation_drop_pct=5), dict(best_fare=True)),
        (dict(summary_time="09:30"), {}),
        ({}, dict(best_fare=True, range_lowest=True)),
    ],
)
def test_invalid_combinations(options, fields):
    with pytest.raises(ValueError):
        RuleOptions(**options).validate_for(spec(**fields))


def test_percentage_uses_fractional_mean_before_rounding():
    task = spec(
        best_fare=True,
        observe=True,
        relative_drop_pct=10,
        rules=RuleOptions(baseline="observation_mean"),
    )
    assert evaluate(task, 900, observation_mean=Fraction(3000, 3)).reasons == {
        "relative_drop"
    }
    assert not evaluate(task, 900, observation_mean=Fraction(2999, 3)).reasons
