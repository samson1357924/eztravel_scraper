# -*- coding: utf-8 -*-
"""domain_models.py 階段一領域模型的離線測試（以 pytest 執行）。

驗證矩陣重點：bool 混入整數／布林欄位、日期與 datetime 的區別、
aware datetime 要求、幣別最小單位指數換算與表外幣別拒絕、
RunResult 一致性不變量，以及錯誤訊息不回顯傳入值。
"""

import os
import sys
import time
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from types import MappingProxyType

import pytest

# Repository root（與其他測試檔相同慣例；本檔不依賴 tests/conftest.py 的假 config）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from domain_models import (  # noqa: E402
    CURRENCY_MINOR_EXPONENTS,
    MONEY_MAX_BITS,
    MONEY_MAX_DIGITS,
    MONEY_MAX_EXPONENT,
    Money,
    PriceObservation,
    RunResult,
    SearchCriteria,
    TaskConfig,
)

START = date(2026, 12, 1)
END = date(2026, 12, 3)
AWARE_NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _criteria(**overrides):
    kwargs = {
        'origin': 'SPK',
        'destination': 'TPE',
        'start_date': START,
        'end_date': END,
    }
    kwargs.update(overrides)
    return SearchCriteria(**kwargs)


def _observation(**overrides):
    kwargs = {
        'criteria': _criteria(),
        'travel_date': date(2026, 12, 2),
        'observed_at': AWARE_NOW,
        'amount_minor': 4000,
        'currency': 'TWD',
        'source': 'ezTravel',
        'semantics': 'detail',
        'verified': True,
    }
    kwargs.update(overrides)
    return PriceObservation(**kwargs)


# ---------- SearchCriteria ----------

def test_search_criteria_valid_defaults_and_day_count():
    criteria = _criteria()
    assert criteria.trip_type == 'oneway'
    assert criteria.cabin == 'economy'
    assert criteria.adults == 1
    assert criteria.day_count == 3
    assert _criteria(end_date=START).day_count == 1


def test_search_criteria_strips_trip_type_and_cabin():
    criteria = _criteria(trip_type=' roundtrip ', cabin=' business ')
    assert criteria.trip_type == 'roundtrip'
    assert criteria.cabin == 'business'


@pytest.mark.parametrize('field,value', [
    ('origin', 'spk'),
    ('origin', 'SP'),
    ('origin', 'SPKX1'),
    ('origin', 'S1K'),
    ('origin', ''),
    ('origin', 123),
    ('origin', None),
    ('destination', 'tpe'),
    ('destination', 'TP'),
    ('destination', 'TPE1'),
    ('destination', ['TPE']),
])
def test_search_criteria_rejects_bad_city_codes(field, value):
    with pytest.raises(ValueError):
        _criteria(**{field: value})


@pytest.mark.parametrize('field,value', [
    ('start_date', '2026-12-01'),
    ('start_date', datetime(2026, 12, 1, 9, 0)),
    ('start_date', None),
    ('end_date', '2026-12-31'),
    ('end_date', datetime(2026, 12, 31, 9, 0)),
])
def test_search_criteria_rejects_non_date_fields(field, value):
    with pytest.raises(ValueError):
        _criteria(**{field: value})


def test_search_criteria_rejects_end_before_start():
    with pytest.raises(ValueError):
        _criteria(start_date=END, end_date=START)


def test_search_criteria_rejects_origin_equals_destination():
    with pytest.raises(ValueError) as excinfo:
        _criteria(origin='SPK', destination='SPK')
    # 錯誤訊息不應回顯航線代碼以外的傳入值（此處僅欄位語意）
    assert 'origin' in str(excinfo.value) and 'destination' in str(excinfo.value)


@pytest.mark.parametrize('field,value', [
    ('trip_type', ''),
    ('trip_type', '   '),
    ('trip_type', 1),
    ('cabin', ''),
    ('cabin', '  '),
    ('cabin', None),
])
def test_search_criteria_rejects_empty_trip_or_cabin(field, value):
    with pytest.raises(ValueError):
        _criteria(**{field: value})


@pytest.mark.parametrize('value', [0, -1, True, False, 1.0, '2', None])
def test_search_criteria_rejects_bad_adults(value):
    with pytest.raises(ValueError):
        _criteria(adults=value)


def test_search_criteria_adults_bit_length_limit():
    with pytest.raises(ValueError, match='adults 超出數值上限'):
        _criteria(adults=1 << MONEY_MAX_BITS)
    assert _criteria(adults=(1 << MONEY_MAX_BITS) - 1).adults == (1 << MONEY_MAX_BITS) - 1


# ---------- Money ----------

