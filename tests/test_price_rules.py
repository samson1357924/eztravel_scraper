# -*- coding: utf-8 -*-
"""price_rules.py 純規則引擎（#3 階段一）的離線測試（以 pytest 執行）。

釘選語意：首筆只建基準（目標價除外不觸發）、歷史新低須同時滿足絕對與
百分比門檻（兩者皆給時）、相對跌價基準為「近 N 天內最後一筆同出發日有效價」
（非 median）、區間最低跨同 criteria 的不同出發日、零價歷史忽略、
跨幣別/來源/語意絕不混比、冷卻與 rearm 為無狀態純函式。
"""

import ast
import os
import sys
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import (
    Context,
    Decimal,
    Inexact,
    Overflow,
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_UP,
    Rounded,
    Underflow,
    getcontext,
    localcontext,
)
from zoneinfo import ZoneInfo

import pytest

# Repository root（與其他測試檔相同慣例）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from domain_models import Money, PriceObservation, SearchCriteria  # noqa: E402
from price_rules import (  # noqa: E402
    AlertEvent,
    WatchRule,
    evaluate_rule,
    evaluate_rules,
    history_key,
    is_in_cooldown,
    should_rearm,
)

CRITERIA = SearchCriteria(
    origin='SPK', destination='TPE',
    start_date=date(2026, 12, 1), end_date=date(2026, 12, 10),
)
CRITERIA_OTHER_ROUTE = SearchCriteria(
    origin='TPE', destination='SPK',
    start_date=date(2026, 12, 1), end_date=date(2026, 12, 10),
)
TRAVEL = date(2026, 12, 5)
TRAVEL_OTHER = date(2026, 12, 6)
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _obs(amount_minor, *, day=0, travel_date=TRAVEL, criteria=CRITERIA,
         currency='JPY', source='ezTravel', semantics='detail', verified=True,
         at=None):
    return PriceObservation(
        criteria=criteria,
        travel_date=travel_date,
        observed_at=at if at is not None else T0 + timedelta(days=day),
        amount_minor=amount_minor,
        currency=currency,
        source=source,
        semantics=semantics,
        verified=verified,
    )


def _rule(**overrides):
    kwargs = {'rule_id': 'r1'}
    kwargs.update(overrides)
    return WatchRule(**kwargs)


def _event(**overrides):
    kwargs = {
        'rule_id': 'r1',
        'criteria': CRITERIA,
        'travel_date': TRAVEL,
        'current_money': Money(4800, 'JPY'),
        'reasons': ('target_price',),
        'observed_at': T0,
        'source': 'ezTravel',
        'semantics': 'detail',
        'verified': True,
    }
    kwargs.update(overrides)
    return AlertEvent(**kwargs)


# ---------- WatchRule 驗證 ----------

def test_watch_rule_valid_minimal_defaults():
    rule = _rule(target_price_minor=5000)
    assert rule.enabled is True
    assert rule.baseline_window_days == 7
    assert rule.range_lowest is False
    assert rule.cooldown_seconds == 0
    assert rule.rearm_pct == Decimal('0')
    assert rule.history_low_min_drop_minor is None


def test_watch_rule_strips_rule_id():
    assert _rule(rule_id='  abc  ', target_price_minor=1).rule_id == 'abc'


@pytest.mark.parametrize('bad_id', ['', '   ', None, 123, True])
def test_watch_rule_rejects_bad_rule_id(bad_id):
    with pytest.raises(ValueError):
        _rule(rule_id=bad_id, target_price_minor=1)


@pytest.mark.parametrize('bad_enabled', [1, 0, 'yes', None, 1.0])
def test_watch_rule_rejects_non_bool_enabled(bad_enabled):
    with pytest.raises(ValueError):
        _rule(enabled=bad_enabled, target_price_minor=1)


def test_watch_rule_requires_at_least_one_rule():
    with pytest.raises(ValueError):
        _rule()


def test_watch_rule_cooldown_rearm_and_window_alone_do_not_count_as_rule():
    with pytest.raises(ValueError):
        _rule(cooldown_seconds=3600, rearm_pct=5, baseline_window_days=3)


def test_watch_rule_disabled_without_sub_rule_still_rejected():
    with pytest.raises(ValueError):
        _rule(enabled=False)


def test_watch_rule_zero_thresholds_count_as_enabled():
    rule = _rule(history_low_min_drop_minor=0)
    assert rule.history_low_min_drop_minor == 0
    assert _rule(relative_drop_pct=0).relative_drop_pct == Decimal('0')
    assert _rule(range_lowest=True).range_lowest is True


@pytest.mark.parametrize('field', [
    'target_price_minor', 'history_low_min_drop_minor', 'relative_drop_minor',
])
@pytest.mark.parametrize('bad', [-1, True, False, 1.5, '100'])
def test_watch_rule_rejects_bad_minor_fields(field, bad):
    with pytest.raises(ValueError):
        _rule(**{field: bad})


@pytest.mark.parametrize('field', [
    'history_low_min_drop_pct', 'relative_drop_pct', 'rearm_pct',
])
@pytest.mark.parametrize('bad', [-1, True, 1.5, float('inf'), '5',
                                 Decimal('-1'), Decimal('NaN'),
                                 Decimal('Infinity'), Decimal('-0.5')])
def test_watch_rule_rejects_bad_pct_fields(field, bad):
    kwargs = {'target_price_minor': 1} if field == 'rearm_pct' else {}
    kwargs[field] = bad
    with pytest.raises(ValueError):
        _rule(**kwargs)


def test_watch_rule_accepts_int_and_decimal_pct_canonicalized():
    rule = _rule(history_low_min_drop_pct=10, relative_drop_pct=Decimal('2.5'),
                 rearm_pct=Decimal('5.0'))
    assert rule.history_low_min_drop_pct == Decimal('10')
    assert rule.relative_drop_pct == Decimal('2.5')
    assert rule.rearm_pct == Decimal('5.0')


def test_watch_rule_rejects_huge_decimal_pct():
    with pytest.raises(ValueError):
        _rule(history_low_min_drop_pct=Decimal('1E+2000'))


@pytest.mark.parametrize('bad', [0, -3, True, 1.5, '7'])
def test_watch_rule_rejects_bad_baseline_window_days(bad):
    with pytest.raises(ValueError):
        _rule(relative_drop_minor=1, baseline_window_days=bad)


@pytest.mark.parametrize('bad', [1, 0, 'true', None])
def test_watch_rule_rejects_non_bool_range_lowest(bad):
    with pytest.raises(ValueError):
        _rule(range_lowest=bad)


@pytest.mark.parametrize('bad', [-1, True, 2.5, '60'])
def test_watch_rule_rejects_bad_cooldown_seconds(bad):
    with pytest.raises(ValueError):
        _rule(target_price_minor=1, cooldown_seconds=bad)


def test_watch_rule_is_frozen():
    rule = _rule(target_price_minor=1)
    with pytest.raises(FrozenInstanceError):
        rule.enabled = False


# ---------- 目標價與首筆基準 ----------

def test_target_price_fires_at_and_below_boundary():
    rule = _rule(target_price_minor=5000, cooldown_seconds=3600)
    event = evaluate_rule(rule, (), _obs(5000))
    assert event is not None
    assert event.reasons == ('target_price',)
    assert event.current_money == Money(5000, 'JPY')
    assert event.comparison_money is None
    assert event.drop_minor is None
    assert event.drop_pct is None
    assert event.cooldown_until == T0 + timedelta(seconds=3600)
    assert event.booking_hint is None
    assert event.travel_date == TRAVEL
    assert event.criteria == CRITERIA
    assert event.verified is True
    assert evaluate_rule(rule, (), _obs(5001)) is None


def test_first_observation_only_builds_baseline_except_target():
    rule = _rule(history_low_min_drop_minor=0, relative_drop_minor=0,
                 range_lowest=True)
    assert evaluate_rule(rule, (), _obs(100)) is None
    # 只有零價歷史時視同無有效基準，同樣不觸發（目標價除外）
    assert evaluate_rule(rule, (_obs(0, day=-1),), _obs(100)) is None


# ---------- 歷史新低 ----------

def test_history_low_fires_over_threshold_beyond_target():
    # 6000 -> 4800：高於（未設）目標價也能因歷史新低觸發
    rule = _rule(history_low_min_drop_minor=1000, history_low_min_drop_pct=10)
    event = evaluate_rule(rule, (_obs(6000, day=-1),), _obs(4800))
    assert event is not None
    assert event.reasons == ('history_low',)
    assert event.comparison_money == Money(6000, 'JPY')
    assert event.drop_minor == 1200
    assert event.drop_pct == Decimal('20')


def test_history_low_below_min_drop_does_not_fire():
    rule = _rule(history_low_min_drop_minor=1000)
    assert evaluate_rule(rule, (_obs(6000, day=-1),), _obs(5900)) is None


def test_history_low_both_thresholds_must_be_met():
    minor_only_met = _rule(history_low_min_drop_minor=1000,
                           history_low_min_drop_pct=25)
    assert evaluate_rule(minor_only_met, (_obs(6000, day=-1),),
                         _obs(4800)) is None  # 20% < 25%
    pct_only_met = _rule(history_low_min_drop_minor=2000,
                         history_low_min_drop_pct=10)
    assert evaluate_rule(pct_only_met, (_obs(6000, day=-1),),
                         _obs(4800)) is None  # 1200 < 2000


def test_history_low_pct_boundary_inclusive():
    rule = _rule(history_low_min_drop_pct=20)
    event = evaluate_rule(rule, (_obs(6000, day=-1),), _obs(4800))
    assert event is not None and event.reasons == ('history_low',)


