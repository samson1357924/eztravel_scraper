# -*- coding: utf-8 -*-
"""由 ``config.json`` 或 ``config.py`` 讀出不可變的 ``Settings``。

CLI 經 ``sanitize_util.startup_config`` 選取來源。JSON 模式使用
``private_json_version`` 與 ``load_private_json``，只接受目前使用者
擁有、僅限本人讀寫的單一連結一般檔案，且不會退回 Python。舊版
``config.py`` 的相容 import 僅存在於 CLI，遷移工具不執行原檔。

刻意只用標準函式庫、不引入 Pydantic 等新依賴：避免 lock 檔案變更，
且現行 runtime 依賴面維持不變；待 FastAPI 階段再評估遷移至 Pydantic
模型（屆時欄位與驗證語意以本模組為對照基線）。

載入優先序（``load_settings``）：同目錄 ``config.json`` 存在時一律
解析 JSON（損壞不回退 config.py，避免讀到非預期設定）；否則以 AST
萃取 ``config.py`` 頂層字面量指派，絕不 exec／import 原檔；兩者皆無
時 raise ``SettingsError``。本載入器驗證數值下界
``TARGET_PRICE >= 0``／``REQUEST_DELAY_SECONDS >= 0``／
``SCHEDULE_INTERVAL_MINUTES >= 1``（見 ``_validate_and_normalize``）、
設定檔以 fd 開啟、fstat 驗證為 regular file，並以
``CONFIG_MAX_BYTES``（1MiB，比照 sanitize 快照上限）+1 讀取上限
把關，超限一律 ``SettingsError``。

型別專用（type-only）邊界：本載入器只做型別／下界檢查與預設
補齊，不做現行主路徑的語意正規化（數值字串轉換與截斷、夾限、
``RESOURCE_TYPES`` 過濾／去重、城市 strip／大寫、日期解析與
順序、機密 strip／佔位符處理等）；``TARGET_PRICE`` 亦然——舊版
的 0（或 ≤0／bool）僅警告、仍作門檻，``None`` 經 ``float()``
為致命設定錯誤，而本載入器與領域模型以 ``None`` 表示未設定，
CLI 另檢查必要欄位。本載入器刻意較嚴格（拒絕 str／bool 數值），
寬鬆的舊設定可能無法載入／遷移。供遷移的 ``load_settings`` 不強制檔案 mode。
遷移寫出權限在 POSIX 上保證 0600（``tempfile.mkstemp``＋
``os.fchmod``）；原生 Windows 無 POSIX mode 與 ``os.fchmod``，
權限由父目錄 ACL 決定，0600 不保證（``mkstemp`` 的 POSIX mode
bits 在 Windows 被忽略）；手建 ``config.json`` 可能為 0644。
CLI 使用 JSON 時請在支援 POSIX 權限的平台執行 ``chmod 600 config.json``。
"""

import ast
import codecs
import io
import json
import math
import re
from datetime import date
import os
import stat
import tempfile
import tokenize
import warnings
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

__all__ = [
    'Settings',
    'SettingsError',
    'SETTINGS_FIELDS',
    'CONFIG_MAX_BYTES',
    'load_settings',
    'private_json_version',
    'load_private_json',
    'extract_config_literals',
    'scan_config_literals',
    'convert_config_py_to_json',
]

# 設定檔大小上限（比照 sanitize 快照既有 1MiB 上限）：fd 開啟後以
# fstat 檢查 regular file 與 st_size，讀取再以「上限+1」總量封頂，
# 超限直接 SettingsError，避免巨型檔案／裝置／TOCTOU 增長耗盡資源。
CONFIG_MAX_BYTES = 1024 * 1024

# Settings 欄位與 config.py.template 全部欄位一一對應（順序同範本）。
SETTINGS_FIELDS = (
    'LINE_CHANNEL_ACCESS_TOKEN',
    'LINE_USER_ID',
    'GMAIL_USER',
    'GMAIL_PASSWORD',
    'TO_EMAIL',
    'TARGET_PRICE',
    'START_DATE',
    'END_DATE',
    'FROM_CITY',
    'TO_CITY',
    'SCHEDULE_INTERVAL_MINUTES',
    'SCHEDULE_JITTER_ENABLED',
    'SCHEDULE_JITTER_RATIO',
    'SCHEDULE_JITTER_MAX_SECONDS',
    'RESOURCE_TYPES',
    'REQUEST_DELAY_SECONDS',
    'REQUEST_JITTER_ENABLED',
    'REQUEST_DELAY_MIN_SECONDS',
    'REQUEST_DELAY_MAX_SECONDS',
    'TELEGRAM_BOT_TOKEN',
    'TELEGRAM_CHAT_ID',
)

_KNOWN_FIELD_SET = frozenset(SETTINGS_FIELDS)

_STRING_FIELDS = frozenset({
    'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER',
    'GMAIL_PASSWORD', 'TO_EMAIL', 'START_DATE', 'END_DATE',
    'FROM_CITY', 'TO_CITY', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
})

# 未提供（或顯式為 None）欄位的預設值，對照 scraper／run_schedule
# 現行正規化預設；TARGET_PRICE／START_DATE／END_DATE 在現行主路徑為
# 必填欄位，載入器保留 None 作為「未設定」標記，不自訂門檻／日期。
_DEFAULTS = {
    'LINE_CHANNEL_ACCESS_TOKEN': '',
    'LINE_USER_ID': '',
    'GMAIL_USER': '',
    'GMAIL_PASSWORD': '',
    'TO_EMAIL': '',
    'TARGET_PRICE': None,
    'START_DATE': None,
    'END_DATE': None,
    'FROM_CITY': 'SPK',
    'TO_CITY': 'TPE',
    'SCHEDULE_INTERVAL_MINUTES': 60,
    'SCHEDULE_JITTER_ENABLED': False,
    'SCHEDULE_JITTER_RATIO': 0.025,
    'SCHEDULE_JITTER_MAX_SECONDS': 120,
    'RESOURCE_TYPES': ('Ct', 'EzTravel'),
    'REQUEST_DELAY_SECONDS': 0.7,
    'REQUEST_JITTER_ENABLED': False,
    'REQUEST_DELAY_MIN_SECONDS': 0.7,
    'REQUEST_DELAY_MAX_SECONDS': 1.2,
    'TELEGRAM_BOT_TOKEN': '',
    'TELEGRAM_CHAT_ID': '',
}


class SettingsError(ValueError):
    """設定載入／遷移失敗（訊息只含欄位名與期望型別，不回顯值）。"""


def _private_version(path, st):
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
            or not hasattr(os, 'geteuid') or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) not in (0o400, 0o600)):
        raise SettingsError('config.json 須為本人擁有的非連結一般檔案，請確認權限（chmod 600 config.json）')
    if st.st_size > CONFIG_MAX_BYTES:
        raise SettingsError('config.json 超過大小上限')
    return (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def private_json_version(path):
    """檢查 CLI 的 JSON 來源，回傳供檔案快照和通知閘門核對的版本鍵。"""
    try:
        return _private_version(path, os.lstat(path))
    except OSError:
        raise SettingsError('config.json 無法讀取') from None


def _read_config_bytes(path, kind, *, expected_version=None):
    """以 fd 讀取設定檔原始位元組並封頂大小（``kind`` 為顯示用檔名）。

    以 ``O_RDONLY|O_CLOEXEC|O_NONBLOCK|O_BINARY`` 開啟（缺旗標者以
    0 補齊，保證不被 FIFO 開啟阻塞；``O_BINARY`` 在 Windows 避免
    CRLF 翻譯、POSIX 缺此旗標時以 0 補齊），``fstat`` 驗證為
    regular file（CLI 傳入 expected_version 時禁止連結，並於讀取前後
    檢查權限和版本；遷移仍允許 symlink 指向 regular file），``st_size``
    超過 ``CONFIG_MAX_BYTES`` 先行拒絕；實際讀取再以總量
    ``CONFIG_MAX_BYTES + 1`` 封頂（關閉 stat 後 TOCTOU 增長窗口），
    任一超限 raise ``SettingsError(f'{kind} 超過大小上限')``。
    回傳未解碼的原始位元組（BOM 保留，位元組計入上限）；
    讀取失敗（斷鏈 symlink、權限、MemoryError 等）一律
    ``SettingsError(f'{kind} 無法讀取') from None``，且 fd 必關閉。
    解碼由呼叫端負責（見 ``_read_config_text`` 與 ``_parse_config_py``）：
    ``config.py`` 路徑須先在原始位元組上判定編碼宣告，BOM 資訊不得
    在解碼後遺失。
    """
    flags = (
        os.O_RDONLY
        | getattr(os, 'O_BINARY', 0)
        | getattr(os, 'O_CLOEXEC', 0)
        | getattr(os, 'O_NONBLOCK', 0)
    )
    if expected_version is not None:
        if not hasattr(os, 'O_NOFOLLOW'):
            raise SettingsError('config.json 無法確認檔案安全性')
        flags |= os.O_NOFOLLOW
    fd = None
    try:
        fd = os.open(path, flags)
        file_stat = os.fstat(fd)
        if expected_version is not None and _private_version(path, file_stat) != expected_version:
            raise SettingsError('config.json 讀取期間已變更')
        if not stat.S_ISREG(file_stat.st_mode):
            raise SettingsError(f'{kind} 無法讀取') from None
        if file_stat.st_size > CONFIG_MAX_BYTES:
            raise SettingsError(f'{kind} 超過大小上限')
        chunks = []
        total = 0
        while True:
            remaining = CONFIG_MAX_BYTES + 1 - total
            if remaining <= 0:
                raise SettingsError(f'{kind} 超過大小上限')
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > CONFIG_MAX_BYTES:
                raise SettingsError(f'{kind} 超過大小上限')
        if expected_version is not None and (
                total != file_stat.st_size or _private_version(path, os.fstat(fd)) != expected_version):
            raise SettingsError('config.json 讀取期間已變更')
        return b''.join(chunks)
    except SettingsError:
        raise
    except (OSError, MemoryError, ValueError):
        # ValueError 涵蓋 os.open 對 NUL 路徑的
        # 'embedded null character'（SettingsError 已於上行先行處理）
        raise SettingsError(f'{kind} 無法讀取') from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_config_text(path, kind, *, expected_version=None):
    """讀取設定檔並以 ``utf-8-sig`` 解碼為文字（BOM 剝除）。

    位元組讀取／大小封頂見 ``_read_config_bytes``；解碼失敗
    （非 UTF-8 位元組、MemoryError 等）一律
    ``SettingsError(f'{kind} 無法讀取') from None``。
    """
    raw = _read_config_bytes(path, kind, expected_version=expected_version)
    try:
        return raw.decode('utf-8-sig')
    except (UnicodeDecodeError, MemoryError):
        raise SettingsError(f'{kind} 無法讀取') from None


def _int_bits_ok(value):
    # 上限須與 domain_models.MONEY_MAX_BITS（4096）一致
    return value.bit_length() <= 4096


def _digits_to_int(digits):
    # 由 Decimal 有效位數 tuple 折算整數（逐位乘 10，不經十進位字串
    # 轉換，故不受 host sys.get_int_max_str_digits 影響）；呼叫端須先
    # 以位數估計／float-finite 閘封頂位數，避免巨整數放大。
    coeff = 0
    for digit in digits:
        coeff = coeff * 10 + digit
    return coeff


def _decimal_exact_parts(value):
    """以 ``Decimal.as_tuple``（unbound 呼叫）精確讀取 Decimal 子類別實例。

    回傳 ``(plain, canonical_failed, sign, eff_digits, eff_exp)``：
    ``plain`` 為以 tuple 重建的原生 ``Decimal``；非有限值
    （tuple ``exponent`` 為 ``'F'``／``'n'``／``'N'``）回傳
    ``plain=None`` 哨兵（``canonical_failed=False``，由各欄位以自身
    期望字串拒絕）；任一讀取／重建例外回傳 ``canonical_failed=True``
    （呼叫端須在 except 區塊之外 ``_fail``，避免攜帶 ``__context__``）。
    ``eff_*`` 為剝除尾隨零後的有效係數／指數：有效係數為空 tuple
    表示係數為零；非零時 ``eff_exp >= 0`` 等價於整數值，``sign == 1``
    且係數非零等價於嚴格負值（帶號零不算負）。不呼叫子類別可能覆寫
    的 ``as_tuple``／``is_signed``／``__float__`` 等方法。
    """
    try:
        tup = Decimal.as_tuple(value)
        sign = tup.sign
        digits = tup.digits
        exponent = tup.exponent
        if exponent in ('F', 'n', 'N'):
            return (None, False, sign, (), 0)
        if (type(sign) is not int or sign not in (0, 1)
                or type(digits) is not tuple
                or any(type(digit) is not int or not 0 <= digit <= 9
                       for digit in digits)
                or type(exponent) is not int):
            raise ValueError('invalid Decimal tuple')
        plain = Decimal((sign, digits, exponent))
        plain_tup = Decimal.as_tuple(plain)
        eff_end = len(plain_tup.digits)
        while eff_end > 0 and plain_tup.digits[eff_end - 1] == 0:
            eff_end -= 1
        eff_digits = plain_tup.digits[:eff_end]
        eff_exp = plain_tup.exponent + (len(plain_tup.digits) - eff_end)
        return (plain, False, plain_tup.sign, eff_digits, eff_exp)
    except Exception:
        return (None, True, 0, (), 0)


def _validate_and_normalize(raw):
    """對已知欄位做輕量型別檢查並回傳含全部欄位的正規化 dict。

    未提供或顯式 ``None`` 視為未設定、套用預設值；字串欄位須為
    ``str``；數值欄位須為非 bool 的 ``int``／``float`` 且有限
    （``int`` 另以 ``bit_length() <= 4096`` 封頂，避免後續 float
    轉換溢位；``SCHEDULE_INTERVAL_MINUTES`` 另須為整數值，``float``
    小數部分非零時拒絕）；``RESOURCE_TYPES`` 須為 list/tuple 且元素皆為
    ``str``，正規化為 tuple。失敗 raise ``SettingsError``，僅列
    欄位名與期望型別。``Decimal`` 為邊界暫態型別：JSON 以
    ``_bounded_parse_float`` 產生的 Decimal（及直接建構 ``Settings``
    傳入的 Decimal）經精確驗證後正規化回原生 ``int``／``float``，
    儲存的快照型別恆為原生型別；直接傳入的 ``float`` 維持既有
    binary float 語意（此 Decimal 精確、float 二進位近似的非對稱
    為刻意設計，見各數值欄位分支）。

    本載入器的驗證下界為（對齊領域模型 ``TaskConfig`` 下界）：
    ``TARGET_PRICE >= 0``、``REQUEST_DELAY_SECONDS >= 0``、
    ``SCHEDULE_INTERVAL_MINUTES >= 1``，違反同樣走 ``_fail`` 只列
    欄位名。所有字串（含 ``RESOURCE_TYPES`` 元素）另拒絕 lone
    surrogate（以 UTF-8 encode 試驗），避免寫入／下游編碼時爆出
    未包裝的 ``UnicodeEncodeError``。
    """

    def _fail(field_name, expected):
        raise SettingsError(f'{field_name} 型別錯誤：期望 {expected}')

    def _has_lone_surrogate(value):
        try:
            value.encode('utf-8')
        except Exception:
            # str 子類別 encode() 拋出任意例外同樣視為不合規字串，
            # 收斂為同欄位錯誤，不外洩原例外型別
            return True
        return False

    normalized = {}
    for field_name in SETTINGS_FIELDS:
        value = raw.get(field_name)
        if value is None:
            normalized[field_name] = _DEFAULTS[field_name]
            continue
        if field_name in _STRING_FIELDS:
            if not isinstance(value, str):
                _fail(field_name, 'str')
            if _has_lone_surrogate(value):
                _fail(field_name, '不含孤立代理字元的 str')
            normalized[field_name] = value
        elif field_name == 'TARGET_PRICE':
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float, Decimal))):
                _fail(field_name, 'int/float')
            if isinstance(value, Decimal):
                # Decimal 精確分支：不經 float() 判負／判整，負號與
                # 整數性皆由 as_tuple 有效係數判定；float 轉換僅作
                # 溢位閘（在建構整數之前，封頂其位數）。直接 float()
                # 路徑維持 binary 語意不變（刻意非對稱）。
                (plain, _canonical_failed, _sign,
                 _eff_digits, _eff_exp) = _decimal_exact_parts(value)
                if _canonical_failed:
                    _fail(field_name, 'int/float')
                if plain is None:
                    _fail(field_name, '有限的 int/float')
                if _sign == 1 and _eff_digits:
                    _fail(field_name, '>= 0 的 int/float')
                if not _eff_digits:
                    normalized[field_name] = 0
                else:
                    _float_failed = False
                    _float_value = None
                    try:
                        _float_value = float(plain)
                    except (OverflowError, ValueError, ArithmeticError):
                        _float_failed = True
                    if _float_failed or not math.isfinite(_float_value):
                        _fail(field_name, '有限的 int/float')
                    if _eff_exp >= 0:
                        _int_value = (
                            _digits_to_int(_eff_digits) * (10 ** _eff_exp))
                        if not _int_bits_ok(_int_value):
                            _fail(field_name, '有限的 int/float')
                        normalized[field_name] = _int_value
                    else:
                        normalized[field_name] = _float_value
                continue
            # 先正規化為原生 int/float：int/float 子類別可能覆寫
            # bit_length()／比較運算子說謊，後續檢查只能面對原生型別值；
            # 子類別 __int__／__float__ 拋出任意例外時以旗標收斂，_fail
            # 置於 except 區塊之外（訊息不變、不攜帶 __context__）
            _canonical_failed = False
            try:
                value = int(value) if isinstance(value, int) else float(value)
            except Exception:
                _canonical_failed = True
            if _canonical_failed:
                _fail(field_name, 'int/float')
            if isinstance(value, int):
                # int 本身恆有限，跳過 isfinite（巨整數轉 float 會
                # OverflowError），改以 bits 上限 deliberate 把關
                if not _int_bits_ok(value):
                    _fail(field_name, '有限的 int/float')
            else:
                try:
                    finite = math.isfinite(value)
                except (OverflowError, ValueError):
                    finite = False
                if not finite:
                    _fail(field_name, '有限的 int/float')
            if value < 0:
                _fail(field_name, '>= 0 的 int/float')
            normalized[field_name] = value
        elif field_name == 'SCHEDULE_INTERVAL_MINUTES':
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float, Decimal))):
                _fail(field_name, 'int')
            if isinstance(value, Decimal):
                # Decimal 精確分支：非整數（1.00000000000000001、
                # 1e-400、-0.5）不經 int／float 轉換直接拒絕；整數
                # 僅在 len(eff_digits)+eff_exp 位數估計封頂後才建構
                # （1234 位約對應 4096 bits 上限），避免巨指數放大。
                (plain, _canonical_failed, _sign,
                 _eff_digits, _eff_exp) = _decimal_exact_parts(value)
                if _canonical_failed:
                    _fail(field_name, 'int')
                if plain is None:
                    _fail(field_name, 'int')
                if _eff_digits and _eff_exp < 0:
                    _fail(field_name, 'int')
                if not _eff_digits:
                    _fail(field_name, '>= 1 的 int')
                if len(_eff_digits) + _eff_exp > 1234:
                    _fail(field_name, 'int')
                _int_value = _digits_to_int(_eff_digits) * (10 ** _eff_exp)
                if _sign == 1:
                    _int_value = -_int_value
                if not _int_bits_ok(_int_value):
                    _fail(field_name, 'int')
                if _int_value < 1:
                    _fail(field_name, '>= 1 的 int')
                normalized[field_name] = _int_value
                continue
            # 先正規化為原生 int/float：float 子類別可能覆寫
            # is_integer() 說謊、int 子類別可能覆寫 bit_length()，
            # 須在任何檢查（is_integer／bit_length／下界比較）前完成；
            # __float__／__int__ 任意例外以旗標收斂（理由同 TARGET_PRICE）
            _canonical_failed = False
            try:
                value = float(value) if isinstance(value, float) else int(value)
            except Exception:
                _canonical_failed = True
            if _canonical_failed:
                _fail(field_name, 'int')
            if isinstance(value, float):
                if not math.isfinite(value) or not value.is_integer():
                    _fail(field_name, 'int')
                value = int(value)
            elif not _int_bits_ok(value):
                _fail(field_name, 'int')
            if value < 1:
                _fail(field_name, '>= 1 的 int')
            normalized[field_name] = value
        elif field_name in ('SCHEDULE_JITTER_ENABLED', 'REQUEST_JITTER_ENABLED'):
            if type(value) is not bool:
                _fail(field_name, 'bool')
            normalized[field_name] = value
        elif field_name in ('SCHEDULE_JITTER_RATIO', 'SCHEDULE_JITTER_MAX_SECONDS',
                            'REQUEST_DELAY_MIN_SECONDS', 'REQUEST_DELAY_MAX_SECONDS'):
            bounds = {'SCHEDULE_JITTER_RATIO': (0, 0.25),
                      'SCHEDULE_JITTER_MAX_SECONDS': (0, 3600),
                      'REQUEST_DELAY_MIN_SECONDS': (0.3, 60),
                      'REQUEST_DELAY_MAX_SECONDS': (0.3, 60)}
            if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
                _fail(field_name, '有限的 int/float')
            try:
                number = Decimal(str(value))
                low, high = (Decimal(str(x)) for x in bounds[field_name])
                valid = number.is_finite() and low <= number <= high
            except Exception:
                valid = False
            if not valid:
                _fail(field_name, '範圍內的有限數字')
            normalized[field_name] = float(number)
        elif field_name == 'REQUEST_DELAY_SECONDS':
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float, Decimal))):
                _fail(field_name, 'int/float')
            if isinstance(value, Decimal):
                # Decimal 精確分支：負號由 as_tuple 有效係數判定
                # （-1e-400 的 float 會下溢為 -0.0 並誤判非負）；
                # float(plain) 僅作溢位閘並保留帶號零（-0.0）。
                (plain, _canonical_failed, _sign,
                 _eff_digits, _eff_exp) = _decimal_exact_parts(value)
                if _canonical_failed:
                    _fail(field_name, 'int/float')
                if plain is None:
                    _fail(field_name, '有限的 int/float')
                if _sign == 1 and _eff_digits:
                    _fail(field_name, '>= 0 的 int/float')
                _float_failed = False
                _float_value = None
                try:
                    _float_value = float(plain)
                except (OverflowError, ValueError, ArithmeticError):
                    _float_failed = True
                if _float_failed or not math.isfinite(_float_value):
                    _fail(field_name, '有限的 int/float')
                normalized[field_name] = _float_value
                continue
            # 先正規化為原生 int/float（理由同 TARGET_PRICE），
            # 再做 bit_length 上限與 float 轉換；canonicalize 任意例外
            # 以旗標收斂，_fail 置於 except 區塊之外
            _canonical_failed = False
            try:
                value = int(value) if isinstance(value, int) else float(value)
            except Exception:
                _canonical_failed = True
            if _canonical_failed:
                _fail(field_name, 'int/float')
            if isinstance(value, int) and not _int_bits_ok(value):
                _fail(field_name, '有限的 int/float')
            delay = None
            try:
                delay = float(value)
            except (OverflowError, ValueError):
                delay = None
            # _fail 置於 except 區塊之外，避免失敗例外攜帶 __context__
            if delay is None:
                _fail(field_name, '有限的 int/float')
            if not math.isfinite(delay):
                _fail(field_name, '有限的 int/float')
            if delay < 0:
                _fail(field_name, '>= 0 的 int/float')
            normalized[field_name] = delay
        elif field_name == 'RESOURCE_TYPES':
            if not isinstance(value, (list, tuple)):
                _fail(field_name, 'list/tuple 元素為 str')
            if any(not isinstance(item, str) for item in value):
                _fail(field_name, 'list/tuple 元素為 str')
            if any(_has_lone_surrogate(item) for item in value):
                _fail(field_name, '不含孤立代理字元的 str 元素')
            normalized[field_name] = tuple(value)
        else:  # pragma: no cover - SETTINGS_FIELDS 已全部分類
            normalized[field_name] = value
    if normalized['REQUEST_DELAY_MIN_SECONDS'] > normalized['REQUEST_DELAY_MAX_SECONDS']:
        _fail('REQUEST_DELAY_MIN_SECONDS', '<= REQUEST_DELAY_MAX_SECONDS')
    return normalized