def test_money_valid_zero_and_positive():
    assert Money(0, 'TWD').amount_minor == 0
    assert Money(4000, 'TWD') == Money(4000, 'TWD')
    # 表外但合法三碼幣別可直接建構（換算才受指數表限制）
    assert Money(100, 'XXX').currency == 'XXX'


def test_currency_minor_exponents_exact_iso4217_table():
    assert isinstance(CURRENCY_MINOR_EXPONENTS, MappingProxyType)
    assert dict(CURRENCY_MINOR_EXPONENTS) == {
        'TWD': 2,
        'JPY': 0,
        'KRW': 0,
        'USD': 2,
        'EUR': 2,
        'GBP': 2,
        'HKD': 2,
        'AUD': 2,
        'SGD': 2,
        'CNY': 2,
    }
    with pytest.raises(TypeError):
        CURRENCY_MINOR_EXPONENTS['TWD'] = 0
    # 資源守衛與唯一 bits 不變量對齊：2**4096-1 共 1234 位
    assert MONEY_MAX_DIGITS == 1234
    assert MONEY_MAX_EXPONENT == 1234
    assert len(str((1 << MONEY_MAX_BITS) - 1)) == MONEY_MAX_DIGITS


@pytest.mark.parametrize('value', [-1, True, False, 1.5, '100', None])
def test_money_rejects_bad_amount_minor(value):
    with pytest.raises(ValueError):
        Money(value, 'USD')


@pytest.mark.parametrize('value', ['usd', 'US', 'USDT', 'U1D', '', 123, None])
def test_money_rejects_bad_currency(value):
    with pytest.raises(ValueError):
        Money(100, value)


@pytest.mark.parametrize('amount,currency,expected_minor', [
    (Decimal('4000'), 'TWD', 400000),
    (Decimal('0'), 'TWD', 0),
    (Decimal('500'), 'JPY', 500),
    (Decimal('12.34'), 'USD', 1234),
    (Decimal('12.30'), 'USD', 1230),
    (Decimal('0.01'), 'USD', 1),
    (Decimal('10'), 'EUR', 1000),
    (7, 'USD', 700),
])
def test_money_from_major_converts_by_exponent(amount, currency, expected_minor):
    assert Money.from_major(amount, currency) == Money(expected_minor, currency)


@pytest.mark.parametrize('amount,currency', [
    (Decimal('1.005'), 'USD'),     # 小數位超過最小單位
    (Decimal('-1'), 'USD'),
    (Decimal('-0.01'), 'TWD'),
    (Decimal('NaN'), 'USD'),
    (Decimal('Infinity'), 'USD'),
    (12.34, 'USD'),                # float 拒絕（避免二進位誤差）
    ('12.34', 'USD'),
    (True, 'USD'),
    (None, 'USD'),
    (Decimal('100'), 'XXX'),       # 表外幣別
    (Decimal('100'), 'usd'),
])
def test_money_from_major_rejects(amount, currency):
    with pytest.raises(ValueError):
        Money.from_major(amount, currency)


@pytest.mark.parametrize('minor,currency,major', [
    (400000, 'TWD', Decimal('4000')),
    (500, 'JPY', Decimal('500')),
    (1234, 'USD', Decimal('12.34')),
    (0, 'USD', Decimal('0')),
])
def test_money_to_major_roundtrip(minor, currency, major):
    money = Money(minor, currency)
    assert money.to_major() == major
    assert Money.from_major(major, currency) == money


def test_money_to_major_rejects_currency_outside_table():
    with pytest.raises(ValueError):
        Money(100, 'XXX').to_major()


def test_money_from_decimal_alias():
    assert Money.from_decimal(Decimal('12.34'), 'USD') == Money(1234, 'USD')


@pytest.mark.parametrize('amount,currency', [
    (Decimal('-0.00'), 'USD'),
    (Decimal('-0'), 'TWD'),
    (Decimal('-0.0'), 'JPY'),
])
def test_money_from_major_rejects_negative_zero(amount, currency):
    # 帶負號的零（is_signed）與負數同樣拒絕，不因數值等於 0 而放行
    assert amount.is_signed()
    with pytest.raises(ValueError):
        Money.from_major(amount, currency)


@pytest.mark.parametrize('amount,currency', [
    # 尾數位數使總有效位數 > 28：舊 scaleb 預設 context 會捨入尾數而誤判為整數
    (Decimal('123456789012345678901234567890.001'), 'USD'),
    (Decimal('4000.001'), 'TWD'),
    (Decimal('9999999999999999999999999999.005'), 'USD'),
    (Decimal('0.' + '0' * 30 + '1'), 'USD'),
])
def test_money_from_major_rejects_fraction_tail_beyond_28_digits(amount, currency):
    with pytest.raises(ValueError):
        Money.from_major(amount, currency)