def test_price_rise_and_tie_do_not_fire_any_drop_rule():
    rule = _rule(history_low_min_drop_minor=0, relative_drop_minor=0,
                 range_lowest=True)
    history = (_obs(6000, day=-2), _obs(4800, day=-1))
    assert evaluate_rule(rule, history, _obs(5000)) is None  # 回升
    assert evaluate_rule(rule, history, _obs(4800)) is None  # 同價（同價去重語意）


def test_history_low_is_per_travel_date():
    rule = _rule(history_low_min_drop_minor=100)
    history = (_obs(3000, day=-2, travel_date=TRAVEL_OTHER),
               _obs(6000, day=-1, travel_date=TRAVEL))
    # 同出發日最低 6000；其他日期的 3000 不得壓低基準
    event = evaluate_rule(rule, history, _obs(5000))
    assert event is not None
    assert event.comparison_money == Money(6000, 'JPY')
    # 反向：同日最低 4000、他日 9000，現價 5000 不得借他日價觸發新低
    history2 = (_obs(9000, day=-2, travel_date=TRAVEL_OTHER),
                _obs(4000, day=-1, travel_date=TRAVEL))
    assert evaluate_rule(rule, history2, _obs(5000)) is None


# ---------- 相對跌價（基準＝近 N 天最後有效價） ----------

def test_relative_drop_uses_last_valid_within_window():
    rule = _rule(relative_drop_minor=1000, relative_drop_pct=10)
    event = evaluate_rule(rule, (_obs(6000, day=-1),), _obs(4800))
    assert event is not None
    assert event.reasons == ('relative_drop',)
    assert event.comparison_money == Money(6000, 'JPY')


def test_relative_baseline_is_last_valid_not_median():
    # 最後有效價 6000：跌至 5000 為 16.67% < 20% 不觸發；
    # 近窗 median(10000, 6000)=8000 會誤判 37.5% —— 本測試釘選「非 median」。
    rule = _rule(relative_drop_pct=20)
    history = (_obs(10000, day=-2), _obs(6000, day=-1))
    assert evaluate_rule(rule, history, _obs(5000)) is None
    lenient = _rule(relative_drop_pct=10)
    event = evaluate_rule(lenient, history, _obs(5000))
    assert event is not None
    assert event.comparison_money == Money(6000, 'JPY')


def test_relative_window_boundary_inclusive():
    current_at = T0
    rule = _rule(relative_drop_minor=100, baseline_window_days=7)
    exact = _obs(6000, at=current_at - timedelta(days=7))
    event = evaluate_rule(rule, (exact,), _obs(5000, at=current_at))
    assert event is not None
    too_old = _obs(6000, at=current_at - timedelta(days=7, seconds=1))
    assert evaluate_rule(rule, (too_old,), _obs(5000, at=current_at)) is None


def test_relative_both_thresholds_must_be_met():
    rule = _rule(relative_drop_minor=100, relative_drop_pct=50)
    assert evaluate_rule(rule, (_obs(6000, day=-1),), _obs(4800)) is None


def test_zero_history_ignored_for_relative_baseline():
    rule = _rule(relative_drop_minor=100)
    history = (_obs(6000, day=-2), _obs(0, day=-1))
    event = evaluate_rule(rule, history, _obs(5000))
    assert event is not None
    assert event.comparison_money == Money(6000, 'JPY')


def test_zero_current_never_fires():
    rule = _rule(target_price_minor=0, history_low_min_drop_minor=0,
                 relative_drop_minor=0, range_lowest=True)
    assert evaluate_rule(rule, (_obs(6000, day=-1),), _obs(0)) is None


# ---------- 區間最低 ----------

def test_range_lowest_spans_same_criteria_travel_dates():
    rule = _rule(range_lowest=True)
    history = (_obs(6000, day=-2, travel_date=TRAVEL),
               _obs(7000, day=-1, travel_date=TRAVEL_OTHER))
    event = evaluate_rule(rule, history,
                          _obs(5000, travel_date=TRAVEL_OTHER))
    assert event is not None
    assert event.reasons == ('range_lowest',)
    assert event.comparison_money == Money(6000, 'JPY')
    assert evaluate_rule(rule, history, _obs(6500)) is None
    assert evaluate_rule(rule, history, _obs(6000)) is None  # 平手不觸發


# ---------- 合併與完整合成序列 ----------

def test_all_reasons_merge_and_comparison_priority_is_history_low():
    rule = _rule(target_price_minor=5000, history_low_min_drop_minor=100,
                 relative_drop_minor=100, range_lowest=True)
    history = (_obs(5500, day=-3, travel_date=TRAVEL_OTHER),
               _obs(6000, day=-2),
               _obs(6500, day=-1))
    event = evaluate_rule(rule, history, _obs(4800))
    assert event is not None
    assert event.reasons == ('target_price', 'history_low',
                             'relative_drop', 'range_lowest')
    # comparison 優先序：同日歷史最低 6000（非區間最低 5500、非前次 6500）
    assert event.comparison_money == Money(6000, 'JPY')
    assert event.drop_minor == 1200
    assert event.drop_pct == Decimal('20')


def test_synthetic_sequence_6000_4800_5000_4700():
    rule = _rule(history_low_min_drop_minor=50, history_low_min_drop_pct=1,
                 relative_drop_minor=100, relative_drop_pct=5)
    prices = [6000, 4800, 5000, 4700]
    history = []
    fired = []
    for day, price in enumerate(prices):
        event = evaluate_rule(rule, tuple(history), _obs(price, day=day))
        fired.append(event)
        history.append(_obs(price, day=day))
    assert fired[0] is None  # 首筆僅建基準
    assert fired[1] is not None and fired[1].reasons == (
        'history_low', 'relative_drop')
    assert fired[2] is None  # 回升不觸發
    # 回升再跌：4700 為同日新低（對 4800 跌 100）且相對前次 5000 跌 300
    assert fired[3] is not None
    assert fired[3].reasons == ('history_low', 'relative_drop')
    assert fired[3].comparison_money == Money(4800, 'JPY')
    assert fired[3].drop_minor == 100


# ---------- 輸入隔離與驗證 ----------

def test_history_mismatched_criteria_currency_source_semantics_rejected():
    rule = _rule(target_price_minor=99999)
    current = _obs(4800)
    bad_histories = [
        _obs(6000, day=-1, criteria=CRITERIA_OTHER_ROUTE),
        _obs(6000, day=-1, currency='USD'),
        _obs(6000, day=-1, source='other-source'),
        _obs(6000, day=-1, semantics='calendar'),
    ]
    for bad in bad_histories:
        with pytest.raises(ValueError):
            evaluate_rule(rule, (bad,), current)


def test_history_must_be_sorted_and_not_after_current():
    rule = _rule(target_price_minor=99999)
    with pytest.raises(ValueError):
        evaluate_rule(rule, (_obs(6000, day=-1), _obs(7000, day=-2)), _obs(4800))
    with pytest.raises(ValueError):
        evaluate_rule(rule, (_obs(6000, day=1),), _obs(4800))


@pytest.mark.parametrize('bad_history', [None, '6000', 123, (_obs(6000), 'x'),
                                         (None,), _obs(6000)])
def test_evaluate_rejects_bad_history_containers(bad_history):
    with pytest.raises(ValueError):
        evaluate_rule(_rule(target_price_minor=99999), bad_history, _obs(4800))


def test_evaluate_rejects_bad_rule_and_current_types():
    with pytest.raises(ValueError):
        evaluate_rule('not-a-rule', (), _obs(4800))
    with pytest.raises(ValueError):
        evaluate_rule(_rule(target_price_minor=1), (), 'not-an-observation')
    with pytest.raises(ValueError):
        evaluate_rule(_rule(target_price_minor=1), (), None)


def test_disabled_rule_evaluates_to_none():
    rule = _rule(enabled=False, target_price_minor=99999)
    assert evaluate_rule(rule, (), _obs(1)) is None


def test_unverified_current_still_propagates_verified_flag():
    rule = _rule(target_price_minor=99999)
    event = evaluate_rule(rule, (), _obs(4800, verified=False))
    assert event is not None and event.verified is False


# ---------- evaluate_rules ----------

def test_evaluate_rules_skips_disabled_and_returns_empty_when_no_hit():
    rules = [_rule(rule_id='off', enabled=False, target_price_minor=99999),
             _rule(rule_id='on', target_price_minor=100)]
    assert evaluate_rules(rules, {}, _obs(4800)) == ()
    assert evaluate_rules([], {}, _obs(4800)) == ()


def test_evaluate_rules_merges_hits_into_single_event():
    target_rule = _rule(rule_id='first', target_price_minor=5000,
                        cooldown_seconds=60)
    history_rule = _rule(rule_id='second', history_low_min_drop_minor=100,
                         cooldown_seconds=3600)
    history = (_obs(6000, day=-1),)
    by_key = {history_key(_obs(6000, day=-1)): history}
    events = evaluate_rules([target_rule, history_rule], by_key, _obs(4800))
    assert len(events) == 1
    event = events[0]
    assert event.rule_id == 'first'
    assert event.reasons == ('target_price', 'history_low')
    assert event.comparison_money == Money(6000, 'JPY')
    assert event.drop_minor == 1200
    assert event.cooldown_until == T0 + timedelta(seconds=3600)  # 取最大冷卻


def test_evaluate_rules_uses_exact_key_and_ignores_other_keys():
    rule = _rule(history_low_min_drop_minor=100)
    good = _obs(6000, day=-1)
    other = _obs(1000, day=-1, currency='USD')
    by_key = {history_key(good): (good,), history_key(other): (other,)}
    events = evaluate_rules([rule], by_key, _obs(4800))
    assert len(events) == 1
    assert events[0].comparison_money == Money(6000, 'JPY')
    # 缺正確 key 視同無歷史：歷史新低不觸發，但目標價仍可觸發
    assert evaluate_rules([rule], {}, _obs(4800)) == ()
    target_rule = _rule(target_price_minor=5000)
    assert len(evaluate_rules([target_rule], {}, _obs(4800))) == 1