@dataclass(frozen=True, kw_only=True)
class Settings:
    """一份已載入的設定快照，欄位與 ``config.py.template`` 一一對應。

    請透過 ``load_settings`` 取得（直接建構會執行同一型別檢查）。
    未提供的欄位為預設值（見 ``_DEFAULTS`` 對照：管道憑證字串預設
    空字串、``TARGET_PRICE``／``START_DATE``／``END_DATE`` 預設
    ``None`` 表示未設定、``FROM_CITY``／``TO_CITY`` 預設
    ``'SPK'``／``'TPE'``、``SCHEDULE_INTERVAL_MINUTES`` 預設 ``60``、
    ``RESOURCE_TYPES`` 預設 ``('Ct', 'EzTravel')``、
    ``REQUEST_DELAY_SECONDS`` 預設 ``0.7``；隨機排程預設關閉、比例 0.025、上限 120 秒；隨機請求延遲預設關閉、範圍 0.7～1.2 秒）。``source`` 為來源標記
    ``'json'`` 或 ``'py'``；``skipped_fields`` 為來源為 ``config.py``
    時因非字面量指派、或阻擋掃描命中（區塊內指派／except 綁定／import
    alias／Subscript 常數鍵／walrus／``del`` 等，見 ``load_settings``
    與 ``_scan_module_level``）而被跳過的已知欄位名 tuple（去重保序；
    JSON 來源強制清空——即使建構時傳入非空，``__post_init__`` 亦清空）。
    模組層不透明呼叫或星號匯入若指不出受影響欄位，load 不併入本欄位
    而直接 raise ``SettingsError``（設計選擇，見 ``load_settings``）。
    直接建構時傳入 ``Decimal`` 的數值欄位以 Decimal 精確驗證後
    正規化為原生 ``int``／``float``（Decimal 僅為暫態邊界型別，儲存
    快照不保留之）；直接傳入的 ``float`` 維持 binary float 語意，
    此非對稱為刻意設計。

    秘密欄位（``LINE_CHANNEL_ACCESS_TOKEN``／``LINE_USER_ID``／
    ``GMAIL_USER``／``GMAIL_PASSWORD``／``TO_EMAIL``／
    ``TELEGRAM_BOT_TOKEN``／``TELEGRAM_CHAT_ID``）以
    ``field(..., repr=False)`` 宣告，``repr()``／``str()`` 不回顯其值；
    注意 ``dataclasses.asdict()`` 為顯式取值回傳值，仍含欄位值屬
    正常語意，本次僅修 repr 面、不改 asdict 行為。
    """

    LINE_CHANNEL_ACCESS_TOKEN: str = field(default='', repr=False)
    LINE_USER_ID: str = field(default='', repr=False)
    GMAIL_USER: str = field(default='', repr=False)
    GMAIL_PASSWORD: str = field(default='', repr=False)
    TO_EMAIL: str = field(default='', repr=False)
    TARGET_PRICE: int | float | None = None
    START_DATE: str | None = None
    END_DATE: str | None = None
    FROM_CITY: str = 'SPK'
    TO_CITY: str = 'TPE'
    SCHEDULE_INTERVAL_MINUTES: int = 60
    SCHEDULE_JITTER_ENABLED: bool = False
    SCHEDULE_JITTER_RATIO: float = 0.025
    SCHEDULE_JITTER_MAX_SECONDS: float = 120
    RESOURCE_TYPES: tuple[str, ...] = ('Ct', 'EzTravel')
    REQUEST_DELAY_SECONDS: float = 0.7
    REQUEST_JITTER_ENABLED: bool = False
    REQUEST_DELAY_MIN_SECONDS: float = 0.7
    REQUEST_DELAY_MAX_SECONDS: float = 1.2
    TELEGRAM_BOT_TOKEN: str = field(default='', repr=False)
    TELEGRAM_CHAT_ID: str = field(default='', repr=False)
    source: str
    skipped_fields: tuple = ()

    def __post_init__(self):
        if self.source not in ('json', 'py'):
            raise SettingsError('source 必須為 json 或 py')
        if (not isinstance(self.skipped_fields, (list, tuple))
                or any(not isinstance(name, str) or name not in _KNOWN_FIELD_SET
                       for name in self.skipped_fields)):
            raise SettingsError('skipped_fields 必須為已知欄位名 tuple')
        if self.source == 'json':
            unique_skipped = ()
        else:
            unique_skipped = tuple(dict.fromkeys(self.skipped_fields))
        object.__setattr__(self, 'skipped_fields', unique_skipped)
        normalized = _validate_and_normalize(
            {name: getattr(self, name) for name in SETTINGS_FIELDS})
        for field_name, value in normalized.items():
            object.__setattr__(self, field_name, value)


class _DuplicateJsonKey(ValueError):
    pass


def _object_without_duplicates(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJsonKey
        obj[key] = value
    return obj


def _bounded_json_int(text):
    # 與 host sys.get_int_max_str_digits 無關的固定上限（4300 位）：
    # 超限以 ValueError 拒絕，由 _load_json_raw 泛化為解析失敗，
    # 不回顯數字內容。以 ≤9 位分段轉換（value*10**len(chunk)+
    # int(chunk)）避免整段 int(text) 受 host 數字上限影響，
    # 9 位小段的 int() 轉換恆低於任何合法 host 下限。
    negative = text.startswith('-')
    digits = text[1:] if negative else text
    if len(digits) > 4300:
        raise ValueError('integer digit limit exceeded')
    value = 0
    for start in range(0, len(digits), 9):
        chunk = digits[start:start + 9]
        value = value * (10 ** len(chunk)) + int(chunk)
    return -value if negative else value


def _bounded_parse_float(text):
    # 與 host 無關的 JSON float 精確解析：token 已由 JSON 文法驗證。
    # 有效位數（排除符號與小數點）>4300 或指數（剝除符號與前導零）
    # 位數 >18 時以 ValueError 拒絕，由 _load_json_raw 泛化為解析
    # 失敗；其餘以 Decimal(text) 精確保留（不做 finite 檢查——
    # 溢位／下溢的有限性判定留待欄位層，見 _validate_and_normalize）。
    mantissa_text = text
    exponent_text = None
    for index, char in enumerate(text):
        if char in 'eE':
            mantissa_text = text[:index]
            exponent_text = text[index + 1:]
            break
    mantissa_digits = mantissa_text.lstrip('-').replace('.', '')
    if len(mantissa_digits) > 4300:
        raise ValueError('float digit limit exceeded')
    if exponent_text is not None:
        exponent_digits = exponent_text.lstrip('+-').lstrip('0')
        if len(exponent_digits) > 18:
            raise ValueError('float exponent limit exceeded')
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError('invalid float') from None


def _reject_json_constant(value):
    raise SettingsError('config.json 含非標準 JSON 常數')


def load_private_json(path, expected_version):
    """只載入已確認權限的 JSON 快照，連同解析期間的檔案替換亦拒絕。"""
    if expected_version is None:
        raise SettingsError('config.json 無法確認版本')
    raw = _load_json_raw(path, expected_version=expected_version)
    # CLI JSON distinguishes an omitted optional field from an explicit null.
    # Keep the generic Settings normalization compatible with migration.
    for key, value in raw.items():
        if value is None:
            raise SettingsError(f'config.json {key} 不可為 null')
    settings = Settings(**raw, source='json')
    # Validate runnable CLI settings here, before caching or starting a scheduler.
    # Generic settings readers still support incomplete templates for migration.
    for key in ('START_DATE', 'END_DATE', 'FROM_CITY', 'TO_CITY', 'TARGET_PRICE'):
        if key not in raw:
            raise SettingsError(f'config.json 缺少必要欄位 {key}')
    for key in ('START_DATE', 'END_DATE'):
        value = getattr(settings, key)
        try:
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                raise ValueError
            date.fromisoformat(value)
        except (TypeError, ValueError):
            raise SettingsError(f'config.json {key} 須為有效的 YYYY-MM-DD') from None
    if settings.START_DATE > settings.END_DATE:
        raise SettingsError('config.json START_DATE 不可晚於 END_DATE')
    if not settings.TARGET_PRICE or settings.TARGET_PRICE <= 0:
        raise SettingsError('config.json TARGET_PRICE 必須大於零')
    for key in ('FROM_CITY', 'TO_CITY'):
        if not re.fullmatch(r'[A-Z]{3,4}', getattr(settings, key)):
            raise SettingsError(f'config.json {key} 須為 3 至 4 個大寫英文字母')
    if settings.FROM_CITY == settings.TO_CITY:
        raise SettingsError('config.json FROM_CITY 和 TO_CITY 須不同')
    sources = settings.RESOURCE_TYPES
    if (not sources or len(set(sources)) != len(sources)
            or any(name not in ('Ct', 'EzTravel') for name in sources)):
        raise SettingsError('config.json RESOURCE_TYPES 須為非空、不重複的 Ct 或 EzTravel 清單')
    if private_json_version(path) != expected_version:
        raise SettingsError('config.json 讀取期間已變更')
    return settings


def _load_json_raw(path, *, expected_version=None):
    text = _read_config_text(path, 'config.json', expected_version=expected_version)
    try:
        data = json.loads(
            text,
            object_pairs_hook=_object_without_duplicates,
            parse_constant=_reject_json_constant,
            parse_int=_bounded_json_int,
            parse_float=_bounded_parse_float,
        )
    except _DuplicateJsonKey:
        # 不回顯鍵名：鍵可能是誤貼的憑證，回顯即洩漏入日誌
        raise SettingsError('config.json 含重複鍵') from None
    except SettingsError:
        raise
    except json.JSONDecodeError as exc:
        # 只列行欄位置（來自解析器位置資訊），不回顯檔案內容
        raise SettingsError(
            f'config.json 解析失敗（行 {exc.lineno}、欄 {exc.colno}）') from None
    except RecursionError:
        raise SettingsError('config.json 解析失敗') from None
    except MemoryError:
        raise SettingsError('config.json 解析失敗') from None
    except ValueError:
        raise SettingsError('config.json 解析失敗') from None
    if not isinstance(data, dict):
        raise SettingsError('config.json 根必須為 JSON object')
    unknown = set(data) - _KNOWN_FIELD_SET
    if unknown:
        # 只回報件數，不列鍵名（同重複鍵理由：鍵名可能為憑證且長度無界）
        raise SettingsError(f'config.json 含未知鍵（{len(unknown)} 件）')
    return data


def _parse_config_py(py_path):
    try:
        path = Path(py_path)
    except TypeError:
        raise SettingsError('config.py 無法讀取') from None
    raw = _read_config_bytes(path, 'config.py')
    # PEP 263 編碼宣告閘（於原始位元組上判定）：拒絕非 UTF-8 的 coding
    # 宣告，避免與原生 import 以宣稱編碼解碼時語意分歧（例如 latin-1
    # 宣告下 UTF-8 位元組在原生 import 為不同字串）。必須在未解碼的
    # 原始位元組上呼叫 tokenize.detect_encoding：先以 utf-8-sig 解碼
    # 再重新編碼會遺失 BOM 資訊，使 BOM + 非 utf-8-sig 宣告（如
    # cp65001／UTF8／utf8）被誤接受，而原生 compile(bytes) 對此組合
    # 以「encoding problem ... with BOM」拒絕。原始位元組判定下：
    # BOM + utf-8 宣告 detect 回傳 'utf-8-sig'、BOM + utf-8-sig 宣告
    # 亦回傳 'utf-8-sig'、BOM 無宣告回傳 'utf-8-sig'（皆接受）；
    # BOM + 其他宣告 detect 抛 SyntaxError（接受集外）而拒絕。
    # 無 BOM 時 utf8／UTF8／cp65001 canonical 皆為 utf-8 而接受；
    # ascii 宣告 canonical 為 ascii 而 fail-closed 拒絕（刻意 pin）。
    # 以宣告編碼解碼原文本體不在本閘範圍：無宣告的真 latin-1 位元組
    # 仍於下方以 utf-8-sig 解碼階段以「無法讀取」拒絕；帶 latin-1
    # 宣告者則於此閘以宣告訊息拒絕（canonical 不在接受集）。
    # detect_encoding 對未知編碼抛 SyntaxError，對應亦拒絕（不回顯
    # 編碼名）。SettingsError 為 ValueError 子類別，故本閘須在下方
    # parse try 之前獨立處理（raise 置於 except 區塊之外，不攜帶
    # __context__）。
    # 例外：detect_encoding 內部 check() 亦對前兩行無法以宣稱／預設
    # 編碼解碼者抛 SyntaxError('invalid or missing encoding
    # declaration'，BytesIO 無檔名時訊息恰為此字串)——此為位元組不可
    # 解碼的讀取失敗而非宣告問題：原始位元組確實無法以 utf-8-sig
    # 解碼時延至下方解碼階段泛化為「無法讀取」（保留既有 pin），可
    # 解碼時則宣告本身有問題（如 utf-16 宣告）而以宣告訊息拒絕。
    # 原文含 NUL 位元組時 detect_encoding 同樣抛 SyntaxError
    # （與未知編碼同型不可分），跳過本閘交由下方 parse 路徑泛化為
    # 「解析失敗」（R2 既有 pin：NUL 訊息 generic、無行號）。
    if b'\x00' not in raw:
        cookie_rejected = False
        undecodable_deferred = False
        canonical = None
        try:
            detected, _ = tokenize.detect_encoding(
                io.BytesIO(raw).readline)
            canonical = codecs.lookup(detected).name if detected else 'utf-8'
        except (SyntaxError, LookupError, UnicodeEncodeError) as gate_exc:
            if (isinstance(gate_exc, SyntaxError)
                    and str(gate_exc).startswith(
                        'invalid or missing encoding declaration')):
                try:
                    raw.decode('utf-8-sig')
                except (UnicodeDecodeError, MemoryError):
                    undecodable_deferred = True
                else:
                    cookie_rejected = True
            else:
                cookie_rejected = True
        if cookie_rejected:
            raise SettingsError(
                'config.py 含非 UTF-8 編碼宣告，拒絕載入') from None
        if not undecodable_deferred and canonical not in {'utf-8', 'utf-8-sig'}:
            raise SettingsError(
                'config.py 含非 UTF-8 編碼宣告，拒絕載入') from None
    try:
        text = raw.decode('utf-8-sig')
    except (UnicodeDecodeError, MemoryError):
        raise SettingsError('config.py 無法讀取') from None
    try:
        # 有效性檢查：ast.parse 接受模組層 return／break／yield 等原生
        # import 會拒絕的形式，須以 compile 把關方與原生 import 一致；
        # 僅檢查、丟棄編譯結果，絕不執行。兩階段皆可能發出警告
        # （parse 階段無效逸出如 ``\d``：Python <3.12 為
        # DeprecationWarning、3.12+ 為 SyntaxWarning，會顯示該行原始
        # 內容；compile 階段如 ``x is 1`` 為 SyntaxWarning），兩類別
        # 皆須同一 scope 抑制，使靜默與否不隨版本／外層 filter 改變，
        # 不外洩至呼叫端。
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', SyntaxWarning)
            warnings.simplefilter('ignore', DeprecationWarning)
            tree = ast.parse(text)
            compile(tree, '<config>', 'exec')
        return tree
    except SyntaxError as exc:
        # 不回顯 exc.text（可能含該行原始內容），只列行號；無行號時
        # （如 NUL 位元組）退回通用訊息，避免 '（行 None）'
        if exc.lineno is None:
            raise SettingsError('config.py 解析失敗') from None
        raise SettingsError(f'config.py 解析失敗（行 {exc.lineno}）') from None
    except (RecursionError, MemoryError, ValueError):
        raise SettingsError('config.py 解析失敗') from None


def _extract_literals_from_tree(tree):
    values = {}
    skipped = []

    def _mark_skipped(name):
        values.pop(name, None)
        if name not in skipped:
            skipped.append(name)

    def _unmark(name):
        if name in skipped:
            skipped.remove(name)

    for node in tree.body:
        if isinstance(node, ast.AugAssign):
            # 合法 AugAssign 目標形式（Name／Subscript／Attribute；
            # Tuple／List 為 ast.parse 語法錯誤）：generic walk 保留，
            # 子樹中任一已知欄位 Name 視為跳過（鏡射下方非 Name 指派分支）
            for sub in ast.walk(node.target):
                if isinstance(sub, ast.Name) and sub.id in _KNOWN_FIELD_SET:
                    _mark_skipped(sub.id)
            continue
        if isinstance(node, ast.Assign):
            targets = node.targets
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value_node = node.value
        else:
            continue
        if any(not isinstance(target, ast.Name) for target in targets):
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name) and sub.id in _KNOWN_FIELD_SET:
                        _mark_skipped(sub.id)
            continue
        try:
            value = ast.literal_eval(value_node)
        except Exception:
            for target in targets:
                if target.id in _KNOWN_FIELD_SET:
                    _mark_skipped(target.id)
            continue
        for target in targets:
            if target.id in _KNOWN_FIELD_SET:
                values[target.id] = value
                _unmark(target.id)
    return values, tuple(skipped)


def extract_config_literals(py_path):
    """以 AST 萃取 ``config.py`` 頂層字面量指派，絕不執行原檔。

    只看模組頂層的 ``Assign``／帶值 ``AnnAssign``（與合法目標形式
    ``AugAssign``：Name／Subscript／Attribute 子樹中的已知欄位名
    一律視為跳過；Tuple／List 增強指派目標為 ``ast.parse`` 語法錯誤，
    generic walk 僅作縱深保留）：值可由 ``ast.literal_eval`` 求得者收錄
    （同名多次指派以最後一次為準，模擬執行順序）；非字面量值的已知
    欄位指派跳過並記入 ``skipped_fields``（後續若有字面量指派覆蓋則
    移出、反之亦然）；tuple 解包等無法對應的目標形式，其中的已知
    欄位名視為跳過。
    非指派陳述（import、函式呼叫、迴圈等）一律忽略、不執行。
    未知欄位名的指派不收錄、不計入跳過。回傳 ``(values, skipped)``。
    （``load_settings`` 另行併入阻擋掃描命中的欄位至 ``skipped_fields``，
    見 ``_scan_module_level``；本函式僅回頂層字面量萃取結果。）
    """
    return _extract_literals_from_tree(_parse_config_py(py_path))


def scan_config_literals(py_path):
    """解析 ``config.py``，萃取頂層字面量並執行模組層阻擋掃描。

    回傳 ``(literals, skipped, blocked, opaque_unresolved)``，供 CLI
    等需在條件式／就地修改／不透明呼叫出現時 fail-closed 的呼叫端使用。
    """
    tree = _parse_config_py(py_path)
    literals, skipped = _extract_literals_from_tree(tree)
    try:
        blocked, opaque_unresolved = _scan_module_level(tree)
    except RecursionError:
        raise SettingsError('config.py 結構過深，拒絕載入') from None
    return literals, skipped, blocked, opaque_unresolved


_OPAQUE_CALL_NAMES = frozenset({
    'exec', 'eval', 'compile', 'globals', 'locals', 'vars', 'setattr'})

# Subscript 常數鍵僅在 base 鏈含此類 dict 提供呼叫（裸名或 builtins.*）
# 或 __dict__ 屬性／名稱時才視為模組綁定，見 _add_subscript_keys。
_DICT_PROVIDER_CALL_NAMES = frozenset({'globals', 'locals', 'vars'})

# 已知欄位上的 mutating 方法呼叫會就地改寫欄位值，頂層字面量萃取
# 無法還原，見 _scan_module_level 的 mutating 呼叫分支；非 mutating
# 讀取方法（如 len／join／count／copy）不在此集合。
_MUTATING_METHODS = frozenset({
    'append', 'extend', 'insert', 'remove', 'pop', 'clear', 'sort',
    'reverse', 'update', 'add', 'discard', 'setdefault', 'popitem',
    '__setitem__', '__delitem__', '__iadd__', '__imul__', '__ior__',
})

# 回傳別名追蹤（E4）的純讀取 allowlist：裸名呼叫回傳新值／純量者不
# 追蹤為欄位別名；屬性形式僅 ``copy``（回傳複本）在 _track_name 判定。
_PURE_RETURN_CALL_NAMES = frozenset({
    'len', 'list', 'tuple', 'set', 'dict', 'str', 'int', 'float', 'bool',
    'sorted', 'reversed', 'min', 'max', 'sum', 'any', 'all', 'abs', 'repr',
    'print',
})