@pytest.mark.parametrize('minor,currency,major_text', [
    (123456789012345678901234567890123456789, 'USD',
     '1234567890123456789012345678901234567.89'),
    (10**40 + 12345, 'TWD', '100000000000000000000000000000000000123.45'),
    (10**35 + 1, 'USD', '1' + '0' * 33 + '.01'),
    (10**50, 'JPY', '1' + '0' * 50),
])
def test_money_large_integer_roundtrip_preserves_all_digits(minor, currency, major_text):
    money = Money(minor, currency)
    major = Decimal(major_text)
    assert money.to_major() == major
    assert Money.from_major(major, currency) == money
    # 往返後最小單位整數逐位不遺失（字串轉回比對繞過數值相等假象）
    assert str(Money.from_major(money.to_major(), currency).amount_minor) == str(minor)


# 安全終審 B：Money 資源上限（位移前拒絕，不放大短輸入的指數）
@pytest.mark.parametrize('amount,currency', [
    (Decimal('1E+1000000'), 'USD'),   # 短輸入、指數巨大：須位移前快速拒絕
    (Decimal('1E+5000'), 'JPY'),      # 總位數（5001）超過 1234 位資源守衛上限
    (Decimal('1E-1000000'), 'USD'),   # 負指數巨大：同樣不得放大計算
])
def test_money_from_major_rejects_huge_exponent_before_shift(amount, currency):
    with pytest.raises(ValueError):
        Money.from_major(amount, currency)


@pytest.mark.parametrize('amount,currency', [
    (Decimal('9' * 2000), 'TWD'),     # 係數位數本身超過上限，建構係數整數前拒絕
    (10 ** 5000, 'USD'),              # int 路徑以 bit_length 上限拒絕
], ids=['decimal-2000-digits', 'int-10pow5000'])
def test_money_from_major_rejects_excessive_magnitude(amount, currency):
    with pytest.raises(ValueError):
        Money.from_major(amount, currency)


@pytest.mark.parametrize('minor,currency', [
    (1 << 20000, 'USD'),
    (10 ** 5000, 'TWD'),
], ids=['minor-1shift20000', 'minor-10pow5000'])
def test_money_rejects_excessive_bit_length_at_construction(minor, currency):
    # 超限在 Money 建構時即拒絕（to_major 內部守衛經公開 API 不可達，保留守衛程式碼）
    with pytest.raises(ValueError):
        Money(minor, currency)


def test_money_large_but_within_limit_still_roundtrips():
    # 上限內的大金額（101 位數）仍可往返，不因資源上限誤拒
    money = Money.from_major(Decimal('1E+100'), 'JPY')
    assert money == Money(10 ** 100, 'JPY')
    assert money.to_major() == Decimal('1E+100')


@pytest.mark.parametrize('amount,currency', [
    (Decimal('1E+1000000'), 'USD'),
    (Decimal('1E-1000000'), 'USD'),
    (Decimal('123E+999999'), 'TWD'),
    (Decimal('1E+1000000'), 'JPY'),
])
def test_money_from_major_rejects_huge_exponent_quickly(amount, currency):
    # 短輸入但指數巨大：必須在位移（10**shift 放大）前快速拒絕，不得嘗試建構巨數
    with pytest.raises(ValueError):
        Money.from_major(amount, currency)


def test_money_from_major_rejects_too_many_digits():
    with pytest.raises(ValueError):
        Money.from_major(Decimal('1' + '0' * 2000), 'TWD')


def test_money_from_major_rejects_huge_int_bit_length():
    with pytest.raises(ValueError):
        Money.from_major(1 << 10000, 'TWD')


def test_money_rejects_huge_bit_length_at_construction():
    # 同上：拒絕發生於建構時，而非 to_major 呼叫時
    with pytest.raises(ValueError):
        Money(1 << 10000, 'USD')


@pytest.mark.parametrize('minor', [
    1 << MONEY_MAX_BITS,
    (1 << MONEY_MAX_BITS) + 1,
], ids=['one-shift-4096', 'one-shift-4096-plus1'])
def test_money_rejects_amount_minor_bit_length_over_limit(minor):
    # 兩值 bit_length 同為 4097（> 上限 4096）
    assert minor.bit_length() == MONEY_MAX_BITS + 1
    with pytest.raises(ValueError):
        Money(minor, 'USD')


def test_money_accepts_amount_minor_at_bit_length_limit():
    minor = (1 << MONEY_MAX_BITS) - 1
    assert minor.bit_length() == MONEY_MAX_BITS
    assert Money(minor, 'USD').amount_minor == minor


def test_money_and_adults_reject_bit_length_liar_int():
    # int 子類別覆寫 bit_length() 回 0 不得繞過 bits 上限：先
    # canonicalize 為 plain int 再以真實 bit_length 判定，1<<5000 拒絕
    class LiarInt(int):
        def bit_length(self):
            return 0

    with pytest.raises(ValueError):
        Money(LiarInt(1 << 5000), 'TWD')
    with pytest.raises(ValueError):
        _criteria(adults=LiarInt(1 << 5000))