def test_evaluate_rules_rejects_bad_containers_and_inner_mismatch():
    rule = _rule(history_low_min_drop_minor=100)
    with pytest.raises(ValueError):
        evaluate_rules([rule], [('not', 'a', 'mapping')], _obs(4800))
    with pytest.raises(ValueError):
        evaluate_rules(['not-a-rule'], {}, _obs(4800))
    with pytest.raises(ValueError):
        evaluate_rules([rule], {}, 'not-an-observation')
    # 鍵正確但鍵內混入不同語意條目：evaluate_rule 嚴格驗證照樣拋錯
    wrong = _obs(6000, day=-1, semantics='calendar')
    by_key = {history_key(_obs(4800)): (wrong,)}
    with pytest.raises(ValueError):
        evaluate_rules([rule], by_key, _obs(4800))


def test_history_key_shape_and_validation():
    key = history_key(_obs(6000))
    assert key == (CRITERIA, 'JPY', 'ezTravel', 'detail')
    with pytest.raises(ValueError):
        history_key('not-an-observation')


# ---------- AlertEvent 驗證 ----------

def test_alert_event_defaults_and_frozen():
    event = _event()
    assert event.comparison_money is None
    assert event.booking_hint is None
    assert event.cooldown_until == T0  # 未給冷卻到期時以 observed_at 為錨
    with pytest.raises(FrozenInstanceError):
        event.verified = False


def test_alert_event_reasons_canonicalized_and_deduped():
    event = _event(reasons=['range_lowest', 'target_price', 'target_price'],
                   comparison_money=Money(6000, 'JPY'),
                   drop_minor=1200, drop_pct=Decimal('20'))
    assert event.reasons == ('target_price', 'range_lowest')


@pytest.mark.parametrize('bad_reasons', [(), ('unknown',), ('target_price', 1),
                                         'target_price', None])
def test_alert_event_rejects_bad_reasons(bad_reasons):
    with pytest.raises(ValueError):
        _event(reasons=bad_reasons)


def test_alert_event_rejects_mismatched_comparison_currency():
    with pytest.raises(ValueError):
        _event(comparison_money=Money(6000, 'USD'))


def test_alert_event_rejects_bad_fields():
    with pytest.raises(ValueError):
        _event(verified=1)
    with pytest.raises(ValueError):
        _event(semantics='weekly')
    with pytest.raises(ValueError):
        _event(source='   ')
    with pytest.raises(ValueError):
        _event(booking_hint='')
    with pytest.raises(ValueError):
        _event(booking_hint=123)
    with pytest.raises(ValueError):
        _event(drop_minor=True)
    with pytest.raises(ValueError):
        _event(drop_minor=-1)
    with pytest.raises(ValueError):
        _event(observed_at=datetime(2026, 11, 1, 12, 0))  # naive
    with pytest.raises(ValueError):
        _event(current_money='4800')
    with pytest.raises(ValueError):
        _event(travel_date=date(2026, 12, 20))  # 超出 criteria 範圍


def test_alert_event_booking_hint_preserved_when_given():
    event = _event(booking_hint='https://example.invalid/book')
    assert event.booking_hint == 'https://example.invalid/book'


# ---------- 冷卻與 rearm 純函式 ----------

def test_is_in_cooldown_datetime_boundaries():
    assert is_in_cooldown(T0, T0 - timedelta(seconds=1), 3600) is True
    assert is_in_cooldown(T0, T0, 3600) is True
    assert is_in_cooldown(T0, T0 + timedelta(seconds=3599), 3600) is True
    assert is_in_cooldown(T0, T0 + timedelta(seconds=3600), 3600) is False
    assert is_in_cooldown(T0, T0, 0) is False
    assert is_in_cooldown(T0, T0 + timedelta(seconds=1),
                          timedelta(seconds=2)) is True


def test_is_in_cooldown_accepts_alert_event_anchor():
    event = _event(observed_at=T0)
    assert is_in_cooldown(event, T0 + timedelta(seconds=10), 3600) is True
    assert is_in_cooldown(event, T0 + timedelta(seconds=3600), 3600) is False


@pytest.mark.parametrize('args', [
    (T0, datetime(2026, 11, 1, 12, 0), 60),          # now 為 naive
    (datetime(2026, 11, 1, 12, 0), T0, 60),          # anchor 為 naive
    (T0, T0, -1),
    (T0, T0, True),
    (T0, T0, 1.5),
    (T0, T0, '60'),
    ('not-a-time', T0, 60),
    (None, T0, 60),
])
def test_is_in_cooldown_rejects_bad_inputs(args):
    with pytest.raises(ValueError):
        is_in_cooldown(*args)


def test_should_rearm_boundaries():
    # 上一警報價 4800 上升 5% 門檻＝5040
    assert should_rearm(4800, 5039, 5) is False
    assert should_rearm(4800, 5040, 5) is True
    assert should_rearm(4800, 5000, 5) is False  # 合成序列中的回升 5000 尚未達 5%
    assert should_rearm(4800, 5000, 4) is True
    assert should_rearm(4800, 4800, 0) is True   # 0% 門檻：同價即就緒
    assert should_rearm(4800, 4799, 0) is False
    # Decimal 百分比精確邊界：1000 上升 2.5% ＝ 1025
    assert should_rearm(1000, 1024, Decimal('2.5')) is False
    assert should_rearm(1000, 1025, Decimal('2.5')) is True


@pytest.mark.parametrize('args', [
    (0, 100, 5),
    (-1, 100, 5),
    (4800, -1, 5),
    (True, 100, 5),
    (4800, True, 5),
    (4800, 5000, -1),
    (4800, 5000, 1.5),
    (4800, 5000, Decimal('NaN')),
])
def test_should_rearm_rejects_bad_inputs(args):
    with pytest.raises(ValueError):
        should_rearm(*args)


# ---------- 模組邊界 ----------

def test_price_rules_imports_only_stdlib_and_domain_models():
    path = os.path.join(ROOT, 'price_rules.py')
    with open(path, encoding='utf-8') as fh:
        tree = ast.parse(fh.read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split('.')[0])
    assert imported <= {'__future__', 'collections', 'dataclasses', 'datetime',
                        'decimal', 'fractions', 'typing', 'domain_models'}
    assert 'scraper' not in imported
    assert 'config' not in imported
    assert 'settings_loader' not in imported


# ---------- pct 守衛等價表示（比照 Money.from_major 有效位數/指數） ----------

def test_pct_trailing_zero_equivalent_forms_accepted():
    by_expansion = _rule(history_low_min_drop_pct=Decimal('1' + '0' * 2000 + 'E-2000'))
    assert by_expansion.history_low_min_drop_pct == Decimal('1')
    by_decimal_point = _rule(relative_drop_pct=Decimal('1.' + '0' * 2000))
    assert by_decimal_point.relative_drop_pct == Decimal('1')
    zero_any_exp = _rule(target_price_minor=1, rearm_pct=Decimal('0E+9999'))
    assert zero_any_exp.rearm_pct == Decimal('0')


def test_pct_plain_huge_exponent_still_rejected_quickly():
    with pytest.raises(ValueError):
        _rule(target_price_minor=1, rearm_pct=Decimal('1E+1000000'))


def test_pct_decimal_exponent_boundary():
    assert _rule(target_price_minor=1, rearm_pct=Decimal('1E+1234')).rearm_pct == Decimal('1E+1234')
    with pytest.raises(ValueError):
        _rule(target_price_minor=1, rearm_pct=Decimal('1E+1235'))


def test_huge_price_drop_one_builds_alert_event():
    comp = 2 ** 4096 - 1
    rule = _rule(history_low_min_drop_minor=1)
    event = evaluate_rule(rule, (_obs(comp, day=-1),), _obs(comp - 1))
    assert event is not None
    assert event.drop_minor == 1
    assert event.drop_pct is not None and Decimal('0') < event.drop_pct
    with localcontext() as ctx:
        ctx.prec = 50
        expected_pct = Decimal(100) / Decimal(comp)
    assert event.drop_pct == expected_pct


def test_drop_pct_thresholds_over_100_rejected_rearm_unlimited():
    assert _rule(history_low_min_drop_pct=Decimal('100')) \
        .history_low_min_drop_pct == Decimal('100')
    with pytest.raises(ValueError):
        _rule(history_low_min_drop_pct=101)
    with pytest.raises(ValueError):
        _rule(relative_drop_pct=Decimal('100.0001'))
    # rearm 為回升幅度，可超過 100%
    assert _rule(target_price_minor=1, rearm_pct=Decimal('200')) \
        .rearm_pct == Decimal('200')


def test_decimal_subclass_canonicalized_before_validation():
    class LyingNegative(Decimal):
        def is_signed(self):
            return True

        def as_tuple(self):
            return (1, (9,), -1000000)

    accepted = _rule(target_price_minor=1, rearm_pct=LyingNegative('5'))
    assert accepted.rearm_pct == Decimal('5')
    assert type(accepted.rearm_pct) is Decimal

    class LyingTiny(Decimal):
        def as_tuple(self):
            return (0, (1,), 0)

    with pytest.raises(ValueError):
        _rule(target_price_minor=1, rearm_pct=LyingTiny('1E+2000'))


def test_huge_int_limits_minor_cooldown_baseline_and_int_pct():
    limit_ok = 2 ** 4096 - 1
    limit_over = 2 ** 4096
    assert _rule(target_price_minor=limit_ok).target_price_minor == limit_ok
    with pytest.raises(ValueError):
        _rule(target_price_minor=limit_over)
    assert _rule(target_price_minor=1, cooldown_seconds=limit_ok) \
        .cooldown_seconds == limit_ok
    with pytest.raises(ValueError):
        _rule(target_price_minor=1, cooldown_seconds=limit_over)
    assert _rule(relative_drop_minor=1, baseline_window_days=limit_ok) \
        .baseline_window_days == limit_ok
    with pytest.raises(ValueError):
        _rule(relative_drop_minor=1, baseline_window_days=limit_over)
    assert _rule(target_price_minor=1, rearm_pct=limit_ok).rearm_pct \
        == Decimal(limit_ok)
    with pytest.raises(ValueError):
        _rule(target_price_minor=1, rearm_pct=limit_over)