def _scan_module_level(tree):
    """掃描模組層阻擋指派，回傳 ``(blocked_fields, opaque_unresolved)``。

    ``blocked_fields`` 為保序去重的已知欄位名 tuple，涵蓋：模組層
    ``If``／``Try``／``For``／``While``／``With``／``Match``（含 async
    版與 ``TryStar``）區塊內的已知欄位指派（無值的純標註
    ``AnnAssign`` 除外，含 ``if TYPE_CHECKING:`` 區塊內）、
    ``For``／``With`` 綁定目標、match 模式捕獲綁定、
    ``ExceptHandler.name``、``Import``／``ImportFrom`` 的
    ``alias.asname``（無 asname 時簡單綁定名；dotted ``import`` 另綁
    頂層名，如 ``import FIELD.sub`` 綁定 ``FIELD``）、已知欄位上的
    mutating 方法呼叫（receiver 根名為已知欄位，含未綁定形式
    ``list.append(FIELD, ...)``／``set``／``dict`` 與
    ``builtins.list.append(FIELD, ...)`` 等 ``builtins.*`` 形式；見
    ``_MUTATING_METHODS``）、``def``／``async def``／``class`` 定義與
    ``type FIELD = ...``（``TypeAlias``）的名稱重綁、Subscript 常數鍵目標
    （僅 base 鏈含 ``globals()``／``locals()``／``vars()`` 呼叫、
    ``__dict__`` 屬性／名稱或 ``getattr(_, '__dict__')`` 呼叫時，見
    下方收窄說明，任意指派形式）、模組層任意
    位置的 walrus（``NamedExpr``，含 match subject／guard）、
    ``Delete``（``del``），以及不透明呼叫中以常數／名稱論證得出受影響
    的已知欄位——這些形式無法由頂層字面量萃取忠實還原。函式／
    lambda 本體內的同名指派為局部名稱，整體忽略、不下探；但其
    decorator、參數 defaults／kw_defaults 與標註、以及 ``ClassDef``
    的 bases／keywords 在定義時於模組作用域求值，其中出現同樣阻擋。
    類別本體在類別建立時執行，其可執行的 mutating／不透明／別名
    命中照常掃描，但其中的純名稱綁定僅屬類別命名空間，不重綁
    模組層欄位（本體內經 ``global`` 宣告改綁模組層同名者除外，
    宣告以本類別為單位 static 收集、不下探巢狀定義；方法本體仍
    不下探，方法 defaults 除外）：本體走訪
    以 undo log 記錄追蹤狀態變動、結束逆放還原（屬性儲存本身為
    持續副作用不入 log，見下方狀態註解），同類別內循序別名＋
    改寫仍在快照窗口內命中，類別本體不得污染模組層後續陳述的
    別名狀態。例外：本體內經 ``global`` 宣告的名稱（含非已知欄位
    的別名名稱）為真實模組綁定，本體結束時的追蹤狀態於還原後
    依宣告名逐一重套（無條目者清除還原後的過期條目、``root_rep``
    無條目者回復隱式名稱 token），巢狀類別的宣告並傳遞至外層
    類別的保全集；純類別局部別名（無 ``global`` 宣告）仍隨快照
    還原丟棄。本體內無條件的同名類別局部綁定（``global`` 宣告
    者除外）循序形成影子：其後同名已知欄位的名稱型阻擋（mutating
    receiver／subscript／attribute 儲存／AugAssign）於同一類別
    本體（含其方法標頭）內抑制，條件式綁定不形成影子、別名名稱
    （追蹤於 ``field_alias`` 者）不抑制、巢狀類別以空影子集替換
    外層影子。

    順序別名追蹤：依走訪／執行順序追蹤欄位別名（``_r = FIELD``、
    別名鏈）、模組 dict 提供者別名（``__dict__``／``globals()`` 等
    及其 ``update`` 等方法改寫）、不透明 callable 別名與 builtins
    模組別名。無條件重綁至非別名值即停止追蹤（``def``／``class``／
    ``type`` 於標頭求值後 untrack）；``for``／``with`` 目標為
    may-bind 絕不 untrack，僅依字面量 iter 元素／context 子樹的
    已知／別名名 may-add 欄位別名；條件式重綁僅 MAY-ADD（欄位別名
    取聯集、其餘集合只加不減，絕不移除既有追蹤、不加本地影子，
    條件式 ``def`` 亦不解除既有影子），match 捕獲／``except``
    綁定在區塊走訪下同屬 may-only 不移除（fail-closed）。等長無
    ``Starred`` 的 Tuple／List 解包逐對遞迴追蹤（巢狀亦同）；單一
    ``Starred`` 解包長度足夠時 prefix／suffix 逐對對齊、Starred
    目標無條件 untrack（條件式保留），arity 不符／過短／非字面量
    右值絕不 untrack 僅保留原追蹤。模組層本地函式呼叫則依本體
    路徑敏感分析污點：caller-bound 為 may-alias 集合沿本體線程，
    分支（If／Try／For／While／With／Match／comprehension 等）各
    以複本走訪後聯集合併，累計器全路徑累積；參數經 Assign／帶值
    AnnAssign／Delete／walrus／巢狀 def／class 名稱重綁後僅於該
    路徑離開集合（identity ``x = x`` 不離開），AugAssign／mutating
    呼叫／Subscript-Attribute 目標僅於參數仍在當路徑集合時計入；
    ``global`` 已知欄位僅於本體實際寫入（Assign／帶值 AnnAssign／
    AugAssign／walrus 名稱目標，以及 for／with／except／match
    捕獲綁定名）時污點化，直接就地改寫已知欄位不論 ``global``
    宣告照計（本體含收窄不透明呼叫時視為未解析）。模組層另追蹤
    lambda 別名與本地類別實例別名（``_f = lambda ...``、``_c = C()``，
    名稱複製與條件式 may-add 依循同一線程語意並納入類別本體快照），
    呼叫端依與本地函式相同的參數對映套用污點（函式／lambda 的
    ``*args``／``**kwargs`` 鬆散阻擋、類別方法排除首參）；``IfExp``／
    ``BoolOp`` 右值 may-alias、索引字面量容器提取（``[FIELD][0]``、
    ``{'k': FIELD}['k']``）的 mutating receiver、屬性儲存
    （``_o.x = FIELD`` 後 ``_o.x`` 為 receiver）與未知呼叫回傳別名
    （``_r = unknown(FIELD)``，純讀取 allowlist 與本地可呼叫物件
    除外）皆追蹤。殘餘風險（包括但不限於）：未知／匯入函式引數
    是否就地改寫、遞移 helper 呼叫（helper 內再呼叫他函式傳入參
    數、以呼叫端物件回傳的遞移別名）、helper 本體內的別名
    （``y = x`` 後改寫 ``y``）、helper／lambda 參數預設值捕獲的
    欄位（呼叫端未傳入參數時，如 ``def _m(x=FIELD)`` 後 ``_m()``）、
    變數來源的 tuple／dict 解包、``for``／``with`` 迭代與
    comprehension 來源、helper 內的巢狀函式呼叫、星號目標清單的
    元素存取（``_rest[0].append(...)``）、非字面量 ``**`` dict 解
    包的身分、``getattr(FIELD, 'append')`` 動態分派，以及經容器
    變數取得的函式呼叫，皆未完全追蹤。效能前沿：備援根增刪／屬
    性儲存與查閱交錯時，每次查閱須重算備援聯集（快取失效前沿），
    成本隨備援集大小成長。

    不透明呼叫（``exec``／``eval``／``compile``／``globals``／
    ``locals``／``vars``／``setattr``，模組作用域內出現即掃描）採
    收窄比對：僅裸名稱呼叫（func 為 ``Name`` 且 id 在不透明集合）
    計入；``Attribute`` 呼叫僅當 receiver 為裸名 ``builtins``／
    ``__builtins__`` 或追蹤中的 builtins 別名才計入（如
    ``builtins.eval``），另含不透明別名呼叫、``__builtins__['eval']``
    等常數鍵 subscript 與 ``getattr(builtins, 'eval')`` 等取用形式；
    ``re.compile``／``obj.eval`` 等自訂物件方法皆放行。若呼叫
    子樹的常數字串或名稱可指出已知欄位，併入
    ``blocked_fields``；若指不出（``opaque_unresolved=True``），呼叫端
    （convert／load）須直接拒絕——見 ``load_settings`` 的設計選擇
    說明。星號匯入（``ImportFrom`` 且 ``alias.name == '*'``）無法
    指名綁定，同樣視為未指名不透明（``opaque_unresolved=True``）。
    """
    blocked = []
    opaque_unresolved = []
    # 順序追蹤狀態（traversal／執行順序；無條件重綁至非別名值即
    # untrack，條件式重綁 may-add only，類別本體走訪以 undo log
    # 快照還原）：field_alias 名稱→其所別名之已知欄位（同一可變
    # 物件）、dict_alias 綁定至模組 dict 提供者、opaque_alias 綁定
    # 至不透明可呼叫物件、builtins_alias 綁定至 builtins 模組、
    # func_alias 別名→原本地函式名集合、func_agg 名稱→其增量聚合
    # 資訊（與 lambda_agg 平行，隨 func_alias 變動經 _t_set 維護）、
    # lambda_alias 名稱→其所綁定的 Lambda 節點清單、lambda_agg
    # 名稱→清單的增量聚合資訊、instance_alias 名稱→本地類別名
    # 集合、instance_agg 名稱→(方法名, 是否類別名 receiver)→聚合
    # 資訊（隨 instance_alias 變動增量維護，變數 receiver 呼叫端
    # O(1) 讀取）。物件 token 模型：root_rep 名稱→物件 token（未
    # 指名者隱式以名稱本身為 token，#counter 新鮮 token 之 # 不
    # 可能出現在識別字中；名稱複製僅 O(1) 轉指來源 token，複製
    # 時即解析、轉移由建構保證，無 rep 鏈追蹤／壓縮；無條件
    # _untrack 重綁指派新鮮 token，舊 token 條目持續存在並可由仍
    # 指向該 token 的他名讀取；條件式複製至已追蹤目標僅 may-add
    # fallback_roots 備援 token 集，不複製屬性條目、無 changelog，
    # 讀取聯集主 token 與備援 tokens）。
    # attr_alias (token, 屬性)→該屬性儲存的已知欄位（attr_by_root
    # 為其 token→屬性集索引，供已追蹤判定與刪除）原則上不入 undo
    # log／快照：屬性儲存／del 刪除為持續副作用，類別本體內亦然
    # （類別局部根之後過度阻擋為 fail-closed 可接受方向）；類別
    # 窗口內名稱重綁僅經 _t_set 換 token、還原時回復舊 token，舊
    # 條目全程不受影響，無 purge 還原需求。屬性儲存欄位非空時
    # 寫入主 token ∪ 備援 tokens 各條目（經備援名儲存者，其備
    # 援物件的他名讀取亦可見）；無欄位（無條件式）僅清除主
    # token 條目。名稱複製繼承來源備援集（無條件重置複本、條
    # 件式聯集來源主 token 與備援集），讀取聯集不漏視經複製
    # 傳遞的備援儲存。
    field_alias = {}
    dict_alias = set()
    opaque_alias = set()
    builtins_alias = set()
    func_alias = {}
    func_agg = {}
    lambda_alias = {}
    lambda_seen = {}
    lambda_agg = {}
    instance_alias = {}
    instance_agg = {}
    root_rep = {}
    fallback_roots = {}
    attr_alias = {}
    attr_by_root = {}
    # 備援查閱版本化快取（效能）：_fb_version 名稱→fallback_roots
    # 版本、_attr_version 屬性名→attr_alias 版本，皆單調遞增且不入
    # undo log（快照還原不回復）；_fallback_cache 鍵含兩版本，
    # 任一相關狀態變更（備援集增刪／重置、屬性儲存／刪除）皆 bump
    # 對應版本使舊鍵不再命中。窗口內 bump 過的名稱記入各層
    # _fb_dirty_stack，快照還原後再 bump 一次：還原後版本與窗口
    # 內版本必不同，窗口快取永不命中還原後狀態（詳 _bump_fb）。
    _fb_version = {}
    _attr_version = {}
    _fallback_cache = {}
    _fb_dirty_stack = []
    _token_counter = [0]
    local_funcs = {}
    local_classes = {}
    local_shadowed = set()
    _undo_stack = []
    # 類別 global 宣告的詞彙棧：每層為最內層類別本體 static 收集
    # 而得的已知欄位宣告集（巢狀類別替換棧頂而非聯集，見下方
    # _collect_class_globals 與 ClassDef 分支）。全名宣告棧為同
    # 層未過濾的宣告集（影子登記排除 global 名稱用，含非欄位名）；
    # 保全棧每層初值同全名集，巢狀類別的保全名於其重套後傳遞
    # 併入外層（見 ClassDef 分支的 capture／apply）。
    # 類別局部影子棧：每層為目前類別本體已無條件綁定、且未經
    # global 宣告的名稱集（循序登記，巢狀類別以空集替換入棧）。
    _class_global_stack = []
    _class_global_all_stack = []
    _class_preserve_stack = []
    _class_shadow_stack = []
    # comprehension 非最外層 iter 部分於自身作用域求值，類別命名
    # 影子不可見（深度 >0 時 _is_class_shadowed 恆假）。
    _shadow_block_depth = [0]

    def _current_class_globals():
        return _class_global_stack[-1] if _class_global_stack \
            else frozenset()

    def _current_class_all_globals():
        return _class_global_all_stack[-1] \
            if _class_global_all_stack else frozenset()

    def _is_class_shadowed(name):
        return bool(_class_shadow_stack and not _shadow_block_depth[0]
                    and name in _class_shadow_stack[-1])

    def _register_class_shadow(name):
        if (_class_shadow_stack
                and name not in _current_class_all_globals()):
            _class_shadow_stack[-1].add(name)

    def _unregister_class_shadow(name):
        if _class_shadow_stack:
            _class_shadow_stack[-1].discard(name)

    def _collect_class_globals(class_node):
        # Python 作用域為每個 code block 靜態決定：迭代下探本體
        # 所有子節點，但不下探巢狀函式／lambda／類別子樹（其 global
        # 宣告僅屬該子樹作用域），遇 Global 收集，回傳
        # (已知欄位宣告集, 全部宣告集)：前者供既有欄位綁定判定，
        # 後者供快照還原後保全非欄位 global 別名與影子排除。
        names = set()
        stack = list(class_node.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(node, ast.Global):
                names.update(node.names)
            stack.extend(ast.iter_child_nodes(node))
        return (frozenset(names & _KNOWN_FIELD_SET), frozenset(names))

    def _begin_snapshot():
        _undo_stack.append([])
        _fb_dirty_stack.append(set())

    def _restore_snapshot():
        _inv_log = _undo_stack.pop()
        _fb_dirty = _fb_dirty_stack.pop()
        for _inverse in reversed(_inv_log):
            _inverse()
        # 窗口內備援集曾變更的名稱：還原後再 bump 一次版本，使
        # 窗口內以當時版本計算的 _fallback_cache 條目對還原後
        # 版本永不命中（還原後 fallback_roots 經 undo 回復，
        # 內容與窗口內不同）；未 bump 過的名稱狀態還原前後
        # 恆等，沿用快取條目仍正確。attr 版本不需還原 bump：
        # attr_alias 儲存／刪除為持續副作用、不入 undo log，
        # 窗口內的 attr bump 於還原後仍使窗口鍵失效，而窗口
        # 內計算的聯集亦含該等持續條目，對還原後鍵若再命中
        # 亦同值。
        for _dirty_name in _fb_dirty:
            _fb_version[_dirty_name] = _fb_version.get(_dirty_name, 0) + 1

    def _bump_fb(_name):
        # fallback_roots[_name] 實際變更時 bump 版本並登記至所
        # 有作用中快照層（外層還原時同樣須使內層窗口鍵失效）。
        _fb_version[_name] = _fb_version.get(_name, 0) + 1
        for _dirty in _fb_dirty_stack:
            _dirty.add(_name)

    def _bump_attr(_attr):
        _attr_version[_attr] = _attr_version.get(_attr, 0) + 1

    def _t_set(_d, _k, _v):
        if _undo_stack:
            if _k in _d:
                _old = _d[_k]

                def _undo(_d=_d, _k=_k, _old=_old):
                    _d[_k] = _old
            else:
                def _undo(_d=_d, _k=_k):
                    _d.pop(_k, None)
            _undo_stack[-1].append(_undo)
        _d[_k] = _v

    def _t_del(_d, _k):
        if _k not in _d:
            return
        if _undo_stack:
            _old = _d[_k]

            def _undo(_d=_d, _k=_k, _old=_old):
                _d[_k] = _old
            _undo_stack[-1].append(_undo)
        del _d[_k]

    def _t_add(_s, _x):
        if _x in _s:
            return
        if _undo_stack:
            def _undo(_s=_s, _x=_x):
                _s.discard(_x)
            _undo_stack[-1].append(_undo)
        _s.add(_x)

    def _t_discard(_s, _x):
        if _x not in _s:
            return
        if _undo_stack:
            def _undo(_s=_s, _x=_x):
                _s.add(_x)
            _undo_stack[-1].append(_undo)
        _s.discard(_x)

    def _t_union(_d, _k, _vals):
        # 增量聯集：vals 已含於現有集合時免複製／免登錄直接回
        # （子集早退）；缺席時登錄刪除逆操作並建新集合；否則就地
        # 更新現存集合，逆操作只丟棄本次新增元素（added 為新建
        # 集合、與現存集合不共享）。就地更新保留集合 identity：
        # 快照還原時逆操作以 discard added 還原內容，後續以 _t_set
        # 置換條目者則由其逆操作先還原舊集合物件再 discard，順序
        # 由 undo log 逆序播放保證一致。
        _vals_set = _vals if isinstance(_vals, set) else set(_vals)
        _cur = _d.get(_k)
        if _cur is None:
            if _undo_stack:
                def _undo(_d=_d, _k=_k):
                    _d.pop(_k, None)
                _undo_stack[-1].append(_undo)
            _d[_k] = set(_vals_set)
            return
        _added = _vals_set - _cur
        if not _added:
            return
        if _undo_stack:
            def _undo(_cur=_cur, _added=_added):
                for _x in _added:
                    _cur.discard(_x)
            _undo_stack[-1].append(_undo)
        _cur.update(_added)

    def _t_list_append(_lst, _x):
        if _undo_stack:
            def _undo(_lst=_lst):
                _lst.pop()
            _undo_stack[-1].append(_undo)
        _lst.append(_x)

    def _capture_class_global_entries(names):
        # 類別本體結束、快照還原前擷取宣告 global 名稱的完整追蹤
        # 狀態：dict 類條目記 (presence, 複本)，集合類記 membership，
        # 聚合值（func_agg／lambda_agg／instance_agg）為建立後不就地
        # 修改的共享資訊、直接引用保留。lambda_seen 與 local_shadowed
        # 同屬須保全狀態（去重集／函式影子旗標經 _t_* 登錄還原）。
        captured = {}
        for _name in names:
            captured[_name] = {
                'field_alias': (
                    _name in field_alias,
                    set(field_alias[_name]) if _name in field_alias
                    else None),
                'dict_alias': _name in dict_alias,
                'opaque_alias': _name in opaque_alias,
                'builtins_alias': _name in builtins_alias,
                'func_alias': (
                    _name in func_alias,
                    set(func_alias[_name]) if _name in func_alias
                    else None),
                'func_agg': (
                    _name in func_agg, func_agg.get(_name)),
                'lambda_alias': (
                    _name in lambda_alias,
                    list(lambda_alias[_name]) if _name in lambda_alias
                    else None),
                'lambda_seen': (
                    _name in lambda_seen,
                    set(lambda_seen[_name]) if _name in lambda_seen
                    else None),
                'lambda_agg': (
                    _name in lambda_agg, lambda_agg.get(_name)),
                'instance_alias': (
                    _name in instance_alias,
                    set(instance_alias[_name])
                    if _name in instance_alias else None),
                'instance_agg': (
                    _name in instance_agg, instance_agg.get(_name)),
                'root_rep': (
                    _name in root_rep, root_rep.get(_name)),
                'fallback_roots': (
                    _name in fallback_roots,
                    set(fallback_roots[_name])
                    if _name in fallback_roots else None),
                'local_shadowed': _name in local_shadowed,
            }
        return captured

    def _apply_class_global_entries(captured):
        # 快照還原後重套擷取狀態，使宣告名稱的模組層追蹤狀態恰為
        # 本體結束時狀態：有條目者經 _t_* 置入複本（外層類別窗口
        # 存在時登錄入外層 undo log），無條目者清除還原後可能復活
        # 的過期條目（root_rep 無條目即回復隱式名稱 token 的查閱；
        # fallback 內容變更前先 bump 版本使快取鍵失效）。
        for _name, _entry in captured.items():
            _present, _value = _entry['field_alias']
            if _present:
                _t_set(field_alias, _name, set(_value))
            else:
                _t_del(field_alias, _name)
            if _entry['dict_alias']:
                _t_add(dict_alias, _name)
            else:
                _t_discard(dict_alias, _name)
            if _entry['opaque_alias']:
                _t_add(opaque_alias, _name)
            else:
                _t_discard(opaque_alias, _name)
            if _entry['builtins_alias']:
                _t_add(builtins_alias, _name)
            else:
                _t_discard(builtins_alias, _name)
            _present, _value = _entry['func_alias']
            if _present:
                _t_set(func_alias, _name, set(_value))
            else:
                _t_del(func_alias, _name)
            _present, _value = _entry['func_agg']
            if _present:
                _t_set(func_agg, _name, _value)
            else:
                _t_del(func_agg, _name)
            _present, _value = _entry['lambda_alias']
            if _present:
                _t_set(lambda_alias, _name, list(_value))
            else:
                _t_del(lambda_alias, _name)
            _present, _value = _entry['lambda_seen']
            if _present:
                _t_set(lambda_seen, _name, set(_value))
            else:
                _t_del(lambda_seen, _name)
            _present, _value = _entry['lambda_agg']
            if _present:
                _t_set(lambda_agg, _name, _value)
            else:
                _t_del(lambda_agg, _name)
            _present, _value = _entry['instance_alias']
            if _present:
                _t_set(instance_alias, _name, set(_value))
            else:
                _t_del(instance_alias, _name)
            _present, _value = _entry['instance_agg']
            if _present:
                _t_set(instance_agg, _name, _value)
            else:
                _t_del(instance_agg, _name)
            _present, _value = _entry['root_rep']
            if _present:
                _t_set(root_rep, _name, _value)
            else:
                _t_del(root_rep, _name)
            _present, _value = _entry['fallback_roots']
            if _present:
                if fallback_roots.get(_name) != _value:
                    _bump_fb(_name)
                _t_set(fallback_roots, _name, set(_value))
            elif _name in fallback_roots:
                _bump_fb(_name)
                _t_del(fallback_roots, _name)
            if _entry['local_shadowed']:
                _t_add(local_shadowed, _name)
            else:
                _t_discard(local_shadowed, _name)

    def _fresh_token():
        # counter 單調遞增、不入 undo log（快照還原後重用舊 token
        # 僅回復名稱解析，窗口內新鮮 token 棄置即可；重號會誤接
        # 條目，故不回滾）。
        _token_counter[0] += 1
        return f'#{_token_counter[0]}'

    def _rep_of(_name):
        # 名稱的物件主 token：複製時已解析來源 token 存入，無鏈
        # 追蹤；未指名者以名稱本身為隱式 token。
        return root_rep.get(_name, _name)

    def _add(name):
        if name not in blocked:
            blocked.append(name)

    def _unwrap_named_expr(expr):
        while isinstance(expr, ast.NamedExpr):
            expr = expr.value
        return expr

    def _expr_candidate_names(expr):
        # 沿 Attribute／Subscript .value 與 NamedExpr .value 層下探，
        # 每一層的根 Name（NamedExpr 目標名與最內層值名）皆收集，供
        # mutating receiver／未綁定首參／本地函式位置／不透明函式位
        # 置分類：walrus 尚未追蹤時其值層名稱仍可命中。
        names = []
        node = expr
        while True:
            if isinstance(node, ast.NamedExpr):
                if isinstance(node.target, ast.Name):
                    names.append(node.target.id)
                node = node.value
            elif isinstance(node, ast.Starred):
                node = node.value
            elif isinstance(node, (ast.Attribute, ast.Subscript)):
                node = node.value
            elif isinstance(node, ast.Name):
                names.append(node.id)
                break
            else:
                break
        return names

    def _binding_names(target):
        # Tuple／List／Starred 下探的綁定 Name 葉（Subscript／
        # Attribute 目標的根名非綁定，不計入）。
        names = []
        stack = [target]
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Name):
                names.append(node.id)
            elif isinstance(node, (ast.Tuple, ast.List)):
                stack.extend(node.elts)
            elif isinstance(node, ast.Starred):
                stack.append(node.value)
        return names

    def _narrowed_call_name(node, allowed):
        # 裸名呼叫直接比對；屬性呼叫 receiver 為裸名 builtins／
        # __builtins__ 或追蹤中的 builtins 別名時才計入。函式位置
        # 先剝除 NamedExpr 層，receiver 候選名（含 walrus 值層）任一
        # 為 builtins 名／別名即計入。
        func = _unwrap_named_expr(node.func)
        if isinstance(func, ast.Name):
            return func.id if func.id in allowed else None
        if isinstance(func, ast.Attribute):
            if (any(candidate in ('builtins', '__builtins__')
                    or candidate in builtins_alias
                    for candidate in _expr_candidate_names(func.value))
                    and func.attr in allowed):
                return func.attr
        return None

    def _opaque_call_name(node):
        return _narrowed_call_name(node, _OPAQUE_CALL_NAMES)

    def _is_getattr_call(node):
        if not isinstance(node, ast.Call):
            return False
        func = _unwrap_named_expr(node.func)
        if isinstance(func, ast.Name):
            return func.id == 'getattr'
        return (isinstance(func, ast.Attribute)
                and any(candidate in ('builtins', '__builtins__')
                        or candidate in builtins_alias
                        for candidate in _expr_candidate_names(func.value))
                and func.attr == 'getattr')

    _opaque_subtree_cache = {}

    def _is_opaque_dict_marker(node):
        return (
            (isinstance(node, ast.Attribute) and node.attr == '__dict__')
            or (isinstance(node, ast.Name)
                and (node.id == '__dict__' or node.id in dict_alias))
            or (isinstance(node, ast.Call)
                and _narrowed_call_name(node, _DICT_PROVIDER_CALL_NAMES)
                is not None)
            or (isinstance(node, ast.Call)
                and _is_getattr_call(node) and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == '__dict__'))

    def _base_is_opaque_dict(base):
        # base 子樹含 globals()/locals()/vars()（裸名或 builtins.*，
        # 同收窄規則）呼叫或 __dict__ 屬性／名稱時為真。首次查詢以
        # 反向 walk（子節點先於父節點）一次填滿整棵子樹的快取，後續
        # 鏈上查詢 O(1)；避免長 Subscript 鏈逐層重走造成平方耗時，
        # 判定語意與逐節點掃描完全一致。
        if id(base) in _opaque_subtree_cache:
            return _opaque_subtree_cache[id(base)]
        for node in reversed(list(ast.walk(base))):
            opaque = _is_opaque_dict_marker(node)
            if not opaque:
                opaque = any(
                    _opaque_subtree_cache.get(id(child), False)
                    for child in ast.iter_child_nodes(node))
            _opaque_subtree_cache[id(node)] = opaque
        return _opaque_subtree_cache[id(base)]

    def _add_subscript_keys(target):
        # 僅當 subscript 的 base 鏈為不透明 dict 提供者時，方依常數鍵
        # 命中阻擋；普通 dict 指派（如 _d['FIELD'] = v）不算模組綁定。
        # 鏈式下探快取：每條最長 .value 鏈（Subscript／Attribute）只走
        # 一次至根節點，根的不透明性依根 id 僅算一次，再由根往上累計
        # （__dict__ 屬性節點與各層 slice 子樹的不透明標記），依序對
        # 已知常數鍵 _add；鏈上已處理的 Subscript 不再重複下探。語意
        # 與逐 Subscript 掃描 _base_is_opaque_dict(sub.value) 一致。
        root_opaque_cache = {}
        processed = set()
        nodes = list(ast.walk(target))
        hits = {}
        for sub in nodes:
            if not isinstance(sub, ast.Subscript) or id(sub) in processed:
                continue
            chain = []
            node = sub
            while isinstance(node, (ast.Subscript, ast.Attribute)):
                chain.append(node)
                node = node.value
            for element in chain:
                if isinstance(element, ast.Subscript):
                    processed.add(id(element))
            if id(node) not in root_opaque_cache:
                root_opaque_cache[id(node)] = _base_is_opaque_dict(node)
            opaque = root_opaque_cache[id(node)]
            for element in reversed(chain):
                if isinstance(element, ast.Attribute):
                    if element.attr == '__dict__':
                        opaque = True
                    continue
                if (opaque
                        and isinstance(element.slice, ast.Constant)
                        and isinstance(element.slice.value, str)
                        and element.slice.value in _KNOWN_FIELD_SET):
                    hits[id(element)] = element.slice.value
                if _base_is_opaque_dict(element.slice):
                    opaque = True
        # 命中依原 walk（BFS）順序 _add，保序語意與逐節點掃描一致
        for node in nodes:
            if id(node) in hits:
                _add(hits[id(node)])

    def _root_name(node):
        # 沿 Attribute／Subscript／NamedExpr 的 .value 下探至根 Name；
        # 根非 Name（呼叫、常數等）回傳 None。NamedExpr 值層即該
        # 表達式的值，剝除後與同表達式後續求值一致。
        while isinstance(node, (ast.Attribute, ast.Subscript,
                                ast.NamedExpr)):
            node = node.value
        return node if isinstance(node, ast.Name) else None

    def _fields_for_name(name):
        if name in _KNOWN_FIELD_SET:
            # 類別本體內同名無條件局部綁定形成影子時，該名稱查閱為
            # 類別命名空間物件、非模組欄位本身，名稱型阻擋抑制；
            # 非欄位別名名（field_alias 追蹤者）不在此抑制（其局部
            # 綁定可能正是欄位物件本身）。
            if _is_class_shadowed(name):
                return set()
            return {name}
        return set(field_alias.get(name, ()))

    def _fields_for_expr(expr):
        # 候選名聯集（含 walrus 目標層與值層）：同表達式 walrus 尚未
        # 追蹤時，值層已知欄位／別名名仍命中。IfExp／BoolOp 形右值
        # 可能求值為分支內的欄位物件本身，遞迴聯集分支欄位（may-alias）。
        fields = set()
        for candidate in _expr_candidate_names(expr):
            fields.update(_fields_for_name(candidate))
        unwrapped = _unwrap_named_expr(expr)
        if isinstance(unwrapped, ast.IfExp):
            fields.update(_fields_for_expr(unwrapped.body))
            fields.update(_fields_for_expr(unwrapped.orelse))
        elif isinstance(unwrapped, ast.BoolOp):
            for sub_value in unwrapped.values:
                fields.update(_fields_for_expr(sub_value))
        return fields

    def _receiver_fields(expr):
        # mutating receiver 的欄位聯集：沿 Attribute／Subscript／
        # NamedExpr .value 鏈下探，屬性步查 attr_alias 儲存，
        # 落在 List／Tuple／Set literal 時收集元素欄位（遞迴，巢狀
        # literal 亦同）、Dict literal 時收集值欄位（索引提取可能
        # 選中欄位本身，保守 may-alias）；根 Name 取已知／別名欄位，
        # Call 根停下（copy() 等回傳新物件，保留放行）。
        fields = set()

        def _visit_receiver(node):
            node = _unwrap_named_expr(node)
            while isinstance(node, (ast.Attribute, ast.Subscript)):
                if isinstance(node, ast.Attribute):
                    inner = _unwrap_named_expr(node.value)
                    if isinstance(inner, ast.Name):
                        # 主 token 聯集備援 tokens（條件式複製至
                        # 已追蹤名者可能仍指備援物件，儲存經備援
                        # token 仍可見）：無備援者直查主 token；
                        # 有備援者經版本化快取（鍵含名稱備援版本
                        # 與屬性版本）讀取聯集，同一 (名, 屬性)
                        # 反覆查閱 O(1) 命中，不逐次 O(#備援)。
                        _fb_tokens = fallback_roots.get(inner.id)
                        if not _fb_tokens:
                            fields.update(attr_alias.get(
                                (_rep_of(inner.id), node.attr), ()))
                        else:
                            _cache_key = (
                                inner.id, node.attr,
                                _fb_version.get(inner.id, 0),
                                _attr_version.get(node.attr, 0))
                            _cached_fields = _fallback_cache.get(
                                _cache_key)
                            if _cached_fields is None:
                                _main_token = _rep_of(inner.id)
                                _merged_fields = set(attr_alias.get(
                                    (_main_token, node.attr), ()))
                                for _tok in _fb_tokens:
                                    if _tok != _main_token:
                                        _merged_fields.update(
                                            attr_alias.get(
                                                (_tok, node.attr), ()))
                                _cached_fields = frozenset(
                                    _merged_fields)
                                _fallback_cache[_cache_key] = (
                                    _cached_fields)
                            fields.update(_cached_fields)
                node = _unwrap_named_expr(node.value)
            if isinstance(node, ast.Name):
                fields.update(_fields_for_name(node.id))
            elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                for element in node.elts:
                    _visit_receiver(element)
            elif isinstance(node, ast.Dict):
                for value_expr in node.values:
                    if value_expr is not None:
                        _visit_receiver(value_expr)
            elif isinstance(node, ast.Starred):
                _visit_receiver(node.value)
            elif isinstance(node, (ast.IfExp, ast.BoolOp)):
                fields.update(_fields_for_expr(node))

        _visit_receiver(expr)
        return fields

    def _is_allowlisted_return_call(node):
        # E4 回傳別名追蹤的豁免判定：純讀取裸名 allowlist、屬性 copy、
        # 本地函式／lambda／實例方法（呼叫端污點已由本地分析處理）。
        func = _unwrap_named_expr(node.func)
        if isinstance(func, ast.Name):
            if func.id in _PURE_RETURN_CALL_NAMES:
                return True
            if func.id in lambda_alias or func.id in func_alias:
                return True
            return (func.id in local_funcs
                    and func.id not in local_shadowed)
        if isinstance(func, ast.Lambda):
            return True
        if isinstance(func, ast.Attribute):
            if func.attr == 'copy':
                return True
            receiver = _unwrap_named_expr(func.value)
            class_names = set()
            if (isinstance(receiver, ast.Name)
                    and receiver.id in instance_alias):
                class_names = set(instance_alias[receiver.id])
            elif isinstance(receiver, ast.Call):
                ctor = _unwrap_named_expr(receiver.func)
                if (isinstance(ctor, ast.Name)
                        and ctor.id in local_classes):
                    class_names = {ctor.id}
            return any(
                func.attr in _methods_by_version
                for _class_name in class_names
                for _methods_by_version
                in local_classes.get(_class_name, ()))
        return False

    def _fields_for_arg(arg):
        if isinstance(arg, ast.Starred):
            return _fields_for_expr(arg.value)
        return _fields_for_expr(arg)

    def _loose_fields_in_expr(expr):
        # Starred／**kwargs 無法對映位置時的保守掃描：表達式中任何
        # 已知欄位名／欄位別名名稱皆命中（含 dict 字面量值內的名稱）
        fields = set()
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Name):
                fields.update(_fields_for_name(sub.id))
        return fields

    def _add_fields(fields):
        for field_name in SETTINGS_FIELDS:
            if field_name in fields:
                _add(field_name)

    def _is_dict_provider_expr(expr):
        # dict 提供者表達式：__dict__ 名稱／屬性、追蹤中的 dict 別名、
        # globals()/locals()/vars() 呼叫、getattr(_, '__dict__')，或
        # 沿 Subscript／Attribute 鏈下探至上述根者（鏈本身不下探 slice）。
        node = expr
        while isinstance(node, (ast.Subscript, ast.Attribute,
                                ast.NamedExpr)):
            if isinstance(node, ast.Attribute) and node.attr == '__dict__':
                return True
            node = node.value
        if isinstance(node, ast.Name):
            return node.id == '__dict__' or node.id in dict_alias
        if isinstance(node, ast.Call):
            if _narrowed_call_name(
                    node, _DICT_PROVIDER_CALL_NAMES) is not None:
                return True
            return (_is_getattr_call(node) and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == '__dict__')
        return False

    def _is_dict_provider_call(node):
        return (isinstance(node, ast.Call)
                and _narrowed_call_name(
                    node, _DICT_PROVIDER_CALL_NAMES) is not None)

    def _untrack(name):
        _t_del(field_alias, name)
        _t_discard(dict_alias, name)
        _t_discard(opaque_alias, name)
        _t_discard(builtins_alias, name)
        _t_del(func_alias, name)
        _t_del(func_agg, name)
        _t_del(lambda_alias, name)
        _t_del(lambda_seen, name)
        _t_del(lambda_agg, name)
        _t_del(instance_alias, name)
        _t_del(instance_agg, name)
        if name in fallback_roots:
            _bump_fb(name)
        _t_del(fallback_roots, name)
        _t_set(root_rep, name, _fresh_token())
        # 無條件重綁至新物件：主 token 換新鮮 token（經 _t_set，
        # 類別窗口還原時回復舊 token），不清除任何屬性條目——舊
        # token 條目持續存在，他名仍指向舊物件者照常讀取。非名稱
        # 複製的無條件尾段即以此新鮮 token 為新物件身分。

    def _untrack_bound_names(target):
        # 無條件綁定（For/With 目標、解包回退）對綁定名的 untrack＋
        # 影子處理，鏡射 _track_name 的無條件尾段。
        for bound_name in _binding_names(target):
            _untrack(bound_name)
            if bound_name in local_funcs:
                _t_add(local_shadowed, bound_name)

    def _index_attr_key(key):
        attr_by_root.setdefault(key[0], set()).add(key[1])

    def _erase_attr_entry(root_name, attr_name):
        # 直接（不入 undo log）清除主 token 條目（持續副作用，
        # 如類別本體內 del _o.x，刪除不因快照還原復活）；快照
        # 窗口內另清除名稱隱式 token 條目——窗口內重綁後主 token
        # 已換新鮮 token，而類別本體名稱查閱仍可落至模組物件，
        # del 目標即該模組條目（round-3 del 持續語意）。備援
        # tokens 條目不清除（經他名仍可讀取備援物件屬性）。
        _tokens = {_rep_of(root_name)}
        if _undo_stack:
            _tokens.add(root_name)
        for _key_root in _tokens:
            attr_alias.pop((_key_root, attr_name), None)
            _idx_attrs = attr_by_root.get(_key_root)
            if _idx_attrs is not None:
                _idx_attrs.discard(attr_name)
        _bump_attr(attr_name)

    def _set_attr_entry(root_name, attr_name, fields, conditional=False):
        # 屬性儲存：欄位非空時寫入主 token ∪ 備援 tokens 各鍵
        # （根名經 _rep_of 解析主 token）：經備援名儲存者（根名
        # 可能仍指備援物件）其備援物件的他名讀取亦可見該儲存，
        # 不漏視；備援集為空時退化為僅主 token 寫入，與既有
        # 語意一致。無欄位（無條件式）僅清除主 token 鍵（備援
        # tokens 條目不清除，他名仍可讀取備援物件屬性，鏡射
        # _erase_attr_entry）。條件式僅 may-add 聯集保留既有
        # 條目、無條件置換。任一寫入／清除路徑皆 bump 該屬性
        # 版本（_fallback_cache 鍵失效）。
        _primary_token = _rep_of(root_name)
        if fields:
            _write_tokens = {_primary_token}
            _fb_tokens = fallback_roots.get(root_name)
            if _fb_tokens:
                _write_tokens.update(_fb_tokens)
            for _tok in _write_tokens:
                _attr_key = (_tok, attr_name)
                if conditional:
                    attr_alias[_attr_key] = (
                        attr_alias.get(_attr_key, set()) | set(fields))
                else:
                    attr_alias[_attr_key] = set(fields)
                _index_attr_key(_attr_key)
            _bump_attr(attr_name)
        elif not conditional:
            _attr_key = (_primary_token, attr_name)
            attr_alias.pop(_attr_key, None)
            _idx_attrs = attr_by_root.get(_attr_key[0])
            if _idx_attrs is not None:
                _idx_attrs.discard(_attr_key[1])
            _bump_attr(attr_name)

    def _track_name(name, value, conditional=False):
        # 單一 Name 目標依右值形狀更新追蹤。無條件（conditional 為
        # 假）沿用 replace／untrack 語意；條件式（區塊內）僅 MAY-ADD：
        # 欄位別名取聯集、集合／func 別名只加不減，絕不 untrack、
        # 絕不加入 local_shadowed——條件分支未執行時原別名仍在。
        effective = _unwrap_named_expr(value)
        new_fields = set()
        add_dict = False
        add_opaque = False
        add_builtins = False
        new_func = None
        new_lambda = None
        new_instance = None
        new_rep = None
        new_src_fallbacks = None
        if isinstance(effective, ast.Name):
            src = effective.id
            if src in _KNOWN_FIELD_SET:
                new_fields = {src}
            elif src in field_alias:
                new_fields = set(field_alias[src])
            if src == '__dict__' or src in dict_alias:
                add_dict = True
            if src in opaque_alias or src in _OPAQUE_CALL_NAMES:
                add_opaque = True
            if (src in ('builtins', '__builtins__')
                    or src in builtins_alias):
                add_builtins = True
            if src in local_funcs:
                new_func = {src}
            elif src in func_alias:
                new_func = set(func_alias[src])
            if src in lambda_alias:
                new_lambda = list(lambda_alias[src])
            if src in instance_alias:
                new_instance = set(instance_alias[src])
            # 名稱複製的屬性轉指：解析來源主 token 與備援集
            # 複本備於尾段 O(1) 處理（不複製屬性條目）；來源
            # 可能仍指其備援物件，目標須繼承來源備援集方能於
            # 後續讀取聯集命中經備援儲存的條目（條件式尾段
            # 聯集、無條件尾段重置）。複本於此截取，尾段
            # _untrack 清除目標條目後仍可回復（自複製亦然）。
            new_rep = _rep_of(src)
            new_src_fallbacks = set(fallback_roots.get(src, ()))
        elif isinstance(effective, ast.Lambda):
            new_lambda = [effective]
        elif isinstance(effective, (ast.IfExp, ast.BoolOp)):
            new_fields.update(_fields_for_expr(effective))
        elif isinstance(effective, ast.Attribute):
            if effective.attr == '__dict__':
                add_dict = True
            elif (effective.attr in _OPAQUE_CALL_NAMES
                    and any(candidate in ('builtins', '__builtins__')
                            or candidate in builtins_alias
                            for candidate
                            in _expr_candidate_names(effective.value))):
                add_opaque = True
        elif isinstance(effective, ast.Subscript):
            if (isinstance(effective.slice, ast.Constant)
                    and isinstance(effective.slice.value, str)
                    and effective.slice.value in _OPAQUE_CALL_NAMES):
                if (_base_is_opaque_dict(effective.value)
                        or any(candidate in ('builtins', '__builtins__')
                               or candidate in builtins_alias
                               or candidate in dict_alias
                               for candidate in _expr_candidate_names(
                                   effective.value))):
                    add_opaque = True
        elif isinstance(effective, ast.Call):
            if _narrowed_call_name(
                    effective, _DICT_PROVIDER_CALL_NAMES) is not None:
                add_dict = True
            elif (_is_getattr_call(effective) and len(effective.args) >= 2
                    and isinstance(effective.args[1], ast.Constant)
                    and isinstance(effective.args[1].value, str)):
                if effective.args[1].value == '__dict__':
                    add_dict = True
                elif effective.args[1].value in _OPAQUE_CALL_NAMES:
                    add_opaque = True
            _call_func = _unwrap_named_expr(effective.func)
            if (isinstance(_call_func, ast.Name)
                    and _call_func.id in local_classes):
                new_instance = {_call_func.id}
            elif (not add_dict and not add_opaque
                    and not _is_allowlisted_return_call(effective)):
                # 未知呼叫回傳可能為傳入欄位物件本身（may-alias return）；
                # Starred／字面量容器包裝的論證經 _receiver_fields
                # 遞迴聯集（*[FIELD] 等）。
                _ret_fields = set()
                for _arg in effective.args:
                    _ret_fields.update(
                        _fields_for_arg(_arg) | _receiver_fields(_arg))
                for _keyword in effective.keywords:
                    _ret_fields.update(_fields_for_expr(_keyword.value))
                if _ret_fields:
                    new_fields.update(_ret_fields)
        if conditional:
            if new_fields:
                _t_union(field_alias, name, new_fields)
            if add_dict:
                _t_add(dict_alias, name)
            if add_opaque:
                _t_add(opaque_alias, name)
            if add_builtins:
                _t_add(builtins_alias, name)
            if new_func is not None:
                # func_agg 增量維護（與 lambda_agg 平行）：僅新
                # 增定義名各自的聚合 union 進入既存 func_agg，
                # 呼叫端 O(1) 讀取，不逐呼叫點重聚合定義名集合。
                _existing_func = func_alias.get(name)
                _added_func = [
                    _def_name for _def_name in new_func
                    if _existing_func is None
                    or _def_name not in _existing_func]
                _t_union(func_alias, name, new_func)
                if _added_func:
                    _func_agg = (
                        func_agg.get(name)
                        if _existing_func is not None else None)
                    if _func_agg is None and _existing_func:
                        for _def_name in _existing_func:
                            _func_agg = _merge_agg(
                                _func_agg,
                                _aggregated_for_def(_def_name))
                    for _def_name in _added_func:
                        _func_agg = _merge_agg(
                            _func_agg, _aggregated_for_def(_def_name))
                    _t_set(func_agg, name, _func_agg)
            if new_lambda:
                # 增量聚合：每新增節點以其聚合 union 進入既存
                # lambda_agg（O(節點資訊)），呼叫端讀取 O(1)，不
                # 隨清單長度重聚合。新清單／seen 集的建立經 _t_set
                # 登錄使快照還原一致。
                _existing_lambda = lambda_alias.get(name)
                if _existing_lambda is None:
                    _existing_lambda = []
                    _t_set(lambda_alias, name, _existing_lambda)
                _seen_lambda = lambda_seen.get(name)
                if _seen_lambda is None:
                    _seen_lambda = set()
                    _t_set(lambda_seen, name, _seen_lambda)
                _lambda_agg = lambda_agg.get(name)
                _lambda_changed = False
                for _lambda_node in new_lambda:
                    if id(_lambda_node) not in _seen_lambda:
                        _t_list_append(_existing_lambda, _lambda_node)
                        _t_add(_seen_lambda, id(_lambda_node))
                        _node_agg = _agg_for_lambda_node(_lambda_node)
                        _lambda_agg = (
                            _node_agg if _lambda_agg is None
                            else _merge_agg(_lambda_agg, _node_agg))
                        _lambda_changed = True
                if _lambda_changed:
                    _t_set(lambda_agg, name, _lambda_agg)
            if new_instance is not None:
                _existing_instance = instance_alias.get(name)
                _added_instance = [
                    _cls for _cls in new_instance
                    if _existing_instance is None
                    or _cls not in _existing_instance]
                if _existing_instance is None:
                    _t_del(instance_agg, name)
                _t_union(instance_alias, name, new_instance)
                if _added_instance:
                    _refresh_instance_agg(name, _added_instance)
            if new_rep is not None:
                _cur_token = _rep_of(name)
                if (name in root_rep
                        or fallback_roots.get(name)
                        or attr_by_root.get(_cur_token)):
                    # 條件式複製 may-copy：目標已追蹤（主 token
                    # 指名或備援在案、或主 token 已有屬性條目）
                    # 時保留主 token，備援集聯集來源主 token 與
                    # 來源備援集（來源可能仍指其備援物件；不複
                    # 製條目，複製後儲存經備援讀取聯集可見）。
                    # 主 token 相同時亦須聯集來源備援集：其內容
                    # 可能為目標備援集所無。實際新增元素時 bump
                    # 備援版本（_fallback_cache 鍵失效）。
                    _inherited = set(new_src_fallbacks or ())
                    _inherited.add(new_rep)
                    _cur_fb = fallback_roots.get(name)
                    if not _cur_fb or not _inherited <= _cur_fb:
                        _bump_fb(name)
                    _t_union(fallback_roots, name, _inherited)
                elif new_rep != _cur_token:
                    # 未追蹤者直接以來源主 token 為主 token
                    # （其原隱式物件無條目可失），並繼承來源
                    # 備援集為自身備援集。
                    _t_set(root_rep, name, new_rep)
                    if new_src_fallbacks:
                        _t_set(
                            fallback_roots, name,
                            set(new_src_fallbacks))
                        _bump_fb(name)
            return
        _untrack(name)
        if new_fields:
            _t_set(field_alias, name, set(new_fields))
        if add_dict:
            _t_add(dict_alias, name)
        if add_opaque:
            _t_add(opaque_alias, name)
        if add_builtins:
            _t_add(builtins_alias, name)
        if new_func is not None:
            _t_set(func_alias, name, set(new_func))
            _func_agg = None
            for _def_name in new_func:
                _func_agg = _merge_agg(
                    _func_agg, _aggregated_for_def(_def_name))
            _t_set(func_agg, name, _func_agg)
        if new_lambda is not None:
            _new_lambda_list = list(new_lambda)
            _t_set(lambda_alias, name, _new_lambda_list)
            _t_set(lambda_seen, name,
                   {id(_node) for _node in _new_lambda_list})
            _t_set(lambda_agg, name, _agg_for_lambda_list(
                _new_lambda_list))
        if new_instance is not None:
            _t_set(instance_alias, name, set(new_instance))
            _refresh_instance_agg(name)
        if new_rep is not None:
            # 無條件複製：主 token 轉指來源主 token，並繼承
            # 來源備援集複本為自身備援集（_untrack 已清除目標
            # 原備援條目）；來源備援集為空時清除後空集即正確
            # 語意（備援查閱走無備援直查路徑）。
            _t_set(root_rep, name, new_rep)
            if new_src_fallbacks:
                _t_set(fallback_roots, name, set(new_src_fallbacks))
                _bump_fb(name)
        if name in local_funcs and name not in func_alias:
            # 直接以本地函式同名重綁至非該函式值：後續呼叫不再
            # 視為原函式（def 重新定義時於 FunctionDef 分支清除）
            _t_add(local_shadowed, name)

    def _track_target(target, value, conditional=False):
        effective = _unwrap_named_expr(value)
        if isinstance(target, ast.Name):
            _track_name(target.id, effective, conditional)
        elif isinstance(target, (ast.Tuple, ast.List)):
            # 右值 Starred 元素 operand 為 Tuple/List 字面量時遞迴
            # 展開（多個亦同、巢狀 Starred operand 亦同）；operand
            # 非字面量者保留為 Starred 標記節點（不整體放棄展開，
            # 否則標記外靜態確定的 prefix/suffix 綁定會遺失），供
            # 下方 segment 對齊。展開後以合成 Tuple 沿用既有逐對／
            # Starred 對齊邏輯；標記 operand 內的元素別名（如
            # [*FIELD] 的 FIELD）不在此追蹤。遞迴深度受 AST 有限
            # 深度所限（parser 深度上限，掃描邊界的 RecursionError
            # 轉 SettingsError）。
            def _expand_literal_starred(elts):
                expanded = []
                for element in elts:
                    if not isinstance(element, ast.Starred):
                        expanded.append(element)
                        continue
                    operand = _unwrap_named_expr(element.value)
                    if not isinstance(operand, (ast.Tuple, ast.List)):
                        expanded.append(element)
                        continue
                    expanded.extend(_expand_literal_starred(operand.elts))
                return expanded

            if isinstance(effective, (ast.Tuple, ast.List)):
                effective = ast.Tuple(
                    elts=_expand_literal_starred(effective.elts),
                    ctx=ast.Load())
            if (isinstance(effective, (ast.Tuple, ast.List))
                    and len(target.elts) == len(effective.elts)
                    and not any(isinstance(element, ast.Starred)
                                for element in target.elts)
                    and not any(isinstance(element, ast.Starred)
                                for element in effective.elts)):
                # 等長無 Starred 解包：逐對遞迴追蹤（含巢狀 Tuple）
                for target_element, value_element in zip(
                        target.elts, effective.elts):
                    _track_target(target_element, value_element, conditional)
                return
            # 單一 Starred 目標＋Tuple／List 字面量右值且長度足夠：
            # prefix／suffix 逐對對齊追蹤（巢狀遞迴），Starred 目標
            # 無條件 untrack、條件式保留（其值為新清單非元素別名）。
            starred_indices = [
                index for index, element in enumerate(target.elts)
                if isinstance(element, ast.Starred)]
            if (len(starred_indices) == 1
                    and isinstance(effective, (ast.Tuple, ast.List))
                    and not any(isinstance(element, ast.Starred)
                                for element in effective.elts)
                    and len(effective.elts) >= len(target.elts) - 1):
                starred_index = starred_indices[0]
                prefix_targets = target.elts[:starred_index]
                suffix_targets = target.elts[starred_index + 1:]
                prefix_values = effective.elts[:len(prefix_targets)]
                if suffix_targets:
                    suffix_values = effective.elts[
                        len(effective.elts) - len(suffix_targets):]
                else:
                    suffix_values = ()
                for target_element, value_element in zip(
                        prefix_targets, prefix_values):
                    _track_target(
                        target_element, value_element, conditional)
                for target_element, value_element in zip(
                        suffix_targets, suffix_values):
                    _track_target(
                        target_element, value_element, conditional)
                if not conditional:
                    _untrack_bound_names(target.elts[starred_index])
                return
            # 右值含未展開 Starred 標記（字面量與非字面量 operand
            # 混合）：僅首個標記之前／末個標記之後的 definite 元素
            # 與目標端對齊位置恆定（wildcard 長度只影響中段），以
            # 既有逐對 helper 追蹤（巢狀遞迴、conditional 沿用）；
            # 中段目標與左值 Starred 目標保留既有狀態（不 untrack、
            # 不新增），非字面量 iterable 內容為殘餘未追蹤面。
            if (isinstance(effective, (ast.Tuple, ast.List))
                    and any(isinstance(element, ast.Starred)
                            for element in effective.elts)):
                marker_indices = [
                    index for index, element in enumerate(effective.elts)
                    if isinstance(element, ast.Starred)]
                prefix_values = effective.elts[:marker_indices[0]]
                suffix_values = effective.elts[marker_indices[-1] + 1:]
                if not starred_indices:
                    # 無左值 Starred：definite 總數超過目標數必為
                    # arity 不符，retain-only 不更動任何追蹤。
                    if (len(prefix_values) + len(suffix_values)
                            <= len(target.elts)):
                        for target_element, value_element in zip(
                                target.elts, prefix_values):
                            _track_target(
                                target_element, value_element, conditional)
                        if suffix_values:
                            suffix_start = (
                                len(target.elts) - len(suffix_values))
                            for target_element, value_element in zip(
                                    target.elts[suffix_start:],
                                    suffix_values):
                                _track_target(
                                    target_element, value_element,
                                    conditional)
                    return
                if len(starred_indices) == 1:
                    # prefix 僅與 Starred 之前目標對齊（溢出 definite
                    # 元素落入 Starred 清單綁定，忽略）；suffix 自尾
                    # 對齊 Starred 之後目標（溢出同樣落入清單，忽略）。
                    starred_index = starred_indices[0]
                    for target_element, value_element in zip(
                            target.elts[:starred_index], prefix_values):
                        _track_target(
                            target_element, value_element, conditional)
                    suffix_targets = target.elts[starred_index + 1:]
                    suffix_count = min(
                        len(suffix_values), len(suffix_targets))
                    if suffix_count:
                        paired_targets = suffix_targets[
                            len(suffix_targets) - suffix_count:]
                        paired_values = suffix_values[
                            len(suffix_values) - suffix_count:]
                        for target_element, value_element in zip(
                                paired_targets, paired_values):
                            _track_target(
                                target_element, value_element, conditional)
                return
            # 形狀不符（arity 不符／右值過短／非字面量）：絕不
            # untrack——執行期可能 raise 而保留原綁定，或長度未知
            # 無法對映；一律保留既有追蹤狀態（may-add 語意，逐對
            # 追蹤僅限 exact-match 字面量；右值含 Starred 標記已由
            # 上方 segment 對齊分支處理）。
            return
        elif isinstance(target, ast.Starred):
            if not conditional:
                _untrack_bound_names(target)
        elif isinstance(target, ast.Attribute):
            # 屬性儲存：``_o.x = FIELD`` 記 (主 token, 屬性)→欄位
            # （根名先經 _rep_of 解析主 token，別名儲存與讀取一致）；
            # 無條件重綁至非欄位右值移除該鍵，條件式僅 may-add 聯集
            # 保留。條目不入 undo log（持續副作用，見狀態註解）。
            _attr_root = _unwrap_named_expr(target.value)
            if isinstance(_attr_root, ast.Name) and effective is not None:
                _store_fields = (
                    _fields_for_expr(effective)
                    | _receiver_fields(effective))
                if (isinstance(effective, ast.Call)
                        and not _is_allowlisted_return_call(effective)):
                    for _arg in effective.args:
                        _store_fields.update(
                            _fields_for_arg(_arg)
                            | _receiver_fields(_arg))
                    for _keyword in effective.keywords:
                        _store_fields.update(
                            _fields_for_expr(_keyword.value))
                if conditional:
                    if _store_fields:
                        _set_attr_entry(
                            _attr_root.id, target.attr, _store_fields,
                            conditional=True)
                elif _store_fields:
                    _set_attr_entry(
                        _attr_root.id, target.attr, _store_fields)
                else:
                    _erase_attr_entry(_attr_root.id, target.attr)

    def _check_alias_dict_target(target, name_mode='assign'):
        # 指派目標位置（Subscript／Attribute .value 鏈與 Tuple／List
        # 元素，不含 slice 內表達式）根名為欄位別名時命中欄位；根名為
        # dict 別名／提供者（Call 根如 getattr(_, '__dict__') 標記者
        # 亦然）時依 slice 常數鍵命中，非 Const slice 則
        # 不透明未解析。name_mode 為 'aug'／'delete' 時，純 Name 目標
        # 為別名本身亦命中（就地增廣／刪除別名保守命中）。
        stack = [(target, False, None)]
        while stack:
            node, root_computed, root_id = stack.pop()
            if isinstance(node, (ast.Tuple, ast.List)):
                for element in reversed(node.elts):
                    stack.append((element, False, None))
            elif isinstance(node, ast.Starred):
                stack.append((node.value, False, None))
            elif isinstance(node, (ast.Subscript, ast.Attribute)):
                if not root_computed:
                    root = _root_name(node)
                    root_id = root.id if root is not None else None
                fields = (
                    _fields_for_name(root_id) if root_id is not None
                    else set())
                if fields:
                    _add_fields(fields)
                elif ((root_id is not None
                        and (root_id in dict_alias or root_id == '__dict__'))
                        or _base_is_opaque_dict(node.value)
                        or (isinstance(node.value, ast.Call)
                            and _is_dict_provider_expr(node.value))):
                    if isinstance(node, ast.Subscript):
                        if isinstance(node.slice, ast.Constant):
                            if (isinstance(node.slice.value, str)
                                    and node.slice.value
                                    in _KNOWN_FIELD_SET):
                                _add(node.slice.value)
                        else:
                            opaque_unresolved.append(True)
                    elif node.attr in _KNOWN_FIELD_SET:
                        _add(node.attr)
                stack.append((node.value, True, root_id))
            elif isinstance(node, ast.Name):
                if name_mode in ('aug', 'delete'):
                    _add_fields(_fields_for_name(node.id))

    def _add_from_target(target, class_body=False, name_mode='assign'):
        _add_subscript_keys(target)
        _check_alias_dict_target(target, name_mode)
        if class_body:
            # 類別命名空間綁定不重綁模組層名稱（subscript 鍵與別名／
            # dict 目標命中仍已於上方處理），但本類別經 global 宣告
            # 的同名綁定改綁模組層名稱（_binding_names 僅含 Tuple／
            # List／Starred 下的 Name 葉，Subscript／Attribute 根名
            # 非綁定、不計入，已由上方處理）。
            for bound_name in _binding_names(target):
                if bound_name in _current_class_globals():
                    _add(bound_name)
            return
        for sub in ast.walk(target):
            if isinstance(sub, ast.Name) and sub.id in _KNOWN_FIELD_SET:
                _add(sub.id)

    def _collect_local_funcs(node):
        # 預掃：下探頂層 compound 陳述，但不進入其他函式／類別／lambda
        # 本體（方法非裸名可呼叫的模組函式）
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_funcs.setdefault(node.name, []).append(node)
            return
        if isinstance(node, (ast.ClassDef, ast.Lambda)):
            return
        for child in ast.iter_child_nodes(node):
            _collect_local_funcs(child)

    for _statement in tree.body:
        _collect_local_funcs(_statement)

    def _collect_local_classes(node):
        # 預掃本地類別：下探頂層 compound 陳述，但不進入函式／lambda
        # 本體或類別本體（巢狀類別非模組層裸名）；方法僅取類別本體
        # 頂層 FunctionDef／AsyncFunctionDef。同一類別名多版本定義
        # 並存（清單，順序同定義序），呼叫解析跨全部版本聯集，
        # 與同名函式聚合一致（舊版本實例經新版本定義名呼叫仍阻擋）。
        if isinstance(node, ast.ClassDef):
            _methods = {}
            for _class_stmt in node.body:
                if isinstance(_class_stmt, (ast.FunctionDef,
                                             ast.AsyncFunctionDef)):
                    _methods[_class_stmt.name] = _class_stmt
            local_classes.setdefault(node.name, []).append(_methods)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.Lambda)):
            return
        for child in ast.iter_child_nodes(node):
            _collect_local_classes(child)

    for _statement in tree.body:
        _collect_local_classes(_statement)

    _func_info_cache = {}

    def _analyze_local_func(func_node):
        # 分析單一本地函式定義（依 id 快取）：路徑敏感 may-alias
        # 線程（caller_bound 為參數可能仍別名呼叫端物件的集合，隨
        # _walk 回傳；分支各以狀態複本走訪後取聯集合併，累計器於
        # 全部路徑 may-accumulate；參數重綁僅於該路徑離開集合後不
        # 再視為呼叫端改寫，identity 重綁不離開；global 已知欄位僅
        # 於本體實際寫入（含 for／with／except／match 捕獲綁定）時
        # 污點化；直接就地改寫已知欄位與收窄不透明呼叫照計）。巢狀
        # func／class／lambda 本體不下探，其 decorator／defaults
        # 標頭照常循序走訪，def／class 名稱綁定依同一線程規則離開
        # 集合。殘餘：本體內別名（y=x; y.append）不追蹤。
        if id(func_node) in _func_info_cache:
            return _func_info_cache[id(func_node)]
        params_pos = [
            argument.arg for argument in
            (*func_node.args.posonlyargs, *func_node.args.args)]
        param_names = set(params_pos)
        param_names.update(
            argument.arg for argument in func_node.args.kwonlyargs)
        vararg_name = (
            func_node.args.vararg.arg
            if func_node.args.vararg is not None else None)
        kwarg_name = (
            func_node.args.kwarg.arg
            if func_node.args.kwarg is not None else None)
        if vararg_name is not None:
            param_names.add(vararg_name)
        if kwarg_name is not None:
            param_names.add(kwarg_name)

        def _has_decorator(decorator_name):
            # decorator_list 含裸名或屬性形式（attr 為目標名）即旗標；
            # Lambda 無 decorator_list。
            for _decorator in getattr(func_node, 'decorator_list', ()) \
                    or ():
                _decorator = _unwrap_named_expr(_decorator)
                if isinstance(_decorator, ast.Name) \
                        and _decorator.id == decorator_name:
                    return True
                if isinstance(_decorator, ast.Attribute) \
                        and _decorator.attr == decorator_name:
                    return True
            return False

        is_staticmethod = _has_decorator('staticmethod')
        is_classmethod = _has_decorator('classmethod')
        global_declared = set()
        global_known = set()
        param_mutated = set()
        body_direct = set()
        body_has_opaque = False
        match_type = getattr(ast, 'Match', None)
        try_star_type = getattr(ast, 'TryStar', None)
        typealias_type = getattr(ast, 'TypeAlias', None)
        match_as_type = getattr(ast, 'MatchAs', None)
        match_star_type = getattr(ast, 'MatchStar', None)
        match_mapping_type = getattr(ast, 'MatchMapping', None)
        comprehension_types = (
            ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)

        def _note_candidate(candidate, state):
            if candidate in param_names:
                if candidate in state:
                    param_mutated.add(candidate)
            elif candidate in _KNOWN_FIELD_SET:
                body_direct.add(candidate)

        def _note_global_name(name):
            if name in global_declared:
                global_known.add(name)

        def _note_global_target(target):
            for bound_name in _binding_names(target):
                _note_global_name(bound_name)

        def _note_global_pattern(pattern):
            for sub in ast.walk(pattern):
                bound_name = None
                if match_as_type is not None and isinstance(
                        sub, match_as_type):
                    bound_name = sub.name
                elif match_star_type is not None and isinstance(
                        sub, match_star_type):
                    bound_name = sub.name
                elif match_mapping_type is not None and isinstance(
                        sub, match_mapping_type):
                    bound_name = sub.rest
                if bound_name is not None:
                    _note_global_name(bound_name)

        def _rhs_may_be_param(value, name):
            # 右值是否可能求值為參數物件本身（identity 保留
            # caller_bound）：Name 本身、BoolOp 任一運算元、IfExp
            # 任一分支、Starred 內層、索引字面量容器（索引可能選中
            # 為參數本身的元素／值，見 Subscript 分支）；其餘形式
            # （含 comprehension、新容器）求值為新物件 → False。
            node = _unwrap_named_expr(value)
            if isinstance(node, ast.Name):
                return node.id == name
            if isinstance(node, ast.BoolOp):
                return any(_rhs_may_be_param(item, name)
                           for item in node.values)
            if isinstance(node, ast.IfExp):
                return (_rhs_may_be_param(node.body, name)
                        or _rhs_may_be_param(node.orelse, name))
            if isinstance(node, ast.Starred):
                return _rhs_may_be_param(node.value, name)
            if isinstance(node, ast.Subscript):
                def _const_value(expr):
                    # Constant 本身或 +/- 數值常數（負數鍵／索引的
                    # UnaryOp 形）→ (True, 值)；其餘 → (False, None)。
                    if isinstance(expr, ast.Constant):
                        return True, expr.value
                    if (isinstance(expr, ast.UnaryOp)
                            and isinstance(expr.op, (ast.USub, ast.UAdd))
                            and isinstance(expr.operand, ast.Constant)
                            and isinstance(
                                expr.operand.value, (int, float, complex))
                            and not isinstance(
                                expr.operand.value, bool)):
                        value = expr.operand.value
                        return True, (
                            -value if isinstance(expr.op, ast.USub)
                            else value)
                    return False, None

                is_const_slice, slice_value = _const_value(node.slice)
                container = node.value
                if isinstance(container, ast.Dict):
                    def _dict_may_be_param(dict_node):
                        # **inner 字面量 dict 展開：inner 鍵併入外層
                        # dict，索引可直接選中 inner 的值（inner 本身
                        # 為新 dict、非參數物件，對其整體呼叫
                        # _rhs_may_be_param 恆 False），故遞迴沿用
                        # 同一索引比對邏輯進入 inner。
                        if not is_const_slice:
                            # 非 const 索引執行期可能命中任一鍵：任一值
                            # 可能為參數本身即保留（may-alias）。
                            for key_node, item in zip(
                                    dict_node.keys, dict_node.values):
                                if (key_node is None
                                        and isinstance(item, ast.Dict)):
                                    if _dict_may_be_param(item):
                                        return True
                                elif _rhs_may_be_param(item, name):
                                    return True
                            return False
                        # const 索引僅選擇相符鍵：相符 const 鍵的值可能
                        # 為參數本身才保留；無相符 const 鍵而存在非
                        # const 鍵時，鍵執行期可能相符，同樣保留（**
                        # 非字面量展開以其值判定、**字面量 inner dict
                        # 遞迴以上方分支比對 inner 鍵後判定）。
                        for key_node, item in zip(
                                dict_node.keys, dict_node.values):
                            if (key_node is None
                                    and isinstance(item, ast.Dict)):
                                if _dict_may_be_param(item):
                                    return True
                                continue
                            is_const_key, key_value = (
                                (False, None) if key_node is None
                                else _const_value(key_node))
                            if (not is_const_key
                                    or key_value == slice_value):
                                if _rhs_may_be_param(item, name):
                                    return True
                        return False

                    return _dict_may_be_param(container)
                if isinstance(container, (ast.List, ast.Tuple)):
                    # const 索引維持既有任一元素判定；非 const 索引
                    # 執行期可能選中任一元素，含 may-be-param 元素
                    # 即保留。
                    return any(_rhs_may_be_param(item, name)
                               for item in container.elts)
                return False
            return False

        def _apply_target(target, kind, state, value=None):
            # kind: assign／ann（帶值）／named／aug／delete；state 為
            # 當前路徑的 caller_bound 複本／集合，就地增刪參數。
            # identity 重綁（Name 目標與 RHS 根名同名且仍 caller-bound）
            # 不離開集合；Tuple 目標與等長 Tuple 右值逐對傳遞右值。
            if isinstance(target, (ast.Tuple, ast.List)):
                effective = (
                    _unwrap_named_expr(value) if value is not None else None)
                paired = (
                    isinstance(effective, (ast.Tuple, ast.List))
                    and len(target.elts) == len(effective.elts)
                    and not any(isinstance(element, ast.Starred)
                                for element in target.elts)
                    and not any(isinstance(element, ast.Starred)
                                for element in effective.elts))
                for index, element in enumerate(target.elts):
                    _apply_target(
                        element, kind, state,
                        effective.elts[index] if paired else None)
            elif isinstance(target, ast.Starred):
                _apply_target(target.value, kind, state)
            elif isinstance(target, ast.Name):
                if kind == 'aug':
                    if (target.id in param_names
                            and target.id in state):
                        param_mutated.add(target.id)
                    if (target.id in global_declared
                            and target.id in _KNOWN_FIELD_SET):
                        global_known.add(target.id)
                else:
                    identity = False
                    if kind != 'delete' and value is not None:
                        identity = _rhs_may_be_param(
                            value, target.id)
                    if target.id in param_names and not identity:
                        state.discard(target.id)
                    if (kind in ('assign', 'ann', 'named')
                            and target.id in global_declared
                            and target.id in _KNOWN_FIELD_SET):
                        global_known.add(target.id)
            elif isinstance(target, (ast.Subscript, ast.Attribute)):
                for candidate in _expr_candidate_names(target):
                    _note_candidate(candidate, state)

        def _receiver_candidates(expr):
            # 本體 receiver 候選根名：沿 Attribute／Subscript 鏈下探，
            # 字面量容器元素／值遞迴（含巢狀，保守 may-alias）
            names = set()

            def _visit_receiver(node):
                node = _unwrap_named_expr(node)
                while isinstance(node, (ast.Attribute, ast.Subscript)):
                    node = _unwrap_named_expr(node.value)
                if isinstance(node, ast.Name):
                    names.add(node.id)
                elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                    for element in node.elts:
                        _visit_receiver(element)
                elif isinstance(node, ast.Dict):
                    for value_expr in node.values:
                        if value_expr is not None:
                            _visit_receiver(value_expr)
                elif isinstance(node, ast.Starred):
                    _visit_receiver(node.value)
                elif isinstance(node, ast.IfExp):
                    _visit_receiver(node.body)
                    _visit_receiver(node.orelse)
                elif isinstance(node, ast.BoolOp):
                    for sub_value in node.values:
                        _visit_receiver(sub_value)

            _visit_receiver(expr)
            return names

        def _apply_call(node, state):
            nonlocal body_has_opaque
            if _opaque_call_name(node) is not None:
                body_has_opaque = True
            func = _unwrap_named_expr(node.func)
            if not (isinstance(func, ast.Attribute)
                    and func.attr in _MUTATING_METHODS):
                return
            for candidate in _expr_candidate_names(func.value):
                _note_candidate(candidate, state)
            for candidate in _receiver_candidates(func.value):
                _note_candidate(candidate, state)
            receiver = _unwrap_named_expr(func.value)
            unbound = (
                (isinstance(receiver, ast.Name)
                 and receiver.id in {'list', 'set', 'dict'})
                or (isinstance(receiver, ast.Attribute)
                    and receiver.attr in {'list', 'set', 'dict'}
                    and any(candidate in ('builtins', '__builtins__')
                            or candidate in builtins_alias
                            for candidate in _expr_candidate_names(
                                receiver.value))))
            if unbound and node.args:
                for candidate in _expr_candidate_names(node.args[0]):
                    _note_candidate(candidate, state)

        def _walk_target_exprs(target, state):
            if isinstance(target, ast.Subscript):
                state = _walk(target.value, state)
                state = _walk(target.slice, state)
            elif isinstance(target, ast.Attribute):
                state = _walk(target.value, state)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for element in target.elts:
                    state = _walk_target_exprs(element, state)
            elif isinstance(target, ast.Starred):
                state = _walk_target_exprs(target.value, state)
            elif isinstance(target, ast.NamedExpr):
                state = _walk(target, state)
            return state

        def _walk_scoped_header(node, state):
            if isinstance(node, ast.Lambda):
                for default in node.args.defaults:
                    state = _walk(default, state)
                for kw_default in node.args.kw_defaults:
                    if kw_default is not None:
                        state = _walk(kw_default, state)
                return state
            for decorator in node.decorator_list:
                state = _walk(decorator, state)
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    state = _walk(base, state)
                for keyword in node.keywords:
                    state = _walk(keyword.value, state)
                return state
            for default in node.args.defaults:
                state = _walk(default, state)
            for kw_default in node.args.kw_defaults:
                if kw_default is not None:
                    state = _walk(kw_default, state)
            for argument in (
                    *node.args.posonlyargs, *node.args.args,
                    *node.args.kwonlyargs, node.args.vararg,
                    node.args.kwarg):
                if argument is not None and argument.annotation is not None:
                    state = _walk(argument.annotation, state)
            if node.returns is not None:
                state = _walk(node.returns, state)
            return state

        def _walk_block(statements, state):
            for statement in statements:
                state = _walk(statement, state)
            return state

        def _walk(node, state):
            # 路徑敏感線程：直線敘述循序回傳新狀態；條件分支各走
            # 複本後聯集合併（may-alias），累計器全路徑累積。state
            # 參數集合元素僅增刪於複本／循序狀態，不回溯已走路徑。
            if node is None:
                return state
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef, ast.Lambda)):
                state = _walk_scoped_header(node, state)
                # def／class 名稱綁定於標頭求值後發生：同名參數於
                # 直線路徑離開 caller_bound，條件分支由聯集合併
                # 保留 may-alias（見各分支）。
                if isinstance(node, (ast.FunctionDef,
                                     ast.AsyncFunctionDef, ast.ClassDef)):
                    if node.name in param_names:
                        state.discard(node.name)
                    # global 宣告已知欄位被 def/class 名稱重綁即寫入
                    if node.name in global_declared:
                        global_known.add(node.name)
                return state
            if (typealias_type is not None
                    and isinstance(node, typealias_type)):
                for type_param in getattr(node, 'type_params', ()):
                    state = _walk(type_param, state)
                state = _walk(node.value, state)
                if (isinstance(node.name, ast.Name)
                        and node.name.id in param_names):
                    state.discard(node.name.id)
                return state
            if isinstance(node, ast.Global):
                for global_name in node.names:
                    if global_name in _KNOWN_FIELD_SET:
                        global_declared.add(global_name)
                return state
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == '*':
                        continue
                    if isinstance(node, ast.Import):
                        bound_name = alias.name.split('.')[0]
                    else:
                        bound_name = alias.name
                    if alias.asname is not None:
                        bound_name = alias.asname
                    if bound_name in param_names:
                        state.discard(bound_name)
                    # global 宣告已知欄位被 import 名稱重綁即寫入
                    if bound_name in global_declared:
                        global_known.add(bound_name)
                return state
            if isinstance(node, ast.Assign):
                state = _walk(node.value, state)
                for target in node.targets:
                    state = _walk_target_exprs(target, state)
                for target in node.targets:
                    _apply_target(target, 'assign', state, node.value)
                return state
            if isinstance(node, ast.AnnAssign):
                state = _walk(node.annotation, state)
                if node.value is not None:
                    state = _walk(node.value, state)
                    state = _walk_target_exprs(node.target, state)
                    _apply_target(node.target, 'ann', state, node.value)
                return state
            if isinstance(node, ast.AugAssign):
                state = _walk(node.value, state)
                state = _walk_target_exprs(node.target, state)
                _apply_target(node.target, 'aug', state, node.value)
                return state
            if isinstance(node, ast.Delete):
                for target in node.targets:
                    state = _walk_target_exprs(target, state)
                for target in node.targets:
                    _apply_target(target, 'delete', state)
                return state
            if isinstance(node, ast.NamedExpr):
                state = _walk(node.value, state)
                _apply_target(node.target, 'named', state, node.value)
                return state
            if isinstance(node, ast.Call):
                state = _walk(node.func, state)
                for arg in node.args:
                    state = _walk(arg, state)
                for keyword in node.keywords:
                    state = _walk(keyword.value, state)
                _apply_call(node, state)
                return state
            if isinstance(node, ast.If):
                state = _walk(node.test, state)
                body_state = _walk_block(node.body, set(state))
                else_state = _walk_block(node.orelse, set(state))
                return body_state | else_state
            if isinstance(node, (ast.For, ast.AsyncFor)):
                state = _walk(node.iter, state)
                # for 目標 may-bind（零次迭代不綁）：不移出參數
                # caller_bound；global 宣告名則 may-write 污點化。
                _note_global_target(node.target)
                body_state = _walk_target_exprs(node.target, set(state))
                body_state = _walk_block(node.body, body_state)
                else_state = _walk_block(node.orelse, set(state))
                return state | body_state | else_state
            if isinstance(node, ast.While):
                state = _walk(node.test, state)
                body_state = _walk_block(node.body, set(state))
                else_state = _walk_block(node.orelse, set(state))
                return state | body_state | else_state
            try_types = (ast.Try,) if try_star_type is None else (
                ast.Try, try_star_type)
            if isinstance(node, try_types):
                body_state = _walk_block(node.body, set(state))
                handler_states = [
                    _walk(handler, set(state)) for handler in node.handlers]
                else_state = _walk_block(node.orelse, set(body_state))
                merged = set(state) | body_state | else_state
                for handler_state in handler_states:
                    merged |= handler_state
                if node.finalbody:
                    # finally 恆執行：其結束狀態即結果（不聯集）
                    return _walk_block(node.finalbody, set(merged))
                return merged
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    state = _walk(item.context_expr, state)
                    if item.optional_vars is not None:
                        # with 目標 may-bind：不移出參數 caller_bound；
                        # global 宣告名 may-write 污點化。
                        _note_global_target(item.optional_vars)
                        state = _walk_target_exprs(
                            item.optional_vars, state)
                body_state = _walk_block(node.body, set(state))
                return state | body_state
            if isinstance(node, ast.ExceptHandler):
                if node.type is not None:
                    state = _walk(node.type, state)
                # except 綁定 may 發生：global 宣告名 may-write
                if node.name is not None:
                    _note_global_name(node.name)
                return _walk_block(node.body, state)
            if match_type is not None and isinstance(node, match_type):
                state = _walk(node.subject, state)
                merged = set(state)
                for case in node.cases:
                    case_state = set(state)
                    # pattern 內值表達式（MatchValue／MatchClass.cls／
                    # MatchMapping 鍵）於比對時求值，循序走訪
                    for sub in ast.walk(case.pattern):
                        if isinstance(sub, ast.MatchValue):
                            case_state = _walk(sub.value, case_state)
                        elif isinstance(sub, ast.MatchClass):
                            cls_expr = getattr(sub, 'cls', None)
                            if cls_expr is not None:
                                case_state = _walk(cls_expr, case_state)
                        elif isinstance(sub, ast.MatchMapping):
                            for key_expr in sub.keys:
                                if key_expr is not None:
                                    case_state = _walk(key_expr, case_state)
                    # match 捕獲 may-bind：不移出 caller_bound；
                    # global 宣告捕獲名 may-write 污點化
                    _note_global_pattern(case.pattern)
                    if case.guard is not None:
                        case_state = _walk(case.guard, case_state)
                    case_state = _walk_block(case.body, case_state)
                    merged |= case_state
                return merged
            if isinstance(node, comprehension_types):
                # comprehension 於複本走訪後聯集合併：walrus 等
                # 綁定可能因零次迭代／短路未執行，不得永久離開
                comp_state = _walk_block(
                    list(ast.iter_child_nodes(node)), set(state))
                return state | comp_state
            if isinstance(node, ast.IfExp):
                state = _walk(node.test, state)
                body_state = _walk(node.body, set(state))
                else_state = _walk(node.orelse, set(state))
                return body_state | else_state
            if isinstance(node, ast.BoolOp):
                for index, sub_value in enumerate(node.values):
                    if index == 0:
                        state = _walk(sub_value, state)
                    else:
                        # 短路後續運算元可能未執行：複本走訪聯集
                        state = state | _walk(sub_value, set(state))
                return state
            for child in ast.iter_child_nodes(node):
                state = _walk(child, state)
            return state

        if isinstance(func_node, ast.Lambda):
            # lambda 本體為單一表達式（路徑狀態以累計器為準）
            _walk(func_node.body, set(param_names))
        else:
            _walk_block(func_node.body, set(param_names))
        info = {
            'params_pos': params_pos,
            'global_known': global_known,
            'param_mutated': param_mutated,
            'body_direct': body_direct,
            'body_has_opaque': body_has_opaque,
            'vararg_name': vararg_name,
            'kwarg_name': kwarg_name,
            'is_staticmethod': is_staticmethod,
            'is_classmethod': is_classmethod,
        }
        _func_info_cache[id(func_node)] = info
        return info

    def _analyze_lambda(lambda_node):
        # lambda 污點分析：參數／vararg／kwarg／kwonly 名稱與本體單一
        # 表達式的 mutating receiver／直接已知欄位／收窄不透明呼叫語意
        # 與本地函式相同，global 欄位不適用（本體無 Global 陳述）。
        # 依 id 快取與 _analyze_local_func 共用。
        return _analyze_local_func(lambda_node)

    def _known_fields_in_call(node):
        found = []

        def _add_found(name):
            if name not in found:
                found.append(name)

        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                present = [name for name in SETTINGS_FIELDS if name in sub.value]
                present.sort(key=lambda name: sub.value.find(name))
                for name in present:
                    _add_found(name)
            elif isinstance(sub, ast.Name) and sub.id in _KNOWN_FIELD_SET:
                _add_found(sub.id)
        return found

    def _is_extended_opaque_call(node):
        # 收窄不透明呼叫的擴充形式：追蹤中的不透明別名（builtins
        # 屬性形式已含於上方收窄比對）、以常數不透明
        # 名稱為鍵的 builtins 字典 subscript 形式、getattr 取不透明
        #  callable 的呼叫形式。
        if _opaque_call_name(node) is not None:
            return True
        func = _unwrap_named_expr(node.func)
        if func is not node.func:
            # 函式位置含 NamedExpr 層時，目標層與值層候選名任一為
            # 不透明名／別名即按不透明處理（值層形狀另由下方剝除
            # 層分支涵蓋）。
            for candidate in _expr_candidate_names(node.func):
                if (candidate in opaque_alias
                        or candidate in _OPAQUE_CALL_NAMES):
                    return True
        if isinstance(func, ast.Name) and func.id in opaque_alias:
            return True
        if (isinstance(func, ast.Subscript)
                and isinstance(func.slice, ast.Constant)
                and isinstance(func.slice.value, str)
                and func.slice.value in _OPAQUE_CALL_NAMES):
            if any(candidate in ('builtins', '__builtins__')
                   or candidate in builtins_alias
                   or candidate in dict_alias
                   for candidate in _expr_candidate_names(func.value)):
                return True
            if _base_is_opaque_dict(func.value):
                return True
            if (isinstance(func.value, ast.Call)
                    and _is_dict_provider_expr(func.value)):
                return True
        if (isinstance(func, ast.Call) and _is_getattr_call(func)
                and len(func.args) >= 2
                and isinstance(func.args[1], ast.Constant)
                and isinstance(func.args[1].value, str)
                and func.args[1].value in _OPAQUE_CALL_NAMES):
            return True
        return False

    _DICT_PROVIDER_METHODS = frozenset({
        'update', 'setdefault', 'pop', '__setitem__'})

    _local_agg_cache = {}
    _lambda_agg_cache = {}
    _method_node_agg_cache = {}
    _method_agg_cache = {}

    def _aggregate_infos(infos):
        # 同名定義聚合（B）：各定義的 global／本體直接欄位、mutated
        # 位置索引（於各自 params_pos 中的索引）、mutated 參數名
        # （含 kwonly／vararg／kwarg 名）與 vararg／kwarg 旗標取聯集；
        # vararg 鬆散門檻取各 vararg-mutated 定義的位置參數數最小值，
        # 與逐定義對映的聯集語意一致。聚合後每呼叫點僅套用一次。
        direct_fields = set()
        mutated_names = set()
        mutated_indices = set()
        vararg_mutated = False
        kwarg_mutated = False
        vararg_min_pos = None
        any_opaque = False
        for info in infos:
            direct_fields.update(
                info.get('global_known', ()) | info.get('body_direct', ()))
            if info.get('body_has_opaque'):
                any_opaque = True
            params_pos = info.get('params_pos', ())
            param_mutated = info.get('param_mutated', ())
            for param_name in param_mutated:
                mutated_names.add(param_name)
                if param_name in params_pos:
                    mutated_indices.add(params_pos.index(param_name))
            vararg_name = info.get('vararg_name')
            if vararg_name is not None and vararg_name in param_mutated:
                vararg_mutated = True
                vararg_min_pos = (
                    len(params_pos) if vararg_min_pos is None
                    else min(vararg_min_pos, len(params_pos)))
            kwarg_name = info.get('kwarg_name')
            if kwarg_name is not None and kwarg_name in param_mutated:
                kwarg_mutated = True
        return {
            'direct_fields': direct_fields,
            'mutated_names': mutated_names,
            'mutated_indices': mutated_indices,
            'vararg_mutated': vararg_mutated,
            'kwarg_mutated': kwarg_mutated,
            'vararg_min_pos': vararg_min_pos,
            'any_opaque': any_opaque,
        }

    def _aggregated_for_def(def_name):
        # 同名定義聚合快取：首次呼叫彙總全部定義（O(n)），後續呼叫
        # 點 O(1) 套用，避免逐呼叫點重走全部同名定義的二次耗時。
        if def_name not in _local_agg_cache:
            _local_agg_cache[def_name] = _aggregate_infos([
                _analyze_local_func(func_node)
                for func_node in local_funcs.get(def_name, ())])
        return _local_agg_cache[def_name]

    def _agg_for_lambda_node(lambda_node):
        _cache_key = id(lambda_node)
        if _cache_key not in _lambda_agg_cache:
            _lambda_agg_cache[_cache_key] = _aggregate_infos(
                [_analyze_lambda(lambda_node)])
        return _lambda_agg_cache[_cache_key]

    def _merge_agg(_old_agg, _new_agg):
        # 兩聚合資訊聯集（增量維護用）：集合取聯集、vararg 門檻取
        # 最小非 None、旗標取或；不就地改寫入參（lambda_agg 值經
        # undo log 以引用還原，須不可變）。
        if _old_agg is None:
            return _new_agg
        if _old_agg['vararg_min_pos'] is None:
            _vararg_min_pos = _new_agg['vararg_min_pos']
        elif _new_agg['vararg_min_pos'] is None:
            _vararg_min_pos = _old_agg['vararg_min_pos']
        else:
            _vararg_min_pos = min(
                _old_agg['vararg_min_pos'], _new_agg['vararg_min_pos'])
        return {
            'direct_fields': (
                _old_agg['direct_fields'] | _new_agg['direct_fields']),
            'mutated_names': (
                _old_agg['mutated_names'] | _new_agg['mutated_names']),
            'mutated_indices': (
                _old_agg['mutated_indices']
                | _new_agg['mutated_indices']),
            'vararg_mutated': (
                _old_agg['vararg_mutated'] or _new_agg['vararg_mutated']),
            'kwarg_mutated': (
                _old_agg['kwarg_mutated'] or _new_agg['kwarg_mutated']),
            'vararg_min_pos': _vararg_min_pos,
            'any_opaque': _old_agg['any_opaque'] or _new_agg['any_opaque'],
        }

    def _agg_for_lambda_list(lambda_nodes):
        # 無條件重綁時的聚合重算（自新清單彙總；單一節點清單為常態，
        # 多節點來自名稱複製）。條件式 may-add 走 lambda_agg 增量
        # union，不經此路徑。
        return _aggregate_infos([
            _analyze_lambda(lambda_node)
            for lambda_node in lambda_nodes])

    def _apply_call_mapping(node, agg):
        # 聚合對映套用一次（正規保序＋冪等加入）：本體直接／global
        # 欄位直接命中；位置索引與關鍵字名對映回呼叫端欄位；
        # vararg-mutated 時門檻之後的位置論證（含 Starred）鬆散命中，
        # kwarg-mutated 時全部關鍵字值鬆散命中；呼叫端 Starred 之後
        # 位置無法對映時亦鬆散命中（既有語意保留）。
        _add_fields(agg['direct_fields'])
        if (agg['mutated_names'] or agg['vararg_mutated']
                or agg['kwarg_mutated']):
            starred_seen = False
            for index, arg in enumerate(node.args):
                if isinstance(arg, ast.Starred):
                    starred_seen = True
                    _add_fields(_fields_for_arg(arg)
                                | _loose_fields_in_expr(arg.value))
                elif starred_seen:
                    _add_fields(_fields_for_arg(arg)
                                | _loose_fields_in_expr(arg))
                elif index in agg['mutated_indices']:
                    _add_fields(_fields_for_arg(arg))
                elif (agg['vararg_mutated']
                        and agg['vararg_min_pos'] is not None
                        and index >= agg['vararg_min_pos']):
                    _add_fields(_fields_for_arg(arg)
                                | _loose_fields_in_expr(arg))
            for keyword in node.keywords:
                if keyword.arg is None:
                    _add_fields(_fields_for_arg(keyword.value)
                                | _loose_fields_in_expr(keyword.value))
                elif agg['kwarg_mutated']:
                    _add_fields(_fields_for_arg(keyword.value)
                                | _loose_fields_in_expr(keyword.value))
                elif keyword.arg in agg['mutated_names']:
                    _add_fields(_fields_for_arg(keyword.value))
        return agg['any_opaque']

    def _method_node_agg(method_node, receiver_is_class_name):
        # 單一方法節點聚合（逐節點快取，依 receiver 形式決定首參
        # 排除）：staticmethod 一律不排除；類別名未綁定形式不排
        # 除（顯式 self），但 classmethod 仍排除（cls 由類別綁
        # 定）；其餘實例／建構／變數形式排除 self／cls。
        info = _analyze_local_func(method_node)
        if info.get('is_staticmethod'):
            _drop_first = False
        elif receiver_is_class_name \
                and not info.get('is_classmethod'):
            _drop_first = False
        else:
            _drop_first = True
        _cache_key = (id(method_node), _drop_first)
        _node_agg = _method_node_agg_cache.get(_cache_key)
        if _node_agg is None:
            adjusted = dict(info)
            _params = list(info.get('params_pos', ()))
            adjusted['params_pos'] = (
                _params[1:] if _drop_first else _params)
            _node_agg = _aggregate_infos([adjusted])
            _method_node_agg_cache[_cache_key] = _node_agg
        return _node_agg

    def _combined_method_agg(class_set, method_name,
                             receiver_is_class):
        # 組合聚合快取（_method_agg_cache）：以候選類別集合
        # （frozenset 快照鍵）、方法名與 receiver 形式為鍵，首次
        # 計算跨類別／跨版本聯集後跨呼叫點共享；無命中方法亦
        # 快取 None。local_classes 於預掃後靜態不變（純衍生狀
        # 態、不入快照），故快取跨掃描維持有效。傳入集合須為
        # frozenset。
        _key = (class_set, method_name, receiver_is_class)
        if _key in _method_agg_cache:
            return _method_agg_cache[_key]
        _combined_agg = None
        for _class_name in class_set:
            for _methods in local_classes.get(_class_name, ()):
                _method_node = _methods.get(method_name)
                if _method_node is None:
                    continue
                _node_agg = _method_node_agg(
                    _method_node, receiver_is_class)
                _combined_agg = (
                    _node_agg if _combined_agg is None
                    else _merge_agg(_combined_agg, _node_agg))
        _method_agg_cache[_key] = _combined_agg
        return _combined_agg

    # instance_agg 共享內層 dict 快取：per-class 內層為單一類別
    # 全部版本聯集（變數 receiver 形式，鍵 (方法名, False)），
    # combined 內層為候選集合聯集（鍵 frozenset 候選集）。兩者
    # 建立後永不就地修改（聯集皆建新 dict、新 agg 經
    # _merge_agg 回傳新 dict），instance_agg[name] 直接引用
    # 共享 dict（經 _t_set 登錄，類別窗口還原僅換回引用）：
    # 單一候選者重加（reset 後條件再加同類別）O(1) 命中；
    # 增長型候選集經子集合快取複本增量合併新類別（複本建新
    # dict，不寫回子集合快取條目）。首次建構成本：per-class
    # 內層 O(該類別方法數)、combined 內層 O(各候選類別方法
    # 數總和）；同集合後續重加 O(1)。
    _class_inner_agg_cache = {}
    _class_set_inner_cache = {}

    def _per_class_inner(class_name, receiver_is_class=False):
        _key = (class_name, receiver_is_class)
        _inner = _class_inner_agg_cache.get(_key)
        if _inner is not None:
            return _inner
        _method_names = set()
        for _methods in local_classes.get(class_name, ()):
            _method_names.update(_methods)
        _inner = {}
        _class_set = frozenset((class_name,))
        for _method_name in _method_names:
            _agg = _combined_method_agg(
                _class_set, _method_name, receiver_is_class)
            if _agg is not None:
                _inner[(_method_name, receiver_is_class)] = _agg
        _class_inner_agg_cache[_key] = _inner
        return _inner

    def _cached_inner_for(class_set):
        # 僅查既有共享內層（不建構）：單一候選查 per-class
        # 快取、多候選查 combined 快取，無則 None（空集合回 {}）。
        if not class_set:
            return {}
        if len(class_set) == 1:
            return _class_inner_agg_cache.get(
                (next(iter(class_set)), False))
        return _class_set_inner_cache.get(class_set)

    def _instance_inner_for(class_set, added_classes=()):
        # 候選集合（frozenset）的變數 receiver 共享內層 dict；
        # added_classes 為本次新增候選（子集合快取命中時以其
        # 複本增量合併，避免全量重併）。
        if not class_set:
            return {}
        if len(class_set) == 1:
            return _per_class_inner(next(iter(class_set)), False)
        _inner = _class_set_inner_cache.get(class_set)
        if _inner is not None:
            return _inner
        if added_classes:
            _subset = class_set - frozenset(added_classes)
            _subset_inner = (
                _cached_inner_for(_subset) if _subset else None)
            if _subset_inner is not None:
                _inner = dict(_subset_inner)
                for _class_name in added_classes:
                    for _agg_key, _agg in _per_class_inner(
                            _class_name, False).items():
                        _existing_agg = _inner.get(_agg_key)
                        _inner[_agg_key] = (
                            _agg if _existing_agg is None
                            else _merge_agg(_existing_agg, _agg))
        if _inner is None:
            _inner = {}
            for _class_name in class_set:
                for _agg_key, _agg in _per_class_inner(
                        _class_name, False).items():
                    _existing_agg = _inner.get(_agg_key)
                    _inner[_agg_key] = (
                        _agg if _existing_agg is None
                        else _merge_agg(_existing_agg, _agg))
        _class_set_inner_cache[class_set] = _inner
        return _inner

    def _refresh_instance_agg(name, added_classes=()):
        # instance_agg[name] 換為候選集合最新狀態的共享內層
        # dict（經 _t_set 登錄，快照還原回復舊引用；共享 dict
        # 本身不入 undo log、建立後不修改）。
        _candidates = instance_alias.get(name)
        if _candidates is None:
            return
        _t_set(
            instance_agg, name,
            _instance_inner_for(
                frozenset(_candidates), added_classes))

    def _method_agg_for_call(func):
        # 方法呼叫解析：receiver 為追蹤中實例名（instance_agg 增量聚合 O(1) 讀取）、
        # 直接建構呼叫（``C().m(...)``），或本地類別名本身
        # （``C.m(...)`` 未綁定形式，顯式 self 耗用 arg0）。attr 命中
        # 任一候選類別任一版本的方法時，跨版本聯集聚合；首參排除
        # 規則：staticmethod 一律不排除（無 receiver 綁定）；未綁定
        # 類別名形式不排除（顯式 self），但 classmethod 仍排除
        # （cls 由類別綁定）；其餘實例／建構例排除 self／cls。
        if not isinstance(func, ast.Attribute):
            return None
        receiver = _unwrap_named_expr(func.value)
        if isinstance(receiver, ast.Name) \
                and receiver.id in instance_alias:
            # 變數 receiver：instance_agg 增量聚合 O(1) 讀取，不
            # 逐呼叫點合併候選集合（無命中方法回 None）。類別名／
            # 建構例 receiver 候選集合為單一類別，續走下方組合
            # 快取路徑。
            return instance_agg.get(
                receiver.id, {}).get((func.attr, False))
        class_names = None
        receiver_is_class_name = False
        if isinstance(receiver, ast.Name) \
                and receiver.id in local_classes:
            class_names = {receiver.id}
            receiver_is_class_name = True
        elif isinstance(receiver, ast.Call):
            ctor = _unwrap_named_expr(receiver.func)
            if (isinstance(ctor, ast.Name)
                    and ctor.id in local_classes):
                class_names = {ctor.id}
        if not class_names:
            return None
        # 組合聚合快取（_combined_method_agg）：以候選類別集合
        # （frozenset 快照鍵，內容固定後引用留存於鍵中）、方法
        # 名與 receiver 形式（類別名未綁定 vs 實例／建構例，
        # 決定各版本首參排除與否；同一方法各版本 staticmethod
        # 旗標可異，排除與否逐節點由形式決定，故形式旗標入鍵
        # 而非單一 drop 值）為鍵，首次計算跨版本聯集後跨呼叫
        # 點共享；無命中方法亦快取 None。此快取鍵即
        # per-class／combined 內層建構的單方法聯集來源（單一
        # 候選集時為 per-class 聯集）。
        return _combined_method_agg(
            frozenset(class_names), func.attr,
            receiver_is_class_name)

    def _handle_local_func_call(node):
        # 本地可呼叫物件呼叫污點：本地函式／lambda／實例方法經
        # _apply_call_mapping 以聚合資訊套用（見該函式）。未知／
        # 匯入函式不追蹤傳入欄位（殘餘風險，純讀取內建如
        # len／join／print 須放行）。
        func = _unwrap_named_expr(node.func)
        any_opaque = False
        if isinstance(func, ast.Lambda):
            any_opaque = _apply_call_mapping(
                node, _agg_for_lambda_node(func))
            if any_opaque:
                opaque_unresolved.append(True)
            return
        method_agg = _method_agg_for_call(func)
        if method_agg is not None:
            any_opaque = _apply_call_mapping(node, method_agg)
            if any_opaque:
                opaque_unresolved.append(True)
            return
        def_agg_for_call = None
        lambda_agg_for_call = None
        if isinstance(func, ast.Name):
            if func.id in func_alias:
                # func_agg 隨 func_alias 增量維護，呼叫端 O(1)
                # 讀取，不逐呼叫點合併定義名集合；缺席時（保守
                # 回退）方自集合聯集重算。
                def_agg_for_call = func_agg.get(func.id)
                if def_agg_for_call is None:
                    for _def_name in func_alias[func.id]:
                        def_agg_for_call = _merge_agg(
                            def_agg_for_call,
                            _aggregated_for_def(_def_name))
            elif (func.id in local_funcs
                    and func.id not in local_shadowed):
                def_agg_for_call = _aggregated_for_def(func.id)
            if func.id in lambda_agg:
                # 增量聚合直接讀取 O(1)（無條件重綁時已重算、
                # 條件式 may-add 時已 union），不重走清單。
                lambda_agg_for_call = lambda_agg[func.id]
            elif func.id in lambda_alias:
                lambda_agg_for_call = _agg_for_lambda_list(
                    list(lambda_alias[func.id]))
        else:
            # 函式位置剝除 NamedExpr 層後非裸名時，候選名（目標層／
            # 值層根名）中任一本地函式／其別名／lambda 別名按本地
            # 呼叫處理（walrus 同表達式尚未追蹤時由值層命中）；函式
            # 與 lambda 各取首個命中候選（沿用既有優先序）。
            for candidate in _expr_candidate_names(node.func):
                if def_agg_for_call is None:
                    if candidate in func_alias:
                        def_agg_for_call = func_agg.get(candidate)
                        if def_agg_for_call is None:
                            for _def_name in func_alias[candidate]:
                                def_agg_for_call = _merge_agg(
                                    def_agg_for_call,
                                    _aggregated_for_def(_def_name))
                    elif (candidate in local_funcs
                            and candidate not in local_shadowed):
                        def_agg_for_call = _aggregated_for_def(candidate)
                if lambda_agg_for_call is None:
                    if candidate in lambda_agg:
                        lambda_agg_for_call = lambda_agg[candidate]
                    elif candidate in lambda_alias:
                        lambda_agg_for_call = _agg_for_lambda_list(
                            list(lambda_alias[candidate]))
                if def_agg_for_call is not None \
                        and lambda_agg_for_call is not None:
                    break
        if def_agg_for_call is not None and _apply_call_mapping(
                node, def_agg_for_call):
            any_opaque = True
        if lambda_agg_for_call is not None:
            if _apply_call_mapping(node, lambda_agg_for_call):
                any_opaque = True
        if any_opaque:
            opaque_unresolved.append(True)

    compound_types = (
        ast.If, ast.Try, ast.For, ast.While, ast.With,
        ast.AsyncFor, ast.AsyncWith,
    )
    try_star = getattr(ast, 'TryStar', None)
    if try_star is not None:
        compound_types = compound_types + (try_star,)
    match_type = getattr(ast, 'Match', None)
    if match_type is not None:
        compound_types = compound_types + (match_type,)
    pattern_types = tuple(
        pattern_type for pattern_type in (
            getattr(ast, 'MatchAs', None),
            getattr(ast, 'MatchStar', None),
            getattr(ast, 'MatchMapping', None),
        ) if pattern_type is not None)
    typealias_type = getattr(ast, 'TypeAlias', None)

    def _visit_scoped_defaults(arguments, in_block, opaque_resolved=False,
                               class_body=False):
        for default in arguments.defaults:
            _visit(default, in_block, opaque_resolved,
                   class_body=class_body)
        for kw_default in arguments.kw_defaults:
            if kw_default is not None:
                _visit(kw_default, in_block, opaque_resolved,
                       class_body=class_body)

    def _visit(node, in_block, opaque_resolved=False, target_context=False,
               class_body=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # 標頭（decorator／defaults／標註／returns）先於名稱綁定
            # 求值：其內對舊綁定的別名呼叫（如 _e=eval 後
            # def _e(x=_e(...))) 須以綁定前狀態判定；名稱重綁（本體
            # 仍不下探；類別本體內的方法僅綁類別命名空間）於標頭
            # 走訪後 untrack。條件式 def may-only，不移除狀態、不
            # 解除影子（分支未執行時舊綁定仍在）。類別本體內的 def
            # 在快照窗口內 untrack 由外層還原模組狀態。
            for decorator in node.decorator_list:
                _visit(decorator, in_block, opaque_resolved,
                       class_body=class_body)
            _visit_scoped_defaults(node.args, in_block, opaque_resolved,
                                   class_body)
            # 標註在定義時亦於外層（模組）作用域求值，一併掃描
            all_args = (
                (*node.args.posonlyargs, *node.args.args,
                 *node.args.kwonlyargs, node.args.vararg, node.args.kwarg))
            for argument in all_args:
                if argument is not None and argument.annotation is not None:
                    _visit(argument.annotation, in_block, opaque_resolved,
                           class_body=class_body)
            if node.returns is not None:
                _visit(node.returns, in_block, opaque_resolved,
                       class_body=class_body)
            if node.name in _KNOWN_FIELD_SET and (
                    not class_body
                    or node.name in _current_class_globals()):
                _add(node.name)
            if not class_body and not in_block:
                _t_discard(local_shadowed, node.name)
            if not in_block:
                # 無條件 def 重綁 untrack 別名狀態（def 重新定義同名
                # 即新的本地函式）；條件式 def 為 may-only，不移除。
                _untrack(node.name)
                if class_body:
                    # 標頭求值後名稱綁定於類別命名空間：同名欄位其後
                    # 查閱為該定義，登記類別局部影子（global 宣告者
                    # 由 _register_class_shadow 排除）。
                    _register_class_shadow(node.name)
            return
        if isinstance(node, ast.ClassDef):
            # 定義名稱本身即模組層重綁；本體在類別建立時執行，屬
            # 已執行程式碼須掃描（class_body=True 傳播），但其中純
            # 名稱綁定僅屬類別命名空間（見 _add_from_target 守衛），
            # 本類別經 global 宣告者改綁模組層（見本體走訪的棧頂
            # 推入）。巢狀 ClassDef 的 decorator／bases 以外層
            # class_body 與外層棧頂走訪、其本體以 True 走訪並替換
            # 棧頂（非聯集）。
            # 標頭（decorator／bases／keywords）先於名稱綁定求值：
            # 其內舊綁定別名呼叫以綁定前狀態判定；untrack／影子
            # 登記於標頭走訪後、本體快照前進行（快照含 untrack 後
            # 狀態，模組層重綁於類別建立後持續有效；條件式 class
            # may-only，不 untrack、不加影子）。
            for decorator in node.decorator_list:
                _visit(decorator, in_block, opaque_resolved,
                       class_body=class_body)
            for base in node.bases:
                _visit(base, in_block, opaque_resolved,
                       class_body=class_body)
            for keyword in node.keywords:
                _visit(keyword.value, in_block, opaque_resolved,
                       class_body=class_body)
            if node.name in _KNOWN_FIELD_SET and (
                    not class_body
                    or node.name in _current_class_globals()):
                _add(node.name)
            if not in_block:
                _untrack(node.name)
                if class_body:
                    # 巢狀類別名於標頭求值、內層本體執行後綁定外層
                    # 類別命名空間：內層入棧前先登記外層影子（內層
                    # 本體另以空影子集入棧，不見外層影子）。
                    _register_class_shadow(node.name)
            if not class_body and not in_block and node.name in local_funcs:
                _t_add(local_shadowed, node.name)
            # 本體追蹤快照（undo log）：類別本體內的別名／影子變動
            # 僅在窗口內有效（同類別內循序別名＋改寫照常阻擋），走訪
            # 結束逆放還原模組追蹤狀態，類別本體不得污染模組層別名
            # 狀態；巢狀類別以 undo stack 深度遞迴成立。attr_alias／
            # attr_by_root 原則上不入 log（屬性儲存為持續副作用，類別
            # 本體內儲存亦持續；惟窗口內名稱重綁僅經 _t_set 換
            # token、還原時回復舊 token，del 刪除持續除外，見狀態
            # 註解）；decorator／bases／
            # keywords 已於快照前以模組狀態走訪。本體走訪期間推入
            # 本類別的 global 宣告集為棧頂（標頭／名稱檢查已於上方
            # 以外層棧頂判定），結束時與快照一併還原；還原後仍在棧
            # 頂期間重套本體結束時宣告 global 名稱（含非欄位名）的
            # 追蹤狀態，重套經 _t_* 登錄外層窗口（若巢狀）並傳遞
            # 保全名至外層保全集，使模組綁定效果於外層還原後仍存；
            # 純類別局部別名不重套、隨還原丟棄。影子棧於本體期間
            # 以空集入棧（外層影子不漏入內層本體）。異常時還原
            # 快照與各棧後續傳（undo stack 配平）。
            _declared, _declared_all = _collect_class_globals(node)
            _begin_snapshot()
            _class_global_stack.append(_declared)
            _class_global_all_stack.append(_declared_all)
            _class_preserve_stack.append(set(_declared_all))
            _class_shadow_stack.append(set())
            try:
                for statement in node.body:
                    _visit(statement, in_block, opaque_resolved,
                           class_body=True)
                _captured_names = frozenset(_class_preserve_stack[-1])
                _captured_globals = _capture_class_global_entries(
                    _captured_names)
            except BaseException:
                _class_shadow_stack.pop()
                _class_preserve_stack.pop()
                _class_global_all_stack.pop()
                _class_global_stack.pop()
                _restore_snapshot()
                raise
            _restore_snapshot()
            _apply_class_global_entries(_captured_globals)
            _class_preserve_stack.pop()
            if _class_preserve_stack:
                _class_preserve_stack[-1].update(_captured_names)
            _class_shadow_stack.pop()
            _class_global_all_stack.pop()
            _class_global_stack.pop()
            return
        if isinstance(node, ast.Lambda):
            _visit_scoped_defaults(node.args, in_block, opaque_resolved,
                                   class_body)
            return
        if typealias_type is not None and isinstance(node, typealias_type):
            # type_params／value 先於名稱綁定求值，舊綁定別名以
            # 綁定前狀態判定；綁定後無條件 untrack／影子登記，條件
            # 式 may-only 不移除、不加影子。
            for type_param in getattr(node, 'type_params', ()):
                _visit(type_param, in_block, opaque_resolved,
                       target_context, class_body)
            _visit(node.value, in_block, opaque_resolved,
                   target_context, class_body)
            if isinstance(node.name, ast.Name):
                if node.name.id in _KNOWN_FIELD_SET and (
                        not class_body
                        or node.name.id in _current_class_globals()):
                    _add(node.name.id)
                if not in_block:
                    _untrack(node.name.id)
                    if class_body:
                        _register_class_shadow(node.name.id)
                if (not class_body and not in_block
                        and node.name.id in local_funcs):
                    _t_add(local_shadowed, node.name.id)
            return
        # match 捕獲／ExceptHandler 綁定皆在 in_block 走訪之下，按
        # 條件式 may-only 語意不移除既有追蹤（fail-closed 方向：
        # 已知欄位名本身仍由下方分支阻擋）。
        if pattern_types and isinstance(node, pattern_types):
            bound_name = getattr(node, 'name', None)
            if bound_name is None:
                bound_name = getattr(node, 'rest', None)
            if bound_name in _KNOWN_FIELD_SET and (
                    not class_body
                    or bound_name in _current_class_globals()):
                _add(bound_name)
        if isinstance(node, ast.ExceptHandler):
            _except_name = getattr(node, 'name', None)
            if _except_name in _KNOWN_FIELD_SET and (
                    not class_body
                    or _except_name in _current_class_globals()):
                _add(_except_name)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if isinstance(node, ast.ImportFrom) and alias.name == '*':
                    # 星號匯入無法指名綁定，視為未指名不透明（類別
                    # 本體內的星號匯入同樣 fail-closed）
                    opaque_unresolved.append(True)
                    continue
                bound = alias.asname
                if bound is None:
                    # dotted import 無 asname 時綁定頂層名稱（如
                    # import FIELD.sub 綁定 FIELD）；ImportFrom 綁定名
                    # 本身無點號，維持 alias.name
                    if isinstance(node, ast.Import):
                        bound = alias.name.split('.')[0]
                    else:
                        bound = alias.name
                if bound in _KNOWN_FIELD_SET and (
                        not class_body
                        or bound in _current_class_globals()):
                    _add(bound)
                # 追蹤更新：無條件匯入重綁先 untrack 再依形式登記；
                # 條件式匯入 may-add only（不 untrack、不加影子）。
                if in_block:
                    if isinstance(node, ast.Import):
                        if alias.name == 'builtins':
                            _t_add(builtins_alias, bound)
                    elif (node.module == 'builtins'
                            and alias.name in _OPAQUE_CALL_NAMES):
                        _t_add(opaque_alias, bound)
                else:
                    if isinstance(node, ast.Import):
                        if alias.name == 'builtins':
                            _untrack(bound)
                            _t_add(builtins_alias, bound)
                        else:
                            _untrack(bound)
                    elif (node.module == 'builtins'
                            and alias.name in _OPAQUE_CALL_NAMES):
                        _untrack(bound)
                        _t_add(opaque_alias, bound)
                    else:
                        _untrack(bound)
                    if bound in local_funcs and bound not in func_alias:
                        _t_add(local_shadowed, bound)
                if class_body and not in_block:
                    _register_class_shadow(bound)
        # Subscript 常數鍵目標不論在頂層或區塊內都阻擋（僅鍵命中且
        # base 為不透明 dict 提供者時，見 _add_subscript_keys；一般
        # Name 目標在頂層為正常字面量指派，不在此分支處理；無值
        # AnnAssign 為純標註不綁定，豁免）
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _add_subscript_keys(target)
                _check_alias_dict_target(target, 'assign')
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            _add_subscript_keys(node.target)
            _check_alias_dict_target(node.target, 'assign')
        elif isinstance(node, ast.AugAssign):
            _add_subscript_keys(node.target)
            _check_alias_dict_target(node.target, 'aug')
            # 屬性增廣（_o.x += ...）就地改寫已儲存的欄位物件：
            # receiver 欄位聯集含 attr_alias 儲存（主 token 解析），
            # 對 Name／Subscript 目標亦冪等無害。
            _add_fields(_receiver_fields(node.target))
        child_opaque_resolved = opaque_resolved
        if isinstance(node, ast.Call) and _is_extended_opaque_call(node):
            implicated = _known_fields_in_call(node)
            for name in implicated:
                _add(name)
            if implicated:
                child_opaque_resolved = True
            elif not opaque_resolved:
                opaque_unresolved.append(True)
        if isinstance(node, ast.Call):
            _handle_local_func_call(node)
        # mutating 方法呼叫就地改寫 receiver：receiver 根名（或其欄位
        # 別名）為已知欄位時阻擋（函式／lambda 本體不下探，局部副本
        # 呼叫 root 非欄位名故放行）；未綁定形式
        # list/set/dict.method(FIELD, ...) 與
        # builtins.list/set/dict.method(FIELD, ...)（比照
        # _narrowed_call_name 的 builtins.* 收窄前例，含 builtins
        # 別名與 __builtins__）另以第一參數根名判定。具名讀取方法
        # 不在 _MUTATING_METHODS。
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _MUTATING_METHODS):
            # receiver 候選名聯集涵蓋 Attribute／Subscript 鏈與
            # NamedExpr 目標／值層（同表達式 walrus 尚未追蹤時命中），
            # 並聯集 _receiver_fields（索引字面量提取與屬性儲存形）
            _add_fields(_fields_for_expr(node.func.value)
                        | _receiver_fields(node.func.value))
            receiver = _unwrap_named_expr(node.func.value)
            unbound_receiver = (
                (isinstance(receiver, ast.Name)
                 and receiver.id in {'list', 'set', 'dict'})
                or (isinstance(receiver, ast.Attribute)
                    and receiver.attr in {'list', 'set', 'dict'}
                    and any(candidate in ('builtins', '__builtins__')
                            or candidate in builtins_alias
                            for candidate in _expr_candidate_names(
                                receiver.value))))
            if unbound_receiver and node.args:
                _add_fields(_fields_for_arg(node.args[0]))
        # dict 提供者的方法改寫（update/setdefault/pop/__setitem__）：
        # receiver 為 dict 提供者表達式時，依呼叫中可指認的已知欄位
        # 命中，否則不透明未解析。普通變數 dict receiver 未被追蹤
        # 為提供者，不觸發（保留普通 dict 放行）。
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _DICT_PROVIDER_METHODS
                and _is_dict_provider_expr(node.func.value)):
            implicated = _known_fields_in_call(node)
            for name in implicated:
                _add(name)
            if implicated:
                child_opaque_resolved = True
            elif not opaque_resolved:
                opaque_unresolved.append(True)
        if isinstance(node, ast.NamedExpr):
            # walrus 追蹤更新於入口：後續同表達式／陳述式中的別名
            # 命中以此狀態為準（條件式 walrus may-add only）
            _track_target(node.target, node.value, in_block)
            _add_from_target(node.target, class_body, 'assign')
            if class_body and not in_block:
                for _bound_name in _binding_names(node.target):
                    _register_class_shadow(_bound_name)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                _add_from_target(target, class_body, 'delete')
                if in_block:
                    # 條件式 del may-only：不 untrack、不加影子
                    continue
                if isinstance(target, ast.Name):
                    _untrack(target.id)
                    if class_body:
                        _unregister_class_shadow(target.id)
                    if target.id in local_funcs:
                        _t_add(local_shadowed, target.id)
                elif isinstance(target, (ast.Tuple, ast.List)):
                    for sub in ast.walk(target):
                        if isinstance(sub, ast.Name):
                            _untrack(sub.id)
                            if sub.id in local_funcs:
                                _t_add(local_shadowed, sub.id)
                    if class_body:
                        for _bound_name in _binding_names(target):
                            _unregister_class_shadow(_bound_name)
                elif isinstance(target, ast.Attribute):
                    _del_root = _unwrap_named_expr(target.value)
                    if isinstance(_del_root, ast.Name):
                        _erase_attr_entry(_del_root.id, target.attr)
        elif (in_block or _current_class_globals()) \
                and isinstance(node, ast.Assign):
            for target in node.targets:
                _add_from_target(target, class_body, 'assign')
        elif ((in_block or _current_class_globals())
                and isinstance(node, ast.AnnAssign)
                and node.value is not None):
            # 無值 AnnAssign 為純標註不綁定（含 TYPE_CHECKING 區塊），豁免
            _add_from_target(node.target, class_body, 'assign')
        elif (in_block or _current_class_globals()) \
                and isinstance(node, ast.AugAssign):
            _add_from_target(node.target, class_body, 'aug')
        if isinstance(node, (ast.For, ast.AsyncFor)):
            _add_from_target(node.target, class_body, 'assign')
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _add_from_target(item.optional_vars, class_body,
                                     'assign')
        child_in_block = in_block or isinstance(node, compound_types)
        # 指派目標與值分流走訪：target_context 僅在目標子樹為真，使
        # subscript 已知鍵的 resolved 抑制只適用指派目標（如
        # globals()['FIELD'] = v），純讀取（_x = globals()['FIELD']）
        # 仍按不透明呼叫未解析處理。
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _visit(target, child_in_block, child_opaque_resolved, True,
                       class_body)
            # 直接將 dict 提供者呼叫指派予單一名稱時，別名追蹤即為
            # 其解析（後續 dict 別名目標命中另行判定），不按裸
            # globals()/vars() 呼叫未解析處理。
            value_resolved = child_opaque_resolved or (
                _is_dict_provider_call(node.value)
                and any(isinstance(t, ast.Name) for t in node.targets))
            _visit(node.value, child_in_block, value_resolved, False,
                   class_body)
            for target in node.targets:
                _track_target(target, node.value, in_block)
            if class_body and not in_block:
                # 值求值並追蹤後才登記影子：同陳述右值內的同名改寫
                # 已以綁定前（模組）狀態判定，其後陳述方見局部綁定。
                for target in node.targets:
                    for _bound_name in _binding_names(target):
                        _register_class_shadow(_bound_name)
            return
        if isinstance(node, ast.AnnAssign):
            _visit(node.target, child_in_block, child_opaque_resolved, True,
                   class_body)
            _visit(node.annotation, child_in_block, child_opaque_resolved,
                   False, class_body)
            if node.value is not None:
                value_resolved = child_opaque_resolved or (
                    _is_dict_provider_call(node.value)
                    and isinstance(node.target, ast.Name))
                _visit(node.value, child_in_block, value_resolved, False,
                       class_body)
                _track_target(node.target, node.value, in_block)
                if class_body and not in_block:
                    for _bound_name in _binding_names(node.target):
                        _register_class_shadow(_bound_name)
            return
        if isinstance(node, ast.AugAssign):
            _visit(node.target, child_in_block, child_opaque_resolved, True,
                   class_body)
            _visit(node.value, child_in_block, child_opaque_resolved, False,
                   class_body)
            return
        if isinstance(node, ast.Delete):
            for target in node.targets:
                _visit(target, child_in_block, child_opaque_resolved, True,
                       class_body)
            return
        if isinstance(node, ast.NamedExpr):
            _visit(node.target, child_in_block, child_opaque_resolved, True,
                   class_body)
            value_resolved = child_opaque_resolved or (
                _is_dict_provider_call(node.value)
                and isinstance(node.target, ast.Name))
            _visit(node.value, child_in_block, value_resolved, False,
                   class_body)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            _visit(node.target, child_in_block, child_opaque_resolved, True,
                   class_body)
            _visit(node.iter, child_in_block, child_opaque_resolved, False,
                   class_body)
            # for 目標 may-bind（零次迭代不綁、迴圈後保留末元素）：
            # 絕不 untrack 既有追蹤；iter 為 List／Tuple／Set 字面量
            # 時依其元素子樹（任意巢狀 Name／Subscript 根）may-add
            # 欄位別名（裸名 iter 迭代欄位元素本身，不自其別名）。
            if isinstance(node.iter, (ast.List, ast.Tuple, ast.Set)):
                iter_fields = set()
                for element in node.iter.elts:
                    iter_fields.update(_fields_for_expr(element))
                    iter_fields.update(_loose_fields_in_expr(element))
                if iter_fields:
                    for bound_name in _binding_names(node.target):
                        _t_union(field_alias, bound_name, iter_fields)
            if class_body and not in_block:
                # iter 求值後目標綁定於類別命名空間（直下層級）：
                # 登記影子供迴圈後同名查閱抑制（global 宣告者排除）。
                for _bound_name in _binding_names(node.target):
                    _register_class_shadow(_bound_name)
            for child in (*node.body, *node.orelse):
                _visit(child, child_in_block, child_opaque_resolved, False,
                       class_body)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                _visit(item.context_expr, child_in_block,
                       child_opaque_resolved, False, class_body)
                if item.optional_vars is not None:
                    _visit(item.optional_vars, child_in_block,
                           child_opaque_resolved, True, class_body)
                    # with 目標 may-bind：絕不 untrack 既有追蹤；
                    # 依 context_expr 子樹候選名 may-add 欄位別名
                    # （如 nullcontext(FIELD) 的 __enter__ 回傳）。
                    context_fields = _fields_for_expr(item.context_expr)
                    context_fields.update(
                        _loose_fields_in_expr(item.context_expr))
                    if context_fields:
                        for bound_name in _binding_names(
                                item.optional_vars):
                            _t_union(
                                field_alias, bound_name, context_fields)
            if class_body and not in_block:
                for item in node.items:
                    if item.optional_vars is not None:
                        for _bound_name in _binding_names(
                                item.optional_vars):
                            _register_class_shadow(_bound_name)
            for child in node.body:
                _visit(child, child_in_block, child_opaque_resolved, False,
                       class_body)
            return
        if isinstance(node, ast.Subscript):
            # 已知常數鍵且 base 為不透明 dict 提供者（如 globals() 本身）
            # 時，受影響欄位已由鍵指出，內層呼叫視為 resolved；鍵本身
            # 不繼承 resolved。普通 dict 下標不抑制，base 內的裸名／
            # builtins 不透明呼叫仍按未解析處理。
            known_slice = (
                isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
                and node.slice.value in _KNOWN_FIELD_SET)
            _visit(node.value, child_in_block,
                   True if (known_slice and target_context
                            and _base_is_opaque_dict(node.value))
                   else child_opaque_resolved,
                   target_context, class_body)
            _visit(node.slice, child_in_block, False, False, class_body)
        elif isinstance(node, (ast.ListComp, ast.SetComp,
                               ast.GeneratorExp, ast.DictComp)):
            # comprehension 自身作用域：僅最外層 iter 於外圍（類別
            # 本體）作用域求值，其餘部分（elt／key／value、其餘
            # iter／ifs 與目標）看不到類別命名空間、影子抑制不生效；
            # 走訪順序與既有 generic 分支一致（元素先於 generators）。
            def _visit_shadow_hidden(_child):
                _shadow_block_depth[0] += 1
                try:
                    _visit(_child, child_in_block, child_opaque_resolved,
                           target_context, class_body)
                finally:
                    _shadow_block_depth[0] -= 1

            if isinstance(node, ast.DictComp):
                _visit_shadow_hidden(node.key)
                _visit_shadow_hidden(node.value)
            else:
                _visit_shadow_hidden(node.elt)
            for _gen_index, _generator in enumerate(node.generators):
                _visit_shadow_hidden(_generator.target)
                if _gen_index == 0:
                    _visit(_generator.iter, child_in_block,
                           child_opaque_resolved, target_context,
                           class_body)
                else:
                    _visit_shadow_hidden(_generator.iter)
                for _generator_if in _generator.ifs:
                    _visit_shadow_hidden(_generator_if)
        else:
            for child in ast.iter_child_nodes(node):
                _visit(child, child_in_block, child_opaque_resolved,
                       target_context, class_body)

    for statement in tree.body:
        _visit(statement, False)
    return tuple(blocked), bool(opaque_unresolved)