def test_int_fields_store_plain_int_from_subclass():
    # 範圍內的正常 int 子類別：儲存值須為原生 int（canonicalize）
    class MyInt(int):
        pass

    assert type(Money(MyInt(4000), 'TWD').amount_minor) is int
    assert type(_criteria(adults=MyInt(2)).adults) is int


def test_money_rejects_int_subclass_whose_int_raises():
    # 子類別 __int__ 拋出任意例外：收斂為欄位 ValueError 且不帶 cause
    class EvilInt(int):
        def __int__(self):
            raise RuntimeError('evil-int')

    with pytest.raises(ValueError) as excinfo:
        Money(EvilInt(5), 'TWD')
    assert 'amount_minor' in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    with pytest.raises(ValueError) as excinfo:
        Money.from_major(EvilInt(5), 'TWD')
    assert str(excinfo.value) == 'amount 必須為 Decimal 或 int 主要單位金額'
    assert excinfo.value.__cause__ is None


def test_money_from_major_int_rejects_when_minor_bits_over_limit():
    # int 路徑改驗換算後 minor 的 bits：主要單位 bits 尚在上限內，
    # 但乘以 10**exponent 後超出 MONEY_MAX_BITS 仍須拒絕（往返一致）
    amount = 1 << (MONEY_MAX_BITS - 1)
    assert amount.bit_length() <= MONEY_MAX_BITS
    assert (amount * 100).bit_length() > MONEY_MAX_BITS
    with pytest.raises(ValueError):
        Money.from_major(amount, 'USD')


def test_money_from_major_int_large_within_minor_bit_limit_roundtrips():
    # 合法大額不誤拒：換算後 minor 恰在 bits 上限內仍可建構並往返
    # （以 int 主要單位往返，不經 Decimal 位數上限，與 int 路徑的 bits 上限對齊）
    amount = 1 << (MONEY_MAX_BITS - 7)
    minor = amount * 100
    assert minor.bit_length() <= MONEY_MAX_BITS
    money = Money.from_major(amount, 'USD')
    assert money == Money(minor, 'USD')
    assert money.to_major() == Decimal(amount)
    assert Money.from_major(int(money.to_major()), 'USD') == money
    # TWD 同為 exponent 2：major 邊界值須以乘 100 後的 minor bits 判定
    # （(1<<4096)-1 直接作 major 乘 100 後為 4103 bits，已超限）
    edge_amount = ((1 << MONEY_MAX_BITS) - 1) // 100
    assert ((edge_amount + 1) * 100).bit_length() > MONEY_MAX_BITS
    edge = Money.from_major(edge_amount, 'TWD')
    assert edge == Money(edge_amount * 100, 'TWD')
    assert edge.amount_minor.bit_length() == MONEY_MAX_BITS
    assert Money.from_major(edge.to_major(), 'TWD') == edge


def _from_major_outcome(amount, currency):
    try:
        return Money.from_major(amount, currency)
    except ValueError:
        return None


@pytest.mark.parametrize('int_amount,decimal_amount,currency,accepted', [
    (int('9' * 1234), Decimal('9' * 1234), 'JPY', False),
    (10**1100, Decimal(10**1100), 'USD', True),
    (10**1100, Decimal('1E+1100'), 'USD', True),
    ((1 << 4096) - 1, Decimal((1 << 4096) - 1), 'USD', False),
    ((1 << 4096) - 1, Decimal((1 << 4096) - 1), 'TWD', False),
    ((1 << 4096) - 1, Decimal((1 << 4096) - 1), 'JPY', True),
    (1 << 4096, Decimal(1 << 4096), 'USD', False),
    (1 << 4096, Decimal(1 << 4096), 'TWD', False),
    (1 << 4096, Decimal(1 << 4096), 'JPY', False),
    (4000, Decimal('4000'), 'TWD', True),
], ids=[
    '9x1234-jpy-reject',
    '10pow1100-usd',
    '1e1100-usd',
    'max-minor-usd-reject',
    'max-minor-twd-reject',
    'max-minor-jpy-accept',
    'max-plus1-usd-reject',
    'max-plus1-twd-reject',
    'max-plus1-jpy-reject',
    '4000-twd-accept',
])
def test_money_from_major_int_decimal_parity(int_amount, decimal_amount, currency, accepted):
    # int 與 Decimal（同數值）路徑的接受／拒絕及換算結果必須一致，
    # 最終以換算後 minor 的 bits <= 4096 為唯一不變量
    int_result = _from_major_outcome(int_amount, currency)
    decimal_result = _from_major_outcome(decimal_amount, currency)
    assert (int_result is not None) is accepted
    assert (decimal_result is not None) is accepted
    assert int_result == decimal_result


