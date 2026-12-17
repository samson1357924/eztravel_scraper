# -*- coding: utf-8 -*-
"""階段一領域模型：搜尋條件、價格金額、價格觀察、執行結果與任務設定。

本模組（N5／#8 W6 階段一）為純新增、尚未接線：現行主路徑
（``scraper.py``／``run_schedule.py``）不 import 本模組，CLI 行為不變；
接線留待後續階段（W8）。

刻意只用標準函式庫、不引入 Pydantic 等新依賴：避免 lock 檔案變更，
且現行 runtime 依賴面維持不變；待 FastAPI 階段再評估遷移至 Pydantic
模型（屆時欄位與驗證語意以本模組為對照基線）。

設計要點：
- 全部模型為 frozen dataclass，建構時即完成驗證，驗證失敗拋
  ``ValueError``；錯誤訊息只含欄位名與期望格式，絕不回顯傳入值，
  避免整物件 repr 或誤傳的機密字串經錯誤訊息外洩。
- 整數欄位一律拒絕 ``bool``（``True`` 是 ``int`` 子類別，易誤判），
  布林欄位只接受真正的 ``bool``。
- ``Decimal`` 子類別方法屬 in-process 呼叫端信任邊界（檔案路徑僅產
  生 plain ``Decimal``／整數）；``int`` 子類別一律 canonicalize 為
  plain ``int`` 後驗證。
- 日期欄位接受 ``datetime.date`` 但拒絕其子類別 ``datetime.datetime``；
  ``observed_at`` 則必須是帶時區的 aware ``datetime``。
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType

__all__ = [
    'SearchCriteria',
    'Money',
    'PriceObservation',
    'RunResult',
    'TaskConfig',
    'CURRENCY_MINOR_EXPONENTS',
    'PRICE_SEMANTICS',
    'RUN_STATUSES',
    'MONEY_MAX_DIGITS',
    'MONEY_MAX_EXPONENT',
    'MONEY_MAX_BITS',
]

_CITY_CODE_RE = re.compile(r'[A-Z]{3,4}')
_CURRENCY_RE = re.compile(r'[A-Z]{3}')

# 幣別最小單位指數（ISO 4217 minor unit exponent）：金額（主要單位）
# 乘以 10**exponent 即為最小單位整數。表外幣別無法由主要單位換算。
# TWD 依 ISO 4217 指數為 2；UI 以 NT$ 整數元呈現僅屬呈現層關注
# （whole-dollar presentation），最小單位仍由 ISO 4217 exponent 2
# 定義（NT$100 = 10000 最小單位）。
CURRENCY_MINOR_EXPONENTS = MappingProxyType({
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
})

# Money 換算資源上限：位移／建構前先檢查，拒絕以短輸入（如 Decimal('1E+1000000')）
# 放大出巨型整數（10**shift）或對巨型 bit_length 做逐位除法，造成 CPU／記憶體耗盡。
# 唯一數值不變量為換算後 amount_minor 的 bit_length <= MONEY_MAX_BITS，
# 由 Money.__post_init__ 強制；位數／指數上限僅為位移前的資源守衛，
# 設定為 2**4096 - 1 的位數（1234 位），必須容納所有滿足 bits 上限的
# 合法值，不得拒絕換算後 minor 滿足 bits 上限的值。
MONEY_MAX_DIGITS = 1234    # Decimal 係數位數與換算後最小單位總位數資源守衛上限
MONEY_MAX_EXPONENT = 1234  # Decimal 指數（有效指數）絕對值資源守衛上限
MONEY_MAX_BITS = 4096      # amount_minor／int 金額 bit_length 上限（唯一不變量）

PRICE_SEMANTICS = frozenset({'detail', 'calendar'})

RUN_STATUSES = frozenset({
    'success', 'partial', 'failed', 'incomplete',
    'rate_limited', 'cancelled', 'config_error',
})


def _require_int(value, field, minimum=None, maximum_bits=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'{field} 必須為整數')
    # canonicalize 為 plain int 後再驗證：int 子類別可能覆寫
    # bit_length()／比較運算子說謊，後續檢查只能面對原生型別值；
    # 子類別 __int__ 拋出任意例外同樣收斂為欄位錯誤，不外洩原例外
    try:
        value = int(value)
    except Exception:
        raise ValueError(f'{field} 必須為整數') from None
    if minimum is not None and value < minimum:
        raise ValueError(f'{field} 必須 >= {minimum}')
    if maximum_bits is not None and value.bit_length() > maximum_bits:
        raise ValueError(f'{field} 超出數值上限')
    return value


def _require_money_minor(value, field='amount_minor'):
    plain = _require_int(value, field, minimum=0)
    if plain.bit_length() > MONEY_MAX_BITS:
        raise ValueError(f'{field} 超出 Money 數值上限')
    return plain


def _require_bool(value, field):
    if not isinstance(value, bool):
        raise ValueError(f'{field} 必須為布林值')
    return value


def _require_nonempty_str(value, field):
    """非空字串驗證，回傳 strip 後的字串（供正規化儲存）。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} 必須為非空字串')
    return value.strip()