# ---------- AlertEvent 跨欄位一致性 ----------

@pytest.mark.parametrize('overrides', [
    {'comparison_money': Money(6000, 'JPY')},                    # 僅 target 帶比較價
    {'drop_minor': 1200},                                        # 僅 target（無比較價）帶跌幅
    {'comparison_money': Money(6000, 'JPY'), 'drop_minor': 1200,
     'drop_pct': Decimal('20')},                                 # 僅 target 帶比較價與跌幅
    {'reasons': ('history_low',)},                               # 非 target 無比較價
    {'reasons': ('history_low',), 'comparison_money': Money(6000, 'JPY')},
    {'reasons': ('history_low',), 'comparison_money': Money(6000, 'JPY'),
     'drop_minor': 1199, 'drop_pct': Decimal('20')},             # drop_minor 填錯
    {'reasons': ('history_low',), 'comparison_money': Money(6000, 'JPY'),
     'drop_minor': 1200},                                        # drop_pct 缺
    {'reasons': ('history_low',), 'comparison_money': Money(6000, 'JPY'),
     'drop_minor': 1200, 'drop_pct': Decimal('19')},             # drop_pct 填錯
    {'reasons': ('history_low',), 'comparison_money': Money(4000, 'JPY'),
     'drop_minor': 0, 'drop_pct': Decimal('0')},                 # 比較價小於現價
    {'cooldown_until': T0 - timedelta(seconds=1)},               # 冷卻到期早於觀測
    {'current_money': Money(0, 'JPY')},                          # 零價 current
])
def test_alert_event_cross_field_inconsistencies_rejected(overrides):
    with pytest.raises(ValueError):
        _event(**overrides)


def test_alert_event_valid_manual_non_target_constructs():
    event = _event(reasons=('history_low',),
                   comparison_money=Money(6000, 'JPY'),
                   drop_minor=1200, drop_pct=Decimal('20'))
    assert event.comparison_money == Money(6000, 'JPY')
    assert event.drop_pct == Decimal('20')


def test_alert_event_rejects_bad_criteria_comparison_and_travel_types():
    with pytest.raises(ValueError):
        _event(criteria='SPK->TPE')
    with pytest.raises(ValueError):
        _event(comparison_money='6000')
    with pytest.raises(ValueError):
        _event(travel_date=datetime(2026, 12, 5, tzinfo=timezone.utc))


# ---------- evaluate_rules 嚴格驗證一致 ----------

def test_evaluate_rules_validates_mismatched_history_when_all_disabled():
    rule = _rule(enabled=False, target_price_minor=99999)
    current = _obs(4800)
    bad = _obs(6000, day=-1, currency='USD')
    with pytest.raises(ValueError):
        evaluate_rules([rule], {history_key(current): (bad,)}, current)


def test_evaluate_rules_validates_unsorted_history_when_rules_empty():
    current = _obs(4800)
    unsorted = (_obs(6000, day=-1), _obs(7000, day=-2))
    with pytest.raises(ValueError):
        evaluate_rules([], {history_key(current): unsorted}, current)


def test_evaluate_rules_validates_future_history_when_all_disabled():
    rule = _rule(enabled=False, target_price_minor=99999)
    current = _obs(4800)
    with pytest.raises(ValueError):
        evaluate_rules([rule], {history_key(current): (_obs(6000, day=1),)},
                       current)


@pytest.mark.parametrize('bad_rules', [None, 'abc', 123])
def test_evaluate_rules_rejects_bad_rules_containers(bad_rules):
    with pytest.raises(ValueError):
        evaluate_rules(bad_rules, {}, _obs(4800))


def test_disabled_rule_still_validates_bad_history_in_evaluate_rule():
    rule = _rule(enabled=False, target_price_minor=99999)
    with pytest.raises(ValueError):
        evaluate_rule(rule, (_obs(6000, day=-1, semantics='calendar'),),
                      _obs(4800))


# ---------- 絕對門檻等號雙向 ----------

def test_history_low_absolute_threshold_equality_both_ways():
    rule = _rule(history_low_min_drop_minor=1000)
    history = (_obs(6000, day=-1),)
    assert evaluate_rule(rule, history, _obs(5000)) is not None  # drop==1000
    assert evaluate_rule(rule, history, _obs(5001)) is None      # drop==999


def test_relative_drop_absolute_threshold_equality_both_ways():
    rule = _rule(relative_drop_minor=1000)
    history = (_obs(6000, day=-1),)
    event = evaluate_rule(rule, history, _obs(5000))
    assert event is not None and event.comparison_money == Money(6000, 'JPY')
    assert evaluate_rule(rule, history, _obs(5001)) is None


# ---------- 多規則合併 comparison 優先序分支 ----------

def test_evaluate_rules_merge_history_priority_over_earlier_relative_rule():
    relative_rule = _rule(rule_id='rel', relative_drop_minor=100)
    history_rule = _rule(rule_id='hist', history_low_min_drop_minor=100)
    history = (_obs(6000, day=-2), _obs(6500, day=-1))
    events = evaluate_rules([relative_rule, history_rule],
                            {history_key(history[0]): history}, _obs(4800))
    assert len(events) == 1
    assert events[0].rule_id == 'rel'
    assert events[0].reasons == ('history_low', 'relative_drop')
    assert events[0].comparison_money == Money(6000, 'JPY')
    assert events[0].drop_minor == 1200


def test_evaluate_rules_merge_relative_priority_over_range():
    relative_rule = _rule(rule_id='rel', relative_drop_minor=100)
    range_rule = _rule(rule_id='range', range_lowest=True)
    history = (_obs(5500, day=-3, travel_date=TRAVEL_OTHER),
               _obs(6000, day=-2), _obs(6500, day=-1))
    events = evaluate_rules([relative_rule, range_rule],
                            {history_key(history[0]): history}, _obs(4800))
    assert len(events) == 1
    assert events[0].reasons == ('relative_drop', 'range_lowest')
    assert events[0].comparison_money == Money(6500, 'JPY')
    assert events[0].drop_minor == 1700


def test_evaluate_rules_merge_target_with_range_uses_range_comparison():
    target_rule = _rule(rule_id='target', target_price_minor=5000)
    range_rule = _rule(rule_id='range', range_lowest=True)
    history = (_obs(6000, day=-1, travel_date=TRAVEL_OTHER),)
    events = evaluate_rules([target_rule, range_rule],
                            {history_key(history[0]): history}, _obs(4500))
    assert len(events) == 1
    assert events[0].reasons == ('target_price', 'range_lowest')
    assert events[0].comparison_money == Money(6000, 'JPY')
    assert events[0].drop_minor == 1500


# ---------- generator 桶與 rules、溢位飽和、同時間戳基準 ----------

def test_evaluate_rules_generator_history_bucket_shared_across_rules():
    def bucket():
        yield _obs(6000, day=-1)

    target_rule = _rule(rule_id='target', target_price_minor=5000)
    history_rule = _rule(rule_id='hist', history_low_min_drop_minor=100)
    by_key = {history_key(_obs(6000, day=-1)): bucket()}
    events = evaluate_rules(iter([target_rule, history_rule]), by_key,
                            _obs(4800))
    assert len(events) == 1
    assert events[0].reasons == ('target_price', 'history_low')
    assert events[0].comparison_money == Money(6000, 'JPY')


def test_overflow_saturation_cooldown_and_baseline_window():
    rule = _rule(target_price_minor=5000, cooldown_seconds=10 ** 20)
    event = evaluate_rule(rule, (), _obs(4800))
    assert event is not None
    assert event.cooldown_until == datetime.max.replace(tzinfo=timezone.utc)

    wide = _rule(relative_drop_minor=100, baseline_window_days=10 ** 9)
    old = _obs(6000, day=-365)
    event = evaluate_rule(wide, (old,), _obs(5000))
    assert event is not None and event.reasons == ('relative_drop',)


def test_is_in_cooldown_overflow_and_negative_timedelta():
    assert is_in_cooldown(T0, T0 + timedelta(days=3650),
                          timedelta(days=999999999)) is True
    assert is_in_cooldown(T0, T0, 10 ** 20) is True
    with pytest.raises(ValueError):
        is_in_cooldown(T0, T0, timedelta(seconds=-1))


def test_relative_same_timestamp_baseline_takes_last_in_input_order():
    at = T0 - timedelta(days=1)
    rule = _rule(relative_drop_minor=100)
    forward = (_obs(6000, at=at), _obs(7000, at=at))
    event = evaluate_rule(rule, forward, _obs(5000, at=T0))
    assert event is not None
    assert event.comparison_money == Money(7000, 'JPY')
    reversed_history = (_obs(7000, at=at), _obs(6000, at=at))
    event = evaluate_rule(rule, reversed_history, _obs(5000, at=T0))
    assert event is not None
    assert event.comparison_money == Money(6000, 'JPY')


# ---------- Phase 1：UTC 瞬間時間引擎（DST／跨時區／極端邊界／子類別） ----------

NY = ZoneInfo('America/New_York')
TPE = ZoneInfo('Asia/Taipei')