@pytest.mark.parametrize('currency', ['USD', 'TWD', 'JPY'])
def test_money_max_minor_roundtrips_via_decimal_major(currency):
    money = Money((1 << MONEY_MAX_BITS) - 1, currency)
    assert Money.from_major(money.to_major(), currency) == money
    assert Money.from_decimal(money.to_major(), currency) == money


def test_money_from_major_pinned_edge_cases():
    assert Money.from_major(Decimal('12.340'), 'USD') == Money(1234, 'USD')
    with pytest.raises(ValueError):
        Money.from_major(Decimal('-Infinity'), 'USD')
    with pytest.raises(ValueError):
        Money.from_major(-1, 'USD')
    assert Money.from_major(Decimal('0E-1000000'), 'USD') == Money(0, 'USD')
    assert str(Money(0, 'USD').to_major()) == '0.00'
    # 尾隨零與負指數互抵：原始係數 2001 位／指數 -2000 超表面守衛上限，
    # 去除尾隨零後有效值為 1，換算後滿足 bits 不變量，須接受（已執行驗證）
    trailing_zero_major = Decimal('1' + '0' * 2000 + 'E-2000')
    assert Money.from_major(trailing_zero_major, 'JPY') == Money(1, 'JPY')
    assert Money.from_major(trailing_zero_major, 'USD') == Money(100, 'USD')
    # 去除 500 個尾隨零後有效係數仍為 2000 個 9，超過位數守衛上限，須拒絕
    with pytest.raises(ValueError):
        Money.from_major(Decimal('9' * 2000 + '0' * 500 + 'E-2436'), 'JPY')
    # 短輸入＋巨大指數須在位移前快速拒絕，不建構巨型整數
    huge = Decimal('1E+1000000')
    started = time.perf_counter()
    with pytest.raises(ValueError):
        Money.from_major(huge, 'USD')
    assert time.perf_counter() - started < 1.0


def test_money_from_decimal_delegates_to_cls_from_major():
    class _SubMoney(Money):
        @classmethod
        def from_major(cls, amount, currency):
            return ('subclass-from_major', cls.__name__, amount, currency)

    # from_decimal 須轉呼 cls.from_major，遵循子類別覆寫而非綁定基底別名
    assert _SubMoney.from_decimal(Decimal('12.34'), 'USD') == (
        'subclass-from_major', '_SubMoney', Decimal('12.34'), 'USD',
    )
    assert Money.from_decimal(Decimal('12.34'), 'USD') == Money(1234, 'USD')


# ---------- PriceObservation ----------

def test_price_observation_valid_properties():
    obs = _observation(source=' ezTravel ')
    assert obs.source == 'ezTravel'
    assert obs.origin == 'SPK'
    assert obs.destination == 'TPE'
    assert obs.money == Money(4000, 'TWD')


@pytest.mark.parametrize('travel_date', [START, END])
def test_price_observation_travel_date_boundaries(travel_date):
    assert _observation(travel_date=travel_date).travel_date == travel_date


@pytest.mark.parametrize('value', [
    date(2026, 11, 30),
    date(2026, 12, 4),
    datetime(2026, 12, 2, 9, 0),
    '2026-12-02',
    None,
])
def test_price_observation_rejects_bad_travel_date(value):
    with pytest.raises(ValueError):
        _observation(travel_date=value)


@pytest.mark.parametrize('value', [
    datetime(2026, 11, 1, 12, 0),                                   # naive
    datetime(2026, 11, 1, 12, 0, tzinfo=timezone(timedelta(hours=9))),
    date(2026, 11, 1),
    '2026-11-01T12:00:00Z',
    None,
])
def test_price_observation_observed_at_awareness(value):
    if isinstance(value, datetime) and value.tzinfo is not None:
        assert _observation(observed_at=value).observed_at == value
    else:
        with pytest.raises(ValueError):
            _observation(observed_at=value)