def load_settings(directory=None):
    """從設定目錄載入 ``Settings``。

    ``directory`` 可為 ``str``／``Path``；``None`` 時以本模組所在
    目錄為設定目錄（對照現行以腳本目錄執行／import config 的慣例）。
    優先序：``config.json`` 存在（lexists 語意：``exists()`` 或
    ``is_symlink()``，斷鏈 symlink 亦視為存在並走 JSON 讀取錯誤）
    → 解析 JSON（dict 根、未知鍵與重複
    鍵 raise ``SettingsError``，損壞不回退）；否則 ``config.py``
    存在（同 lexists 語意，斷鏈 symlink 走 ``config.py`` 讀取錯誤）以
    AST 字面量萃取（不執行原檔，非字面量指派的已知欄位列入回傳的
    ``Settings.skipped_fields``）；兩者皆無 → ``SettingsError``。
    欄位型別檢查與未提供欄位預設見 ``Settings`` docstring。

    ``config.py`` 路徑另併入阻擋掃描（``_scan_module_level``）：掃描
    命中的已知欄位一併列入 ``skipped_fields`` 且由萃取結果移除（退回
    預設值並可見回報，不再靜默採用／靜默套預設）。設計選擇：模組層
    不透明呼叫（``exec``／``eval``／``compile``／``globals``／
    ``locals``／``vars``／``setattr``，收窄比對見 ``_scan_module_level``）
    或星號匯入若常數論證指不出受影響欄位，load 直接 raise
    ``SettingsError`` 拒絕載入（fail-closed 量化行為），不併入
    ``skipped_fields``——因無從指名是哪個欄位被跳過。
    """
    if directory is None:
        base = Path(__file__).resolve().parent
    else:
        try:
            base = Path(directory)
        except TypeError:
            raise SettingsError('設定目錄不存在或不是目錄') from None
    if not base.is_dir():
        raise SettingsError('設定目錄不存在或不是目錄')
    json_path = base / 'config.json'
    py_path = base / 'config.py'
    if json_path.exists() or json_path.is_symlink():
        raw = _load_json_raw(json_path)
        source = 'json'
        skipped = ()
    elif py_path.exists() or py_path.is_symlink():
        tree = _parse_config_py(py_path)
        raw, extract_skipped = _extract_literals_from_tree(tree)
        try:
            blocked, opaque_unresolved = _scan_module_level(tree)
        except RecursionError:
            raise SettingsError('config.py 結構過深，拒絕載入') from None
        if opaque_unresolved:
            raise SettingsError(
                'config.py 含不透明呼叫或星號匯入'
                '（如 exec/eval/compile/globals/locals/vars/setattr），'
                '無法確定性載入')
        merged_skipped = list(blocked)
        for name in extract_skipped:
            if name not in merged_skipped:
                merged_skipped.append(name)
        for name in blocked:
            raw.pop(name, None)
        skipped = tuple(merged_skipped)
        source = 'py'
    else:
        raise SettingsError('設定目錄中找不到 config.json 或 config.py')
    normalized = _validate_and_normalize(raw)
    return Settings(**normalized, source=source, skipped_fields=skipped)