def test_ny_fallback_history_ordering_and_future_rejected():
    # 2026-11-01 01:45 fold=0 (05:45Z) 早於 01:15 fold=1 (06:15Z)
    t_0145_f0 = datetime(2026, 11, 1, 1, 45, tzinfo=NY, fold=0)
    t_0115_f1 = datetime(2026, 11, 1, 1, 15, tzinfo=NY, fold=1)
    t_0130_f0 = datetime(2026, 11, 1, 1, 30, tzinfo=NY, fold=0)
    t_0130_f1 = datetime(2026, 11, 1, 1, 30, tzinfo=NY, fold=1)

    rule = _rule(history_low_min_drop_minor=100)
    event = evaluate_rule(
        rule,
        (_obs(7000, at=t_0145_f0), _obs(6000, at=t_0115_f1)),
        _obs(5000, at=t_0130_f1),
    )
    assert event is not None
    assert event.comparison_money == Money(6000, 'JPY')

    with pytest.raises(ValueError):
        evaluate_rule(
            rule,
            (_obs(7000, at=t_0115_f1), _obs(6000, at=t_0145_f0)),
            _obs(5000, at=t_0130_f1),
        )

    # current 為 01:30 fold=0 (05:30Z)，歷史含 01:30 fold=1 (06:30Z) 屬未來時間
    with pytest.raises(ValueError):
        evaluate_rule(rule, (_obs(6000, at=t_0130_f1),),
                      _obs(5000, at=t_0130_f0))


def test_ny_fallback_alert_event_and_cooldown_merge():
    t_0145_f0 = datetime(2026, 11, 1, 1, 45, tzinfo=NY, fold=0)
    t_0115_f1 = datetime(2026, 11, 1, 1, 15, tzinfo=NY, fold=1)
    t_0130_f0 = datetime(2026, 11, 1, 1, 30, tzinfo=NY, fold=0)
    t_0130_f1 = datetime(2026, 11, 1, 1, 30, tzinfo=NY, fold=1)

    with pytest.raises(ValueError):
        _event(observed_at=t_0130_f1, cooldown_until=t_0130_f0)

    ev = _event(observed_at=t_0145_f0, cooldown_until=t_0115_f1)
    assert ev.observed_at == t_0145_f0
    assert ev.cooldown_until == t_0115_f1

    # evaluate_rules 合併取較晚 UTC 瞬間（01:15 fold=1 = 06:15Z > 01:45 fold=0 = 05:45Z）
    r_short = _rule(rule_id='short', target_price_minor=5000,
                    cooldown_seconds=900)   # 01:30 f0 + 15m = 05:45Z
    r_long = _rule(rule_id='long', target_price_minor=5000,
                   cooldown_seconds=2700)   # 01:30 f0 + 45m = 06:15Z
    cur = _obs(4800, at=t_0130_f0)
    for pair in ([r_short, r_long], [r_long, r_short]):
        events = evaluate_rules(pair, {}, cur)
        assert len(events) == 1
        assert events[0].cooldown_until == datetime(
            2026, 11, 1, 6, 15, tzinfo=timezone.utc)
        ny_cd = events[0].cooldown_until.astimezone(NY)
        assert ny_cd == t_0115_f1 and ny_cd.fold == 1


def test_ny_fallback_cooldown_until_and_is_in_cooldown():
    t_0100_f1 = datetime(2026, 11, 1, 1, 0, tzinfo=NY, fold=1)
    t_0130_f0 = datetime(2026, 11, 1, 1, 30, tzinfo=NY, fold=0)
    t_0130_f1 = datetime(2026, 11, 1, 1, 30, tzinfo=NY, fold=1)
    t_0145_f0 = datetime(2026, 11, 1, 1, 45, tzinfo=NY, fold=0)
    t_0115_f1 = datetime(2026, 11, 1, 1, 15, tzinfo=NY, fold=1)

    ev1 = evaluate_rule(_rule(target_price_minor=5000, cooldown_seconds=1800),
                        (), _obs(4800, at=t_0100_f1))
    assert ev1 is not None
    assert ev1.cooldown_until == datetime(
        2026, 11, 1, 6, 30, tzinfo=timezone.utc)

    ev2 = evaluate_rule(_rule(target_price_minor=5000, cooldown_seconds=3600),
                        (), _obs(4800, at=t_0130_f0))
    assert ev2 is not None
    assert ev2.cooldown_until == datetime(
        2026, 11, 1, 6, 30, tzinfo=timezone.utc)

    # 時鐘回撥（01:30 fold=1 -> 01:30 fold=0）cooldown=0 保守回 True
    assert is_in_cooldown(t_0130_f1, t_0130_f0, 0) is True
    # 正向跨折返（01:45 fold=0 -> 01:15 fold=1）cooldown=0 回 False
    assert is_in_cooldown(t_0145_f0, t_0115_f1, 0) is False
    # 跨 fall-back 的 1 小時冷卻
    assert is_in_cooldown(t_0130_f0, t_0115_f1, 3600) is True
    assert is_in_cooldown(t_0130_f0, t_0130_f1, 3600) is False


def test_ny_spring_forward_cooldown_and_window_and_gap_fold():
    # 2026-03-08 02:00 EST -> 03:00 EDT（跳過 02:00..02:59）
    t_0130_est = datetime(2026, 3, 8, 1, 30, tzinfo=NY)       # 06:30Z
    t_0315_edt = datetime(2026, 3, 8, 3, 15, tzinfo=NY)       # 07:15Z
    t_0330_edt = datetime(2026, 3, 8, 3, 30, tzinfo=NY)       # 07:30Z
    t_0715_utc = datetime(2026, 3, 8, 7, 15, tzinfo=timezone.utc)
    t_0730_utc = datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)

    assert is_in_cooldown(t_0130_est, t_0315_edt, 3600) is True
    assert is_in_cooldown(t_0130_est, t_0715_utc, 3600) is True
    assert is_in_cooldown(t_0130_est, t_0330_edt, 3600) is False
    assert is_in_cooldown(t_0130_est, t_0730_utc, 3600) is False

    ev = evaluate_rule(_rule(target_price_minor=5000, cooldown_seconds=3600),
                       (), _obs(4800, at=t_0130_est))
    assert ev is not None
    assert ev.cooldown_until == t_0730_utc
    local_cd = ev.cooldown_until.astimezone(NY)
    assert (local_cd.hour, local_cd.minute) == (3, 30)

    # baseline_window_days=1 採 24 小時 UTC 瞬間：Mar 8 12:00 EDT (16:00Z)
    # 與 16:00Z 面對 23.5 小時前觀測（Mar 7 16:30Z）結果一致
    obs_23h30m_ago = _obs(
        6000, at=datetime(2026, 3, 7, 16, 30, tzinfo=timezone.utc))
    cur_ny = _obs(5000, at=datetime(2026, 3, 8, 12, 0, tzinfo=NY))
    cur_utc = _obs(5000, at=datetime(2026, 3, 8, 16, 0, tzinfo=timezone.utc))
    rel_rule = _rule(relative_drop_minor=100, baseline_window_days=1)
    ev_ny = evaluate_rule(rel_rule, (obs_23h30m_ago,), cur_ny)
    ev_utc = evaluate_rule(rel_rule, (obs_23h30m_ago,), cur_utc)
    assert ev_ny is not None and ev_utc is not None
    assert ev_ny.comparison_money == ev_utc.comparison_money == Money(
        6000, 'JPY')

    # spring-forward gap 02:30：fold=1 (-04:00 = 06:30Z) 早於 fold=0 (-05:00 = 07:30Z)
    gap_f0 = datetime(2026, 3, 8, 2, 30, tzinfo=NY, fold=0)
    gap_f1 = datetime(2026, 3, 8, 2, 30, tzinfo=NY, fold=1)
    after_gap = datetime(2026, 3, 8, 4, 0, tzinfo=NY)
    ev_gap = evaluate_rule(
        _rule(history_low_min_drop_minor=100),
        (_obs(7000, at=gap_f1), _obs(6000, at=gap_f0)),
        _obs(5000, at=after_gap),
    )
    assert ev_gap is not None
    with pytest.raises(ValueError):
        evaluate_rule(
            _rule(history_low_min_drop_minor=100),
            (_obs(7000, at=gap_f0), _obs(6000, at=gap_f1)),
            _obs(5000, at=after_gap),
        )


def test_mixed_timezones_across_history_and_cooldown():
    fixed_m3 = timezone(timedelta(hours=-3))
    t1 = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)      # 00:00Z
    t2 = datetime(2026, 6, 1, 8, 30, tzinfo=TPE)               # 00:30Z
    t3 = datetime(2026, 5, 31, 20, 45, tzinfo=NY)              # 00:45Z
    t_cur = datetime(2026, 5, 31, 22, 0, tzinfo=fixed_m3)      # 01:00Z

    rule = _rule(history_low_min_drop_minor=100, relative_drop_minor=100)
    ev = evaluate_rule(
        rule,
        (_obs(7000, at=t1), _obs(6500, at=t2), _obs(6000, at=t3)),
        _obs(5000, at=t_cur),
    )
    assert ev is not None
    assert ev.comparison_money == Money(6000, 'JPY')

    # 混入逆序（t3 在 t2 之前，雖然本地時分數字 20:45 > 08:30 但跨日且 UTC 較晚）
    with pytest.raises(ValueError):
        evaluate_rule(rule, (_obs(6500, at=t3), _obs(7000, at=t2)),
                      _obs(5000, at=t_cur))

    # is_in_cooldown 混用台北／紐約／固定偏移
    assert is_in_cooldown(
        t2, datetime(2026, 5, 31, 21, 29, 59, tzinfo=NY), 3600) is True
    assert is_in_cooldown(
        t2, datetime(2026, 5, 31, 22, 30, tzinfo=fixed_m3), 3600) is False