def _require_city_code(value, field):
    if not isinstance(value, str) or _CITY_CODE_RE.fullmatch(value) is None:
        raise ValueError(f'{field} 必須符合 3–4 碼大寫城市碼格式')
    return value


def _require_currency(value, field='currency'):
    if not isinstance(value, str) or _CURRENCY_RE.fullmatch(value) is None:
        raise ValueError(f'{field} 必須為 3 字母大寫幣別碼')
    return value


def _require_plain_date(value, field):
    # datetime 為 date 子類別，但日期欄位不接受時刻混入
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f'{field} 必須為 date 物件')
    return value


@dataclass(frozen=True)
class SearchCriteria:
    """單次搜尋的航線與日期範圍條件。

    不變量：``origin``／``destination`` 符合 ``^[A-Z]{3,4}$`` 且
    ``origin != destination``；
    ``start_date``／``end_date`` 為 ``date`` 且 ``end_date >= start_date``；
    ``trip_type``／``cabin`` 為非空字串（儲存時 strip）；
    ``adults`` 為非 bool 的 ``int`` 且 ``>= 1``，
    其 ``bit_length()`` 不得超過 ``MONEY_MAX_BITS``。
    """

    origin: str
    destination: str
    start_date: date
    end_date: date
    trip_type: str = 'oneway'
    cabin: str = 'economy'
    adults: int = 1

    def __post_init__(self):
        _require_city_code(self.origin, 'origin')
        _require_city_code(self.destination, 'destination')
        if self.origin == self.destination:
            raise ValueError('origin 與 destination 不得相同（origin != destination）')
        _require_plain_date(self.start_date, 'start_date')
        _require_plain_date(self.end_date, 'end_date')
        if self.end_date < self.start_date:
            raise ValueError('end_date 必須 >= start_date')
        object.__setattr__(self, 'trip_type', _require_nonempty_str(self.trip_type, 'trip_type'))
        object.__setattr__(self, 'cabin', _require_nonempty_str(self.cabin, 'cabin'))
        object.__setattr__(self, 'adults', _require_int(
            self.adults, 'adults', minimum=1, maximum_bits=MONEY_MAX_BITS))

    @property
    def day_count(self):
        """含頭尾的日期範圍天數（>= 1，由不變量保證）。"""
        return (self.end_date - self.start_date).days + 1