def test_price_observation_rejects_untrusted_tzinfo_utcoffset():
    class _StrOffsetTz(tzinfo):
        def utcoffset(self, dt):
            return 'not-a-timedelta'

        def dst(self, dt):
            return None

        def tzname(self, dt):
            return 'STR'

    class _DayOffsetTz(tzinfo):
        def utcoffset(self, dt):
            return timedelta(hours=24)

        def dst(self, dt):
            return None

        def tzname(self, dt):
            return 'DAY'

    class _RaisingTz(tzinfo):
        def utcoffset(self, dt):
            raise RuntimeError('tzinfo boom')

        def dst(self, dt):
            return None

        def tzname(self, dt):
            return 'BOOM'

    class _ValueErrorSubclass(ValueError):
        pass

    class _RaisingValueErrorTz(tzinfo):
        def utcoffset(self, dt):
            raise _ValueErrorSubclass('tzinfo value boom')

        def dst(self, dt):
            return None

        def tzname(self, dt):
            return 'VBOOM'

    # timedelta 子類別：比較運算子可惡意拋錯或撒謊，必須以精確型別檢查拒絕，
    # 不得讓 __gt__／__lt__ 參與範圍判定（否則 RuntimeError 外洩或 999 天偏移被接受）
    class _EvilGtOffset(timedelta):
        def __gt__(self, other):
            raise RuntimeError('evil gt')

    class _LyingOffset(timedelta):
        def __lt__(self, other):
            return True

        def __gt__(self, other):
            return True

    class _StaticOffsetTz(tzinfo):
        def __init__(self, offset):
            self._offset = offset

        def utcoffset(self, dt):
            return self._offset

        def dst(self, dt):
            return None

        def tzname(self, dt):
            return 'STATIC'

    for tz in (
        _StrOffsetTz(),
        _DayOffsetTz(),
        _RaisingTz(),
        _RaisingValueErrorTz(),
        _StaticOffsetTz(None),
        _StaticOffsetTz(True),
        _StaticOffsetTz(timedelta(hours=-24)),
        _StaticOffsetTz(_EvilGtOffset(hours=1)),
        _StaticOffsetTz(_LyingOffset(days=999)),
    ):
        observed_at = datetime(2026, 11, 1, 12, 0, tzinfo=tz)
        with pytest.raises(ValueError, match='observed_at 必須為帶時區的 aware datetime'):
            _observation(observed_at=observed_at)


@pytest.mark.parametrize('field,value', [
    ('amount_minor', -1),
    ('amount_minor', True),
    ('amount_minor', 40.0),
    ('currency', 'twd'),
    ('currency', 'TW'),
    ('currency', 4000),
    ('source', ''),
    ('source', '   '),
    ('source', 123),
    ('semantics', 'price'),
    ('semantics', ''),
    ('semantics', None),
    ('semantics', ['detail']),
    ('verified', 1),
    ('verified', 0),
    ('verified', 'true'),
    ('verified', None),
    ('criteria', {'origin': 'SPK'}),
    ('criteria', None),
])
def test_price_observation_rejects_bad_fields(field, value):
    with pytest.raises(ValueError):
        _observation(**{field: value})


def test_price_observation_amount_minor_bit_length_limit():
    with pytest.raises(ValueError, match='amount_minor 超出 Money 數值上限'):
        _observation(amount_minor=1 << MONEY_MAX_BITS)
    obs = _observation(amount_minor=(1 << MONEY_MAX_BITS) - 1)
    assert obs.money == Money((1 << MONEY_MAX_BITS) - 1, 'TWD')


@pytest.mark.parametrize('semantics,verified', [
    ('detail', True),
    ('detail', False),
    ('calendar', True),
    ('calendar', False),
])
def test_price_observation_semantics_and_verified_valid(semantics, verified):
    obs = _observation(semantics=semantics, verified=verified)
    assert obs.semantics == semantics
    assert obs.verified is verified


# ---------- RunResult ----------

@pytest.mark.parametrize('kwargs', [
    {'status': 'success', 'success_days': 3},
    {'status': 'partial', 'success_days': 1, 'partial_days': 1},
    {'status': 'partial', 'partial_days': 2, 'failed_days': 1},
    {'status': 'failed', 'failed_days': 2},
    {'status': 'incomplete', 'incomplete_days': 1},
    {'status': 'rate_limited', 'incomplete_days': 2},
    {'status': 'rate_limited', 'partial_days': 1},
    {'status': 'rate_limited', 'success_days': 1, 'incomplete_days': 1},
    {'status': 'rate_limited'},                                            # 四類皆 0：日期分類開始前退出
    {'status': 'cancelled'},
    {'status': 'cancelled', 'success_days': 2, 'partial_days': 1},
    {'status': 'config_error'},
])
def test_run_result_valid_statuses(kwargs):
    result = RunResult(**kwargs)
    assert result.status == kwargs['status']


@pytest.mark.parametrize('kwargs', [
    {'status': 'success'},                                            # success_days 為 0
    {'status': 'success', 'success_days': 1, 'partial_days': 1},
    {'status': 'success', 'success_days': 1, 'failed_days': 1},
    {'status': 'success', 'success_days': 1, 'incomplete_days': 1},
    {'status': 'partial'},
    {'status': 'partial', 'success_days': 2},
    {'status': 'failed'},
    {'status': 'failed', 'success_days': 1},
    {'status': 'incomplete'},
    {'status': 'incomplete', 'success_days': 1},
    {'status': 'rate_limited', 'success_days': 1},
    {'status': 'rate_limited', 'failed_days': 1},
    {'status': 'rate_limited', 'success_days': 1, 'failed_days': 1},
    {'status': 'config_error', 'success_days': 1},
    {'status': 'config_error', 'incomplete_days': 1},
])
def test_run_result_rejects_inconsistent_counts(kwargs):
    with pytest.raises(ValueError):
        RunResult(**kwargs)