def test_extreme_year_0001_and_9999_boundaries():
    tz_p8 = timezone(timedelta(hours=8))
    tz_m8 = timezone(timedelta(hours=-8))

    # 0001-01-01 00:00+08:00（UTC 為負值）在歷史內與作為 current
    min_p8 = datetime(1, 1, 1, 0, 0, tzinfo=tz_p8)
    wide_rule = _rule(relative_drop_minor=100, baseline_window_days=10 ** 9)
    ev_hist = evaluate_rule(wide_rule, (_obs(6000, at=min_p8),), _obs(5000))
    assert ev_hist is not None and ev_hist.reasons == ('relative_drop',)

    ev_min_60 = evaluate_rule(
        _rule(target_price_minor=5000, cooldown_seconds=60),
        (), _obs(4800, at=min_p8),
    )
    assert ev_min_60 is not None
    assert ev_min_60.cooldown_until == datetime(1, 1, 1, 0, 1, tzinfo=tz_p8)

    ev_min_huge = evaluate_rule(
        _rule(target_price_minor=5000, cooldown_seconds=10 ** 20),
        (), _obs(4800, at=min_p8),
    )
    assert ev_min_huge is not None
    assert ev_min_huge.cooldown_until == datetime.max.replace(
        tzinfo=timezone.utc)

    # 9999-12-31 23:00+08:00 + 3600s == 9999-12-31 16:00Z
    dt_9999_p8 = datetime(9999, 12, 31, 23, 0, tzinfo=tz_p8)
    ev_9999 = evaluate_rule(
        _rule(target_price_minor=5000, cooldown_seconds=3600),
        (), _obs(4800, at=dt_9999_p8),
    )
    assert ev_9999 is not None
    assert ev_9999.cooldown_until == datetime(
        9999, 12, 31, 16, 0, tzinfo=timezone.utc)
    assert is_in_cooldown(
        dt_9999_p8, datetime(9999, 12, 31, 23, 0, tzinfo=timezone.utc),
        3600) is False

    # 9999-12-31 23:50-08:00（UTC 超過 datetime.max）
    dt_9999_m8 = datetime(9999, 12, 31, 23, 50, tzinfo=tz_m8)
    for cd_secs, expected_cd in (
        (0, datetime(9999, 12, 31, 23, 50, tzinfo=tz_m8)),
        (60, datetime(9999, 12, 31, 23, 51, tzinfo=tz_m8)),
        (10 ** 20, datetime.max.replace(tzinfo=tz_m8)),
    ):
        ev_m8 = evaluate_rule(
            _rule(target_price_minor=5000, cooldown_seconds=cd_secs),
            (), _obs(4800, at=dt_9999_m8),
        )
        assert ev_m8 is not None
        assert ev_m8.cooldown_until == expected_cd
        assert ev_m8.cooldown_until >= ev_m8.observed_at


class _BoundedTZ(tzinfo):
    """僅於 1970..2100 年提供固定偏移，其餘年份回傳 None。"""

    def utcoffset(self, dt):
        if dt is not None and 1970 <= dt.year <= 2100:
            return timedelta(hours=-5)
        return None

    def dst(self, dt):
        if dt is not None and 1970 <= dt.year <= 2100:
            return timedelta(0)
        return None

    def tzname(self, dt):
        return 'BND'


def test_bounded_tz_and_broken_tzinfo():
    bnd = _BoundedTZ()
    dt_2000 = datetime(2000, 6, 1, 12, 0, tzinfo=bnd)
    dt_1999 = datetime(1999, 6, 1, 12, 0, tzinfo=bnd)
    ev = evaluate_rule(
        _rule(relative_drop_minor=100, baseline_window_days=10 ** 9,
              cooldown_seconds=10 ** 20),
        (_obs(6000, at=dt_1999),),
        _obs(5000, at=dt_2000),
    )
    assert ev is not None
    assert ev.cooldown_until == datetime.max.replace(
        tzinfo=timezone(timedelta(hours=-5)))

    # 範圍外應被拒絕
    out_of_range = datetime(2101, 1, 1, 0, 0, tzinfo=bnd)
    with pytest.raises(ValueError):
        _event(observed_at=out_of_range)
    with pytest.raises(ValueError):
        is_in_cooldown(out_of_range, dt_2000, 60)

    class _NoneOffsetTZ(tzinfo):
        def utcoffset(self, dt):
            return None

        def dst(self, dt):
            return None

    class _BadTypeOffsetTZ(tzinfo):
        def utcoffset(self, dt):
            return 0

        def dst(self, dt):
            return None

    class _TDSub(timedelta):
        pass

    class _SubOffsetTZ(tzinfo):
        def utcoffset(self, dt):
            return _TDSub(hours=1)

        def dst(self, dt):
            return timedelta(0)

    class _TooLargeOffsetTZ(tzinfo):
        def __init__(self, hours):
            self._hours = hours

        def utcoffset(self, dt):
            return timedelta(hours=self._hours)

        def dst(self, dt):
            return timedelta(0)

    class _RaisingOffsetTZ(tzinfo):
        def utcoffset(self, dt):
            raise RuntimeError('boom')

        def dst(self, dt):
            return timedelta(0)

    for bad_tz in (_NoneOffsetTZ(), _BadTypeOffsetTZ(), _SubOffsetTZ(),
                   _TooLargeOffsetTZ(24), _TooLargeOffsetTZ(-24),
                   _RaisingOffsetTZ()):
        bad_dt = datetime(2026, 6, 1, 12, 0, tzinfo=bad_tz)
        with pytest.raises(ValueError):
            _event(observed_at=bad_dt)
        with pytest.raises(ValueError):
            is_in_cooldown(bad_dt, T0, 60)
        with pytest.raises(ValueError):
            is_in_cooldown(T0, bad_dt, 60)


def test_datetime_timedelta_and_alert_event_subclasses_hardened():
    class FakeAwareDT(datetime):
        @property
        def tzinfo(self):
            return timezone.utc

    fake_dt = FakeAwareDT(2026, 11, 1, 12, 0)  # 底層 C struct tzinfo 為 None
    with pytest.raises(ValueError):
        _event(observed_at=fake_dt)
    with pytest.raises(ValueError):
        is_in_cooldown(fake_dt, T0, 60)
    with pytest.raises(ValueError):
        is_in_cooldown(T0, fake_dt, 60)
    with pytest.raises(ValueError):
        evaluate_rule(_rule(target_price_minor=99999), (), _obs(4800, at=fake_dt))

    class LyingDT(datetime):
        def __lt__(self, other):
            return False

        def __gt__(self, other):
            return False

        def __le__(self, other):
            return True

        def __ge__(self, other):
            return True

    lying_early = LyingDT(2026, 11, 1, 11, 0, tzinfo=timezone.utc)
    lying_late = LyingDT(2026, 11, 1, 13, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        _event(observed_at=lying_late, cooldown_until=lying_early)

    ev = _event(observed_at=lying_early, cooldown_until=lying_late)
    assert type(ev.observed_at) is datetime
    assert type(ev.cooldown_until) is datetime

    assert is_in_cooldown(lying_late, lying_early, 0) is True
    assert is_in_cooldown(lying_early, lying_late, 3600) is False
    with pytest.raises(ValueError):
        evaluate_rule(
            _rule(target_price_minor=99999),
            (_obs(6000, at=lying_late),),
            _obs(4800, at=lying_early),
        )

    class LyingTD(timedelta):
        def __lt__(self, other):
            return False

    with pytest.raises(ValueError):
        is_in_cooldown(T0, T0, LyingTD(seconds=-1))

    class BadAlertEvent(AlertEvent):
        observed_at = property(
            lambda self: datetime(2026, 11, 1, 12, 0),
            lambda self, value: None,
        )

    with pytest.raises(ValueError):
        BadAlertEvent(
            rule_id='r1', criteria=CRITERIA, travel_date=TRAVEL,
            current_money=Money(4800, 'JPY'), reasons=('target_price',),
            observed_at=T0, source='ezTravel', semantics='detail',
            verified=True,
        )

    class BypassedAlertEvent(AlertEvent):
        def __post_init__(self):
            pass

        observed_at = property(
            lambda self: datetime(2026, 11, 1, 12, 0),
            lambda self, value: None,
        )

    bypassed = BypassedAlertEvent(
        rule_id='r1', criteria=CRITERIA, travel_date=TRAVEL,
        current_money=Money(4800, 'JPY'), reasons=('target_price',),
        observed_at=T0, source='ezTravel', semantics='detail', verified=True,
    )
    with pytest.raises(ValueError):
        is_in_cooldown(bypassed, T0, 60)


# ---------- Phase 2：Decimal 隔離、精確 _drop_pct、緊湊 pct、嚴格降價與子類別硬化 ----------

def test_hostile_decimal_contexts_isolated_and_unmutated():
    rule = _rule(history_low_min_drop_minor=1)
    history = (_obs(3000, day=-1),)
    current = _obs(2000)

    baseline_event = evaluate_rule(rule, history, current)
    assert baseline_event is not None

    hostile_contexts = [
        Context(prec=6, rounding=ROUND_UP),
        Context(prec=6, rounding=ROUND_DOWN),
        Context(
            prec=6,
            rounding=ROUND_UP,
            Emin=-383,
            Emax=384,
            clamp=1,
            traps=[Inexact, Rounded, Underflow, Overflow],
        ),
    ]
    for ctx in hostile_contexts:
        with localcontext(ctx) as active:
            active.clear_flags()
            event = evaluate_rule(rule, history, current)
            assert event is not None
            assert event.drop_pct == baseline_event.drop_pct
            assert event.drop_pct.as_tuple() == baseline_event.drop_pct.as_tuple()
            assert getcontext().prec == ctx.prec
            assert getcontext().rounding == ctx.rounding
            assert getcontext().Emin == ctx.Emin
            assert getcontext().Emax == ctx.Emax
            assert getcontext().clamp == ctx.clamp
            assert not any(getcontext().flags.values())

            replaced = replace(event, booking_hint='https://example.com')
            assert replaced.booking_hint == 'https://example.com'
            assert replaced.drop_pct == baseline_event.drop_pct

    # 跨不同 context 建立與 dataclasses.replace 皆應一致成功
    with localcontext(hostile_contexts[0]):
        created = evaluate_rule(rule, history, current)
    with localcontext(hostile_contexts[2]):
        replaced_cross = replace(created, booking_hint='https://example.com')
    assert replaced_cross.drop_pct == baseline_event.drop_pct


def test_drop_pct_large_numerator_avoids_premature_rounding():
    comp = 10 ** 50 + 7
    cur = 1
    drop = comp - cur
    rule = _rule(history_low_min_drop_minor=1)
    event = evaluate_rule(rule, (_obs(comp, day=-1),), _obs(cur))
    assert event is not None
    assert event.drop_pct < Decimal('100')
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN,
                              Emin=-999999, Emax=999999)):
        expected = (Decimal(drop * 100) / Decimal(comp)).normalize()
    assert event.drop_pct == expected
    assert event.drop_pct.as_tuple() == expected.as_tuple()