def _int_to_decimal_text(value):
    """以 divmod 1e9 分段將 int 轉為十進位文字（與 host 數字上限無關）。

    前提：``value`` 為 int（``type(value) is int``）。每段至多 9 位，
    ``str``／``f'{chunk:09d}'`` 只作用於小段，不觸發 host 的
    ``sys.get_int_max_str_digits`` 上限。
    """
    if value == 0:
        return '0'
    negative = value < 0
    remaining = -value if negative else value
    chunks = []
    while remaining:
        remaining, chunk = divmod(remaining, 1000000000)
        chunks.append(chunk)
    parts = [str(chunks[-1])]
    for chunk in reversed(chunks[:-1]):
        parts.append(f'{chunk:09d}')
    text = ''.join(parts)
    return f'-{text}' if negative else text


def _serialize_payload(payload):
    """``json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)``
    的 byte-exact 替代實作，僅供 ``json.dumps`` 因 host 整數位數上限
    拋 ``ValueError`` 時備援（轉換寫出路徑）。

    前提：``payload`` 為扁平 ``dict[str, str | int | float | list[str]]``
    （值型別與本模組 convert 的 payload 一致）。鍵依 ``sort_keys``
    語意排序；空 dict 為 ``'{}'``、空 list 為 ``'[]'``、非空 list 項目
    以 4 空格縮排、閉合以 2 空格；``type(v) is int`` 的值以
    ``_int_to_decimal_text`` 序列化，其餘字串／浮點值（含鍵與 list
    元素）逐值以 ``json.dumps(..., ensure_ascii=False)`` 序列化。
    """
    if not payload:
        return '{}'
    lines = []
    for key in sorted(payload):
        value = payload[key]
        if type(value) is int:
            value_text = _int_to_decimal_text(value)
        elif isinstance(value, list):
            if not value:
                value_text = '[]'
            else:
                items = ',\n'.join(
                    '    ' + json.dumps(item, ensure_ascii=False)
                    for item in value)
                value_text = '[\n' + items + '\n  ]'
        else:
            value_text = json.dumps(value, ensure_ascii=False)
        key_text = json.dumps(key, ensure_ascii=False)
        lines.append(f'  {key_text}: {value_text}')
    return '{\n' + ',\n'.join(lines) + '\n}'