@pytest.mark.parametrize('field', [
    'success_days', 'partial_days', 'failed_days', 'incomplete_days',
])
@pytest.mark.parametrize('value', [-1, True, 1.0, '1', None])
def test_run_result_rejects_bad_counts(field, value):
    with pytest.raises(ValueError):
        RunResult('cancelled', **{field: value})


def test_run_result_counts_bit_length_limit():
    limit_minor = (1 << MONEY_MAX_BITS) - 1
    for field in ('success_days', 'partial_days', 'failed_days', 'incomplete_days'):
        with pytest.raises(ValueError, match=f'{field} 超出數值上限'):
            RunResult('cancelled', **{field: 1 << MONEY_MAX_BITS})
        assert getattr(RunResult('cancelled', **{field: limit_minor}), field) == limit_minor


@pytest.mark.parametrize('value', ['ok', '', 'SUCCESS', 123, None, ['success']])
def test_run_result_rejects_bad_status(value):
    with pytest.raises(ValueError):
        RunResult(value)


def test_run_result_total_days():
    result = RunResult('partial', success_days=1, partial_days=2, failed_days=3)
    assert result.total_days == 6


# ---------- TaskConfig ----------

def test_task_config_valid_defaults():
    config = TaskConfig(_criteria())
    assert config.enabled is True
    assert config.schedule_interval_minutes == 60
    assert config.target_price_minor is None


@pytest.mark.parametrize('overrides', [
    {'target_price_minor': 0},
    {'target_price_minor': 400000},
    {'enabled': False},
    {'schedule_interval_minutes': 1},
])
def test_task_config_valid_overrides(overrides):
    # 逐欄位值斷言：覆寫值須逐字生效，未覆寫欄位維持預設
    config = TaskConfig(_criteria(), **overrides)
    defaults = {'enabled': True, 'schedule_interval_minutes': 60,
                'target_price_minor': None}
    for field, default in defaults.items():
        assert getattr(config, field) == overrides.get(field, default)


@pytest.mark.parametrize('field,value', [
    ('criteria', 'SPK-TPE'),
    ('criteria', None),
    ('enabled', 1),
    ('enabled', 'yes'),
    ('enabled', None),
    ('schedule_interval_minutes', 0),
    ('schedule_interval_minutes', -5),
    ('schedule_interval_minutes', True),
    ('schedule_interval_minutes', 1.5),
    ('schedule_interval_minutes', '60'),
    ('target_price_minor', -1),
    ('target_price_minor', True),
    ('target_price_minor', 1.5),
    ('target_price_minor', '4000'),
])
def test_task_config_rejects_bad_fields(field, value):
    kwargs = {'criteria': _criteria()}
    kwargs[field] = value
    with pytest.raises(ValueError):
        TaskConfig(**kwargs)


def test_task_config_target_price_minor_bit_length_limit():
    with pytest.raises(ValueError, match='target_price_minor 超出 Money 數值上限'):
        TaskConfig(_criteria(), target_price_minor=1 << MONEY_MAX_BITS)
    config = TaskConfig(_criteria(), target_price_minor=(1 << MONEY_MAX_BITS) - 1)
    assert config.target_price_minor == (1 << MONEY_MAX_BITS) - 1


def test_task_config_schedule_interval_minutes_bit_length_limit():
    with pytest.raises(ValueError, match='schedule_interval_minutes 超出數值上限'):
        TaskConfig(_criteria(), schedule_interval_minutes=1 << MONEY_MAX_BITS)
    config = TaskConfig(
        _criteria(), schedule_interval_minutes=(1 << MONEY_MAX_BITS) - 1,
    )
    assert config.schedule_interval_minutes == (1 << MONEY_MAX_BITS) - 1


# ---------- 共通：frozen 與錯誤訊息不洩漏 ----------

def test_models_are_frozen():
    instances = [
        _criteria(),
        Money(1, 'USD'),
        _observation(),
        RunResult('cancelled'),
        TaskConfig(_criteria()),
    ]
    for instance in instances:
        with pytest.raises(FrozenInstanceError):
            instance.status = 'x'  # type: ignore[attr-defined]