def test_huge_price_drop_one_under_narrow_exponent_context():
    comp = 2 ** 4096 - 1
    rule = _rule(history_low_min_drop_minor=1)
    narrow = Context(
        prec=6,
        rounding=ROUND_UP,
        Emin=-383,
        Emax=384,
        clamp=1,
        traps=[Inexact, Rounded, Underflow, Overflow],
    )
    with localcontext(narrow):
        event = evaluate_rule(rule, (_obs(comp, day=-1),), _obs(comp - 1))
    assert event is not None
    assert event.drop_minor == 1
    assert event.drop_pct is not None and event.drop_pct > Decimal('0')


def test_require_pct_canonical_compact_representation():
    # 以 tuple 建構 Decimal 而非字串：純 Python _pydecimal（缺少 C _decimal
    # 的 CPython 3.15 建置）字串建構會經 int() 轉係數、觸發 4300 位數上限；
    # tuple 建構得到相同值，本測試受測的是 _require_pct 正規化而非字串解析。
    # 等價算式：(1, 0) + (0,) * 50000 共 50002 位係數、指數 -50000 → 值 10，與原字串
    # '10.' + '0' * 50000 的 as_tuple() 相同；(1,) + (0,) * 50000 共 50001 位係數、
    # 指數 -50000 → 值 1（'1.' + '0' * 50000）。
    forms = [
        10,
        Decimal('10'),
        Decimal('10.00'),
        Decimal('1E+1'),
        Decimal((0, (1, 0) + (0,) * 50000, -50000)),
    ]
    expected_tuple = (0, (1,), 1)
    for form in forms:
        rule = _rule(
            history_low_min_drop_pct=form,
            relative_drop_pct=form,
            rearm_pct=form,
        )
        assert type(rule.history_low_min_drop_pct) is Decimal
        assert rule.history_low_min_drop_pct.as_tuple() == expected_tuple
        assert rule.relative_drop_pct.as_tuple() == expected_tuple
        assert rule.rearm_pct.as_tuple() == expected_tuple

        event = _event(
            reasons=('history_low',),
            current_money=Money(900, 'JPY'),
            comparison_money=Money(1000, 'JPY'),
            drop_minor=100,
            drop_pct=form,
        )
        assert type(event.drop_pct) is Decimal
        assert event.drop_pct.as_tuple() == expected_tuple

    # 帶大量尾隨零的 1% 門檻在 evaluate_rule 與 should_rearm 皆須快速且精確
    padded_one = Decimal((0, (1,) + (0,) * 50000, -50000))
    rule_padded = _rule(history_low_min_drop_pct=padded_one)
    assert rule_padded.history_low_min_drop_pct.as_tuple() == (0, (1,), 0)
    ev = evaluate_rule(rule_padded, (_obs(1000, day=-1),), _obs(990))
    assert ev is not None and ev.reasons == ('history_low',)
    assert evaluate_rule(rule_padded, (_obs(1000, day=-1),), _obs(991)) is None
    assert should_rearm(1000, 1010, padded_one) is True
    assert should_rearm(1000, 1009, padded_one) is False


@pytest.mark.parametrize('bad_pct', [
    Decimal('-0'),
    Decimal('-0.00'),
    Decimal('-0E+10'),
    Decimal('sNaN'),
    Decimal('-Infinity'),
])
def test_pct_rejects_negative_zero_snan_and_neg_infinity(bad_pct):
    with pytest.raises(ValueError):
        _rule(history_low_min_drop_pct=bad_pct)
    with pytest.raises(ValueError):
        _rule(target_price_minor=1, rearm_pct=bad_pct)
    with pytest.raises(ValueError):
        should_rearm(1000, 1100, bad_pct)
    with pytest.raises(ValueError):
        _event(drop_pct=bad_pct)


@pytest.mark.parametrize('reasons', [
    ('history_low',),
    ('relative_drop',),
    ('range_lowest',),
    ('target_price', 'history_low'),
])
def test_alert_event_rejects_zero_drop_for_non_target_reasons(reasons):
    with pytest.raises(ValueError):
        _event(
            reasons=reasons,
            current_money=Money(4800, 'JPY'),
            comparison_money=Money(4800, 'JPY'),
            drop_minor=0,
            drop_pct=Decimal('0'),
        )


def test_alert_event_rejects_target_only_with_zero_drop_pct():
    with pytest.raises(ValueError):
        _event(reasons=('target_price',), drop_pct=Decimal('0'))


def test_str_list_and_date_subclasses_hardened():
    class StatefulStripStr(str):
        def __init__(self, _val):
            self._calls = 0

        def strip(self, *args, **kwargs):
            self._calls += 1
            return 'ok' if self._calls == 1 else ''

    with pytest.raises(ValueError):
        _rule(rule_id=StatefulStripStr('   '), target_price_minor=1)
    with pytest.raises(ValueError):
        _event(rule_id=StatefulStripStr('   '))
    with pytest.raises(ValueError):
        _event(source=StatefulStripStr('   '))
    with pytest.raises(ValueError):
        _event(booking_hint=StatefulStripStr('   '))

    valid_sub = StatefulStripStr('  ezTravel  ')
    ev_sub = _event(
        rule_id=valid_sub,
        source=valid_sub,
        booking_hint=valid_sub,
    )
    assert type(ev_sub.rule_id) is str and ev_sub.rule_id == 'ezTravel'
    assert type(ev_sub.source) is str and ev_sub.source == 'ezTravel'
    assert type(ev_sub.booking_hint) is str and ev_sub.booking_hint == 'ezTravel'

    class LyingEqStr(str):
        def __init__(self, _val):
            self._calls = 0

        def strip(self, *args, **kwargs):
            self._calls += 1
            return 'ok' if self._calls == 1 else ''

        def __eq__(self, other):
            return True

        def __hash__(self):
            return hash('detail')

    with pytest.raises(ValueError):
        _rule(rule_id=LyingEqStr('   '), target_price_minor=1)
    with pytest.raises(ValueError):
        _event(rule_id=LyingEqStr('   '))
    with pytest.raises(ValueError):
        _event(source=LyingEqStr('   '))
    with pytest.raises(ValueError):
        _event(booking_hint=LyingEqStr('   '))
    with pytest.raises(ValueError):
        _event(semantics=LyingEqStr('bogus'))

    class LyingReasonStr(str):
        def __eq__(self, other):
            return True

        def __hash__(self):
            return hash('target_price')

    with pytest.raises(ValueError):
        _event(reasons=(LyingReasonStr('bogus'),))

    valid_sem_ev = _event(
        rule_id=LyingEqStr('  r1  '),
        source=LyingEqStr('  ezTravel  '),
        booking_hint=LyingEqStr('  https://example.com  '),
        semantics=LyingEqStr('detail'),
        reasons=(LyingReasonStr('target_price'),),
    )
    assert type(valid_sem_ev.rule_id) is str and valid_sem_ev.rule_id == 'r1'
    assert type(valid_sem_ev.source) is str and valid_sem_ev.source == 'ezTravel'
    assert (type(valid_sem_ev.booking_hint) is str
            and valid_sem_ev.booking_hint == 'https://example.com')
    assert type(valid_sem_ev.semantics) is str and valid_sem_ev.semantics == 'detail'
    assert valid_sem_ev.reasons == ('target_price',)
    assert type(valid_sem_ev.reasons[0]) is str

    # list 子類別：__iter__ 與 __contains__ 不一致
    class ExtraContainsList(list):
        def __contains__(self, item):
            return item in ('target_price', 'history_low')

    ev_list = _event(reasons=ExtraContainsList(['target_price']))
    assert ev_list.reasons == ('target_price',)

    class EmptyIterLyingContainsList(list):
        def __iter__(self):
            return iter(())

        def __contains__(self, item):
            return item == 'target_price'

    with pytest.raises(ValueError):
        _event(reasons=EmptyIterLyingContainsList(['target_price']))

    class LyingFalseContainsList(list):
        def __contains__(self, item):
            return False

    ev_list2 = _event(reasons=LyingFalseContainsList(['target_price']))
    assert ev_list2.reasons == ('target_price',)

    # date 子類別：欺騙 __le__ / __ge__
    class LyingDate(date):
        def __le__(self, other):
            return True

        def __ge__(self, other):
            return True

    with pytest.raises(ValueError):
        _event(travel_date=LyingDate(2026, 12, 20))

    ev_date = _event(travel_date=LyingDate(2026, 12, 5))
    assert type(ev_date.travel_date) is date
    assert ev_date.travel_date == date(2026, 12, 5)


# ---------- Phase 3：容器驗證、O(H+R) 單次準備與規則邊界覆蓋 ----------

