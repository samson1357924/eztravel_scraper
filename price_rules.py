# -*- coding: utf-8 -*-
"""#3 階段一純規則引擎：可設定價格規則、歷史比較與警報事件（尚未接線）。

本模組為純新增、尚未接線：現行主路徑（``scraper.py``／
``run_schedule.py``）不 import 本模組，CLI 行為不變；歷史觀測的取得、
警報狀態（冷卻／re-arm 的持久化）、去重與各通知管道的送達追蹤留待
後續階段（W7 資料層之後、接線時在本模組外維護）。本模組頂層零副作用，
僅用標準函式庫，不 import ``scraper``／``config``／``settings_loader``。

金額一律以整數最小單位（minor units）計，幣別與指數邏輯沿用
``domain_models``：共用其公開常數 ``MONEY_MAX_BITS``／
``MONEY_MAX_DIGITS``／``MONEY_MAX_EXPONENT``（資源守衛上限）與
``PRICE_SEMANTICS``（價格語意集合），並直接使用其 ``Money``／
``SearchCriteria``／``PriceObservation`` 型別；不改動
``domain_models.py``。百分比欄位接受 ``int`` 或 ``Decimal``（拒絕
``float`` 以免二進位誤差），正規化存為 ``Decimal``，比較一律以
``Fraction`` 精確（有理）運算完成。

規則語意總表（同一觀測可同時命中多條，合併為單一事件的 reasons）：

- ``target_price``：``current.amount_minor <= target_price_minor``。
  ``target_price_minor`` 為 ``None`` 表示不啟用。門檻以 current 的
  幣別最小單位計數值比較；``WatchRule`` 本身不帶幣別／criteria，
  「規則適用於哪個任務／幣別」由呼叫端（後續持久層）綁定。
- ``history_low``（每個出發日的歷史新低）：同 ``travel_date`` 的有效
  歷史（``amount_minor > 0``）非空，且 current 嚴格低於該同日歷史
  最低價，並同時滿足所有已給門檻（絕對 ``history_low_min_drop_minor``
  與百分比 ``history_low_min_drop_pct`` 兩者皆給時須同時滿足，AND
  語意）。兩者皆 ``None`` 表示不啟用；給 0 表示任意嚴格新低即觸發。
- ``relative_drop``（相對跌價）：基準明示採「近 N 天內最後一筆有效價」
  （非 median）：取同 ``travel_date``、``observed_at``（以 UTC 瞬間比較）在
  ``[current.observed_at - baseline_window_days * 24 小時, current]`` 窗內
  的最後一筆有效歷史為基準值（同 UTC 瞬間多筆時以輸入序列的最後一筆
  為準）；窗口內無同日有效價則不觸發（即使更早
  有價）。current 嚴格低於基準且同時滿足所有已給門檻
  （``relative_drop_minor``／``relative_drop_pct``，皆 ``None`` 為
  不啟用）才觸發。
- ``range_lowest``（區間最低）：``range_lowest=True`` 時，同 criteria／
  幣別／來源／語意但不限出發日的全部有效歷史非空，且 current 嚴格
  低於其最低價（平手不觸發，與現行同價不重發的去重語意一致）。

欄位互斥語意：上述四條規則彼此不互斥（可同時啟用、同時命中並合併）；
同一規則內的絕對與百分比門檻不互斥而是 AND。``baseline_window_days``
僅影響 ``relative_drop``，``cooldown_seconds``／``rearm_pct`` 為通知
狀態參數（不計入「至少啟用一條規則」），且本階段僅由
``AlertEvent.cooldown_until`` 與純函式 ``should_rearm`` 體現，
``evaluate_*`` 不做狀態抑制（冷卻／re-arm 門檻由後續持久層依
``is_in_cooldown``／``should_rearm`` 判斷後再決定是否送出）。

其他邊界：首筆觀測（無有效歷史）僅建立基準——除 ``target_price``
外不觸發任何規則；歷史中 ``amount_minor <= 0`` 的條目一律忽略
（不參與最低價／基準計算）；current 為 0 價（未知／無票）永不觸發；
``verified`` 僅為標籤透傳、不作觸發閘門；本階段無觀測 TTL 欄位，
「過期」新鮮度由歷史提供者負責。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction

from domain_models import (
    MONEY_MAX_BITS,
    MONEY_MAX_DIGITS,
    MONEY_MAX_EXPONENT,
    PRICE_SEMANTICS,
    Money,
    PriceObservation,
    SearchCriteria,
)

__all__ = [
    'WatchRule',
    'AlertEvent',
    'evaluate_rule',
    'evaluate_rules',
    'history_key',
    'is_in_cooldown',
    'should_rearm',
    'REASON_TARGET_PRICE',
    'REASON_HISTORY_LOW',
    'REASON_RELATIVE_DROP',
    'REASON_RANGE_LOWEST',
    'ALERT_REASONS',
]

REASON_TARGET_PRICE = 'target_price'
REASON_HISTORY_LOW = 'history_low'
REASON_RELATIVE_DROP = 'relative_drop'
REASON_RANGE_LOWEST = 'range_lowest'

# reasons 的正規（canonical）順序：合併與儲存皆依此順序，去重保序
_REASON_ORDER = (
    REASON_TARGET_PRICE,
    REASON_HISTORY_LOW,
    REASON_RELATIVE_DROP,
    REASON_RANGE_LOWEST,
)
ALERT_REASONS = frozenset(_REASON_ORDER)

# comparison_money 選擇優先序（多條命中時的單一比較價來源）
_COMPARISON_PRIORITY = (
    REASON_HISTORY_LOW,
    REASON_RELATIVE_DROP,
    REASON_RANGE_LOWEST,
)


def _require_int(value, field_name, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{field_name} 必須為整數')
    try:
        value = int(value)
    except Exception:
        raise ValueError(f'{field_name} 必須為整數') from None
    if value < minimum:
        raise ValueError(f'{field_name} 必須 >= {minimum}')
    if value.bit_length() > MONEY_MAX_BITS:
        raise ValueError(f'{field_name} 超出數值上限')
    return value


def _require_optional_minor(value, field_name):
    if value is None:
        return None
    return _require_int(value, field_name, minimum=0)


def _require_pct(value, field_name):
    """百分比驗證：只接受非 bool 的 int 或有限 Decimal 且 >= 0。

    正規化回傳 plain ``Decimal``；``float``（含 inf/nan）一律拒絕，避免
    二進位誤差闖入精確比較。Decimal 子類別先以 ``Decimal(value)``
    canonicalize 為 plain 副本（子類別覆寫 ``as_tuple``／``is_signed``
    等方法不得影響驗證結果，與 int 路徑的 canonicalize 對齊），再以
    plain 副本驗證。

    資源守衛比照 ``domain_models.Money.from_major``：去除係數尾隨零後
    以有效位數／有效指數檢查，係數全零直接視為 0（不論指數大小），
    避免 ``1E+1000000`` 型輸入放大後續運算（Fraction 換算）。非負
    指數以「有效位數＋指數」的整數總位數為界（與 Money 守衛的
    ``len(digits) + shift`` 同形，1235 位含界）；負指數以指數深度
    不超過 ``MONEY_MAX_EXPONENT`` 加有效位數寬限為界，使極小跌幅
    （如 2**4096 價格跌 1 的約 1E-1232 百分比）不因表示指數被誤拒，
    而 ``1E-1000000`` 仍快速拒絕。
    """
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f'{field_name} 必須為整數或 Decimal 百分比')
    if isinstance(value, int):
        plain_int = _require_int(value, field_name, minimum=0)
        if plain_int == 0:
            return Decimal(0)
        plain = Decimal(plain_int)
    else:
        plain = Decimal(value)
        if not plain.is_finite():
            raise ValueError(f'{field_name} 必須為有限數值')
        if plain.is_signed():
            raise ValueError(f'{field_name} 必須 >= 0')
    _sign, digits, exp10 = plain.as_tuple()
    if not any(digits):
        return Decimal(0)
    trailing_zeros = 0
    while (trailing_zeros < len(digits)
           and digits[len(digits) - 1 - trailing_zeros] == 0):
        trailing_zeros += 1
    effective_digits = (
        digits[:len(digits) - trailing_zeros] if trailing_zeros else digits
    )
    effective_exp = exp10 + trailing_zeros
    if len(effective_digits) > MONEY_MAX_DIGITS:
        raise ValueError(f'{field_name} 超出數值上限')
    if effective_exp >= 0:
        if len(effective_digits) + effective_exp > MONEY_MAX_DIGITS + 1:
            raise ValueError(f'{field_name} 超出數值上限')
    elif -effective_exp > MONEY_MAX_EXPONENT + len(effective_digits):
        raise ValueError(f'{field_name} 超出數值上限')
    return Decimal((0, effective_digits, effective_exp))


def _require_drop_pct(value, field_name):
    """跌幅百分比門檻：同 ``_require_pct`` 且不得超過 100（跌幅至多
    100%，任何非負現價對正比較價的跌幅皆 <= 100%）；``rearm_pct``
    為回升幅度、不適用此上限，仍走 ``_require_pct``。"""
    pct = _require_optional_pct(value, field_name)
    if pct is not None and pct > 100:
        raise ValueError(f'{field_name} 不得超過 100（跌幅上限）')
    return pct


def _require_optional_pct(value, field_name):
    if value is None:
        return None
    return _require_pct(value, field_name)


def _require_bool(value, field_name):
    if not isinstance(value, bool):
        raise ValueError(f'{field_name} 必須為布林值')
    return value


def _require_nonempty_str(value, field_name):
    if not isinstance(value, str):
        raise ValueError(f'{field_name} 必須為非空字串')
    try:
        plain = str.__str__(value)
    except Exception:
        raise ValueError(f'{field_name} 必須為非空字串') from None
    stripped = plain.strip()
    if not stripped:
        raise ValueError(f'{field_name} 必須為非空字串')
    return stripped


def _require_plain_date(value, field_name):
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f'{field_name} 必須為 date 物件')
    try:
        return date(
            date.year.__get__(value),
            date.month.__get__(value),
            date.day.__get__(value),
        )
    except Exception:
        raise ValueError(f'{field_name} 必須為 date 物件') from None


_US_PER_SECOND = 1_000_000
_US_PER_DAY = 86_400 * _US_PER_SECOND
_MAX_NAIVE_US = (
    ((datetime.max.toordinal() - 1) * 86_400 + 86_399) * _US_PER_SECOND
    + 999_999
)


def _extract_aware(value, field_name):
    """驗證 aware datetime（讀取 C-level 欄位與 utcoffset），回傳 ``(plain, offset, utc_us)``。"""
    if not isinstance(value, datetime):
        raise ValueError(f'{field_name} 必須為帶時區的 aware datetime')
    tz = datetime.tzinfo.__get__(value)
    if tz is None:
        raise ValueError(f'{field_name} 必須為帶時區的 aware datetime')
    try:
        plain = datetime(
            datetime.year.__get__(value),
            datetime.month.__get__(value),
            datetime.day.__get__(value),
            datetime.hour.__get__(value),
            datetime.minute.__get__(value),
            datetime.second.__get__(value),
            datetime.microsecond.__get__(value),
            tzinfo=tz,
            fold=datetime.fold.__get__(value),
        )
        offset = tz.utcoffset(plain)
        if type(offset) is not timedelta or not (
                -timedelta(hours=24) < offset < timedelta(hours=24)):
            raise ValueError(f'{field_name} 必須為帶時區的 aware datetime')
    except Exception:
        raise ValueError(f'{field_name} 必須為帶時區的 aware datetime') from None
    local_us = (
        ((plain.toordinal() - 1) * 86_400
         + plain.hour * 3600 + plain.minute * 60 + plain.second)
        * _US_PER_SECOND + plain.microsecond
    )
    offset_us = (
        (offset.days * 86_400 + offset.seconds) * _US_PER_SECOND
        + offset.microseconds
    )
    return plain, offset, local_us - offset_us


def _naive_from_us(us):
    """將 ``0 <= us <= _MAX_NAIVE_US`` 的微秒數還原為 naive datetime。"""
    days, rem_us = divmod(us, _US_PER_DAY)
    total_secs, micro = divmod(rem_us, _US_PER_SECOND)
    hour, rem_secs = divmod(total_secs, 3600)
    minute, second = divmod(rem_secs, 60)
    return datetime.fromordinal(days + 1).replace(
        hour=hour, minute=minute, second=second, microsecond=micro)


def _add_seconds(moment, seconds):
    """依 UTC 瞬間計算 ``moment + seconds``，常態回傳 UTC；極端邊界飽和並維持 >= moment。"""
    _plain, offset, utc_us = _extract_aware(moment, 'observed_at')
    target_us = utc_us + seconds * _US_PER_SECOND
    if 0 <= target_us <= _MAX_NAIVE_US:
        return _naive_from_us(target_us).replace(tzinfo=timezone.utc)
    offset_us = (
        (offset.days * 86_400 + offset.seconds) * _US_PER_SECOND
        + offset.microseconds
    )
    if target_us < 0:
        return _naive_from_us(target_us + offset_us).replace(
            tzinfo=timezone(offset))
    if offset_us < 0:
        local_us = target_us + offset_us
        if local_us <= _MAX_NAIVE_US:
            return _naive_from_us(local_us).replace(tzinfo=timezone(offset))
        return datetime.max.replace(tzinfo=timezone(offset))
    return datetime.max.replace(tzinfo=timezone.utc)


_DROP_PCT_CONTEXT = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emin=-999999,
    Emax=999999,
    capitals=1,
    clamp=0,
    flags=[],
    traps=[],
)


def _drop_pct(drop_minor, comparison_minor):
    """跌幅百分比（Decimal）；使用固定 50 位 ``ROUND_HALF_EVEN`` 的獨立
    ``_DROP_PCT_CONTEXT``，隔離呼叫端環境精度／捨入／陷阱／指數界限。
    先以整數 ``drop_minor * 100`` 再轉 ``Decimal``，避免大額跌幅在
    轉 Decimal 相乘時被 50 位精度提前捨入；回傳前 ``normalize()`` 去除
    尾隨零，使表示指數對齊 ``_require_pct`` 守衛。僅供事件呈現，門檻判定走
    ``Fraction``。"""
    with localcontext(_DROP_PCT_CONTEXT):
        return (Decimal(drop_minor * 100)
                / Decimal(comparison_minor)).normalize()


@dataclass(frozen=True)
class WatchRule:
    """單一監控任務的價格規則設定（per-task，本階段不綁 criteria／幣別）。

    識別欄位：``rule_id``（非空字串、儲存時 strip）、``enabled``
    （真正的 bool；False 時 ``evaluate_rules`` 跳過、
    ``evaluate_rule`` 回 None，但仍須至少設定一條子規則）。

    子規則開關（至少啟用一條，否則 ValueError；``cooldown_seconds``／
    ``rearm_pct``／``baseline_window_days`` 不算子規則）：

    - ``target_price_minor``：``None`` 不啟用；或 >= 0 的整數最小單位
      門檻（以 current 幣別計數值比較，由呼叫端保證規則適用幣別）。
      ``target_price_minor == 0`` 為合法的「永不觸發」邊界值（仍計入
      「至少啟用一條規則」，但因現行零價觀測永不觸發且有效現價皆
      > 0，實際不會命中）。
    - ``history_low_min_drop_minor``／``history_low_min_drop_pct``：
      皆 ``None`` 不啟用歷史新低；任一給定即啟用，兩者皆給時須同時
      滿足（AND）。門檻給 0 表示任意嚴格新低。
    - ``relative_drop_minor``／``relative_drop_pct``：同上語意（AND、
      皆 None 不啟用），基準為近 ``baseline_window_days * 24 小時``（UTC 瞬間）
      內最後一筆同出發日有效價（見模組 docstring；非 median）。
    - ``baseline_window_days``：>= 1 的整數，僅影響相對跌價窗口（以 24 小時為一日）。
    - ``range_lowest``：bool，區間最低規則開關。

    通知狀態參數：``cooldown_seconds`` >= 0 整數（``AlertEvent``
    的 ``cooldown_until`` 由 ``observed_at`` 依 UTC 瞬間加總 ``cooldown_seconds``
    並常態正規化為 UTC 得出）；``rearm_pct`` >= 0 百分比（int/Decimal），供 ``should_rearm``
    判定回升後重新就緒（狀態由後續持久層維護，本階段不存狀態）。
    百分比欄位拒絕 bool／float／非有限／負數；跌幅門檻
    （``history_low_min_drop_pct``／``relative_drop_pct``）另不得
    超過 100（跌幅上限），``rearm_pct`` 為回升幅度則不限。
    """

    rule_id: str
    enabled: bool = True
    target_price_minor: int | None = None
    history_low_min_drop_minor: int | None = None
    history_low_min_drop_pct: Decimal | None = None
    relative_drop_minor: int | None = None
    relative_drop_pct: Decimal | None = None
    baseline_window_days: int = 7
    range_lowest: bool = False
    cooldown_seconds: int = 0
    rearm_pct: Decimal = Decimal(0)

    def __post_init__(self):
        object.__setattr__(self, 'rule_id',
                           _require_nonempty_str(self.rule_id, 'rule_id'))
        _require_bool(self.enabled, 'enabled')
        object.__setattr__(self, 'target_price_minor', _require_optional_minor(
            self.target_price_minor, 'target_price_minor'))
        object.__setattr__(self, 'history_low_min_drop_minor',
                           _require_optional_minor(
                               self.history_low_min_drop_minor,
                               'history_low_min_drop_minor'))
        object.__setattr__(self, 'history_low_min_drop_pct',
                           _require_drop_pct(
                               self.history_low_min_drop_pct,
                               'history_low_min_drop_pct'))
        object.__setattr__(self, 'relative_drop_minor',
                           _require_optional_minor(
                               self.relative_drop_minor,
                               'relative_drop_minor'))
        object.__setattr__(self, 'relative_drop_pct',
                           _require_drop_pct(
                               self.relative_drop_pct,
                               'relative_drop_pct'))
        object.__setattr__(self, 'baseline_window_days', _require_int(
            self.baseline_window_days, 'baseline_window_days', minimum=1))
        _require_bool(self.range_lowest, 'range_lowest')
        object.__setattr__(self, 'cooldown_seconds', _require_int(
            self.cooldown_seconds, 'cooldown_seconds', minimum=0))
        object.__setattr__(self, 'rearm_pct',
                           _require_pct(self.rearm_pct, 'rearm_pct'))
        has_rule = (
            self.target_price_minor is not None
            or self.history_low_min_drop_minor is not None
            or self.history_low_min_drop_pct is not None
            or self.relative_drop_minor is not None
            or self.relative_drop_pct is not None
            or self.range_lowest
        )
        if not has_rule:
            raise ValueError(
                '至少啟用一條規則（target_price／history_low／'
                'relative_drop／range_lowest）')


@dataclass(frozen=True)
class AlertEvent:
    """一筆規則命中事件（frozen 快照，由 ``evaluate_*`` 產生或呼叫端組裝）。

    - ``comparison_money``：比較基準價（歷史新低取同日最低價、相對跌價
      取基準價、區間最低取區間最低價；僅目標價命中時為 ``None``），
      幣別須與 ``current_money`` 相同。``drop_minor``／``drop_pct``
      為相對比較價的跌幅（無比較價時皆 ``None``）。
    - 跨欄位一致性（建構時強制，手動組裝違者拋 ``ValueError``）：
      ``current_money.amount_minor`` 須 > 0（零價現價不構成警報事件，
      ``evaluate_*`` 永不產生）；任一非 ``target_price`` 的 reason
      出現時 ``comparison_money`` 必填，且 ``drop_minor`` 須等於
      ``comparison.amount_minor - current.amount_minor``（> 0，比較價
      須嚴格大於現價）、``drop_pct`` 須與 ``_drop_pct``（固定 50 位
      ``ROUND_HALF_EVEN`` 獨立 context）重算值數值相等（Decimal ==）；
      僅 ``target_price`` 時不得帶比較價或任一跌幅；無比較價時兩跌幅
      皆須為 ``None``；``cooldown_until`` 不得早於 ``observed_at``（UTC 瞬間比較）。
    - ``reasons``：命中的規則名稱 tuple，僅可含 ``ALERT_REASONS``
      內的名稱，儲存時依正規順序（target_price、history_low、
      relative_drop、range_lowest）去重排序，不可為空。
    - ``booking_hint``：``None`` 或非空字串（儲存時 strip）。純規則
      引擎無訂票連結資訊，``evaluate_*`` 恆填 ``None``；呼叫端可於
      接線時以 ``dataclasses.replace`` 補入。呈現時呼叫端必須明示
      「價格未保證可下單」——僅傳連結不得宣稱可下單（#3 要求）。
    - ``cooldown_until``：``observed_at`` 依 UTC 瞬間加總 ``cooldown_seconds``
      （evaluate 產生時常態正規化為 UTC，超大值飽和至 ``datetime.max``）；
      手動組裝未給時預設為 ``observed_at`` 本身（零冷卻錨點）。
    - ``verified``／``source``／``semantics`` 透傳自 current 觀測，
      僅供呈現與後續去重鍵，不作觸發閘門。
    """

    rule_id: str
    criteria: SearchCriteria
    travel_date: date
    current_money: Money
    reasons: tuple
    observed_at: datetime
    source: str
    semantics: str
    verified: bool
    comparison_money: Money | None = None
    drop_minor: int | None = None
    drop_pct: Decimal | None = None
    booking_hint: str | None = None
    cooldown_until: datetime | None = None

    def __post_init__(self):
        object.__setattr__(self, 'rule_id',
                           _require_nonempty_str(self.rule_id, 'rule_id'))
        if not isinstance(self.criteria, SearchCriteria):
            raise ValueError('criteria 必須為 SearchCriteria 物件')
        plain_travel = _require_plain_date(self.travel_date, 'travel_date')
        object.__setattr__(self, 'travel_date', plain_travel)
        if not (self.criteria.start_date <= plain_travel
                <= self.criteria.end_date):
            raise ValueError('travel_date 必須落在 criteria 日期範圍內')
        if not isinstance(self.current_money, Money):
            raise ValueError('current_money 必須為 Money 物件')
        if self.current_money.amount_minor <= 0:
            raise ValueError('current_money.amount_minor 必須 > 0')
        if self.comparison_money is not None:
            if not isinstance(self.comparison_money, Money):
                raise ValueError('comparison_money 必須為 Money 物件')
            if self.comparison_money.currency != self.current_money.currency:
                raise ValueError(
                    'comparison_money 幣別必須與 current_money 相同')
        if self.drop_minor is not None:
            object.__setattr__(self, 'drop_minor', _require_int(
                self.drop_minor, 'drop_minor', minimum=0))
        if self.drop_pct is not None:
            object.__setattr__(self, 'drop_pct',
                               _require_pct(self.drop_pct, 'drop_pct'))
        if isinstance(self.reasons, (str, bytes)) or not isinstance(
                self.reasons, (tuple, list)):
            raise ValueError('reasons 必須為 tuple（或 list）（規則名稱）')
        seen = set()
        for reason in self.reasons:
            if not isinstance(reason, str):
                raise ValueError('reasons 含未知規則名稱')
            try:
                plain_reason = str.__str__(reason)
            except Exception:
                raise ValueError('reasons 含未知規則名稱') from None
            if plain_reason not in ALERT_REASONS:
                raise ValueError('reasons 含未知規則名稱')
            seen.add(plain_reason)
        ordered = tuple(name for name in _REASON_ORDER if name in seen)
        if not ordered:
            raise ValueError('reasons 不可為空')
        object.__setattr__(self, 'reasons', ordered)
        obs_plain, _obs_off, obs_us = _extract_aware(
            self.observed_at, 'observed_at')
        object.__setattr__(self, 'observed_at', obs_plain)
        object.__setattr__(self, 'source',
                           _require_nonempty_str(self.source, 'source'))
        if not isinstance(self.semantics, str):
            raise ValueError("semantics 必須為 'detail' 或 'calendar'")
        try:
            plain_sem = str.__str__(self.semantics)
        except Exception:
            raise ValueError("semantics 必須為 'detail' 或 'calendar'") from None
        if plain_sem not in PRICE_SEMANTICS:
            raise ValueError("semantics 必須為 'detail' 或 'calendar'")
        object.__setattr__(self, 'semantics', plain_sem)
        _require_bool(self.verified, 'verified')
        if self.booking_hint is not None:
            object.__setattr__(self, 'booking_hint', _require_nonempty_str(
                self.booking_hint, 'booking_hint'))
        if self.cooldown_until is None:
            object.__setattr__(self, 'cooldown_until', obs_plain)
            cd_us = obs_us
        else:
            cd_plain, _cd_off, cd_us = _extract_aware(
                self.cooldown_until, 'cooldown_until')
            object.__setattr__(self, 'cooldown_until', cd_plain)
        if cd_us < obs_us:
            raise ValueError('cooldown_until 不得早於 observed_at')
        # 跨欄位一致性：非 target reason 必須有可稽核的比較價與跌幅，
        # 僅 target 時不得攜帶比較價或跌幅（見 class docstring）
        has_non_target = any(
            name != REASON_TARGET_PRICE for name in ordered)
        if has_non_target:
            if self.comparison_money is None:
                raise ValueError(
                    '非 target_price 事件必須提供 comparison_money')
            expected_drop = (self.comparison_money.amount_minor
                             - self.current_money.amount_minor)
            if expected_drop <= 0:
                raise ValueError(
                    'comparison_money 必須嚴格大於 current_money')
            if self.drop_minor is None or self.drop_minor != expected_drop:
                raise ValueError(
                    'drop_minor 必須等於 comparison_money 與 '
                    'current_money 的差額')
            if self.drop_pct is None or self.drop_pct != _drop_pct(
                    expected_drop, self.comparison_money.amount_minor):
                raise ValueError('drop_pct 必須與重算的跌幅百分比相等')
        else:
            if self.comparison_money is not None:
                raise ValueError(
                    '僅 target_price 事件不得提供 comparison_money')
            if self.drop_minor is not None or self.drop_pct is not None:
                raise ValueError(
                    '僅 target_price 事件不得提供 drop_minor／drop_pct')


def _is_observation(value):
    return isinstance(value, PriceObservation)


def _observation_key(observation):
    return (observation.criteria, observation.currency,
            observation.source, observation.semantics)


def history_key(observation):
    """歷史分桶鍵：``(criteria, currency, source, semantics)``。

    本鍵僅依觀測欄位界定（observation-scoped），**不含 ``task_id``**；
    後續持久層（W7）必須依任務隔離 ``history_by_key``（不可讓共用
    相同條件的多個任務共用同一份全域 mapping）。此外 ``SearchCriteria``
    相等性包含 ``start_date`` 與 ``end_date``，因此接線層（W8）建立
    觀測時須填入任務的穩定 ``criteria``，切勿傳入每日裁切後的查詢範圍，
    否則分桶會在 ``start_date`` 前進時每日重置。

    ``evaluate_rules`` 只取與 current 此鍵完全相符的一桶，絕不混比不同
    航線／幣別／來源／語意的歷史。``observation`` 非 ``PriceObservation``
    拋 ``ValueError``。
    """
    if not _is_observation(observation):
        raise ValueError('observation 必須為 PriceObservation 物件')
    return _observation_key(observation)


def _materialize_history(history):
    if history is None or isinstance(
            history, (str, bytes, bytearray, Mapping, set, frozenset)):
        raise ValueError('history 必須為 PriceObservation 序列')
    try:
        items = list(history)
    except TypeError:
        raise ValueError('history 必須為 PriceObservation 序列') from None
    for item in items:
        if not _is_observation(item):
            raise ValueError('history 元素必須為 PriceObservation 物件')
    return items


def _validate_history(items, current):
    """同鍵、已依 observed_at（UTC 瞬間）非遞減排序、且不晚於 current；違者 ValueError。"""
    key = _observation_key(current)
    _cur_plain, _cur_off, current_us = _extract_aware(
        current.observed_at, 'observed_at')
    previous_us = None
    validated_pairs = []
    for item in items:
        if _observation_key(item) != key:
            raise ValueError(
                'history 含不同 criteria／幣別／來源／語意的觀測，禁止混比')
        _item_plain, _item_off, item_us = _extract_aware(
            item.observed_at, 'observed_at')
        if item_us > current_us:
            raise ValueError('history 觀測時間不得晚於 current')
        if previous_us is not None and item_us < previous_us:
            raise ValueError('history 必須依 observed_at 非遞減排序')
        previous_us = item_us
        validated_pairs.append((item, item_us))
    return current_us, validated_pairs


def _meets_thresholds(current_minor, comparison_minor, minor_threshold,
                      pct_threshold):
    """AND 門檻：current 須嚴格低於比較價且達所有已給門檻（精確分數）。"""
    if current_minor >= comparison_minor:
        return False
    drop = comparison_minor - current_minor
    if minor_threshold is not None and drop < minor_threshold:
        return False
    if pct_threshold is not None:
        if Fraction(drop * 100, comparison_minor) < Fraction(pct_threshold):
            return False
    return True


def _build_event(rule_id, current, reasons, comparisons, cooldown_seconds):
    """組 AlertEvent：comparison 依 _COMPARISON_PRIORITY 取第一個有值者
    （target_price 無比較價）；drop 由該比較價一致推導。"""
    comparison_money = None
    for name in _COMPARISON_PRIORITY:
        if name in comparisons:
            comparison_money = comparisons[name]
            break
    drop_minor = None
    drop_pct = None
    if comparison_money is not None:
        drop_minor = comparison_money.amount_minor - current.amount_minor
        drop_pct = _drop_pct(drop_minor, comparison_money.amount_minor)
    return AlertEvent(
        rule_id=rule_id,
        criteria=current.criteria,
        travel_date=current.travel_date,
        current_money=current.money,
        reasons=reasons,
        observed_at=current.observed_at,
        source=current.source,
        semantics=current.semantics,
        verified=current.verified,
        comparison_money=comparison_money,
        drop_minor=drop_minor,
        drop_pct=drop_pct,
        booking_hint=None,
        cooldown_until=_add_seconds(current.observed_at, cooldown_seconds),
    )


def _prepare_history(validated_pairs, current):
    """單次 O(H) 掃描已驗證的 ``(item, item_us)`` 序列，預計算摘要供 O(1) 求值。

    回傳 ``(prior_min, range_min, last_same_date)``：
    - ``prior_min``：同 ``travel_date`` 有效歷史（``amount_minor > 0``）最低價或 ``None``。
    - ``range_min``：不限出發日的全部有效歷史最低價或 ``None``。
    - ``last_same_date``：最後一筆同 ``travel_date`` 有效歷史的
      ``(amount_minor, item_us)`` 或 ``None``（因輸入已依 UTC 瞬間非遞減排序，
      只要 ``last_us >= cutoff_us`` 即為窗口內最後一筆有效價）。
    """
    prior_min = None
    range_min = None
    last_same_date = None
    target_date = current.travel_date
    for item, item_us in validated_pairs:
        amount = item.amount_minor
        if amount <= 0:
            continue
        if range_min is None or amount < range_min:
            range_min = amount
        if item.travel_date == target_date:
            if prior_min is None or amount < prior_min:
                prior_min = amount
            last_same_date = (amount, item_us)
    return prior_min, range_min, last_same_date


def _eval_prepared(rule, current, current_us, prepared):
    """以預計算摘要對單一已啟用規則進行 O(1) 求值（``current.amount_minor > 0``）。"""
    prior_min, range_min, last_same_date = prepared
    currency = current.currency
    reasons = []
    comparisons = {}

    if rule.target_price_minor is not None \
            and current.amount_minor <= rule.target_price_minor:
        reasons.append(REASON_TARGET_PRICE)

    if prior_min is not None and (
            rule.history_low_min_drop_minor is not None
            or rule.history_low_min_drop_pct is not None):
        if _meets_thresholds(current.amount_minor, prior_min,
                             rule.history_low_min_drop_minor,
                             rule.history_low_min_drop_pct):
            reasons.append(REASON_HISTORY_LOW)
            comparisons[REASON_HISTORY_LOW] = Money(prior_min, currency)

    if last_same_date is not None and (
            rule.relative_drop_minor is not None
            or rule.relative_drop_pct is not None):
        baseline, last_us = last_same_date
        cutoff_us = current_us - rule.baseline_window_days * _US_PER_DAY
        if last_us >= cutoff_us and _meets_thresholds(
                current.amount_minor, baseline,
                rule.relative_drop_minor, rule.relative_drop_pct):
            reasons.append(REASON_RELATIVE_DROP)
            comparisons[REASON_RELATIVE_DROP] = Money(baseline, currency)

    if rule.range_lowest and range_min is not None \
            and current.amount_minor < range_min:
        reasons.append(REASON_RANGE_LOWEST)
        comparisons[REASON_RANGE_LOWEST] = Money(range_min, currency)

    return reasons, comparisons


def evaluate_rule(rule, history, current):
    """純函式：以單一 ``WatchRule`` 對 current 觀測與歷史序列求值。

    - ``history``：同 criteria+幣別+source+semantics 的先前觀測序列，
      須已依 ``observed_at``（UTC 瞬間）非遞減排序且不晚於 current；不符（含混入
      不同鍵、未排序、晚於 current、非 ``PriceObservation``）拋
      ``ValueError``。``rule`` 非 ``WatchRule`` 或 ``current`` 非
      ``PriceObservation`` 同樣拋 ``ValueError``。
    - ``rule.enabled`` 為 False 回 ``None``（輸入驗證仍先執行）。
    - 歷史中 ``amount_minor <= 0`` 忽略；current 為 0 價回 ``None``。
    - 無命中回 ``None``；命中回單一 ``AlertEvent``（多條同時命中時
      ``reasons`` 並集、``comparison_money`` 依歷史新低＞相對跌價＞
      區間最低優先，僅目標價命中時比較價為 ``None``）。
    """
    if not isinstance(rule, WatchRule):
        raise ValueError('rule 必須為 WatchRule 物件')
    if not _is_observation(current):
        raise ValueError('current 必須為 PriceObservation 物件')
    items = _materialize_history(history)
    current_us, pairs = _validate_history(items, current)
    if not rule.enabled:
        return None
    if current.amount_minor <= 0:
        return None

    prepared = _prepare_history(pairs, current)
    reasons, comparisons = _eval_prepared(rule, current, current_us, prepared)
    if not reasons:
        return None
    return _build_event(rule.rule_id, current, tuple(reasons), comparisons,
                        rule.cooldown_seconds)


def evaluate_rules(rules, history_by_key, current):
    """對多條規則求值；同一觀測的全部命中合併為至多一筆事件。

    - ``history_by_key``：``history_key(obs) -> 歷史序列`` 的 mapping。
      只使用與 current 完全相同鍵的一桶，其他鍵（不同 criteria／
      幣別／來源／語意）完全忽略、絕不混比；缺鍵視同無歷史（首筆
      基準語意）。桶內條目若仍混入他鍵觀測、無序或時間晚於 current（以 UTC
      瞬間比較），拋 ``ValueError``——此驗證在進入規則迴圈前無條件先執行一次，
      因此全停用或空規則清單搭配壞歷史時與 ``evaluate_rule`` 同樣
      拋錯，不因無規則可跑而放行。``history_by_key`` 非 mapping
      拋 ``ValueError``。
    - ``rules`` 中 ``enabled=False`` 跳過；元素非 ``WatchRule`` 拋
      ``ValueError``。無命中回空 tuple。
    - 合併語意：多規則命中同一觀測時回單一事件——``reasons`` 取並集
      （正規順序）、``rule_id`` 僅記錄首個命中規則（依輸入順序）、
      ``comparison_money`` 依歷史新低＞相對跌價＞區間最低的優先序
      取值並一致推導跌幅、``cooldown_until`` 則持有所有命中規則中的
      最大冷卻時間（``observed_at + max_cooldown``，以 UTC 瞬間計算
      並比較）。因此，實施合併冷卻的呼叫端應以 UTC 瞬間直接比對
      ``event.cooldown_until``（例如 ``now >= event.cooldown_until`` 且
      搭配時鐘回撥防護），切勿再以 ``rules[event.rule_id].cooldown_seconds``
      查表覆寫或傳入 ``is_in_cooldown``；若需追蹤逐規則冷卻／re-arm
      狀態或保留逐規則稽核身分，請在送出合併前逐條呼叫 ``evaluate_rule``。
    """
    if not _is_observation(current):
        raise ValueError('current 必須為 PriceObservation 物件')
    if rules is None or isinstance(
            rules, (str, bytes, bytearray, Mapping, set, frozenset)):
        raise ValueError('rules 必須為 WatchRule 序列')
    try:
        rule_items = list(rules)
    except TypeError:
        raise ValueError('rules 必須為 WatchRule 序列') from None
    for item in rule_items:
        if not isinstance(item, WatchRule):
            raise ValueError('rules 元素必須為 WatchRule 物件')
    if not isinstance(history_by_key, Mapping):
        raise ValueError('history_by_key 必須為 mapping')
    # 桶若為 generator/iterator 只消耗一次；並無條件先驗證一次，
    # 再於 O(H) 掃描建立摘要供各規則共用
    items = _materialize_history(
        history_by_key.get(_observation_key(current), ()))
    current_us, pairs = _validate_history(items, current)
    if current.amount_minor <= 0:
        return ()

    prepared = _prepare_history(pairs, current)
    hits = []
    for item in rule_items:
        if not item.enabled:
            continue
        reasons, comparisons = _eval_prepared(
            item, current, current_us, prepared)
        if reasons:
            hits.append((item, reasons, comparisons))
    if not hits:
        return ()

    merged_reasons = tuple(
        name for name in _REASON_ORDER
        if any(name in r for _, r, _ in hits))
    merged_comparisons = {}
    for name in _COMPARISON_PRIORITY:
        for _, _, comparisons in hits:
            if name in comparisons:
                merged_comparisons[name] = comparisons[name]
                break
    max_cooldown = max(hit_rule.cooldown_seconds for hit_rule, _, _ in hits)
    return (_build_event(
        hits[0][0].rule_id, current, merged_reasons,
        merged_comparisons, max_cooldown),)


def is_in_cooldown(event_or_last_alert_at, now, cooldown):
    """冷卻判定（純函式，無狀態）：``now`` 是否仍在冷卻窗內。

    - ``event_or_last_alert_at``：``AlertEvent``（錨點為其
      ``observed_at``）或 aware ``datetime``（上次警報時間）。
    - ``now``：aware ``datetime``。
    - ``cooldown``：``int`` 秒數（>= 0、拒 bool/float）或
      ``timedelta``（>= 0）；本參數為權威冷卻長度，``AlertEvent``
      已烘入的 ``cooldown_until`` 不在本次判定使用。
    - 合併事件注意：``evaluate_rules`` 回傳的多規則合併事件中，
      ``AlertEvent.rule_id`` 僅記錄首個命中規則，``AlertEvent.cooldown_until``
      才反映所有命中規則的最大冷卻；實施合併冷卻的呼叫端應以 UTC 瞬間
      直接比對 ``event.cooldown_until``，而非以 ``rules[event.rule_id].cooldown_seconds``
      查表後傳入本函式；若需追蹤逐規則冷卻或 re-arm 狀態，請於送出
      合併前逐條呼叫 ``evaluate_rule``。
    - 以 UTC 瞬間比較，回傳 ``anchor <= now < anchor + cooldown``；
      冷卻到期時刻（``now == anchor + cooldown``）回 False。``now < anchor``
      （時鐘回撥）保守回 True；``cooldown == 0`` 時回 False（除
      回撥情形）。超大冷卻不溢位且視為仍在冷卻（True）。
    - 型別／時區／範圍不符拋 ``ValueError``。
    """
    anchor_source = (
        event_or_last_alert_at.observed_at
        if isinstance(event_or_last_alert_at, AlertEvent)
        else event_or_last_alert_at
    )
    _a, _ao, anchor_us = _extract_aware(
        anchor_source, 'event_or_last_alert_at')
    _n, _no, now_us = _extract_aware(now, 'now')
    if isinstance(cooldown, timedelta):
        try:
            days = timedelta.days.__get__(cooldown)
            secs = timedelta.seconds.__get__(cooldown)
            micro = timedelta.microseconds.__get__(cooldown)
        except Exception:
            raise ValueError('cooldown 必須為整數秒數或 timedelta') from None
        cooldown_us = (days * 86_400 + secs) * _US_PER_SECOND + micro
        if cooldown_us < 0:
            raise ValueError('cooldown 必須 >= 0')
    elif isinstance(cooldown, int) and not isinstance(cooldown, bool):
        cooldown_us = _require_int(cooldown, 'cooldown', minimum=0) * _US_PER_SECOND
    else:
        raise ValueError('cooldown 必須為整數秒數或 timedelta')
    return True if now_us < anchor_us else now_us < anchor_us + cooldown_us


def should_rearm(previous_alert_price_minor, current_minor, rearm_pct):
    """re-arm 判定（純函式，無狀態）：現價自上次警報價回升達 ``rearm_pct``
    後允許再次就緒（概念函式）。狀態（是否已警報、警報價）由後續
    持久層維護，本階段不存任何狀態，冷卻與本函式皆在 evaluate 之外
    由呼叫端組合使用。

    - ``current_minor >= previous_alert_price_minor * (1 + pct/100)``
      以 ``Fraction`` 精確比較。``rearm_pct == 0`` 時同價即回 True。
    - ``previous_alert_price_minor`` 須為 >= 1 的整數（0 無基準可比，
      拋 ValueError）；``current_minor`` 須為 >= 0 整數；``rearm_pct``
      須合於 ``WatchRule`` 百分比規則（int/Decimal、有限、>= 0）。
    """
    previous = _require_int(previous_alert_price_minor,
                            'previous_alert_price_minor', minimum=1)
    current = _require_int(current_minor, 'current_minor', minimum=0)
    pct = _require_pct(rearm_pct, 'rearm_pct')
    threshold = Fraction(previous) * (1 + Fraction(pct) / 100)
    return Fraction(current) >= threshold