@dataclass(frozen=True)
class Money:
    """以最小單位整數表示的金額（避免浮點）。

    ``amount_minor`` 為非 bool 的 ``int`` 且 ``>= 0``，其
    ``bit_length()`` 不得超過 ``MONEY_MAX_BITS``；``currency``
    為 3 字母大寫幣別碼。由主要單位換算請用 ``from_major``。
    """

    amount_minor: int
    currency: str

    def __post_init__(self):
        object.__setattr__(
            self, 'amount_minor', _require_money_minor(self.amount_minor))
        _require_currency(self.currency)

    @classmethod
    def from_major(cls, amount, currency):
        """由主要單位金額換算為 ``Money``。

        ``amount`` 必須為 ``Decimal``（整數亦可，視為精確主要單位值；
        拒絕 ``float``／``str``／``bool`` 以免二進位誤差或隱含解析），
        且為有限、非負、換算至最小單位後為整數；``currency`` 必須在
        ``CURRENCY_MINOR_EXPONENTS`` 表內，表外幣別 raise ``ValueError``。
        換算採 ``Decimal.as_tuple()`` 純整數位移（不受預設 context
        精度 28 位捨入）：超過 28 位有效位數的分數尾數若換算後非整數
        一律拒絕，不靜默捨入；帶負號的零（如 ``Decimal('-0.00')``，
        ``is_signed()`` 為真）亦拒絕，不視為一般的 0。位移前以
        ``MONEY_MAX_DIGITS``／``MONEY_MAX_EXPONENT`` 資源守衛上限
        檢查（超限如 ``1E+1000000`` 快速 raise ``ValueError``，不實際
        建構放大後的巨型整數）；最終數值不變量為換算後 minor 的
        ``bit_length() <= MONEY_MAX_BITS``，由 ``Money.__post_init__``
        強制，資源守衛不得拒絕滿足該不變量的合法值。
        """
        _require_currency(currency)
        exponent = CURRENCY_MINOR_EXPONENTS.get(currency)
        if exponent is None:
            raise ValueError('currency 不在最小單位指數表內，無法換算')
        if isinstance(amount, bool) or not isinstance(amount, (Decimal, int)):
            raise ValueError('amount 必須為 Decimal 或 int 主要單位金額')
        if isinstance(amount, int):
            # canonicalize 為 plain int 後再驗證（理由同 _require_int）：
            # 子類別 __int__ 拋出任意例外收斂為 amount 型別錯誤
            try:
                amount = int(amount)
            except Exception:
                raise ValueError(
                    'amount 必須為 Decimal 或 int 主要單位金額') from None
            if amount < 0:
                raise ValueError('amount 必須 >= 0')
            # 改驗換算後 minor 的 bit_length（而非主要單位本身）使往返一致：
            # exponent 最大為 2 且 10**exponent < 2**7，故主要單位 bits
            # 超過上限加 7 位時 minor 必超限，可先行快速拒絕；其餘以實際
            # 乘積精確判定，避免以 bits 上界估計誤拒邊界合法大額。
            if amount.bit_length() > MONEY_MAX_BITS + 7:
                raise ValueError('amount 超出 Money 數值上限')
            minor = amount * (10 ** exponent)
            if minor.bit_length() > MONEY_MAX_BITS:
                raise ValueError('amount 超出 Money 數值上限')
            return cls(minor, currency)
        major = amount
        if not major.is_finite():
            raise ValueError('amount 必須為有限數值')
        if major.is_signed():
            raise ValueError('amount 必須 >= 0（帶負號的零不視為 0）')
        _sign, digits, exp10 = major.as_tuple()
        if not any(digits):
            # 係數為零時直接回傳（指數再大亦不放大），見 Decimal('0E-1000000')
            return cls(0, currency)
        # 去除係數尾隨零後再套用資源守衛：原始 len(digits)／abs(exp10)
        # 可能因尾隨零與負指數互抵（係數 10**2000、exp10=-2000）而超過
        # 守衛上限，但換算後 minor 仍滿足 bits 不變量。以有效係數／
        # 有效指數檢查，可保證守衛不誤拒合法值，同時在建構係數整數
        # 或 10**shift 前快速拒絕真正巨型的換算結果。
        trailing_zeros = 0
        while (trailing_zeros < len(digits)
               and digits[len(digits) - 1 - trailing_zeros] == 0):
            trailing_zeros += 1
        effective_digits = (
            digits[:len(digits) - trailing_zeros] if trailing_zeros else digits
        )
        effective_exp10 = exp10 + trailing_zeros
        if len(effective_digits) > MONEY_MAX_DIGITS:
            raise ValueError('amount 超出 Money 數值上限')
        if abs(effective_exp10) > MONEY_MAX_EXPONENT:
            raise ValueError('amount 超出 Money 數值上限')
        coefficient = 0
        for digit in effective_digits:
            coefficient = coefficient * 10 + digit
        shift = effective_exp10 + exponent
        if shift >= 0:
            if len(effective_digits) + shift > MONEY_MAX_DIGITS:
                raise ValueError('amount 超出 Money 數值上限')
            return cls(coefficient * (10 ** shift), currency)
        need = -shift
        if need > len(effective_digits):
            # 除數嚴格大於係數（係數非零，見上），不可能整除
            raise ValueError('amount 換算至最小單位後必須為整數')
        divisor = 10 ** need
        if coefficient % divisor:
            raise ValueError('amount 換算至最小單位後必須為整數')
        # 尾隨零去除後係數非 10 的倍數，此回傳不可達（防禦性保留）
        return cls(coefficient // divisor, currency)

    @classmethod
    def from_decimal(cls, amount, currency):
        """由 ``Decimal`` 主要單位金額換算（轉呼 ``cls.from_major``）。

        不以別名綁定原 classmethod，使子類別覆寫 ``from_major``
        時 ``from_decimal`` 亦遵循覆寫後的實作。
        """
        return cls.from_major(amount, currency)

    def to_major(self):
        """換算回主要單位 ``Decimal``；幣別不在指數表內時 raise。

        以 ``Decimal`` 元組建構（sign／digits／exponent）避免預設
        context 精度 28 位捨入，大整數往返不遺失位數。逐位除法前以
        ``amount_minor.bit_length()`` 對 ``MONEY_MAX_BITS`` 上限檢查，
        超限直接 raise ``ValueError``。
        """
        exponent = CURRENCY_MINOR_EXPONENTS.get(self.currency)
        if exponent is None:
            raise ValueError('currency 不在最小單位指數表內，無法換算')
        if self.amount_minor.bit_length() > MONEY_MAX_BITS:
            raise ValueError('amount_minor 超出 Money 數值上限，無法換算')
        if self.amount_minor == 0:
            digits = (0,)
        else:
            reversed_digits = []
            remaining = self.amount_minor
            while remaining:
                remaining, digit = divmod(remaining, 10)
                reversed_digits.append(digit)
            digits = tuple(reversed(reversed_digits))
        return Decimal((0, digits, -exponent))


@dataclass(frozen=True)
class PriceObservation:
    """某一時間點對某條航線／日期觀察到的價格。

    路由與日期範圍來自嵌入的 ``criteria``，``travel_date`` 為該觀察
    對應的出行日期且須落在 criteria 範圍內。不變量：``observed_at``
    為 aware ``datetime``（``utcoffset()`` 須回傳落在 ±24 小時內的
    ``timedelta``）；``amount_minor``／``currency`` 同 ``Money`` 規則，
    ``amount_minor.bit_length()`` 不得超過 ``MONEY_MAX_BITS``；
    ``source`` 為非空字串（儲存時 strip）；``semantics`` 僅
    ``'detail'``（航班明細價格）或 ``'calendar'``（日曆矩陣價格），
    僅為來源分類標籤、不保證價格已驗證；``verified`` 為真正的 bool。
    """

    criteria: SearchCriteria
    travel_date: date
    observed_at: datetime
    amount_minor: int
    currency: str
    source: str
    semantics: str
    verified: bool

    def __post_init__(self):
        if not isinstance(self.criteria, SearchCriteria):
            raise ValueError('criteria 必須為 SearchCriteria 物件')
        _require_plain_date(self.travel_date, 'travel_date')
        if not (self.criteria.start_date <= self.travel_date <= self.criteria.end_date):
            raise ValueError('travel_date 必須落在 criteria 日期範圍內')
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None:
            raise ValueError('observed_at 必須為帶時區的 aware datetime')
        try:
            offset = self.observed_at.tzinfo.utcoffset(self.observed_at)
            # 須為精確 timedelta 型別：子類別的 __lt__／__gt__ 可惡意拋錯
            # 或撒謊繞過範圍檢查（標準 timezone／ZoneInfo 均回傳精確型別）
            if type(offset) is not timedelta:
                raise ValueError('observed_at 必須為帶時區的 aware datetime')
            if not (-timedelta(hours=24) < offset < timedelta(hours=24)):
                raise ValueError('observed_at 必須為帶時區的 aware datetime')
        except Exception:
            raise ValueError('observed_at 必須為帶時區的 aware datetime') from None
        object.__setattr__(
            self, 'amount_minor', _require_money_minor(self.amount_minor))
        _require_currency(self.currency)
        object.__setattr__(self, 'source', _require_nonempty_str(self.source, 'source'))
        if not isinstance(self.semantics, str) or self.semantics not in PRICE_SEMANTICS:
            raise ValueError("semantics 必須為 'detail' 或 'calendar'")
        _require_bool(self.verified, 'verified')

    @property
    def origin(self):
        return self.criteria.origin

    @property
    def destination(self):
        return self.criteria.destination

    @property
    def money(self):
        """本觀察的金額物件（``Money``）。"""
        return Money(self.amount_minor, self.currency)


@dataclass(frozen=True)
class RunResult:
    """單輪執行的狀態與四類天數計數（與 scraper 涵蓋統計同名）。

    ``status`` 為獨立因果標籤，不是 counts（計數）的函數
    （independent causal label, not a function of counts）：
    相同計數組合可對應不同 ``status``
    （例如限流停止與一般未完成、取消前部分分類），由呼叫端依執行
    因果決定（限流、取消、設定錯誤發生階段等）；本模型僅驗證下述
    一致性下限，不由計數反推 ``status``。接線（W8）應依因果（而非
    exit code）映射至 ``status``：日期分類迴圈前的 exit-7 站點對應
    全零 ``rate_limited``，迴圈內限流停止則依已分類計數。

    四類計數 ``success_days``／``partial_days``／``failed_days``／
    ``incomplete_days`` 皆為非 bool 的 ``int`` 且 ``>= 0``，
    其 ``bit_length()`` 不得超過 ``MONEY_MAX_BITS``，逐日互斥
    分類、天數合計即已分類日期數。一致性不變量：

    - ``success``：其餘三類皆為 0，且 ``success_days > 0``；
    - ``partial``：``partial_days > 0``；
    - ``failed``：``failed_days > 0``；
    - ``incomplete``：``incomplete_days > 0``；
    - ``rate_limited``：``incomplete_days > 0`` 或 ``partial_days > 0``，或四類計數皆為 0
      （日期分類開始前的冷卻／時鐘回撥退出，尚未分類任何日期；與 ``config_error`` 的區別僅在 status 因果標籤）；
    - ``config_error``：四類皆為 0（尚未開始任何日期分類）；
    - ``cancelled``：不另設下限，計數反映取消前已分類的部分。
    """

    status: str
    success_days: int = 0
    partial_days: int = 0
    failed_days: int = 0
    incomplete_days: int = 0

    def __post_init__(self):
        if not isinstance(self.status, str) or self.status not in RUN_STATUSES:
            raise ValueError('status 不在允許的執行狀態集合內')
        for field_name in ('success_days', 'partial_days', 'failed_days', 'incomplete_days'):
            object.__setattr__(self, field_name, _require_int(
                getattr(self, field_name), field_name,
                minimum=0, maximum_bits=MONEY_MAX_BITS,
            ))
        if self.status == 'success':
            if self.success_days <= 0 or (self.partial_days or self.failed_days or self.incomplete_days):
                raise ValueError('status 為 success 時 success_days 必須 > 0 且其餘三類計數必須為 0')
        elif self.status == 'partial':
            if self.partial_days <= 0:
                raise ValueError('status 為 partial 時 partial_days 必須 > 0')
        elif self.status == 'failed':
            if self.failed_days <= 0:
                raise ValueError('status 為 failed 時 failed_days 必須 > 0')
        elif self.status == 'incomplete':
            if self.incomplete_days <= 0:
                raise ValueError('status 為 incomplete 時 incomplete_days 必須 > 0')
        elif self.status == 'rate_limited':
            if (self.incomplete_days <= 0 and self.partial_days <= 0
                    and (self.success_days > 0 or self.failed_days > 0)):
                raise ValueError('status 為 rate_limited 時 incomplete_days 或 partial_days 必須 > 0（或四類計數皆為 0）')
        elif self.status == 'config_error':
            if (self.success_days or self.partial_days
                    or self.failed_days or self.incomplete_days):
                raise ValueError('status 為 config_error 時四類計數必須皆為 0')

    @property
    def total_days(self):
        """四類計數合計（已分類日期數）。"""
        return self.success_days + self.partial_days + self.failed_days + self.incomplete_days


@dataclass(frozen=True)
class TaskConfig:
    """單一監控任務的設定：搜尋條件、啟停、排程間隔與目標價門檻。

    ``schedule_interval_minutes`` 為非 bool 的 ``int`` 且 ``>= 1``
    （對照範本預設 60），其 ``bit_length()`` 不得超過 ``MONEY_MAX_BITS``；
    ``target_price_minor`` 為 ``None``（未設門檻，不觸發價格通知）或
    非 bool 的 ``int`` 且 ``>= 0``、``bit_length() <= MONEY_MAX_BITS``，
    以最小單位計，幣別由接線階段的 criteria／觀察脈絡決定。
    """

    criteria: SearchCriteria
    enabled: bool = True
    schedule_interval_minutes: int = 60
    target_price_minor: int | None = None

    def __post_init__(self):
        if not isinstance(self.criteria, SearchCriteria):
            raise ValueError('criteria 必須為 SearchCriteria 物件')
        _require_bool(self.enabled, 'enabled')
        object.__setattr__(self, 'schedule_interval_minutes', _require_int(
            self.schedule_interval_minutes, 'schedule_interval_minutes',
            minimum=1, maximum_bits=MONEY_MAX_BITS,
        ))
        if self.target_price_minor is not None:
            object.__setattr__(self, 'target_price_minor', _require_money_minor(
                self.target_price_minor, field='target_price_minor'))