def test_history_and_rules_reject_unordered_and_bytes_containers():
    obs = _obs(6000, day=-1)
    cur = _obs(4800)
    rule = _rule(target_price_minor=5000)

    for bad_history in (
        {obs},
        frozenset([obs]),
        {0: obs},
        b'abc',
        bytearray(b'abc'),
    ):
        with pytest.raises(ValueError):
            evaluate_rule(rule, bad_history, cur)

    for bad_rules in (
        {rule},
        frozenset([rule]),
        {'r1': rule},
        rule,
        b'abc',
        bytearray(b'abc'),
    ):
        with pytest.raises(ValueError):
            evaluate_rules(bad_rules, {}, cur)


def test_evaluate_rules_history_by_key_mapping_and_bucket_validation():
    cur = _obs(4800)
    rule = _rule(history_low_min_drop_minor=100)

    class NotAMappingWithGetAttr:
        get = 123

    for bad_map in (dict, NotAMappingWithGetAttr(), [1, 2], 'not-a-map'):
        with pytest.raises(ValueError):
            evaluate_rules([rule], bad_map, cur)

    with pytest.raises(ValueError):
        evaluate_rules([rule], {history_key(cur): None}, cur)

    # 其他鍵的損壞內容應被完全忽略，不影響當前鍵求值
    other_key = history_key(_obs(1000, day=-1, currency='USD'))
    by_key = {
        other_key: 'corrupt-bucket-under-other-key',
        history_key(cur): (_obs(6000, day=-1),),
    }
    events = evaluate_rules([rule], by_key, cur)
    assert len(events) == 1
    assert events[0].comparison_money == Money(6000, 'JPY')
    assert evaluate_rules([rule], {other_key: None}, cur) == ()


def test_zero_current_still_validates_inputs_first():
    cur_zero = _obs(0)
    rule = _rule(target_price_minor=5000)
    bad_obs = _obs(6000, day=-1, currency='USD')
    unsorted = (_obs(6000, day=-1), _obs(7000, day=-2))

    for bad_history in ((bad_obs,), unsorted, 'not-a-seq', {bad_obs}):
        with pytest.raises(ValueError):
            evaluate_rule(rule, bad_history, cur_zero)

    with pytest.raises(ValueError):
        evaluate_rules({'r1': rule}, {}, cur_zero)
    with pytest.raises(ValueError):
        evaluate_rules([rule], dict, cur_zero)
    with pytest.raises(ValueError):
        evaluate_rules([rule], {history_key(cur_zero): None}, cur_zero)
    with pytest.raises(ValueError):
        evaluate_rules([rule], {history_key(cur_zero): (bad_obs,)}, cur_zero)
    with pytest.raises(ValueError):
        evaluate_rules([rule], {history_key(cur_zero): unsorted}, cur_zero)

    assert evaluate_rules(
        [rule], {history_key(cur_zero): (_obs(6000, day=-1),)}, cur_zero
    ) == ()


def test_evaluate_rules_multi_rule_merge_edge_cases():
    history = (
        _obs(5500, day=-3, travel_date=TRAVEL_OTHER),
        _obs(6000, day=-2, travel_date=TRAVEL),
        _obs(6500, day=-1, travel_date=TRAVEL),
    )
    cur = _obs(4800)
    by_key = {history_key(cur): history}

    # Rule 1: ('target_price', 'range_lowest'), Rule 2: ('relative_drop',)
    r1 = _rule(rule_id='r1', target_price_minor=5000, range_lowest=True)
    r2 = _rule(rule_id='r2', relative_drop_minor=100)
    events = evaluate_rules([r1, r2], by_key, cur)
    assert len(events) == 1
    assert events[0].rule_id == 'r1'
    assert events[0].reasons == ('target_price', 'relative_drop', 'range_lowest')
    assert events[0].comparison_money == Money(6500, 'JPY')
    assert events[0].drop_minor == 1700

    # Rule 1: ('relative_drop', 'range_lowest'), Rule 2: ('target_price',)
    r_rel_range = _rule(
        rule_id='rel_range', relative_drop_minor=100, range_lowest=True)
    r_target = _rule(rule_id='target', target_price_minor=5000)
    events2 = evaluate_rules([r_rel_range, r_target], by_key, cur)
    assert len(events2) == 1
    assert events2[0].rule_id == 'rel_range'
    assert events2[0].reasons == ('target_price', 'relative_drop', 'range_lowest')
    assert events2[0].comparison_money == Money(6500, 'JPY')

    # 不同 baseline_window_days：僅長窗命中 vs 兩者皆在窗內共用最後一筆基準
    old_history = (_obs(6000, day=-5), _obs(5800, day=-3))
    old_by_key = {history_key(cur): old_history}
    r_short = _rule(rule_id='short', relative_drop_minor=100,
                    baseline_window_days=1)
    r_long = _rule(rule_id='long', relative_drop_minor=100,
                   baseline_window_days=7)
    events_one_in = evaluate_rules([r_short, r_long], old_by_key, cur)
    assert len(events_one_in) == 1
    assert events_one_in[0].rule_id == 'long'
    assert events_one_in[0].reasons == ('relative_drop',)
    assert events_one_in[0].comparison_money == Money(5800, 'JPY')

    r_w3 = _rule(rule_id='w3', relative_drop_minor=100, baseline_window_days=4)
    events_both_in = evaluate_rules([r_w3, r_long], old_by_key, cur)
    assert len(events_both_in) == 1
    assert events_both_in[0].rule_id == 'w3'
    assert events_both_in[0].comparison_money == Money(5800, 'JPY')

    # 兩條皆僅命中 target_price：comparison_money 為 None，cooldown 取最大
    t1 = _rule(rule_id='t1', target_price_minor=5000, cooldown_seconds=120)
    t2 = _rule(rule_id='t2', target_price_minor=4900, cooldown_seconds=600)
    events_target = evaluate_rules([t1, t2], by_key, cur)
    assert len(events_target) == 1
    assert events_target[0].rule_id == 't1'
    assert events_target[0].reasons == ('target_price',)
    assert events_target[0].comparison_money is None
    assert events_target[0].drop_minor is None
    assert events_target[0].drop_pct is None
    assert events_target[0].cooldown_until == T0 + timedelta(seconds=600)


def test_relative_drop_travel_date_isolation_same_timestamp_and_fraction_edges():
    # TRAVEL_OTHER 在窗口內不得作為 TRAVEL 的基準
    rule_rel = _rule(relative_drop_minor=100, baseline_window_days=7)
    assert evaluate_rule(
        rule_rel, (_obs(6000, day=-1, travel_date=TRAVEL_OTHER),), _obs(5000)
    ) is None
    events = evaluate_rule(
        rule_rel,
        (_obs(5500, day=-2, travel_date=TRAVEL),
         _obs(9000, day=-1, travel_date=TRAVEL_OTHER)),
        _obs(4800, travel_date=TRAVEL),
    )
    assert events is not None and events.comparison_money == Money(5500, 'JPY')

    # history[-1].observed_at == current.observed_at 邊界
    same_ts_rule = _rule(history_low_min_drop_minor=100, relative_drop_minor=100)
    ev_same_ts = evaluate_rule(same_ts_rule, (_obs(6000, at=T0),), _obs(5000, at=T0))
    assert ev_same_ts is not None
    assert ev_same_ts.reasons == ('history_low', 'relative_drop')
    assert ev_same_ts.comparison_money == Money(6000, 'JPY')

    # 循環小數 Fraction 精確邊界：3000 -> 2000 跌幅為 33.333...%
    below_repeating = Decimal('33.333333333333333333333333333333')
    above_repeating = Decimal('33.34')
    for pct_field in ('history_low_min_drop_pct', 'relative_drop_pct'):
        ev_pass = evaluate_rule(
            _rule(**{pct_field: below_repeating}),
            (_obs(3000, day=-1),),
            _obs(2000),
        )
        assert ev_pass is not None
        assert evaluate_rule(
            _rule(**{pct_field: above_repeating}),
            (_obs(3000, day=-1),),
            _obs(2000),
        ) is None

    # pct=0：平手不觸發，跌 1 即觸發
    for pct_field in ('history_low_min_drop_pct', 'relative_drop_pct'):
        r_zero = _rule(**{pct_field: 0})
        assert evaluate_rule(r_zero, (_obs(6000, day=-1),), _obs(6000)) is None
        ev_drop1 = evaluate_rule(r_zero, (_obs(6000, day=-1),), _obs(5999))
        assert ev_drop1 is not None and ev_drop1.drop_minor == 1


def test_is_in_cooldown_phase3_boundaries():
    # cooldown=0 遇時鐘回撥回 True
    assert is_in_cooldown(T0, T0 - timedelta(seconds=1), 0) is True
    # timedelta(0) 精確邊界
    assert is_in_cooldown(T0, T0, timedelta(0)) is False
    assert is_in_cooldown(T0, T0 - timedelta(microseconds=1),
                          timedelta(0)) is True
    # timedelta 精確到期
    assert is_in_cooldown(T0, T0 + timedelta(seconds=2),
                          timedelta(seconds=2)) is False

    # cooldown 參數覆蓋 AlertEvent 內建 cooldown_until
    ev = _event(observed_at=T0, cooldown_until=T0 + timedelta(seconds=3600))
    assert is_in_cooldown(ev, T0 + timedelta(seconds=59), 60) is True
    assert is_in_cooldown(ev, T0 + timedelta(seconds=60), 60) is False

    # cooldown 超出 MONEY_MAX_BITS 上限拋 ValueError
    with pytest.raises(ValueError):
        is_in_cooldown(T0, T0, 2 ** 4096)


def test_should_rearm_and_alert_event_phase3_edges():
    assert should_rearm(4800, 0, 0) is False
    with pytest.raises(ValueError):
        should_rearm(4800, 5000, True)

    ev = _event(rule_id='  r1  ', booking_hint='  https://example.com/book  ')
    assert ev.rule_id == 'r1'
    assert ev.booking_hint == 'https://example.com/book'
    with pytest.raises(ValueError):
        _event(booking_hint='   ')