def convert_config_py_to_json(py_path, json_path, force=False):
    """將 ``config.py`` 頂層字面量設定遷移為 ``config.json``。

    只以 AST 萃取（不執行原檔），並以與 ``load_settings`` 相同的
    型別檢查把關；僅寫入來源有明確提供、且值非 ``None`` 的已知
    欄位（其餘由載入時的預設值補齊）。若有已知欄位為非字面量
    指派，或模組層 ``If``／``Try``／``For``／``While``／``With``／
    ``Match`` 區塊內、match 模式綁定、``ExceptHandler.name``、import
    alias（dotted ``import`` 綁定頂層名）、已知欄位上的 mutating 方法
    呼叫（含未綁定 ``list.append(FIELD, ...)`` 與
    ``builtins.list.append(FIELD, ...)`` 形式）、
    ``def``／``async def``／``class``／``type``（TypeAlias）定義的名稱
    重綁、Subscript 常數鍵目標（base 為不透明 dict 提供者時）、walrus
    或 ``del`` 出現已知欄位指派／重綁，或模組層不透明呼叫
    （``exec``／``eval``／``compile``／``globals``／``locals``／``vars``／
    ``setattr``，收窄比對見 ``_scan_module_level``）或星號匯入出現時，
    直接拒絕遷移並列出可指認的欄位名（避免靜默遺失原值；函式／類別／
    lambda 本體內的局部同名除外，
    但類別本體內經 global 宣告的同名綁定除外（仍視為模組層重綁）、
    定義時於模組作用域求值的 decorator／預設參數／類別基底等不除外）。
    寫入採同目錄暫存檔原子
    換名並保證目標權限 ``0600``（僅 POSIX：原生 Windows 無 POSIX
    mode／``os.fchmod``，權限由父目錄 ACL 決定，0600 不保證），
    JSON 鍵排序；產出編碼後超過
    ``CONFIG_MAX_BYTES`` 時在建立暫存檔前拒絕（不觸動目標檔）。
    目標已存在且
    ``force`` 為 False 時拒絕覆寫。回傳寫出的 ``Path``。
    TARGET_PRICE 為整數值 float 時以 binary64 精確整數值寫出，確保遷移往返數值等值（reload 為 int，快照數值相等）。
    """
    try:
        src = Path(py_path)
        dst = Path(json_path)
    except TypeError:
        raise SettingsError('來源 config.py 不存在或不是檔案') from None
    if not src.is_file():
        raise SettingsError('來源 config.py 不存在或不是檔案')
    # resolve() 對含 NUL 路徑 raise ValueError（dst 側尤然：exists()
    # 對 NUL 回 False 會放行至此），須轉 SettingsError 不外洩原始例外
    try:
        src_path = src.resolve()
    except (OSError, RuntimeError, ValueError):
        raise SettingsError('來源 config.py 不存在或不是檔案') from None
    try:
        dst_path = dst.resolve()
    except (OSError, RuntimeError, ValueError):
        raise SettingsError('寫入目標 JSON 失敗') from None
    if src_path == dst_path:
        raise SettingsError('來源與目標為同一檔案，拒絕遷移')
    if dst.exists() and not force:
        raise SettingsError('目標檔案已存在，拒絕覆寫（需要覆寫請傳 force=True）')
    tree = _parse_config_py(src)
    raw, skipped = _extract_literals_from_tree(tree)
    try:
        blocked, opaque_unresolved = _scan_module_level(tree)
    except RecursionError:
        raise SettingsError('config.py 結構過深，拒絕遷移') from None
    rejected = list(blocked)
    for name in skipped:
        if name not in rejected:
            rejected.append(name)
    if rejected:
        raise SettingsError(
            'config.py 有模組層綁定（含非字面量指派）的設定欄位，'
            '拒絕遷移以免遺失值: '
            + ', '.join(rejected))
    if opaque_unresolved:
        raise SettingsError(
            'config.py 含不透明呼叫或星號匯入'
            '（如 exec/eval/compile/globals/locals/vars/setattr），'
            '拒絕遷移以免遺失值')
    normalized = _validate_and_normalize(raw)
    payload = {}
    for field_name in SETTINGS_FIELDS:
        if raw.get(field_name) is None:
            continue
        value = normalized[field_name]
        if (field_name == 'TARGET_PRICE' and isinstance(value, float)
                and value.is_integer()):
            # 整數值 float 以 binary64 精確整數值寫出（非其 repr 的
            # 十進位近似），使 reload 快照與來源 float 數值等值
            value = int(value)
        payload[field_name] = list(value) if isinstance(value, tuple) else value
    # 先 dumps＋encode 並以上限把關，寫入時直接寫這批位元組（見下方
    # fdopen 'wb'）：text mode 在 Windows 會把 \n 擴為 CRLF，使實際
    # 寫出長度與此處檢查不一致。json.dumps 拋 ValueError（如 host
    # 整數位數上限）時備援 _serialize_payload（與 host 無關）；但
    # MemoryError 不觸發備援（不得以備援重試放大記憶體壓力）。
    try:
        try:
            serialized = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, indent=2)
        except ValueError:
            serialized = _serialize_payload(payload)
        encoded = (serialized + '\n').encode('utf-8')
    except (MemoryError, UnicodeEncodeError, ValueError, TypeError):
        raise SettingsError('寫入目標 JSON 失敗') from None
    if len(encoded) > CONFIG_MAX_BYTES:
        raise SettingsError('轉換後的 config.json 超過大小上限')

    parent = dst.parent
    if not parent.is_dir():
        raise SettingsError('目標目錄不存在')
    try:
        # 暫存檔前綴用短固定字串，避免目標檔名過長時拼出超過 NAME_MAX 的檔名
        fd, tmp_name = tempfile.mkstemp(
            prefix='.cfg-', suffix='.tmp', dir=str(parent))
    except OSError:
        raise SettingsError('寫入目標 JSON 失敗') from None
    tmp_path = Path(tmp_name)
    try:
        # Windows 無 os.fchmod：缺失時跳過，權限由父目錄 ACL 決定
        # （mkstemp 的 POSIX mode bits 在 Windows 被忽略，原生
        # Windows 不保證 0600）；存在時在寫入前對暫存 fd 明確
        # fchmod 0600（mkstemp 本即 0600）；之後僅 link/replace 發布，
        # 不再以路徑方式改權限，
        # 避免發布後以路徑競態改檔權限／被跟隨 symlink 的時間窗。
        fchmod = getattr(os, 'fchmod', None)
        if fchmod is not None:
            try:
                fchmod(fd, 0o600)
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise SettingsError('寫入目標 JSON 失敗') from None
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
        except (OSError, MemoryError, UnicodeEncodeError):
            raise SettingsError('寫入目標 JSON 失敗') from None
        try:
            if force:
                os.replace(tmp_path, dst)
            else:
                try:
                    os.link(tmp_path, dst)
                except FileExistsError:
                    raise SettingsError(
                        '目標檔案已存在，拒絕覆寫（需要覆寫請傳 force=True）') from None
                # link 已成功即遷移完成；temp unlink 失敗僅 best-effort
                # 清理（finally 亦會嘗試），不得誤報為寫入失敗
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        except SettingsError:
            raise
        except OSError:
            raise SettingsError('寫入目標 JSON 失敗') from None
        try:
            dir_fd = os.open(str(parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass
    return dst