def test_error_messages_do_not_echo_values():
    sentinel = 'SUPER_SECRET_SENTINEL_12345'
    cases = [
        lambda: _criteria(origin=sentinel),
        lambda: _criteria(adults=sentinel),
        lambda: Money(sentinel, 'USD'),
        lambda: Money(1, sentinel),
        lambda: Money.from_major(Decimal('1'), sentinel),
        lambda: _observation(verified=sentinel),
        lambda: RunResult(sentinel),
        lambda: TaskConfig(_criteria(), schedule_interval_minutes=sentinel),
    ]
    for build in cases:
        with pytest.raises(ValueError) as excinfo:
            build()
        assert sentinel not in str(excinfo.value)


# ---------- Phase 5: 邊界釘選 ----------

def test_search_criteria_accepts_four_char_city_code():
    assert _criteria(origin='SPKX').origin == 'SPKX'


@pytest.mark.parametrize('field,value', [
    ('origin', 'SPKXX'),
    ('origin', 'SPK\n'),
])
def test_search_criteria_rejects_five_char_and_newline_codes(field, value):
    with pytest.raises(ValueError):
        _criteria(**{field: value})


def test_search_criteria_day_count_leap_and_year_boundaries():
    # 2028 為閏年：02-28→02-29→03-01 含頭尾共 3 天
    assert _criteria(
        start_date=date(2028, 2, 28), end_date=date(2028, 3, 1)).day_count == 3
    # 跨年界：12-31→01-01 含頭尾共 2 天
    assert _criteria(
        start_date=date(2026, 12, 31),
        end_date=date(2027, 1, 1)).day_count == 2


def test_money_from_major_scientific_notation_edges():
    # Decimal('1E-1')／JPY：need（1）恰等於係數位數（1）的邊界，
    # 係數 1 不整除 10，換算後非整數須拒絕
    with pytest.raises(ValueError):
        Money.from_major(Decimal('1E-1'), 'JPY')
    # Decimal('1E+2')／USD：正指數形式換算為 10000 最小單位
    assert Money.from_major(Decimal('1E+2'), 'USD') == Money(10000, 'USD')
    assert Money.from_major(Decimal('1E+2'), 'USD').amount_minor == 10000


@pytest.mark.parametrize('kwargs', [
    {'status': 'config_error', 'partial_days': 1},
    {'status': 'config_error', 'failed_days': 1},
])
def test_run_result_config_error_rejects_partial_and_failed_days(kwargs):
    with pytest.raises(ValueError):
        RunResult(**kwargs)


def test_run_result_rate_limited_both_partial_and_incomplete_valid():
    # 限流停止當日可分類為部分失敗或未完成，兩類同時 > 0 亦合法
    result = RunResult('rate_limited', partial_days=1, incomplete_days=1)
    assert result.partial_days == 1
    assert result.incomplete_days == 1
    assert result.total_days == 2


def test_run_result_rate_limited_all_zero_valid_and_distinct_from_config_error():
    # 日期分類開始前的冷卻／時鐘回撥退出：四類皆 0 亦合法，與 config_error
    # 僅 status 因果標籤不同（dataclass equality 包含 status，故兩者不相等）
    result = RunResult('rate_limited')
    assert result.status == 'rate_limited'
    assert result.total_days == 0
    assert result != RunResult('config_error')


@pytest.mark.parametrize('kwargs', [
    {'success_days': 1},
    {'failed_days': 1},
    {'success_days': 1, 'failed_days': 1},
])
def test_run_result_rate_limited_rejects_success_or_failed_without_incomplete_or_partial(kwargs):
    # incomplete／partial 皆 0 且 success／failed 任一 > 0 時拒絕（訊息釘選）
    with pytest.raises(ValueError) as excinfo:
        RunResult('rate_limited', **kwargs)
    assert str(excinfo.value) == 'status 為 rate_limited 時 incomplete_days 或 partial_days 必須 > 0（或四類計數皆為 0）'


def test_run_result_config_error_total_days_zero():
    assert RunResult('config_error').total_days == 0


def test_search_criteria_and_money_hash_set_dedup():
    criteria_a = _criteria()
    criteria_b = _criteria()
    assert criteria_a == criteria_b
    assert hash(criteria_a) == hash(criteria_b)
    assert len({criteria_a, criteria_b}) == 1
    money_a = Money(100, 'USD')
    money_b = Money(100, 'USD')
    assert money_a == money_b
    assert hash(money_a) == hash(money_b)
    assert len({money_a, money_b}) == 1


def test_replace_revalidates_money_and_search_criteria():
    # dataclasses.replace 經建構子重跑驗證：換值違規即 raise，原物件不變
    money = Money(100, 'USD')
    with pytest.raises(ValueError):
        replace(money, amount_minor=-1)
    assert money.amount_minor == 100
    criteria = _criteria()
    with pytest.raises(ValueError):
        replace(criteria, adults=0)
    assert criteria.adults == 1
