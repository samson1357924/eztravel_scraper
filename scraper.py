import sys
import re
import os
from pathlib import Path
import errno
import json
import math
import random
import string
import time
from bisect import bisect_left
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from io import BufferedIOBase
from uuid import uuid4

import requests

import cli_policy
import timing_policy
import notification_util
import sanitize_util
from sanitize_util import sanitize  # noqa: F401 （sanitize 為 scraper.sanitize 重匯出，測試直接存取）
from sanitize_util import (
    sanitize_truncated,
    config_permission_warning,
    config_permission_blocked,
    config_version,
    get_config,
    one_line,
)
from state_util import (
    try_acquire_lock,
    update_state,
    _object_pairs_no_duplicates,
    _reject_json_constant,
    _open_regular_state_file,
)

import request_ledger


def _safe_repr(value):
    """載入設定時警告訊息用 repr：__repr__ 拋例外（如自訂物件）或 repr 本身
    失敗（如 10**5000 超過整數轉字串位數上限）時，不得讓載入設定崩潰成
    traceback，改回固定占位字串。"""
    try:
        return repr(value)
    except Exception:
        return f"<{type(value).__name__} repr 失敗>"


# CLI exit codes；run_schedule.py 鏡像同一組常數（scheduler 不得 import scraper），改值須兩處同步。
EXIT_OK = 0
EXIT_CONFIG_ERROR = 1
EXIT_TOTAL_FAILURE_ALERTED = 2
EXIT_TOTAL_FAILURE_UNALERTED = 3
EXIT_CHEAP_UNDELIVERED = 4
EXIT_SKIPPED_ALREADY_RUNNING = 5
EXIT_LOCK_ERROR = 6
EXIT_RATE_LIMITED_INCOMPLETE = 7
EXIT_STREAK_PERSIST_FAILED = 8  # 部分失敗連續計數無法落盤或告警時間取得例外，且本輪無更高優先序（2/3/4/7）時

# 機器可判讀停輪原因標記（寫至 stderr）；run_schedule.py 鏡像同一組常數（scheduler 不得 import scraper），改值須兩處同步。
STOP_REASON_PREFIX = 'EZTRAVEL_STOP_REASON='
STOP_REASON_DAILY_BUDGET_EXHAUSTED = 'daily_budget_exhausted'
STOP_REASON_LEDGER_READ_FAILED = 'ledger_read_failed'
STOP_REASON_LEDGER_RECORD_FAILED = 'ledger_record_failed'
STOP_REASON_RATE_LIMIT_COOLDOWN = 'rate_limit_cooldown'
STOP_REASON_RATE_LIMITED_STOP = 'rate_limited_stop'
STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE = 'clock_rollback_unverifiable'
STOP_REASON_PARTIAL_ALERT_DELIVERED = 'partial_failure_alert_delivered'  # 子程序已送達同故障告警，排程器不重複通知
STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED = 'cooldown_state_persist_failed'
STOP_REASON_STATE_REREAD_FAILED = 'state_reread_failed'


def _emit_stop_reason(reason):
    """向 stderr 輸出穩定可機器判讀的停止原因標記（純固定 ASCII token，不含路徑或例外原文）。"""
    marker = f"{STOP_REASON_PREFIX}{reason}\n"
    try:
        sys.stderr.write(marker)
        sys.stderr.flush()
    except Exception:
        # 排程器直接擷取 fd 2，文字串流失效時仍嘗試送出固定 ASCII 訊號。
        try:
            os.write(2, marker.encode("ascii"))
        except OSError:
            pass


def _report(message):
    """診斷輸出失效時，仍須完成停查存檔、告警及退出碼判定。"""
    try:
        print(message)
    except (OSError, ValueError):  # 斷管、串流已關閉或輸出編碼不支援
        pass


class ConfigError(ValueError):
    """Safe CLI diagnostic. Never include raw JSON values or loader exceptions."""


@dataclass(frozen=True)
class CliSettings:
    """One search, without the mutable legacy module or delivery credentials."""
    START_DATE: str
    END_DATE: str
    TARGET_PRICE: float
    FROM_CITY: str
    TO_CITY: str
    RESOURCE_TYPES: tuple[str, ...]
    REQUEST_DELAY: float
    state_file: str
    config_name: str
    version: tuple | None
    request_jitter: tuple = (False, 0.7, 1.2)


# Keep the legacy two-argument query and notification helpers callable while
# pinning their inputs to the current invocation (including nested calls).
_round_settings: ContextVar[CliSettings | None] = ContextVar("round_settings", default=None)
STATE_FILE = None  # Optional explicit path, as with REQUEST_LEDGER_FILE.


def _state_path():
    snapshot = _round_settings.get()
    if snapshot is not None:
        return snapshot.state_file
    if STATE_FILE is not None:
        return STATE_FILE
    directory = os.environ.get('EZTRAVEL_DATA_DIR')
    if directory is None:
        directory = os.path.dirname(os.path.realpath(__file__))
    else:
        try:
            root = Path(directory)
            private = (root.is_absolute() and '..' not in root.parts and root.is_dir()
                       and not root.is_symlink() and not root.stat().st_mode & 0o077)
        except OSError:
            private = False
        if not private:
            raise ConfigError("EZTRAVEL_DATA_DIR 必須為既有的私有目錄絕對路徑（0700），不可含 ..")
    return os.path.join(directory, '.scraper_state.json')


def load_cli_settings() -> CliSettings:
    """Resolve and validate settings only when a CLI caller requests a round."""
    try:
        config = sanitize_util.startup_config(__file__)
        version = sanitize_util.snapshot_version(config)
        expected = os.environ.get(sanitize_util.EXPECTED_VERSION_ENV)
        if expected is not None and (not version or expected != sanitize_util.version_fingerprint(version)):
            raise ConfigError("排程啟動後設定版本已變更或無法確認，本輪不執行")
        json_config = sanitize_util.using_json_config()
        config_name = 'config.json' if json_config else 'config.py'
        for field in ('START_DATE', 'END_DATE', 'TARGET_PRICE'):
            if not hasattr(config, field) or (json_config and getattr(config, field) is None):
                raise ConfigError(f"{config_name} 缺少必要欄位: {field}")
        if warning := config_permission_warning():
            print(warning, file=sys.stderr)
        return _normalize_settings(config, config_name, version)
    except ConfigError:
        raise
    except ImportError:
        raise ConfigError("找不到 config.py 或 config.json，請先複製 config.json.example 為 config.json，設定權限為 600 並填入設定") from None
    except (Exception, SystemExit) as exc:
        if sanitize_util.config_source_changed():
            raise ConfigError(sanitize_util.SOURCE_CHANGED_MESSAGE) from None
        if sanitize_util.using_json_config() and isinstance(exc, sanitize_util.JsonConfigError):
            raise ConfigError(str(exc)) from None
        raise ConfigError(f"config.py 無法載入（{type(exc).__name__}），請檢查格式後再試") from None


def _normalize_settings(config, config_name, version):
    json_config = config_name == 'config.json'

    def _config_value_repr(value):
        """舊版保留脫敏診斷，JSON 格式錯誤一律不回顯輸入值。"""
        return '***' if json_config else sanitize_truncated(_safe_repr(value), 120)


    _target_price_raw = config.TARGET_PRICE
    try:
        TARGET_PRICE = float(_target_price_raw)
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"{config_name} 格式錯誤: TARGET_PRICE 必須是數字（收到 {_config_value_repr(_target_price_raw)}）")
    if not math.isfinite(TARGET_PRICE):
        raise ConfigError(f"{config_name} 格式錯誤: TARGET_PRICE 必須是有限數字（收到 {_config_value_repr(_target_price_raw)}）")
    if isinstance(_target_price_raw, bool) or TARGET_PRICE <= 0:
        # bool（True==1.0）或非正門檻幾乎永遠不會觸發；僅警告、不改值也不退出
        print(f"警告：TARGET_PRICE 設定為 bool 或非正數（收到 {_config_value_repr(_target_price_raw)}），門檻將幾乎永遠不會觸發，請確認 {config_name} 設定")

    # Ct 與 EzTravel 的報價可能不同，預設都查再取最低價。來源代碼無法確定供應商。
    _resource_types = getattr(config, 'RESOURCE_TYPES', cli_policy.DEFAULT_RESOURCE_TYPES)
    RESOURCE_TYPES, _resource_warning = cli_policy.normalize_resource_types(_resource_types)
    if _resource_warning:
        print(f"警告：RESOURCE_TYPES {_resource_warning}（收到 {_config_value_repr(_resource_types)}），改用預設 {RESOURCE_TYPES}")
    # 白名單只在查詢前檢查，排程器估算逾時仍計入所有格式合法的來源。
    _invalid_resource_types = [name for name in RESOURCE_TYPES if name not in cli_policy.DEFAULT_RESOURCE_TYPES]
    if _invalid_resource_types:
        raise ConfigError(f"{config_name} 格式錯誤: RESOURCE_TYPES 含不被允許的來源項目 {_config_value_repr(_invalid_resource_types)}（僅允許 'Ct'、'EzTravel' 精確字串），已拒絕執行")


    def _reject_city_code_format(field, value):
        raise ConfigError(f"{config_name} 格式錯誤: {field} 格式不正確（收到 {_config_value_repr(value)}，須為 3-4 碼大寫英文字母城市碼），已拒絕執行")


    def _normalize_city_code(field, default):
        value = getattr(config, field, default)
        if value is None:
            return default
        if not isinstance(value, str):
            raise ConfigError(f"{config_name} 型別錯誤: {field} 必須是字串（收到非字串值），已拒絕執行")
        normalized = value.strip()
        if normalized and not normalized.isascii():
            _reject_city_code_format(field, normalized)
        return normalized.upper() if normalized else default


    FROM_CITY = _normalize_city_code('FROM_CITY', 'SPK')
    TO_CITY = _normalize_city_code('TO_CITY', 'TPE')
    if not re.fullmatch(r'[A-Z]{3,4}', FROM_CITY):
        _reject_city_code_format('FROM_CITY', FROM_CITY)
    if not re.fullmatch(r'[A-Z]{3,4}', TO_CITY):
        _reject_city_code_format('TO_CITY', TO_CITY)
    # 每個請求之間的禮貌性間隔（秒），避免連續轟炸 ezTravel
    REQUEST_DELAY, _delay_warning = cli_policy.request_delay_seconds(config)
    if _delay_warning:
        print(f"警告：{_delay_warning}")

    try:
        jitter = cli_policy.request_jitter(config)
    except ValueError as exc:
        raise ConfigError(f"{config_name} 請求延遲設定無效：{exc}") from None
    return CliSettings(str(config.START_DATE), str(config.END_DATE), TARGET_PRICE,
                       FROM_CITY, TO_CITY, tuple(RESOURCE_TYPES), REQUEST_DELAY,
                       _state_path(), config_name, version, jitter)


def _settings():
    return _round_settings.get() or load_cli_settings()


# === ezTravel API 設定 ===
API_URL = 'https://flight.eztravel.com.tw/apiv2/flight/list'
APP_ID = '10101'
API_TIMEOUT = 30  # scheduler 預算以 2*API_TIMEOUT 估算（timeout 分別作用於 connect/read），須同步（scheduler 不能 import scraper）
# 限流/拒絕狀態：命中時立即停止本輪後續查詢，並將 Retry-After 換算的冷卻寫入狀態檔
# （rate_limit_until），跨輪/跨重啟遵守、冷卻內零查詢直接 exit 7（不再「下個排程週期」立即重打）。
ACCESS_DENIED_STATUSES = {401, 403}
STOP_STATUSES = ACCESS_DENIED_STATUSES | {429, 503}
# 舊快照從不寫超過一小時的冷卻。新配對必須有明確標記才允許更長期限。
LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS = cli_policy.LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS
# 可自動恢復的最長等待時間；超過時落盤 request_blocked，禁止到上限就重試。
RATE_LIMIT_MAX_COOLDOWN_SECONDS = cli_policy.RATE_LIMIT_MAX_COOLDOWN_SECONDS
# 429/503 缺少或無法解析 Retry-After 時的預設冷卻。
RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS = cli_policy.RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS


_RETRY_AFTER_UNSET = object()


def _coerce_verified_retry_after_seconds(value):
    """已驗證冷卻秒數的型別/範圍把關（供例外建構子）：非 bool 的 int/float
    有限數值才接受，正分數向上取整、超過上限夾至 MAX；負數（-0.0 除外）、
    非有限值與其他型別一律 None（不進入落盤路徑）。"""
    if value is _RETRY_AFTER_UNSET or value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value < 0:
            return None
        return RATE_LIMIT_MAX_COOLDOWN_SECONDS if value > RATE_LIMIT_MAX_COOLDOWN_SECONDS else int(value)
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        return min(RATE_LIMIT_MAX_COOLDOWN_SECONDS, int(math.ceil(value)))
    return None


def _stop_facts(headers, started_ns):
    """Bounded response evidence only. Diagnostics must never prevent a stop."""
    facts = {}
    try:
        elapsed = (time.monotonic_ns() - started_ns) // 1_000_000
        if type(elapsed) is int and 0 <= elapsed <= 2147483647:
            facts["duration_ms"] = elapsed
    except Exception:
        pass
    try:
        facts["retry_after_present"] = "Retry-After" in headers
        mime = headers.get("Content-Type")
        if type(mime) is str:
            mime = mime.partition(";")[0].strip().lower()
            facts["content_type"] = mime if mime in (
                "application/json", "application/problem+json", "text/html", "text/plain"
            ) else "other"
    except Exception:
        pass
    return facts


class _RateLimitedError(Exception):
    """ezTravel 回 401/403/429/503 時的本輪停止例外（由 query_one_resource 拋出）。

    attrs:
        status_code: HTTP 狀態碼（int；無法轉換為 int 時為 None，不保留原始物件）
        retry_after: 有界診斷顯示字串（生產路徑為已驗證套用秒數之固定格式），或 None
            （手建路徑入參為 None 時）；僅供顯示，絕不作為冷卻落盤的主要解析來源。
            手建參數若含被空白切分的已知切分機密，不再以刪空白重組遮蔽，屬既有
            sanitize 取捨（生產路徑不餵原文，故不依賴此重組）。
        message: 已脫敏的說明訊息（同時作為 Exception 的 args[0]）
        retry_after_seconds / retry_after_deadline / retry_after_issued_at /
        retry_after_clamped: 由原始標頭在拋出前以單次取樣 now 驗證的欄位
            （秒數 int、`deadline`/`issued_at` 為 epoch float 秒、`clamped` 為原始要求
            是否超過上限而被夾限）；未提供已驗證欄位（舊手建路徑）時由顯示值
            以 time.time() 單次取樣推導，取不到時為 None。落盤優先使用 deadline；
            deadline 缺失時以已驗證 seconds/issued_at 推導，再缺失則保守預設 300 秒，
            絕不以顯示字串重新解析。query 端時鐘取樣失敗時四欄位全為 None，核心
            除保守預設 300 秒外另停用自動查詢，須人工確認。
    """

    def __init__(self, message='', status_code=None, retry_after=None, *,
                 retry_after_seconds=_RETRY_AFTER_UNSET,
                 retry_after_deadline=_RETRY_AFTER_UNSET,
                 retry_after_issued_at=_RETRY_AFTER_UNSET,
                 retry_after_clamped=_RETRY_AFTER_UNSET, clock_unavailable=False,
                 retry_after_evidence=None,
                 redact=sanitize_truncated, list_source=None):
        self.list_source = list_source if type(list_source) is str and list_source in ("Ct", "EzTravel") else None
        self.retry_after_evidence = retry_after_evidence
        self.clock_unavailable = clock_unavailable is True
        try:
            _status = int(status_code)
        except Exception:
            _status = None
        self.status_code = _status
        if retry_after is None:
            self.retry_after = None
        else:
            try:
                _ra = str(retry_after)
            except Exception:
                _ra = None
            self.retry_after = _one_line(redact(_ra, 50), 50) if _ra is not None else None
        self.message = _one_line(redact(message, 500), 500)
        super().__init__(self.message)
        if all(_v is _RETRY_AFTER_UNSET for _v in (
                retry_after_seconds, retry_after_deadline,
                retry_after_issued_at, retry_after_clamped)):
            # 舊手建路徑（僅位置參數）：以顯示值推導已驗證欄位，單次取樣 time.time()；
            # 顯示值長度 >=50 可能已被截斷，禁止推導（避免把截斷值誤當完整 delta），
            # 四欄位維持 None 交落盤端走保守預設；時鐘失敗/非有限時亦同。
            _derived = None
            if isinstance(self.retry_after, str) and len(self.retry_after) < 50:
                try:
                    _derived = _retry_after_cooldown_info(self.retry_after, time.time())
                except Exception:
                    _derived = None
            if _derived is None:
                self.retry_after_seconds = None
                self.retry_after_deadline = None
                self.retry_after_issued_at = None
                self.retry_after_clamped = None
            else:
                self.retry_after_seconds = _derived['seconds']
                self.retry_after_deadline = _derived['deadline']
                self.retry_after_issued_at = _derived['issued_at']
                self.retry_after_clamped = _derived['clamped']
        else:
            # 明確傳入（含顯式 None＝取樣失敗訊號，四欄位全 None 時落盤走保守預設）：
            # 只驗證已傳入者，未傳入者為 None，不得以顯示字串推導或二次取樣時間覆蓋。
            # 拒絕超出時間範圍的配對，並驗證超限旗標與已知秒數或期限一致。
            _raw_seconds_over_max = (
                (isinstance(retry_after_seconds, int)
                 and not isinstance(retry_after_seconds, bool)
                 and retry_after_seconds > RATE_LIMIT_MAX_COOLDOWN_SECONDS)
                or (isinstance(retry_after_seconds, float)
                    and math.isfinite(retry_after_seconds)
                    and retry_after_seconds > RATE_LIMIT_MAX_COOLDOWN_SECONDS))
            self.retry_after_seconds = _coerce_verified_retry_after_seconds(retry_after_seconds)
            self.retry_after_deadline = _finite_epoch_number(retry_after_deadline)
            self.retry_after_issued_at = _finite_epoch_number(retry_after_issued_at)
            self.retry_after_clamped = retry_after_clamped if isinstance(retry_after_clamped, bool) else None
            if (self.retry_after_deadline is not None
                    and self.retry_after_issued_at is not None
                    and not (self.retry_after_issued_at <= self.retry_after_deadline
                             <= self.retry_after_issued_at + RATE_LIMIT_MAX_COOLDOWN_SECONDS)):
                self.retry_after_deadline = None
            if _raw_seconds_over_max:
                self.retry_after_clamped = True
            if (self.retry_after_clamped is True
                    and self.retry_after_deadline is not None
                    and self.retry_after_issued_at is not None
                    and self.retry_after_seconds is not None
                    and (self.retry_after_deadline - self.retry_after_issued_at)
                        < RATE_LIMIT_MAX_COOLDOWN_SECONDS
                    and self.retry_after_seconds < RATE_LIMIT_MAX_COOLDOWN_SECONDS):
                self.retry_after_clamped = False


_finite_epoch_number = cli_policy._finite_epoch_number
_active_cooldown_state_unverifiable = cli_policy._active_cooldown_state_unverifiable


def _valid_cooldown_pair(until, issued, state):
    limit = (RATE_LIMIT_MAX_COOLDOWN_SECONDS if state.get('rate_limit_extended') is True
             else LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS)
    return issued is not None and until is not None and issued <= until <= issued + limit


def _retry_after_cooldown_info(raw, now):
    """Retry-After 解析核心：以呼叫端單次取樣的 now（epoch 秒）換算已驗證資訊。

    回傳 dict {'seconds': int[0, MAX], 'deadline': float epoch,
    'issued_at': now(float), 'clamped': bool, 'evidence': str}；now 非有限數值（或型別錯誤）時
    回傳 None，由呼叫端走保守預設（不得以顯示字串重解析原始值）。語意：
    - 缺失（None）/bool/無法轉型/空字串/不可解析 → 預設 300 秒（deadline=now+300）；
      過長的非數字字串視為無效，純數字先去前導零再做位數檢查。
    - delta 字串嚴格 ASCII `[0-9]+`（可前導 `+`），前導零正確處理（在任何脫敏截斷
      之前解析，呼叫端須傳入原始值）；位數守衛夾限，不把長數字串轉成大整數。
    - 負 delta：量值為 0（'-0...'）→ 0 秒；量值 >0（字串或數字型別）→ 無效，預設 300
      （RFC delta-seconds 非負，負值視為伺服器錯誤而非「已到期」）。
    - 數字型別：int 超大先比較夾限；float 非有限→預設；正分數 ceil（never early，
      秒數寧晚勿早）但 deadline 仍為 now+ceil；字串 '120.5' 非整數 delta → 預設。
    - HTTP-date：parsedate_to_datetime，無 tz 視 UTC；deadline 為絕對 timestamp
      （不經 int 截斷、與 now 小數部分精確併存）；過去→0 秒（deadline=now）；
      超過可自動恢復的範圍時 clamped=True，須人工解除；其餘 seconds=ceil(deadline-now)。
    """
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        return None
    try:
        _now = float(now)
    except Exception:
        return None
    if not math.isfinite(_now):
        return None

    # Keep legacy cooldown parsing, but require a complete HTTP field for release.
    evidence = 'invalid'

    def _result(seconds, deadline, clamped=False):
        return {
            'seconds': int(seconds),
            'deadline': float(deadline),
            'issued_at': _now,
            'clamped': bool(clamped),
            'evidence': evidence,
        }

    def _default_result():
        return _result(RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS,
                       _now + RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS, False)

    if raw is None:
        evidence = 'absent'
        return _default_result()
    if isinstance(raw, bool):
        return _default_result()
    if isinstance(raw, int):
        # 超大整數（如 10**400）先以整數大小比較夾限，避免 float 溢位誤套預設值
        if raw > RATE_LIMIT_MAX_COOLDOWN_SECONDS:
            return _result(RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                           _now + RATE_LIMIT_MAX_COOLDOWN_SECONDS, True)
        if raw < 0:
            return _default_result()  # 負非零 delta 無效（見 docstring）
        return _result(raw, _now + raw, False)
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return _default_result()
        if raw < 0:  # -0.0 的比較為 False，落入下方 ceil→0
            return _default_result()
        _secs = int(math.ceil(raw))
        if _secs > RATE_LIMIT_MAX_COOLDOWN_SECONDS:
            return _result(RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                           _now + RATE_LIMIT_MAX_COOLDOWN_SECONDS, True)
        return _result(_secs, _now + _secs, False)
    try:
        _text = raw.strip() if isinstance(raw, str) else str(raw).strip()
    except Exception:
        return _default_result()
    if not isinstance(_text, str):
        return _default_result()
    if not _text:
        return _default_result()
    if len(_text) > 256 and not re.fullmatch(r'[+-]?[0-9]+', _text):
        return _default_result()  # 過長的非數字字串拒絕，不截斷後再解析
    _neg_match = re.fullmatch(r'-([0-9]+)', _text)
    if _neg_match is not None:
        if _neg_match.group(1).lstrip('0'):
            return _default_result()  # 負非零 delta 無效（見 docstring）
        return _result(0, _now, False)
    if re.fullmatch(r'\+?[0-9]+', _text):
        if type(raw) is str and re.fullmatch(r'[0-9]+', raw.strip(' \t')):
            evidence = 'parsed'
        _digits = _text.lstrip('+').lstrip('0')
        if not _digits:
            return _result(0, _now, False)
        # 位數已超過上限位數必然 > 上限，以位數守衛夾限、不轉大整數
        # （界內純數字長串如 '9'*100、'0'*60+'120' 皆在此處正確處理）。
        if len(_digits) > len(str(RATE_LIMIT_MAX_COOLDOWN_SECONDS)):
            return _result(RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                           _now + RATE_LIMIT_MAX_COOLDOWN_SECONDS, True)
        _secs = int(_digits)
        if _secs > RATE_LIMIT_MAX_COOLDOWN_SECONDS:
            return _result(RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                           _now + RATE_LIMIT_MAX_COOLDOWN_SECONDS, True)
        return _result(_secs, _now + _secs, False)
    try:
        _dt = parsedate_to_datetime(_text)
    except Exception:
        return _default_result()
    if _dt is None:
        return _default_result()
    try:
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        _deadline = float(_dt.timestamp())  # 絕對 epoch，不經 int 截斷
    except Exception:
        return _default_result()
    if not math.isfinite(_deadline):
        return _default_result()
    # email.utils accepts trailing junk, including a second combined field.
    if type(raw) is str and _dt.tzinfo is timezone.utc and raw.strip(' \t') == format_datetime(_dt, usegmt=True):
        evidence = 'parsed'
    if _deadline <= _now:
        return _result(0, _now, False)
    if _deadline > _now + RATE_LIMIT_MAX_COOLDOWN_SECONDS:
        return _result(RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                       _now + RATE_LIMIT_MAX_COOLDOWN_SECONDS, True)
    return _result(int(math.ceil(_deadline - _now)), _deadline, False)


def _parse_retry_after_cooldown_seconds(retry_after, now=None):
    """相容包裝：把 Retry-After 原值換算為冷卻秒數（int，夾限 [0, MAX]）。

    既有測試直接呼叫本函式，故保留簽名；實作改以 _retry_after_cooldown_info
    為核心（語意見該函式 docstring，含負 delta 非零→預設 300 的新語意）。
    now=None 時以 time.time() 單次取樣，取樣失敗或非有限 now → 預設 300。
    """
    if now is None:
        try:
            _now = time.time()
        except Exception:
            return RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS
    else:
        _now = now
    _info = _retry_after_cooldown_info(retry_after, _now)
    return _info['seconds'] if _info is not None else RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS


USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')

# 每日帳本政策由 request_ledger 在鎖內讀取；單次執行仍限 800 次。
REQUEST_LEDGER_FILE = None


def _request_ledger_path():
    """本次執行的帳本路徑：REQUEST_LEDGER_FILE 明確設定（非 None，含空字串）
    時用之，否則依目前 STATE_FILE 同目錄推導 .request_ledger.json（手動與
    排程子行程共用同一檔）。空字串不再靜默回落推導，將於預檢 check_planned
    階段直接 fail-closed 停輪 rc7（零查詢且不建立 .lock 鎖檔）。"""
    if REQUEST_LEDGER_FILE is not None:
        return os.fspath(REQUEST_LEDGER_FILE)
    return request_ledger.ledger_path_for_state_file(_state_path())


def _ledger_error_class_name(exc):
    """帳本例外類名清洗：比照通知路徑模式經 one_line 截斷 100 字並去
    控制／換行字元（防自訂例外類名含換行造成日誌注入）；取類名本身失敗回
    固定占位字串，絕不印例外原文。"""
    try:
        _name = exc.__class__.__name__
    except Exception:
        return '***'
    return one_line(_name, 100)


FAILURE_ALERT_COOLDOWN_SECONDS = 6 * 3600  # 全部查詢失敗時的告警冷卻時間（6 小時）
PARTIAL_FAILURE_ALERT_STREAK_THRESHOLD = 3  # 連續部分失敗達此輪數才發部分失敗告警（B2/F2）
_PARTIAL_FAILURE_STREAK_MAX = 1_000_000      # streak 損壞防護上限：超過視為無效（自癒歸 0）
FAILURE_ALERT_EMAIL_SUBJECT = '【爬蟲告警】易遊網全部查詢失敗'  # 全部查詢失敗告警的 Email 主旨
PARTIAL_FAILURE_ALERT_EMAIL_SUBJECT = '【爬蟲告警】易遊網部分查詢失敗持續'  # 部分查詢失敗告警的 Email 主旨
MAX_FLIGHTS_PER_MESSAGE = 20               # 單則通知最多列出的筆數，避免超過 LINE/Telegram 長度上限
MAX_MESSAGE_CHARS = 3800                   # 單則通知字元上限（Telegram 4096 留餘裕）


def dedup_key(date_str):
    """航線範圍去重鍵：``FROM->TO|YYYY-MM-DD``（改航線後舊通知不再抑制新航線）。"""
    settings = _settings()
    return f"{settings.FROM_CITY}->{settings.TO_CITY}|{date_str}"


def _valid_price(value):
    """有效已通知價格：parse_price 成功且 >0（bool 由 parse_price 排除），否則 None。"""
    price = parse_price(value)
    return price if price is not None and price > 0 else None


def _valid_partial_failure_streak(value):
    """有效 partial streak：非 bool 的 int 且 0<=v<=_PARTIAL_FAILURE_STREAK_MAX，否則 None。
    型別無效／負數／超上限皆視為不存在（參與合併時以 0 論、讀取時歸 0 自癒）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _PARTIAL_FAILURE_STREAK_MAX else None


def _valid_partial_failure_alert_ts(value):
    """有效 last_partial_failure_alert 時間戳：非 bool 的有限正數（>0）int/float，否則 None
    （零/負數同樣拒絕；超大整數轉 float 溢位者同樣不適用，處理方式與 last_failure_alert 一致）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) and value > 0 else None
    except OverflowError:
        return None


class StateFileUnverifiableError(ValueError):
    """An existing scraper state file could not be parsed as a JSON object."""


def load_state():
    try:
        with _open_regular_state_file(_state_path()) as f:
            state = json.load(f, object_pairs_hook=_object_pairs_no_duplicates)
    except OSError as e:
        if e.errno != errno.ENOENT:
            raise
        try:
            os.lstat(_state_path())
        except FileNotFoundError:
            return {}
        except OSError:
            raise
        raise StateFileUnverifiableError('狀態檔路徑存在但無法讀取') from None
    except Exception as e:
        raise StateFileUnverifiableError(
            f'狀態檔 JSON 無法驗證（{e.__class__.__name__}）') from None
    if not isinstance(state, dict):
        raise StateFileUnverifiableError(
            f'狀態檔根物件非 JSON 物件（{type(state).__name__}）')
    # intent 鍵僅供 save_state 合併時一次性消費、絕不落盤；檔內殘留
    # （手工植入／舊快照）載入時剔除，避免全快照 save_state 誤消費
    state.pop('_partial_failure_streak_absolute', None)
    state.pop('_partial_failure_alert_absolute', None)
    return state


def save_state(state):
    # 在 state_util 的行程鎖內重讀最新狀態再合併寫回，保留 scraper 自身
    # last_failure_alert 與 notified 鍵，避免彼此以舊快照覆蓋
    def _merge(current):
        if not isinstance(state, dict):
            return state
        try:
            _merge_now = float(time.time())
        except Exception:
            _merge_now = None
        if _merge_now is not None and not math.isfinite(_merge_now):
            _merge_now = None
        if _active_cooldown_state_unverifiable(current, _merge_now):
            raise ValueError('existing cooldown safety state is unverifiable')
        merged = {**current, **state}
        # notified 聯集合併：同鍵取兩側有效價格的 MIN（舊快照不得抬高已通知價格）；
        # 僅一側有效用該側、兩側皆無效捨棄該鍵。舊版無 '|' 的日期鍵為 legacy，
        # 無法航線定範圍，一律捨棄（之後可能重發一次，屬可接受的遷移成本）。
        if 'notified' in current or 'notified' in state:
            _cur_notified = current.get('notified') if isinstance(current.get('notified'), dict) else {}
            _state_notified = state.get('notified') if isinstance(state.get('notified'), dict) else {}
            _today = datetime.now().date()
            _merged_notified = {}
            for _key in sorted(k for k in (set(_cur_notified) | set(_state_notified)) if isinstance(k, str)):
                if '|' not in _key:
                    continue  # legacy 日期鍵，見上
                _route, _, _date_part = _key.rpartition('|')
                if not _route:
                    continue
                try:
                    _date = datetime.strptime(_date_part, '%Y-%m-%d').date()
                except (TypeError, ValueError):
                    continue
                if _date < _today:
                    continue  # 過期鍵 pruning，避免狀態檔無限累積
                _candidates = []
                for _src in (_cur_notified, _state_notified):
                    if _key in _src:
                        _price = _valid_price(_src[_key])
                        if _price is not None:
                            _candidates.append(_price)
                if _candidates:
                    _merged_notified[_key] = min(_candidates)
            merged['notified'] = _merged_notified
            # version 不得降級：任一側有 int（非 bool）>=2 時保留較高者（例如既有 99 不被寫成 2）；
            # 兩側皆無 >=2 的有效 int 時，notified 存在即設為 2。bool 不算有效 int。
            def _valid_version(_v):
                return isinstance(_v, int) and not isinstance(_v, bool) and _v >= 2
            _versions = [_v for _v in (current.get('version'), state.get('version')) if _valid_version(_v)]
            merged['version'] = max(_versions) if _versions else 2
        # last_failure_alert 標量新鮮度：兩側皆為有限數值（非 bool）時取較新者，
        # 避免舊快照把另一行程剛寫入的較新冷卻時間戳回退；其餘情況維持 state 覆蓋。
        # 有限性以 math.isfinite 把關，超大整數轉 float 溢位者視為不適用 max 規則
        # （run_scraper 會以 safe_float 回退並以新時間戳覆蓋）。current 為未來
        # 時間戳時同樣不適用：run_scraper 已將其視為無效（時鐘跳躍／快照還原）
        # 而重置，state 的新時間戳須能覆蓋，否則冷卻永遠被未來值鎖死。
        _cur_alert = current.get('last_failure_alert')
        _state_alert = state.get('last_failure_alert')
        def _finite_number(value):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            try:
                return math.isfinite(value)
            except OverflowError:
                return False
        if _finite_number(_cur_alert) and _finite_number(_state_alert):
            try:
                _now = time.time()
            except Exception:
                _now = None
            if _now is None or _cur_alert <= _now:
                merged['last_failure_alert'] = max(_cur_alert, _state_alert)
        # rate_limit_until/rate_limit_issued_at 整對取捨：每側先分類為候選
        # (until, issued, paired)——pair 有效（兩者有限且 duration 合乎該版本上限）→
        # paired 候選，不受 now 距過濾（壁鐘回撥至 issued 之前時 pair 仍存活，
        # 此為 Phase 2 核心修復）；issued 有限但 duration 越界 → 該側無候選；
        # legacy（issued 缺失/無效）→ 沿用既有 now_filter：now 可取且
        # until-now>3600（恰上限仍有效）時無候選並印既有警告，取不到 now 時不濾。
        # 贏家取 until 最大者，平手優先 paired、再優先 issued 較大者（確定性）；
        # 贏家 paired → 兩鍵同步寫；贏家 legacy → 寫 until 並 pop issued（禁止
        # 與別側 issued 混搭）；無候選 → pop 兩鍵（自癒）。過期 pair/legacy 保留
        # （冷卻檢查以 now 比對後忽略），notified-only 存檔不吞盤上 pair。
        _now_rl = _merge_now

        def _rl_candidate(snapshot, _far_label):
            _until = _finite_epoch_number(snapshot.get('rate_limit_until'))
            if _until is None:
                return None
            _issued = _finite_epoch_number(snapshot.get('rate_limit_issued_at'))
            if _issued is not None:
                if _valid_cooldown_pair(_until, _issued, snapshot):
                    return (_until, _issued, True)
                return None
            if _now_rl is not None and _until - _now_rl > LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS:
                print(f"警告：{_far_label} rate_limit_until 過遠（收到 {sanitize_truncated(_safe_repr(_until), 120)}，距現在 {_until - _now_rl:.0f} 秒超過冷卻上限 {LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS} 秒），merge 時視為壞快照失效")
                return None
            return (_until, None, False)

        _rl_candidates = []
        for snapshot, label in ((current, '狀態檔'), (state, '本次存檔')):
            candidate = _rl_candidate(snapshot, label)
            if candidate is not None:
                _rl_candidates.append(candidate)
        merged.pop('rate_limit_extended', None)
        if _rl_candidates:
            _winner = max(
                _rl_candidates,
                key=lambda _c: (_c[0], _c[2], _c[1] if _c[1] is not None else float('-inf')))
            merged['rate_limit_until'] = _winner[0]
            if _winner[2]:
                merged['rate_limit_issued_at'] = _winner[1]
                if _winner[0] > _winner[1] + LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS:
                    merged['rate_limit_extended'] = True
            else:
                merged.pop('rate_limit_issued_at', None)
        else:
            merged.pop('rate_limit_until', None)
            merged.pop('rate_limit_issued_at', None)
        # partial_failure_streak／last_partial_failure_alert（B2/F2）：比照 notified 的
        # 安全合併——型別無效視同不存在（streak 另含 >上限／負數損壞防護；時間戳另含未來值
        # 防護，任一側未來值視為無效），有效側參與 max；兩側皆無效則移除該鍵（自癒為 0）。
        # plain 的 streak 值採 max：舊快照不得把較新的 streak 回退。但主流程的「遞增／歸零」
        # 是依本次載入快照計算的絕對意圖，max 語意下 plain 0 永遠沖不掉 current 的正值，
        # 故主流程改以 '_partial_failure_streak_absolute'／'_partial_failure_alert_absolute'
        # intent 鍵表達絕對設定（合併時消費並移除、絕不落盤）；alert intent 仍與 current
        # 有效時間戳取 max，避免併發寫入下把較新的冷卻時間戳回退。
        merged.pop('_partial_failure_streak_absolute', None)
        merged.pop('_partial_failure_alert_absolute', None)
        _abs_streak = (_valid_partial_failure_streak(state.get('_partial_failure_streak_absolute'))
                       if '_partial_failure_streak_absolute' in state else None)
        if _abs_streak is not None:
            merged['partial_failure_streak'] = _abs_streak
        elif 'partial_failure_streak' in current or 'partial_failure_streak' in state:
            # intent 存在但無效時不得刪除 current 合法 streak：回退 plain max 候選邏輯
            _streak_candidates = [
                _v for _v in (_valid_partial_failure_streak(current.get('partial_failure_streak')),
                              _valid_partial_failure_streak(state.get('partial_failure_streak')))
                if _v is not None
            ]
            if _streak_candidates:
                merged['partial_failure_streak'] = max(_streak_candidates)
            else:
                merged.pop('partial_failure_streak', None)
        else:
            merged.pop('partial_failure_streak', None)
        # _partial_now 經 validator 把關：取樣失敗/非有限/非正視同取時失敗（None）
        try:
            _partial_now = _valid_partial_failure_alert_ts(time.time())
        except Exception:
            _partial_now = None

        # intent 為送達後捕獲；成對 payload（streak 歸零 + alert）的 alert intent 無效/未來/merge 取時失敗皆整筆拒絕（fail-closed 原子），plain/單獨 intent 未來值仍回退自癒。
        def _effective_partial_alert_ts(value):
            # 下界（>0）由 _valid_partial_failure_alert_ts 單一來源把關；此處只另濾未來值
            _ts = _valid_partial_failure_alert_ts(value)
            if _ts is None or (_partial_now is not None and _ts > _partial_now):
                return None  # 無效（型別/非有限/非正，見 validator）或未來時間戳（時鐘跳躍／快照還原）視同不存在
            return _ts

        if _abs_streak == 0 and '_partial_failure_alert_absolute' in state:
            _paired_alert_ts = _valid_partial_failure_alert_ts(state.get('_partial_failure_alert_absolute'))
            if _paired_alert_ts is None or _partial_now is None or _paired_alert_ts > _partial_now:
                raise ValueError('partial alert intent rejected')
        _alert_intent_ts = (_effective_partial_alert_ts(state.get('_partial_failure_alert_absolute'))
                            if '_partial_failure_alert_absolute' in state else None)
        if _alert_intent_ts is not None:
            _alert_candidates = [
                _v for _v in (_effective_partial_alert_ts(current.get('last_partial_failure_alert')),
                              _alert_intent_ts)
                if _v is not None
            ]
            if _alert_candidates:
                merged['last_partial_failure_alert'] = max(_alert_candidates)
            else:
                merged.pop('last_partial_failure_alert', None)
        elif ('last_partial_failure_alert' in current
              or 'last_partial_failure_alert' in state):
            # intent 存在但無效時比照 streak 回退 plain 候選（current 與 state plain 取 max），而非僅 current
            _alert_candidates = [
                _v for _v in (_effective_partial_alert_ts(current.get('last_partial_failure_alert')),
                              _effective_partial_alert_ts(state.get('last_partial_failure_alert')))
                if _v is not None
            ]
            if _alert_candidates:
                merged['last_partial_failure_alert'] = max(_alert_candidates)
            else:
                merged.pop('last_partial_failure_alert', None)
        else:
            merged.pop('last_partial_failure_alert', None)
        return merged

    try:
        update_state(_state_path(), _merge, indent=1, fail_on_io_error=True)
        return True
    except Exception as e:
        _report(f"警告：無法寫入狀態檔 {os.path.basename(_state_path())}（{e.__class__.__name__}）")
        return False


def safe_float(value, default=0.0):
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return v if math.isfinite(v) else default


def generate_ids():
    """產生與前端相同格式的 clientID / transactionID（每次呼叫隨機）。"""
    client_id = '0317' + ''.join(random.choices(string.digits, k=16))
    transaction_id = ''.join(random.choices(string.ascii_lowercase + string.digits, k=16))
    return client_id, transaction_id


# 幣別判定分兩路徑：marker 清單只作用於價格字串路徑
# （_has_explicit_foreign_currency_marker）——明確非 TWD 標記（常見字面形，
# 大小寫不敏感）命中即拒絕當台幣解析；裸 '$' 不在此列（維持既有解析），
# NT$/NT/TWD 亦不在此列（維持既有剔除後解析）。dict 幣別欄位路徑
# 走 TWD 白名單，僅用 marker 區分明確外幣與未知幣別。
# 符號清單不列 '￥'：compact 經 NFKC 後 ￥ 轉為 ¥，由 '¥' 涵蓋（行為零變化）。
_FOREIGN_CURRENCY_MARKERS = (
    'USD', 'US$', 'JPY', 'EUR', 'GBP', 'HKD', 'HK$',
    'CNY', 'RMB', 'SGD', 'AUD', 'KRW',
)
_FOREIGN_CURRENCY_SYMBOLS = ('¥', '€', '£', '₹', '₩', '₽')
_CURRENCY_EXCLUDED_PREFIX = "幣別不可比較"  # 幣別型失敗 error 前綴（主路徑以結構化 causes 分類，此前綴僅供外部 stub fallback 與 error 字串生成）

_CAUSE_CURRENCY = 'currency_excluded'
_CAUSE_PARSE = 'price_parse_failed'
_CAUSE_STRUCT = 'routing_structure'
_CAUSE_OTHER = 'other_query_failure'
_CAUSE_RATE = 'rate_limited_stop'
_CAUSE_LEDGER = 'ledger_record_failed'
_CAUSE_CLOCK_ROLLBACK = 'clock_rollback_unverifiable'
_CAUSE_BUDGET = 'daily_budget_exhausted'

_CAUSE_ORDER = (_CAUSE_CURRENCY, _CAUSE_PARSE, _CAUSE_STRUCT, _CAUSE_OTHER, _CAUSE_RATE, _CAUSE_LEDGER, _CAUSE_CLOCK_ROLLBACK, _CAUSE_BUDGET)
_CAUSE_LABELS = {
    _CAUSE_CURRENCY: '幣別排除',
    _CAUSE_PARSE: '價格解析失敗',
    _CAUSE_STRUCT: '回應結構異常',
    _CAUSE_OTHER: '其他查詢失敗',
    _CAUSE_RATE: '限流/拒絕停止',
    _CAUSE_LEDGER: '本地請求帳本寫入失敗',
    _CAUSE_CLOCK_ROLLBACK: '系統時鐘回撥至無可驗證日期',
    _CAUSE_BUDGET: '每日請求預算已達上限',
}
_CAUSE_GUIDES = {
    _CAUSE_CURRENCY: '請檢查 API 幣別欄位與暫定 TWD 假設（見 README）',
    _CAUSE_PARSE: '請檢查回應價格格式是否變更',
    _CAUSE_STRUCT: '請檢查 ezTravel 回應結構（routings/prices）是否變更',
    _CAUSE_OTHER: '請檢查網路連線與 ezTravel API 狀態',
    _CAUSE_RATE: '本輪已提前停止，請確認權限及冷卻期限',
    _CAUSE_LEDGER: '本地請求帳本寫入失敗，剩餘查詢未執行，請檢查帳本檔案權限與磁碟狀態',
    _CAUSE_CLOCK_ROLLBACK: '系統時鐘回撥至無可驗證日期，無法安全驗證當日剩餘額度，剩餘查詢未執行；請停止所有查詢，保留帳本與鎖檔，確認系統時鐘及當日用量後再恢復',
    _CAUSE_BUDGET: '今日請求預算已達上限，剩餘查詢未執行，跨日後自動恢復',
}


class _QueryResult(tuple):
    """查詢結果：仍是 (ok, price, error) 三元 tuple，另附唯讀 causes frozenset。

    docstring 明示：tuple 解包、len 與一般 tuple 相等比較皆不變（public tuple
    契約不變），causes 僅供主流程彙總多原因，不得作為對外新欄位依賴。
    """

    def __new__(cls, ok, price, error=None, causes=(), deadline_timed_out=False, *, flight=None, offers=None):
        self = super().__new__(cls, (ok, price, error))
        self.flight = flight
        self.offers = offers
        self.diagnostic = {}
        self._causes = frozenset(causes)
        self._deadline_timed_out = bool(deadline_timed_out)
        return self

    @property
    def causes(self):
        return self._causes

    @property
    def deadline_timed_out(self):
        return self._deadline_timed_out


try:
    import urllib3.exceptions as _urllib3_exceptions
except ImportError:
    _urllib3_exceptions = None


def _timeout_reason(exc):
    """Identify a timeout phase from typed evidence only, including wrapped errors."""
    pending = [exc]
    seen = set()
    reason = None
    while pending:
        cur = pending.pop()
        if not isinstance(cur, BaseException) or id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, requests.ConnectTimeout):
            return "connect_timeout"
        if isinstance(cur, requests.ReadTimeout):
            return "read_timeout"
        if isinstance(cur, (requests.Timeout, TimeoutError)):
            reason = "unknown"
        if _urllib3_exceptions is not None:
            if isinstance(cur, _urllib3_exceptions.MaxRetryError):
                pending.append(cur.reason)
            if isinstance(cur, _urllib3_exceptions.ReadTimeoutError):
                return "read_timeout"
            # DNS failures and refused connections also inherit ConnectTimeoutError.
            if isinstance(cur, _urllib3_exceptions.TimeoutError) and not isinstance(
                cur, _urllib3_exceptions.NewConnectionError
            ):
                if isinstance(cur, _urllib3_exceptions.ConnectTimeoutError):
                    return "connect_timeout"
                reason = "unknown"
        pending.extend(cur.args)
        pending.extend((cur.__context__, cur.__cause__))
    return reason


def _is_timeout_error(exc):
    return _timeout_reason(exc) is not None


def _fallback_causes(error):
    """外部 stub 純 tuple 的字串 fallback 分類（僅服務 stub，主路徑不用字串判分類）。

    正規主路徑回傳 _QueryResult 並帶 causes；僅當呼叫端以純 tuple 替換
    query_one_resource（如測試 stub）而無 causes 時，才以 error 前綴/字樣
    回退分類，主流程不得對正規結果用此邏輯。
    """
    if isinstance(error, str) and error.startswith(_CURRENCY_EXCLUDED_PREFIX):
        causes = {_CAUSE_CURRENCY}
        if '無一可比較' in error:
            causes.add(_CAUSE_PARSE)
        return frozenset(causes)
    return frozenset({_CAUSE_OTHER})


def _compact_currency_code(text):
    """幣別比對前正規化：先 strip()，NFKC 轉全形為半形並剝除 Cc/Cf 控制/格式字元
    （涵蓋 ＵＳＤ 全形與 US\\x00D、US\\u200bD 切斷形），再去空白、轉大寫。"""
    import unicodedata
    stripped = text.strip()
    # 守門以原值長度計，子類別 __len__ 說謊時 strip 後複驗；三呼叫端皆已包覆
    if len(stripped) > 128:
        raise ValueError('幣別字串過長')
    normalized = unicodedata.normalize('NFKC', stripped)
    without_control = ''.join(
        ch for ch in normalized if unicodedata.category(ch) not in ('Cc', 'Cf')
    )
    return re.sub(r'\s+', '', without_control).upper()


# 長度守門分工（上限 128，合法價格/幣別字串遠短於此）：parse_price 超長字串價格
# 回 None；_is_explicit_foreign_currency 超長幣別值 fail-closed 回 True 跳過；
# _has_explicit_foreign_currency_marker 超長回 False（視為解析失敗而非幣別標記，
# 供 query 迴圈分類；此時 parse_price 已先以長度守門回 None）。
def _has_explicit_foreign_currency_marker(text):
    """價格字串是否含明確非 TWD 幣別標記（於剔除 NT$/TWD/$ 之前檢查）。"""
    if len(text) > 128:
        return False
    compact = _compact_currency_code(text)
    if any(symbol in compact for symbol in _FOREIGN_CURRENCY_SYMBOLS):
        return True
    return any(marker in compact for marker in _FOREIGN_CURRENCY_MARKERS)


def _is_explicit_foreign_currency(value):
    """相容舊布林介面，明確外幣及未知幣別皆不納入台幣比價。"""
    return _price_entry_currency_status({'currency': value}) != 'domestic'


def _price_entry_currency_status(price_info):
    """回傳 domestic、foreign 或 unknown；未知與欄位讀取失敗均不比價。"""
    try:
        status = None
        for key in ('currency', 'currencyCode'):
            if key not in price_info:
                continue
            value = price_info.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or len(value) > 128:
                return 'unknown'
            code = _compact_currency_code(value)
            if not code:
                continue
            if code in ('TWD', 'NTD', 'NT$', 'NT', 'TWD$', 'NTD$'):
                kind = 'domestic'
            elif code in _FOREIGN_CURRENCY_MARKERS or code in _FOREIGN_CURRENCY_SYMBOLS:
                kind = 'foreign'
            else:
                return 'unknown'
            if status is not None and status != kind:
                return 'unknown'
            status = kind
        return status or 'domestic'
    except Exception:
        return 'unknown'


def _price_entry_has_foreign_currency(price_info):
    """相容舊呼叫端：外幣或未知幣別皆須排除。"""
    if not isinstance(price_info, dict):
        return False
    return _price_entry_currency_status(price_info) != 'domestic'


def parse_price(value, *, to_minor=None):
    """價格嚴格解析：只接受 int/float（不含 bool）與符合格式的字串，其餘一律回傳 None。

    V3 傳入 to_minor 時也接受 Decimal，保留原始精度並回傳整數最小貨幣單位。
    字串含明確非 TWD 幣別標記（USD/US$/JPY/EUR/GBP/HKD/CNY/RMB/SGD/AUD/KRW 等）
    一律回傳 None，不當台幣比價；裸 $、純數字維持既有行為。字串先去除空白，
    再僅剔除開頭單一錨定幣別前綴標記（NT$/NT/TWD/$，大小寫不敏感；僅前綴、
    不剔除內嵌／重複／後綴標記，殘留字母由下方嚴格數字文法拒絕），再驗證：
    含逗號者必須是千分位格式（如 4,518 或 4,518.00），之後必須完全符合 ^\\d+(\\.\\d+)?$（歐式小數逗號、
    多個小數點、指數記法皆拒絕，避免格式變更被誤讀為價格）。

    價格字串僅接受 ASCII 的 NT$/TWD/$ 等標記（含 NT）；全形形式（ＴＷＤ、＄）
    視為不可解析回 None，屬 fail-closed 現行契約，不放寬文法。明確外幣 marker
    前置檢查是防禦性第二道防線：現行嚴格數字文法本身亦拒絕外幣字串，未來若
    放寬文法它才載重，並非現行拒絕外幣的唯一或主要依據。
    """
    try:
        if isinstance(value, bool):
            return None
        if to_minor is not None and isinstance(value, (int, float, Decimal)):
            return to_minor(value)
        if isinstance(value, (int, float)):
            try:
                result = float(value)
            except OverflowError:  # JSON 超大整數（例如 10**400）會丟出 OverflowError
                return None
            return result if math.isfinite(result) else None
        if not isinstance(value, str):
            return None
        if len(value) > 128:  # 超長字串價格回 None（見 _has_explicit_foreign_currency_marker 上方分工註解）
            return None
        s = re.sub(r'\s+', '', value.strip())
        if len(s) > 128:  # strip 後 plain 字串複驗：子類別 __len__ 說謊時以此攔截（輸出恆為 plain str）
            return None
        if _has_explicit_foreign_currency_marker(s):
            return None
        # 錨定文法：僅剔除開頭單一前綴標記（#9 殘餘收緊）；標記插入數字中間、
        # 重複或後綴出現時不剔除，殘留字串由下方嚴格數字文法回 None
        s = re.sub(r'(?i)^(?:NT\$|TWD|NT|\$)', '', s, count=1)
        if ',' in s:
            if not re.fullmatch(r'\d{1,3}(,\d{3})+(\.\d+)?', s):
                return None
            s = s.replace(',', '')
        if not re.fullmatch(r'\d+(\.\d+)?', s):
            return None
        if to_minor is not None:
            return to_minor(Decimal(s))
        try:
            result = float(s)
        except (ValueError, OverflowError):
            return None
        return result if math.isfinite(result) else None
    except Exception:  # 比照 _is_explicit_foreign_currency：str 子類別 strip、數值子類別 __float__ 等例外一律回 None，不穿透（不捕 BaseException）
        return None


_one_line = one_line  # 相容別名：既有測試／呼叫端使用 scraper._one_line

# 通知 HTTP 詳情降級環境變數（名稱鏡像常數）：排程器以子程序啟動本程式時
# 會設定此變數為 'status'，使 send_notification_text 改用只留狀態碼的模式，
# 避免脫敏後摘要中的未知伺服器片段經 stdout 寫入 schedule_log.log。
# run_schedule 不得 import 本模組，故在該處鏡像同一字面值，改名須兩處同步。
NOTIFY_HTTP_DETAIL_ENV_VAR = 'EZTRAVEL_NOTIFY_HTTP_DETAIL'


def send_notification_text_detailed(text, subject=None):
    """將純文字訊息經共用 adapter 送出到所有已設定的通知管道（LINE/Email/Telegram）。
    回傳 ``notification_util.NotificationResult``（各管道 sent/failed/disabled、
    any_sent、config_unavailable、stopped_early、error_types、http_statuses、
    adapter_error_type、delivery_unknown、messages），參數與相容包裝
    ``send_notification_text`` 完全相同。若 adapter 拋例外或回傳無效結果，
    channels 維持 disabled，adapter_error_type 僅含經 one_line 攤平／有界的
    Python 例外類別名（adapter 回傳無效值時亦可能為回傳值的任意型別名；未脫敏，應視為不可信），且
    delivery_unknown=True；一般 adapter 結果的 adapter_error_type 為 None、
    delivery_unknown=False，故真實全 disabled 仍可區分。

    呈現行為與既有 bool 路徑同一實作、逐字不變：adapter 訊息逐則印到 stdout
    （#19 阻斷時略過兩則通用失效訊息，僅留準確警告；警告本身的印出點相同），
    故 detailed 呼叫端若再自行印 ``result.messages`` 會重複，請勿重印。本函式
    不新增任何輸出：不印結果 dict／憑證，底層逸出未預期例外時與既有路徑相同
    只印經 one_line 攤平／有界但未脫敏的例外類別名（不印例外原文）；若 stdout
    重新導向至持久 log，該類別名亦可能落盤。並回傳已取得的結果（供
    ``any_sent`` 判斷已送達管道不回滾）；尚未取得結果時回傳全 disabled 的新
    NotificationResult（any_sent=False），不拋例外（KeyboardInterrupt／
    GeneratorExit 除外，仍原樣向上傳播）。

    設定檔權限過寬（mode & 0o077）或版本漂移時 fail-closed：provider 於首查及每管道前
    重驗權限並阻斷未開始的發送；每次通知呼叫至多印一次阻斷警告（多批次便宜機票可能每批
    各一次）；已在途／已送達的發送無法撤回、已送達管道不回滾；查詢流程照常。
    subject 省略時沿用 adapter 的 DEFAULT_SUBJECT（便宜機票通知）。
    本 wrapper 明確 opt-in adapter 的 masked_body 模式：HTTP 錯誤內文經
    脫敏後印到 stdout 供互動診斷。唯一的降級路徑：環境變數
    ``EZTRAVEL_NOTIFY_HTTP_DETAIL`` 精確等於 ``'status'`` 時改用 status
    模式（只印狀態碼）——排程器以子程序啟動本程式時會設定此變數，因其
    stdout 會經脫敏後寫入 schedule_log.log，未知伺服器片段若隨脫敏摘要
    落盤即成持久洩漏；其餘環境值（含未設定）一律維持 masked_body，任何
    環境值都不得把手動執行升級或改變為 masked 以外的模式（僅降級）。

    ``result.messages`` 與 ``result.to_dict()['messages']`` 是完整互動診斷，
    並非可安全持久化的格式：手動預設 ``masked_body`` 下，已知憑證雖會遮蔽，
    未知 provider／上游文字仍可能保留。持久化時建議只 allowlist 固定網域的
    管道狀態（``sent``／``failed``／``disabled``）、布林欄位（``any_sent``、
    ``config_unavailable``、``stopped_early``、``delivery_unknown``），以及經驗證的
    HTTP 狀態整數（``http_statuses``）；呼叫端仍應按需求驗證值。明確排除
    ``messages``、``error_types``、``provider_error_types`` 與
    ``adapter_error_type``。這些錯誤類別欄位可能來自任意 Python 例外類別名；adapter
    回傳無效值時，``adapter_error_type`` 也可能是任意回傳型別名。
    ``one_line`` 只攤平／限制長度，不會脫敏或映射至封閉集合，必須視為不可信。
    若需保存錯誤類別，請映射至應用程式自有的封閉集合。direct adapter 呼叫端需傳
    ``http_error_detail='status'``，本 wrapper 則需令
    ``EZTRAVEL_NOTIFY_HTTP_DETAIL`` 精確等於 ``'status'``；status-only 只會使
    通知診斷省略 HTTP 回應內文，不會清理例外類別欄位，也不會清理無關的 stdout／log
    資料。
    """
    _provider_calls = [0]
    _perm_warned = [False]
    _perm_blocked = [False]
    current_round = _round_settings.get()
    expected_version = current_round.version if current_round is not None else None

    def _expected_ver():
        # 每批及各類告警都沿用查詢開始時的版本。獨立通知才在首次載入後取樣。
        nonlocal expected_version
        if expected_version is None:
            expected_version = config_version()
        return expected_version

    def _warn_blocked(perm_warning, first):
        # 每個通知呼叫至多成功印一次阻斷警告（含 provider 與 send_gate 兩處）。
        # 警告旗標只在印出成功後才記、阻斷旗標亦在印出後才設：印出失敗時兩者
        # 維持 False，下個 provider 呼叫會重試印出；重試仍失敗則由 adapter
        # _call_provider 吞下並浮現通用訊息（後備訊號），重試成功才正確略過
        # 通用訊息。成功印出後絕不重複印出。
        if not _perm_warned[0]:
            stage = '本次通知發送' if first else '剩餘通知管道'
            print(f"{perm_warning}，阻斷{stage}（查詢照常）")
            _perm_warned[0] = True
        _perm_blocked[0] = True

    def _cfg_provider():
        # 首查與每管道前各一次：權限與版本漂移都在每次呼叫時重驗（#19 語意），
        # 不可只在入口檢查一次；blocked 回 None 讓 adapter 停止後續管道。
        _provider_calls[0] += 1
        cfg = get_config()
        if cfg is None:
            return None
        blocked, perm_warning = config_permission_blocked(_expected_ver())
        if blocked:
            _warn_blocked(perm_warning, _provider_calls[0] == 1)
            return None
        return cfg

    def _send_gate():
        # 不可逆送出點前再驗一次（SMTP login／send_message、各 HTTP POST），
        # 補足 provider 只在管道邊界檢查的空窗。
        blocked, perm_warning = config_permission_blocked(_expected_ver())
        if blocked:
            _warn_blocked(perm_warning, False)
            return False
        return True

    def _print_unexpected_error(error_type):
        try:
            print(f'通知發送發生未預期錯誤（{error_type}），停止後續通知發送')
        except (KeyboardInterrupt, GeneratorExit):
            raise
        except BaseException:
            # stdout 不可用時仍交還已取得的結果／unknown-delivery fallback。
            pass

    def _safe_error_type_name(value):
        # 動態類別的 __name__ 可被設為 str 子類別，其 __str__ 甚至能拋
        # SystemExit；格式化失敗時使用固定占位字串，勿讓診斷阻斷 fallback。
        try:
            return one_line(type(value).__name__, 100)
        except (KeyboardInterrupt, GeneratorExit):
            raise
        except BaseException:
            return '***'

    # 降級專用：僅當排程器在子程序環境精確設 'status' 時改用 status 模式；
    # 環境值恆為 str，精確比對即可，其餘情境維持本 wrapper 的 masked_body。
    _http_detail = (
        notification_util.HTTP_ERROR_DETAIL_STATUS
        if os.environ.get(NOTIFY_HTTP_DETAIL_ENV_VAR) == notification_util.HTTP_ERROR_DETAIL_STATUS
        else notification_util.HTTP_ERROR_DETAIL_MASKED_BODY)
    try:
        result = notification_util.send_notification(
            _cfg_provider, text, subject=subject or notification_util.DEFAULT_SUBJECT,
            send_gate=_send_gate,
            http_error_detail=_http_detail)
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException as e:
        # 類別名可能被惡意改寫成含換行或機密的字串：只印類別名、不印例外原文。
        error_type = _safe_error_type_name(e)
        _print_unexpected_error(error_type)
        failed_result = notification_util.NotificationResult()
        failed_result.adapter_error_type = error_type
        failed_result.delivery_unknown = True
        return failed_result

    if not isinstance(result, notification_util.NotificationResult):
        error_type = _safe_error_type_name(result)
        _print_unexpected_error(error_type)
        failed_result = notification_util.NotificationResult()
        failed_result.adapter_error_type = error_type
        failed_result.delivery_unknown = True
        return failed_result

    try:
        for _level, _message in result.messages:
            # 權限／版本閘門已印出準確警告時（_perm_blocked），略過 adapter 的兩則
            # 通用訊息：「通知設定已失效…」（中途送出失效）與首查的
            # 「通知設定無法使用…」，避免誤導成 config 真的損毀；真正的 config
            # 遺失（未被權限閘門阻擋）仍照常顯示。其餘 adapter 訊息一律照印。
            if _perm_blocked[0] and _message.startswith(('通知設定已失效', '通知設定無法使用')):
                continue
            print(_message)
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException as e:
        # 結果已取得：保留相同物件與已送達狀態；類別名可能不可信，且 stdout
        # 若重新導向至持久 log 可能落盤，格式化失敗時使用固定占位字串。
        _print_unexpected_error(_safe_error_type_name(e))
        return result
    return result


def send_notification_text(text, subject=None):
    """相容 bool 包裝：委派 ``send_notification_text_detailed`` 單一實作路徑，
    回傳 True 若至少一個管道送出成功（即結果的 ``any_sent``），否則 False。
    參數、權限／版本閘門與印出行為與 detailed 路徑完全相同（見其 docstring）。"""
    return send_notification_text_detailed(text, subject=subject).any_sent

# 每批通知訊息內含靜態聲明：幣別／含稅／艙等均未經 API 證實；置於 build_found_message 內
# 恰一處，使 chunk_found_flights 以實測長度分批（3800 上限）時自動計入。有 dedup
# suffix 時 suffix 跟在聲明之後，聲明未必在訊息最末，文中仍恰一處。
PRICE_DISCLAIMER_LINE = "（幣別／含稅／艙等未經 API 證實，價格以訂票頁為準）\n"


def build_found_message(found_flights, batch_index=None, batch_total=None, batch_label=None):
    """組一則通知訊息：列出所給航班（不截斷，由呼叫端分批），標頭含航線。

    可選批次標籤（向後相容單參數呼叫）：batch_index/batch_total 顯示「第 i/n 批」，
    或直接給 batch_label 字串。
    """
    settings = _settings()
    if batch_label is None and batch_index is not None:
        batch_label = f"（第 {batch_index}/{batch_total} 批）" if batch_total is not None else f"（第 {batch_index} 批）"
    message_body = "機票爬蟲任務 - 發現便宜機票！\n"
    message_body += f"航線: {settings.FROM_CITY}->{settings.TO_CITY}\n"
    if batch_label:
        message_body += f"{batch_label}\n"
    message_body += "（價格即時變動，請以下單頁為準）\n\n"
    for flight in found_flights:
        message_body += (
            f"日期: {flight['date']}\n"
            f"價格: NT$ {flight['price']:,.0f}（門檻 NT$ {settings.TARGET_PRICE:,.0f}）\n"
            f"連結: {flight['link']}\n\n"
        )
    message_body += PRICE_DISCLAIMER_LINE
    return message_body


def chunk_found_flights(found_flights, suffix='', max_chars=None):
    """分批：每批 <=MAX_FLIGHTS_PER_MESSAGE 且實際組出的訊息 <=max_chars（預設 3800）。

    以 build_found_message 實測長度（含批次標籤與 suffix 保守計入）決定邊界；
    單筆本身即超限時仍單獨成一批（無法再拆單筆航班），但該批不得視為可送出：
    run_scraper 的送出迴圈會將超限訊息視為未送達，不呼叫送出且不寫入去重狀態。
    """
    suffix = suffix or ''
    limit = MAX_MESSAGE_CHARS if max_chars is None else max_chars
    flights = list(found_flights)

    def _chunk(assumed_total):
        batches, current = [], []
        for flight in flights:
            index = len(batches) + 1
            label_kwargs = (
                {'batch_index': index, 'batch_total': assumed_total}
                if assumed_total and assumed_total > 1 else {}
            )
            candidate = current + [flight]
            candidate_len = len(build_found_message(candidate, **label_kwargs)) + len(suffix)
            if current and (len(candidate) > MAX_FLIGHTS_PER_MESSAGE or candidate_len > limit):
                batches.append(current)
                current = [flight]
            else:
                current = candidate
        if current:
            batches.append(current)
        return batches

    batches = _chunk(None)
    # 批次標籤會加長訊息：以實際批數迭代重分，直到批數穩定（通常 1-2 次）
    for _ in range(5):
        if len(batches) <= 1:
            break
        rechunked = _chunk(len(batches))
        if len(rechunked) == len(batches):
            batches = rechunked
            break
        batches = rechunked
    # 最終保證：以實際標籤（多批時）+ 末批 suffix 實測，超限且非單筆者對半拆，直到合規
    while True:
        _split_at = None
        for _i, _batch in enumerate(batches):
            _kwargs = {'batch_index': _i + 1, 'batch_total': len(batches)} if len(batches) > 1 else {}
            _len = len(build_found_message(_batch, **_kwargs)) + (len(suffix) if _i == len(batches) - 1 else 0)
            if _len > limit and len(_batch) > 1:
                _split_at = _i
                break
        if _split_at is None:
            break
        _mid = len(batches[_split_at]) // 2
        batches[_split_at:_split_at + 1] = [batches[_split_at][:_mid], batches[_split_at][_mid:]]
    return batches


def _close_quietly(resp):
    """守衛關閉 response：無close/非callable/property或close本身拋錯全吞(僅Exception)，不遮蔽原回傳/例外。"""
    try:
        _close = getattr(resp, 'close', None)
        if callable(_close):
            _close()
    except Exception:
        pass


def _redact_without_config(value, limit):
    return sanitize_truncated(value, limit, config=None)


def _cli_json_float(token):
    # Keep ordinary CLI prices as floats. A nonzero JSON number that underflows
    # must not turn into a successful head.code (or a zero-price fare).
    value = float(token)
    if value == 0 and not Decimal(token).is_zero():
        return Decimal(token)
    return value


def _overseas_supplier(price_info):
    """Return True only for the explicit per-offer label, otherwise unknown."""
    return True if price_info.get('productDesc') == '由海外供應商提供' else None


def _unverified_direct(reason):
    # Only static categories can reach worker diagnostics. Do not print any
    # upstream field, including a malformed airport code or booking token.
    _report(f"無法驗證直飛條件 direct_validation_failed reason={reason}")
    return None


# These city groups also constrain intermediate legs and stored itinerary data.
# Require an explicit city field as well. Never infer a city from an airport.
_DIRECT_CITY_AIRPORTS = {
    'SPK': {'CTS', 'OKD'},
    'TYO': {'NRT', 'HND'},
    'OSA': {'KIX', 'ITM'},
}


# These observed pairs authorize city queries only. They are not exhaustive
# airport inventories for validating unrelated connections or airport searches.
_OBSERVED_CITY_AIRPORTS = {
    'SEL': {'ICN', 'GMP'},
    'LON': {'LHR', 'LGW', 'STN', 'LCY'},
}
_SCOPED_CITY_ALTERNATES = {'TPE': 'TSA', 'BKK': 'DMK', 'LAX': 'ONT', 'SYD': 'WSI'}


def _uses_city_alternate(routing, origin, destination):
    return any(
        expected in _SCOPED_CITY_ALTERNATES
        and routing.get(key) == _SCOPED_CITY_ALTERNATES[expected]
        for expected, key in ((origin, 'departureAirportCode'), (destination, 'arrivalAirportCode'))
    )


def _matches_direct_endpoint(fields, prefix, expected, *, scoped=False, stored=False):
    """True for a match, False for an explicit other endpoint, None if unverified."""
    city_key, airport_key = prefix + 'CityCode', prefix + 'AirportCode'
    codes = {}
    for obj in fields:
        for key in (city_key, airport_key):
            if key not in obj:
                continue
            value = obj[key]
            if not isinstance(value, str) or not re.fullmatch(r'[A-Z]{3,4}', value):
                return None
            if key in codes and codes[key] != value:
                return None
            codes[key] = value
    if not codes:
        return True  # Legacy flag-only format.

    city, airport = codes.get(city_key), codes.get(airport_key)
    if len(fields) == 1 and city is None and airport == expected:
        return True  # Legacy header with an exact airport and no city claim.
    if (len(fields) > 1 and city == airport and city != expected
            and all(city_key in obj and airport_key in obj for obj in fields)):
        # Both header and leg explicitly identify a different city/airport.
        return False
    # Dual-use codes identify both an airport and a city search. Require a full
    # itinerary that retains the actual airport for display and comparison.
    # A stored projection has already passed the raw two-sided check.
    if city == expected and airport and airport == _SCOPED_CITY_ALTERNATES.get(city):
        if stored or (scoped and len(fields) > 1 and all(
            obj.get(city_key) == city and obj.get(airport_key) == airport for obj in fields
        )):
            return True
        return None
    if city == expected:
        # A city echo cannot override a different airport for an unknown code.
        if (not airport or airport == expected
                or airport in _DIRECT_CITY_AIRPORTS.get(city, ())
                or airport in _OBSERVED_CITY_AIRPORTS.get(city, ())):
            return True
        return None
    if city in _DIRECT_CITY_AIRPORTS and expected not in _DIRECT_CITY_AIRPORTS[city]:
        return None
    # A header alone cannot resolve a city mismatch. Require the airport
    # on every single-leg representation supplied by the source.
    if len(fields) > 1 and all(obj.get(airport_key) == expected for obj in fields[1:]):
        return True
    return None


def _direct_status(routing, origin, destination, departure_day, scoped=False):
    """Require explicit evidence. A single segment alone can contain stops."""
    evidence = set()
    fields = [routing]
    for name in ('sectors', 'segments'):
        if name not in routing:
            continue
        legs = routing[name]
        if not isinstance(legs, list) or not legs:
            return _unverified_direct("evidence")
        if len(legs) > 1:
            evidence.add(False)
            continue
        leg = legs[0]
        if not isinstance(leg, dict):
            return _unverified_direct("evidence")
        fields.append(leg)
        if name == 'sectors':
            if not {'departureCityCode', 'arrivalCityCode', 'departureDate',
                    'transitType', 'transferStayMinutes', 'stopList'} <= leg.keys():
                return _unverified_direct("evidence")
            evidence.add(leg['transitType'] == leg['transferStayMinutes'] == 0
                         and leg['stopList'] == [])
    unrelated = False
    for prefix, expected in (('departure', origin), ('arrival', destination)):
        match = _matches_direct_endpoint(fields, prefix, expected, scoped=scoped)
        if match is None:
            return _unverified_direct(prefix + "_code")
        if not match:
            unrelated = True
    for obj in fields:
        if 'departureDate' in obj and obj['departureDate'] != departure_day:
            # A localized header needs independent ISO sector evidence.
            month, day = departure_day.split('-')[1:]
            if not (obj is routing and 'sectors' in routing
                    and obj['departureDate'] == f'{int(month)}月{int(day)}日'):
                return _unverified_direct("date")
        if 'goTime' in obj:
            if not isinstance(obj['goTime'], str) or obj['goTime'][:10] != departure_day:
                return _unverified_direct("date")
        # The fallback format can carry a local departure date even without
        # departureDate. Do not shift it to UTC or constrain overnight arrivals.
        departure = obj.get('departureTime')
        if (isinstance(departure, str) and re.match(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', departure)
                and departure[:10] != departure_day):
            return _unverified_direct("date")
        for key in ('transitType', 'transferStayMinutes'):
            if key in obj:
                if type(obj[key]) is not int or obj[key] < 0:
                    return _unverified_direct("evidence")
                if obj[key]:
                    evidence.add(False)
        if 'stopList' in obj:
            if not isinstance(obj['stopList'], list):
                return _unverified_direct("evidence")
            if obj['stopList']:
                evidence.add(False)
        if 'isDirectFlight' in obj:
            if type(obj['isDirectFlight']) is not bool:
                return _unverified_direct("evidence")
            evidence.add(obj['isDirectFlight'])
        if 'stopCount' in obj:
            count = obj['stopCount']
            if type(count) is not int or count < 0:
                return _unverified_direct("evidence")
            evidence.add(count == 0)
    if len(evidence) != 1:
        return _unverified_direct("evidence")
    return not unrelated and evidence.pop()


def _flight_info(routing):
    """Keep only bounded flight identifiers and local times from the winning route."""
    sector = 'sectors' in routing
    if sector or 'segments' in routing:
        segments = routing['sectors' if sector else 'segments']
        if not isinstance(segments, list) or len(segments) != 1 or not isinstance(segments[0], dict):
            return None
        routing = segments[0]
    info = {}
    for source, field, pattern in (
        ('airlineCode', 'airline', r'[A-Z0-9]{2,3}'),
        ('flightNo', 'flight_number', r'(?:[A-Z0-9]{2,3})?[0-9]{1,4}[A-Z]?'),
    ):
        value = routing.get(source)
        if isinstance(value, str) and re.fullmatch(pattern, value):
            info[field] = value
    times = ('goTime', 'toTime') if sector else ('departureTime', 'arrivalTime')
    for source, field in zip(times, ('departure', 'arrival')):
        value = routing.get(source)
        if not isinstance(value, str) or not re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-9]{2})?', value
        ):
            continue
        try:
            info[field] = datetime.fromisoformat(value.replace('Z', '+00:00')).isoformat()
        except ValueError:
            pass
    return info or None


def _itinerary_times_match(obj, prefix, local, *, header=False):
    """Verify supplementary date claims against the actual local sector time."""
    day = local.date().isoformat()
    if prefix + 'Date' in obj:
        permitted = [day]
        if header:
            permitted.append(f'{local.month}月{local.day}日')
        if obj[prefix + 'Date'] not in permitted:
            return False
    for key in (prefix + 'Time', 'goTime' if prefix == 'departure' else 'toTime'):
        if key not in obj:
            continue
        if obj[key] in (local.strftime('%H:%M'), local.strftime('%H:%M:%S')):
            continue
        if not isinstance(obj[key], str) or re.search(r'[+-][0-9]{2}:[6-9][0-9]$', obj[key]):
            return False
        record = {key: obj[key]}
        info = _flight_info({'sectors': [record]} if key in ('goTime', 'toTime') else record)
        if not info or info.get(prefix) != local.isoformat():
            return False
    return True


def _itinerary_leg(sector, issues=None):
    def reject(code):
        if issues is not None:
            issues.append(code)
        return None

    if not isinstance(sector, dict):
        return reject('segments')
    leg = _flight_info({'sectors': [sector]})
    if not leg or 'departure' not in leg or 'arrival' not in leg:
        return reject('time')
    for prefix in ('departure', 'arrival'):
        for kind in ('City', 'Airport'):
            code = sector.get(prefix + kind + 'Code')
            if not isinstance(code, str) or not re.fullmatch(r'[A-Z]{3,4}', code):
                return reject('city_airport')
            leg[prefix + '_' + kind.lower()] = code
        city = leg[prefix + '_city']
        if city == 'TPE' and leg[prefix + '_airport'] not in ('TPE', 'TSA'):
            return reject('city_airport')
        if city in _DIRECT_CITY_AIRPORTS and leg[prefix + '_airport'] not in _DIRECT_CITY_AIRPORTS[city]:
            return reject('city_airport')
        if not _itinerary_times_match(sector, prefix, datetime.fromisoformat(leg[prefix])):
            return reject('time')
    if leg['departure_airport'] == leg['arrival_airport'] or 'departureDate' not in sector:
        return reject('segments')
    start, end = (datetime.fromisoformat(leg[k]) for k in ('departure', 'arrival'))
    # Without offsets these clocks describe different places. Never infer flight
    # duration from them. An explicit offset on only one side is ambiguous.
    if (start.tzinfo is None) != (end.tzinfo is None):
        return reject('time')
    # At most 26 hours separate civil clocks. Apply a conservative upper
    # bound per sector and use actual elapsed time when offsets are known.
    minimum = timedelta(hours=-26 if start.tzinfo is None else 0)
    if not minimum < end - start <= timedelta(hours=96):
        return reject('time')
    stops = sector.get('stopList')
    if not isinstance(stops, list) or len(stops) > 8 or not all(isinstance(s, dict) for s in stops):
        return reject('segments')
    if 'stopCount' in sector and (type(sector['stopCount']) is not int or sector['stopCount'] != len(stops)):
        return reject('segments')
    if 'isDirectFlight' in sector and sector['isDirectFlight'] is not (not stops):
        return reject('segments')
    leg['stop_count'] = len(stops)
    return leg


def _itinerary_chronological(intervals):
    """Civil clocks may differ by at most 26 hours across any sequence of legs.

    Sum sector differences only: verified waits at the same airport cannot
    offset impossible reversals. A positive prefix cannot mask a later drop.
    """
    reversal = timedelta()
    for departure, arrival in intervals:
        delta = datetime.fromisoformat(arrival) - datetime.fromisoformat(departure)
        reversal = min(timedelta(), reversal + delta)
        if reversal <= timedelta(hours=-26):
            return False
    return True


def classify_itinerary(routing, origin, destination, departure_day, *, issues=None):
    """Project bounded sector evidence for verified itineraries.

    Unknown includes ambiguous representations, mixed transfer conventions,
    airport changes and missing evidence. It must never imply sold out.
    """
    def reject(code='segments'):
        if issues is not None and not issues:
            issues.append(code)
        return {'kind': 'unknown', 'legs': []}

    if not isinstance(routing, dict) or 'segments' in routing:
        return reject()
    sectors = routing.get('sectors')
    if not isinstance(sectors, list) or not 1 <= len(sectors) <= 4:
        return reject()
    legs = []
    transfers = []
    for sector in sectors:
        leg = _itinerary_leg(sector, issues)
        if not leg:
            return reject()
        transit, wait = sector.get('transitType'), sector.get('transferStayMinutes')
        if type(transit) is not int or type(wait) is not int:
            return reject()
        if not ((transit == 0 and wait == 0) or (transit == 1 and 1 <= wait <= 4320)):
            return reject()
        transfers.append(wait)
        legs.append(leg)

    if legs[0]['departure'][:10] != departure_day:
        return reject('time')
    for prefix, expected, index in (('departure', origin, 0), ('arrival', destination, -1)):
        if _matches_direct_endpoint([routing, sectors[index]], prefix, expected, scoped=True) is not True:
            city = sectors[index][prefix + 'CityCode']
            return reject('city_airport' if city == expected else 'endpoint')
        if not _itinerary_times_match(routing, prefix, datetime.fromisoformat(legs[index][prefix]), header=True):
            return reject('time')

    # The sample in #67 confirms a wait at each same-airport connection,
    # but does not specify which adjacent leg owns the metadata. Require
    # exactly one zero at an endpoint, then verify every interval independently.
    if transfers[0] == 0:
        waits = transfers[1:]
    elif transfers[-1] == 0:
        waits = transfers[:-1]
    else:
        return reject()
    for prev, leg, wait in zip(legs, legs[1:], waits):
        if prev['arrival_airport'] != leg['departure_airport']:
            return reject('airport_change')
        if not wait or prev['arrival_city'] != leg['departure_city']:
            return reject()
        arrival = datetime.fromisoformat(prev['arrival'])
        departure = datetime.fromisoformat(leg['departure'])
        if (departure.tzinfo is None) != (arrival.tzinfo is None) or departure - arrival != timedelta(minutes=wait):
            return reject('time')
        leg['transfer_minutes'] = wait

    connecting = len(legs) > 1
    if connecting and not _itinerary_chronological(
        (leg['departure'], leg['arrival']) for leg in legs
    ):
        return reject('time')
    stop_count = sum(leg['stop_count'] for leg in legs)
    kind = 'connecting' if connecting else 'stopover' if stop_count else 'direct'
    if 'isDirectFlight' in routing and routing['isDirectFlight'] is not (kind == 'direct'):
        return reject()
    for key, expected in (('stopCount', stop_count), ('transitType', int(connecting)),
                          ('transferStayMinutes', sum(waits))):
        if key in routing and (type(routing[key]) is not int or routing[key] != expected):
            return reject()
    if 'stopList' in routing and (
        not isinstance(routing['stopList'], list) or len(routing['stopList']) != stop_count
    ):
        return reject()
    if kind == 'direct' and _direct_status(routing, origin, destination, departure_day, True) is not True:
        return reject()
    return {'kind': kind, 'legs': legs}


def _fare_offer(info, routing, source, price, to_minor):
    """Only include bounded evidence from this price and its own route."""
    offer = dict(price_minor=price, source=source)
    flight = _flight_info(routing)
    if flight:
        offer['flight'] = flight
    if _overseas_supplier(info):
        offer['overseas'] = True
    if parse_price(info.get('priceWithTax'), to_minor=to_minor) == price:
        offer['tax_included'] = True
    description = info.get('ticketingDesc')
    if isinstance(description, str):
        match = re.fullmatch(r'付款後([1-9][0-9]{0,4})(分鐘|小時)出票', description)
        if match:
            minutes = int(match[1]) * (60 if match[2] == '小時' else 1)
            if minutes <= 10080:
                offer['ticketing_minutes'] = minutes
    # freeBaggage is an opaque category, never a weight or entitlement.
    code = info.get('freeBaggage')
    if type(code) is int and 0 <= code <= 99:
        offer['baggage_code'] = code
    checked, kg = info.get('checkedBaggage'), info.get('baggageKg')
    if type(kg) is int and 1 <= kg <= 100 and checked is not False:
        offer['baggage_kg'] = kg
    if type(checked) is bool and not (checked is False and kg is not None):
        offer['checked_baggage'] = checked
    if type(info.get('refundable')) is bool:
        offer['refundable'] = info['refundable']
    if info.get('changeCurrency') == 'TWD':
        fee = parse_price(info.get('changeFee'), to_minor=to_minor)
        if fee is not None and fee > 0:
            offer.update(change_fee_minor=fee, change_currency='TWD')
    return offer


def _disable_redirect_body(response, **kwargs):
    # Requests builds a next request even with allow_redirects=False, consuming
    # the redirect body. Discard Location before it can do so.
    if response.is_redirect:
        response.headers.pop("Location", None)
    return response


def _request_failure(exc):
    """Classify typed failures only. Never infer retryability from free text."""
    timeout = _timeout_reason(exc)
    if timeout is not None:
        return timeout
    if isinstance(exc, requests.exceptions.ContentDecodingError) or (
        _urllib3_exceptions is not None and isinstance(exc, _urllib3_exceptions.DecodeError)
    ):
        return "invalid_response"
    if isinstance(exc, requests.RequestException) or (
        _urllib3_exceptions is not None
        and isinstance(exc, (_urllib3_exceptions.ProtocolError, _urllib3_exceptions.SSLError))
    ):
        return "network_error"
    return "unknown"


def _scope_coverage(body, count):
    """Only consistent evidence of omitted routes qualifies for a short retry."""
    facts = {}
    for obj in (body, body['head'], body['data']):
        for key, value in obj.items():
            name = key.lower().replace('_', '')
            if name in {'total', 'totalcount', 'totalrecords', 'routingcount', 'totalroutings', 'totalroutingcount'}:
                if type(value) is not int or value < count:
                    return 'invalid'
                field = 'total'
            elif name in {'offset', 'pageoffset', 'page', 'currentpage', 'pagenum', 'pagenumber',
                          'pages', 'pagecount', 'totalpages'}:
                field = 'offset' if name.endswith('offset') else 'pages' if name in {
                    'pages', 'pagecount', 'totalpages'} else 'page'
                if type(value) is not int or value < (0 if field == 'offset' else 1):
                    return 'invalid'
            elif name in {'hasmore', 'hasnext', 'hasnextpage', 'more', 'islastpage',
                          'hasprevious', 'haspreviouspage', 'hasprev', 'hasprevpage', 'isfirstpage',
                          'truncated', 'istruncated', 'partial', 'ispartial', 'iscomplete', 'complete'}:
                if type(value) is not bool:
                    return 'invalid'
                if name in {'iscomplete', 'complete', 'isfirstpage', 'islastpage'}:
                    value = not value
                if name in {'hasmore', 'hasnext', 'hasnextpage', 'more', 'islastpage'}:
                    field = 'next'
                elif name.startswith('hasprev') or name == 'isfirstpage':
                    field = 'previous'
                else:
                    field = 'partial'
            elif name in {
                'next', 'nextpage', 'nextpagetoken', 'nexttoken', 'cursor', 'nextcursor',
                'previous', 'previouspage', 'previouspagetoken', 'previoustoken', 'previouscursor',
                'prev', 'prevpage', 'prevpagetoken', 'prevtoken', 'prevcursor',
            }:
                if value is not None and (not isinstance(value, str) or value and not value.strip()):
                    return 'invalid'
                field = 'previous' if name.startswith('prev') else 'next'
                value = bool(value)
            elif name in {'pagination', 'paging', 'pageinfo', 'pager'}:
                return 'invalid'
            else:
                continue
            if facts.setdefault(field, value) != value:
                return 'invalid'

    page, pages = facts.get('page'), facts.get('pages')
    offset = facts.get('offset')
    omitted = facts['total'] - count if 'total' in facts else None
    previous, following = facts.get('previous'), facts.get('next')
    if offset is not None:
        if previous is not None and previous != (offset > 0):
            return 'invalid'
        previous = offset > 0
        if omitted is not None:
            if omitted < offset or (following is not None and following != (omitted > offset)):
                return 'invalid'
            following = omitted > offset

    # Bound the possible page number without enumerating untrusted totals.
    # Each other page needs at least one record. A known offset fixes
    # the number of records before this page, not the size of every page.
    lower = 2 if previous else 1
    upper = 1 if previous is False else math.inf
    if page:
        lower, upper = max(lower, page), min(upper, page)
    if offset is not None:
        upper = min(upper, offset + 1)
    if pages:
        upper = min(upper, pages - int(following is True))
        if following is False:
            lower = max(lower, pages)
    if omitted is not None:
        upper = min(upper, omitted + 1 - int(following is True))
        if pages:
            if omitted < pages - 1:
                return 'invalid'
            if offset is not None:
                lower = max(lower, pages - (omitted - offset))
    if lower > upper:
        return 'invalid'

    partial = {facts['partial']} if 'partial' in facts else set()
    if omitted is not None:
        partial.add(omitted > 0)
    if pages:
        partial.add(pages > 1)
    if lower > 1 or following:
        partial.add(True)
    elif following is False:
        partial.add(False)
    if len(partial) > 1:
        return 'invalid'
    return 'truncated' if True in partial else 'complete'


def _recoverable_missing_price(item):
    if not isinstance(item, dict):
        return False
    value = item.get('price')
    return value is None or (isinstance(value, str) and not value.strip())


MAX_CATALOG_OFFERS = 500
_MAX_LIST_BYTES = 8 * 1024 * 1024
_MAX_LIST_ROUTES = 5000
_MAX_LIST_PRICES = 25000


class _ListingTooLarge(ValueError):
    pass


class _ListingDeadline(TimeoutError):
    pass


def _listing_decimal(token):
    # Limit significant digits before converting unusual JSON floats to
    # exact integer ratios. Quoted prices already have the same length cap.
    if len(token) > 128:
        raise _ListingTooLarge
    return Decimal(token)


def _bounded_listing(response, deadline):
    """Count decoded bytes, even for compressed or chunked HTTP responses."""
    content = bytearray()
    # urllib3 read1 returns after one read, so a trickle of bytes cannot
    # postpone the deadline check until an entire chunk has filled.
    raw = response.raw
    if hasattr(raw, 'read1') and not isinstance(raw, BufferedIOBase):
        chunks = iter(lambda: raw.read1(16384, decode_content=True), b'')
    else:
        chunks = response.iter_content(chunk_size=16384)
    for chunk in chunks:
        if deadline is not None and time.monotonic() >= deadline:
            raise _ListingDeadline
        if len(content) + len(chunk) > _MAX_LIST_BYTES:
            raise _ListingTooLarge
        content.extend(chunk)
    if deadline is not None and time.monotonic() >= deadline:
        raise _ListingDeadline
    return json.loads(content, parse_float=_listing_decimal, parse_constant=_reject_json_constant,
                      object_pairs_hook=_object_pairs_no_duplicates)


def _optional_present(value):
    return value is not None and not (isinstance(value, str) and not value.strip())


def _legacy_times_match(obj, prefix, local, *, header=False):
    """Ignore absent or blank optional claims while rejecting contradictions."""
    keys = (prefix + 'Date', prefix + 'Time', 'goTime' if prefix == 'departure' else 'toTime')
    filtered = {key: obj[key] for key in keys if key in obj and _optional_present(obj[key])}
    return _itinerary_times_match(filtered, prefix, local, header=header)


def _legacy_timestamps(obj):
    """Read full timestamps from either label, leaving clock-only claims for validation."""
    times = _flight_info({'sectors': [obj]}) or {}
    if 'departureTime' in obj or 'arrivalTime' in obj:
        times.update(_flight_info({key: obj.get(key) for key in ('departureTime', 'arrivalTime')}) or {})
    return {key: datetime.fromisoformat(times[key]) for key in ('departure', 'arrival') if key in times}


def _legacy_time_order_valid(times):
    # Local clocks at different airports cannot establish elapsed time.
    start, end = times.get('departure'), times.get('arrival')
    return not (start and end and start.tzinfo and end.tzinfo and end <= start)


def _legacy_sector_claims_match(route, sectors, deadline, header):
    """Check explicit claims even when other labels needed for classification are absent."""
    # A zero on an endpoint indicates which adjacent leg owns each wait.
    # Independent claim and chronology checks still apply without this signal.
    first = sectors[0].get('transferStayMinutes')
    last = sectors[-1].get('transferStayMinutes')
    previous = previous_wait = None
    for index, sector in enumerate(sectors):
        if not isinstance(sector, dict) or (index % 64 == 0 and _deadline_reached(deadline)):
            return False
        minutes = sector.get('transferStayMinutes')
        if not _optional_present(minutes):
            minutes = None
        elif type(minutes) is not int or minutes < 0:
            return False
        stops = sector.get('stopList')
        stop_count = sector.get('stopCount')
        if isinstance(stops, list) and _optional_present(stop_count) and (
            type(stop_count) is not int or stop_count != len(stops)
        ):
            return False
        times = _legacy_timestamps(sector)
        for key, endpoint in (('departure', 0), ('arrival', len(sectors) - 1)):
            if index == endpoint and key in header:
                times.setdefault(key, header[key])
            if key not in times:
                continue
            if not _legacy_times_match(sector, key, times[key]):
                return False
            if index == endpoint and not _legacy_times_match(route, key, times[key], header=True):
                return False
        if not _legacy_time_order_valid(times):
            return False
        if previous and 'departure' in times:
            start = times['departure']
            # Offsets establish absolute order. Local clocks are comparable
            # only at the same airport, even if no wait was supplied.
            airport = sector.get('departureAirportCode')
            same_airport = airport and airport == sectors[index - 1].get('arrivalAirportCode')
            if ((start.tzinfo is not None and previous.tzinfo is not None)
                    or (start.tzinfo is previous.tzinfo is None and same_airport)):
                wait = minutes if first == 0 else previous_wait if last == 0 else None
                if start < previous or (wait and (start - previous).total_seconds() != wait * 60):
                    return False
        previous = times.get('arrival')
        previous_wait = minutes
    return True


def _legacy_route_matches(route, origin, destination, day, *, deadline, scoped=False):
    """Check explicit times and endpoints without requiring a complete itinerary."""
    header = _legacy_timestamps(route)
    if not _legacy_time_order_valid(header) or any(
        not _legacy_times_match(route, key, local, header=True) for key, local in header.items()
    ):
        return False
    departures, arrivals = [route], [route]
    for key in ('sectors', 'segments'):
        legs = route.get(key)
        if not legs:
            continue
        if not isinstance(legs, list) or not isinstance(legs[0], dict) or not isinstance(legs[-1], dict):
            return False
        departures.append(legs[0])
        arrivals.append(legs[-1])
        if not _legacy_sector_claims_match(route, legs, deadline, header):
            return False
    for fields, prefix, expected in ((departures, 'departure', origin), (arrivals, 'arrival', destination)):
        # Preserve the existing Taipei fallback. New dual-use city searches
        # require a classified itinerary, even with consistent legacy fields.
        if _matches_direct_endpoint(fields, prefix, expected, scoped=scoped and expected == 'TPE') is not True:
            return False
    for obj in departures:
        dep_date = obj.get('departureDate')
        if _optional_present(dep_date) and dep_date != day:
            month, date = day.split('-')[1:]
            if not (obj is route and 'sectors' in route
                    and dep_date == f'{int(month)}月{int(date)}日'):
                return False
        for key in ('departureTime', 'goTime'):
            value = obj.get(key)
            if not isinstance(value, str) or not re.match(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                continue  # A clock without a date makes no local day claim.
            # Reject 24:00 consistently, including on runtimes accepting rollover.
            if value[:10] != day or value[11:13] == '24':
                return False
    return True


def catalog_sort_key(offer):
    return offer['price_minor'], json.dumps(offer, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _rank_summary(offers, offer, *, collapse_legacy):
    """Keep the first supplier slot for an alias, upgrading it to verified legs."""
    for index, current in enumerate(offers):
        if current == offer:
            return
        if collapse_legacy and ('itinerary' in current) != ('itinerary' in offer):
            verified, legacy = (current, offer) if 'itinerary' in current else (offer, current)
            if legacy == {key: value for key, value in verified.items() if key != 'itinerary'}:
                offers[index] = verified
                return
    offers.append(offer)
    offers.sort(key=lambda item: item['price_minor'])
    del offers[3:]


def _deadline_reached(deadline):
    return deadline is not None and time.monotonic() >= deadline


class _OfferCatalog:
    """Keep only the 500 cheapest distinct public rows, even with late ties."""

    def __init__(self):
        self.keys = []
        self.truncated = False

    def add(self, offer):
        key = catalog_sort_key(offer)
        index = bisect_left(self.keys, key)
        if index < len(self.keys) and self.keys[index] == key:
            return
        if len(self.keys) == MAX_CATALOG_OFFERS:
            self.truncated = True
            if index == MAX_CATALOG_OFFERS:
                return
            self.keys.pop()
        self.keys.insert(index, key)

    def snapshot(self, pagination):
        # Decode once at the end, detached from later summary enrichment.
        return dict(offers=[json.loads(row) for _, row in self.keys],
                    truncated=self.truncated or pagination != 'complete')


def _scoped_projections(body, query, day, selected, to_minor, matching, pagination, catalog, deadline, expansion=None):
    """Rank within each scope before truncating. A missing scope is never sold out."""
    data = body['data']
    routes = data['routings']
    source = query['resourceType']
    malformed_selected = False
    ranked = {'all': [], 'direct': [], 'connecting': []}
    coverage = {
        scope: dict(routes=0, offers=0, affected_routes=0, affected_offers=0, issues={})
        for scope in ranked
    }

    def issue(scopes, key):
        for scope in scopes:
            counts = coverage[scope]['issues']
            counts[key] = counts.get(key, 0) + 1

    if not routes:
        issue(ranked, 'empty')
    for route in routes:
        if _deadline_reached(deadline):
            raise _ListingDeadline
        problems = []
        itinerary = classify_itinerary(
            route, query['fromCityCode'], query['toCityCode'], day, issues=problems,
        )
        kind = itinerary['kind']
        # Unknown routing evidence is global. Once the route is proven, a
        # broken fare only affects the combined and its matching ranking.
        scopes = tuple(ranked) if kind == 'unknown' else ('all', kind) if kind in ranked else ('all',)
        prices = route.get('prices') if isinstance(route, dict) else None
        if not isinstance(prices, list):
            malformed_selected |= selected in scopes
            prices = []
        for scope in scopes:
            coverage[scope]['routes'] += 1
            coverage[scope]['offers'] += len(prices)
        eligible = selected == 'all' or kind == selected
        if prices and matching is not None and not matching.disabled:
            # Keep excluded identifiers in the ambiguity check, never in history.
            segment = matching.route(query, route, eligible=eligible, itinerary=itinerary)
        expanded = _expansion_route(expansion, query, route, itinerary if not problems else None)
        if not prices or problems:
            issue(scopes, problems[0] if problems else 'price')
            for scope in scopes:
                coverage[scope]['affected_routes'] += 1
                coverage[scope]['affected_offers'] += len(prices)
            continue
        buckets = [ranked[scope] for scope in scopes]
        damaged = 0
        for item in prices:
            if _deadline_reached(deadline):
                raise _ListingDeadline
            amount = None
            invalid = 'price'
            if isinstance(item, dict):
                if _price_entry_currency_status(item) != 'domestic':
                    invalid = 'currency'
                else:
                    try:
                        amount = parse_price(item.get('price'), to_minor=to_minor)
                    except Exception:
                        pass
            if not amount or amount <= 0:
                if selected in scopes and not _recoverable_missing_price(item):
                    malformed_selected = True
                issue(scopes, invalid)
                damaged += 1
                continue
            rank = any(len(bucket) < 3 or amount <= bucket[-1]['price_minor'] for bucket in buckets)
            if not rank and catalog is None:
                continue
            offer = _fare_offer(item, route, source, amount, to_minor)
            offer['itinerary'] = itinerary
            if catalog is not None:
                catalog.add(offer)
                _expansion_capture(expansion, expanded, offer, item)
            if not rank:
                continue
            if eligible and matching is not None and not matching.disabled:
                matching.capture(segment, offer, item)
            for bucket in buckets:
                if offer not in bucket:
                    bucket.append(dict(offer))
                    bucket.sort(key=lambda row: row['price_minor'])
                    del bucket[3:]

        if damaged:
            for scope in scopes:
                coverage[scope]['affected_routes'] += 1
                coverage[scope]['affected_offers'] += damaged

    def projection(scope, offers):
        complete = not (coverage[scope]['issues'].keys() - {'empty'})
        if not offers:
            if complete:
                issue((scope,), 'scope_gap')
            return dict(status='scope_gap' if complete else 'error', price_minor=None, complete=False)
        top = offers[0]
        return dict(status='price', price_minor=top['price_minor'], complete=complete, offers=offers,
                    **({'flight': top['flight']} if 'flight' in top else {}))

    # The catalog cap only limits saved rows. Every price entered the ranking.
    if pagination != 'complete':
        issue(ranked, 'truncated')
    recoverable = not malformed_selected and pagination != 'invalid'
    return {scope: projection(scope, offers) for scope, offers in ranked.items()}, coverage, recoverable


def _discard_expansion(expansion):
    expansion.clear()
    expansion.disabled = True


def _expansion_route(expansion, query, routing, itinerary):
    if expansion is None or expansion.disabled:
        return None
    try:
        prices = routing.get('prices')
        if not isinstance(prices, list) or any(not isinstance(p, dict) for p in prices):
            _discard_expansion(expansion)
            return None
        # Even excluded routes and rejected prices can make an ID ambiguous.
        return expansion.route(query, routing, eligible=itinerary is not None, itinerary=itinerary)
    except Exception:
        _discard_expansion(expansion)
        return None


def _expansion_capture(expansion, segment, offer, price):
    # Unverified rows reserve the summary alias without authorizing a lookup.
    if expansion is not None and not expansion.disabled:
        try:
            expansion.capture(segment, offer, price)
        except Exception:
            _discard_expansion(expansion)


def query_detail(date_obj, resource_type, *, origin, destination, redact=_redact_without_config,
                 to_minor=None, get_timeout=None, deadline=None, direct_only=False, matching=None, fare_scope=None,
                 collect_catalog=False, expansion=None):
    """查詢單一 resourceType 實作；回傳 _QueryResult 三元組並附 causes 屬性。

    get_timeout 在送出前取得本次連線與讀取逾時秒數，若拋出例外則不送出請求。
    deadline 使用單調時鐘，仍會先處理拒絕與限流，再略過逾時回應的內容。
    傳入 to_minor 時，每筆價格先精確換算成整數最小貨幣單位再比價，換算失敗計入 causes。
    collect_catalog=True 只在傳入 to_minor 時另保留有界方案，原摘要和補查仍各自限量。
    expansion 僅搭配有界方案清單使用，於同輪暫存核對資料，不增加請求。
    每次呼叫都重新產生 clientID/transactionID，避免同一日期兩種
    resourceType 或連續查詢共用同一交易識別。

    HTTP 狀態為 401/403/429/503（STOP_STATUSES）時，於解析 body 之前即拋出
    _RateLimitedError，請呼叫端停止本輪後續查詢（已取得結果仍保留）。
    先以串流取得 headers，停輪狀態不讀 body 即關閉，非停輪才按需讀取內容。
    """
    if expansion is not None and (not collect_catalog or to_minor is None):
        raise ValueError("expansion requires bounded catalog collection")
    if fare_scope is not None and (
        direct_only or to_minor is None or fare_scope not in ('all', 'direct', 'connecting')
    ):
        raise ValueError("invalid scoped search")
    client_id, transaction_id = generate_ids()
    payload = {
        'head': {
            'clientID': client_id,
            'transactionID': transaction_id,
            'userAgent': USER_AGENT,
            'appid': APP_ID,
        },
        'data': {
            'journeyType': 1,
            'cabinType': 'Any',
            'airlineCode': '',
            'adultCnt': 1,
            'childCnt': 0,
            'infantCnt': 0,
            'isDirectFlight': direct_only,
            'outboundDate': date_obj.strftime('%d/%m/%Y'),
            'fromCityCode': origin,
            'toCityCode': destination,
            'fromAirportCode': '',
            'toAirportCode': '',
            'resourceType': resource_type,
        },
    }
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'appid': APP_ID,
        'clientid': client_id,
        'transactionid': transaction_id,
        'Origin': 'https://flight.eztravel.com.tw',
        'Referer': f'https://flight.eztravel.com.tw/tickets-oneway-{origin.lower()}-{destination.lower()}/',
        'User-Agent': USER_AGENT,
    }
    diagnostic = {}
    catalog = _OfferCatalog() if collect_catalog and to_minor is not None else None
    if catalog is not None:
        headers['Accept-Encoding'] = 'identity'
    pagination = 'complete'

    def measured():
        if to_minor is not None:
            diagnostic["duration_ms"] = (time.monotonic_ns() - started) // 1_000_000

    def result(ok, price, error, causes, *, reason="invalid_response", **kwargs):
        if to_minor is not None and (not ok or causes):
            diagnostic["reason"] = reason
            if not ok:
                error = reason
        if _deadline_reached(deadline):
            return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
        outcome = _QueryResult(ok, price, error, causes, **kwargs)
        outcome.diagnostic = diagnostic
        if catalog is not None and (ok or catalog.truncated or catalog.keys or pagination != 'complete'):
            outcome.catalog = catalog.snapshot(pagination)
        if expansion is not None and (not ok or catalog.truncated or pagination != 'complete'):
            _discard_expansion(expansion)
        return outcome

    def invalid_payload(issue, error=None):
        # Record only a fixed stage, never provider values or exception text.
        if to_minor is not None:
            diagnostic["parse_issue"] = issue
        return result(False, None, error, {_CAUSE_STRUCT} if error else {_CAUSE_OTHER})

    # Keep worker deadline failures outside the HTTP error conversion below.
    timeout = API_TIMEOUT if get_timeout is None else get_timeout()
    clamped = get_timeout is not None and timeout < API_TIMEOUT
    started = time.monotonic_ns() if to_minor is not None else None
    try:
        response = requests.post(
            API_URL, headers=headers, json=payload, timeout=timeout, allow_redirects=False, stream=True,
            **({"hooks": {"response": _disable_redirect_body}} if to_minor is not None else {}),
        )
    except Exception as e:
        response = getattr(e, "response", None)
        status = getattr(response, "status_code", None)
        if to_minor is not None and type(status) is int and 100 <= status <= 599:
            diagnostic["http_status"] = status
        # An attached non-2xx response follows the same refusal, deadline
        # and HTTP error checks as a response returned by the transport.
        if "http_status" not in diagnostic or 200 <= status < 300:
            measured()
            if clamped and _is_timeout_error(e):
                _close_quietly(response)
                return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
            if to_minor is not None:
                _close_quietly(response)
                return result(False, None, None, {_CAUSE_OTHER}, reason=_request_failure(e))
            return _QueryResult(False, None, f"請求失敗: {e.__class__.__name__}: {_one_line(redact(e, 200), 200)}", {_CAUSE_OTHER})

    try:
        _status = response.status_code
    except Exception:
        _status = None
    if to_minor is not None and type(_status) is int and 100 <= _status <= 599:
        diagnostic["http_status"] = _status
    try:
        _is_stop_status = _status in STOP_STATUSES
    except Exception:
        _is_stop_status = False
    if _is_stop_status:
        # 狀態優先於 body 解析：限流頁可能是 HTML/非 JSON，仍須即時停止本輪查詢。
        # 有界診斷：原始 Retry-After 值先純解析（不讀 body、不對原始值字串化顯示），
        # 顯示字串僅由已驗證整數與 has_header 布林推導；標頭/body 原文不進例外、
        # stdout 或通知，顯示字串絕不回餵 parser。
        _headers = None
        _raw_retry_after = None
        _headers_failed = False
        try:
            _headers = getattr(response, 'headers', None)
            _raw_retry_after = _headers.get('Retry-After')
            has_header = _raw_retry_after is not None or 'Retry-After' in _headers
            _headers_failed = has_header and _raw_retry_after is None
        except Exception:
            _raw_retry_after = None
            has_header = False
            _headers_failed = True
        # 已驗證資訊以原始值 + 單次取樣 now 計算（time.time() 失敗/非有限時
        # 核心回 None，四欄位全 None，停用自動查詢並預設冷卻 300 秒）。
        try:
            _issued_now = time.time()
        except Exception:
            _issued_now = None
        _cooldown_info = _retry_after_cooldown_info(_raw_retry_after, _issued_now) if _issued_now is not None else None
        _clock_unavailable = _cooldown_info is None
        if _clock_unavailable:
            _verified_seconds = None
            _verified_deadline = None
            _verified_issued_at = None
            _verified_clamped = None
        else:
            _verified_seconds = _cooldown_info['seconds']
            _verified_deadline = _cooldown_info['deadline']
            _verified_issued_at = _cooldown_info['issued_at']
            # Keep the default cooldown but never treat unreadable headers
            # as proof of the complete wait for a manual release.
            _verified_clamped = None if _headers_failed else _cooldown_info['clamped']
        if _cooldown_info is not None:
            secs = _verified_seconds
            if has_header:
                _retry_after = f'有標頭，套用 {secs} 秒'
                if _verified_clamped is True:
                    _retry_after = '超出自動冷卻範圍，須人工確認'
            else:
                _retry_after = f'無標頭，套用 {secs} 秒'
        else:
            secs = None
            _retry_after = '有標頭，無法驗證' if has_header else '無標頭，無法驗證'
        _evidence = 'unreadable' if _headers_failed else (_cooldown_info or {}).get('evidence')
        _stop_message = f'HTTP {_status} 限流/拒絕停止（Retry-After: {_retry_after}，片段: ***）'
        _close_quietly(response)
        # raise 前刪除原始標頭與 response 等區域參考，避免原始值進 traceback frame locals
        stop_facts = _stop_facts(_headers, started) if to_minor is not None else None
        del has_header, secs, _raw_retry_after, _headers, headers, response, _cooldown_info, _issued_now, payload
        refusal = _RateLimitedError(
            _stop_message,
            _status,
            _retry_after,
            list_source=resource_type,
            retry_after_seconds=_verified_seconds,
            retry_after_deadline=_verified_deadline,
            retry_after_issued_at=_verified_issued_at,
            retry_after_clamped=_verified_clamped,
            retry_after_evidence=_evidence,
            clock_unavailable=_clock_unavailable,
            redact=redact,
        )
        refusal.stop_facts = stop_facts
        raise refusal

    if deadline is not None and time.monotonic() >= deadline:
        _close_quietly(response)
        return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)

    if to_minor is not None and not 200 <= diagnostic.get("http_status", 0) < 300:
        measured()
        _close_quietly(response)
        reason = "http_error" if "http_status" in diagnostic else "invalid_response"
        return result(False, None, None, {_CAUSE_OTHER}, reason=reason)

    try:
        if catalog is not None and isinstance(response, requests.Response):
            body = _bounded_listing(response, deadline)
        elif to_minor is not None:
            body = response.json(parse_float=Decimal)
        elif isinstance(response, requests.Response):
            body = response.json(parse_float=_cli_json_float)
        else:
            body = response.json()
    except _ListingDeadline:
        _close_quietly(response)
        return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
    except _ListingTooLarge:
        measured()
        _close_quietly(response)
        catalog.truncated = True
        return result(False, None, None, {_CAUSE_STRUCT})
    except ValueError as e:
        measured()
        if clamped and _is_timeout_error(e):
            _close_quietly(response)
            return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
        if to_minor is not None:
            _close_quietly(response)
            return invalid_payload("json")
        try:
            body_snippet = _one_line(redact(response.text, 200), 200)
        except Exception:
            body_snippet = "***"
        _close_quietly(response)
        return _QueryResult(False, None, f"HTTP {_status if _status is not None else '?'}，回應不是 JSON（前 200 字: {body_snippet}）", {_CAUSE_OTHER})
    except Exception as e:
        measured()
        _close_quietly(response)
        if clamped and _is_timeout_error(e):
            return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
        if to_minor is not None:
            if isinstance(e, (InvalidOperation, RecursionError)):
                return invalid_payload("json")
            return result(False, None, None, {_CAUSE_OTHER}, reason=_request_failure(e))
        return _QueryResult(False, None, f"回應解析失敗: {e.__class__.__name__}: {_one_line(redact(e, 200), 200)}", {_CAUSE_OTHER})

    measured()
    try:
        _body_snippet = "***" if to_minor is not None else _one_line(redact(response.text, 200), 200)
    except Exception:
        _body_snippet = "***"
    _close_quietly(response)

    try:
        status_ok = 200 <= _status < 300
    except Exception as e:
        return _QueryResult(False, None, f"回應解析失敗: {e.__class__.__name__}: {_one_line(redact(e, 200), 200)}", {_CAUSE_OTHER})
    if not status_ok:
        return _QueryResult(False, None, f"HTTP {_status}，回應狀態非 2xx（前 200 字: {_body_snippet}）", {_CAUSE_OTHER})

    if not isinstance(body, dict):
        return invalid_payload("body", f"HTTP {_status}，回應不是 JSON 物件（型別 {type(body).__name__}）")

    head = body.get('head')
    if not isinstance(head, dict):
        return invalid_payload("head", f"回應結構異常：head 型別 {type(head).__name__}")
    code = head.get('code')
    try:
        # Check a zero significand directly, independent of exponent magnitude.
        code_ok = re.fullmatch(r'[+-]?(?:0+(?:[.]0*)?|[.]0+)(?:[eE][+-]?[0-9]+)?', str(code).strip())
    except (TypeError, ValueError):
        code_ok = False
    if not code_ok:
        # 400405 = 參數無效（程式 bug，不應重試）；其他錯誤也一律回報
        if to_minor is not None:
            return invalid_payload("code")
        code_display = _one_line(redact(code, 50), 50)
        msg_display = _one_line(redact(head.get('message', ''), 200), 200)
        return result(False, None, f"HTTP {_status}，head.code={code_display}，message={msg_display}", {_CAUSE_OTHER})

    _missing = object()
    data = body.get('data', _missing)
    if data is _missing:
        return invalid_payload("data", "回應結構異常：缺少 data 欄位（ezTravel 回應格式可能已變更）")
    # Normalize only documented null responses, retaining pagination signals
    # for coverage checks. Missing keys and malformed values remain errors.
    if to_minor is not None:
        if data is None:
            data = {'routings': []}
        elif isinstance(data, dict) and data.get('routings', _missing) is None:
            data = {**data, 'routings': []}
        body = {**body, 'data': data}
    if data is None:
        # 過去日期 / 無航班時 ezTravel 回 code:0 且 data:null，屬「當日無票」而非錯誤
        return result(True, None, None, frozenset())
    if not isinstance(data, dict):
        return invalid_payload("data", f"回應結構異常：data 型別 {type(data).__name__}")
    if 'routings' not in data:
        return invalid_payload("routings", "回應結構異常：data 缺少 routings 欄位（ezTravel 回應格式可能已變更）")

    routings = data.get('routings')
    if routings is None:
        # 線上驗證（2026-12-15）：code=0 且 data 存在時 routings 可為 null（該來源當日無航班），屬合法空回應
        return result(True, None, None, frozenset())
    if not isinstance(routings, list):
        return invalid_payload("routings", f"回應結構異常：routings 型別 {type(routings).__name__}")

    if catalog is not None and (len(routings) > _MAX_LIST_ROUTES or sum(
        len(route['prices']) for route in routings
        if isinstance(route, dict) and isinstance(route.get('prices'), list)
    ) > _MAX_LIST_PRICES):
        catalog.truncated = True
        return result(False, None, None, {_CAUSE_STRUCT})

    pagination = _scope_coverage(body, len(routings)) if to_minor is not None else 'complete'
    if fare_scope is not None:
        try:
            projections, coverage, recoverable = _scoped_projections(
                body, payload['data'], date_obj.isoformat(), fare_scope, to_minor, matching,
                pagination, catalog, deadline, expansion,
            )
        except _ListingDeadline:
            return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
        diagnostic['coverage'] = coverage
        chosen = projections.pop(fare_scope)
        outcome = result(
            chosen['status'] != 'error', chosen['price_minor'], None,
            frozenset() if chosen['complete'] or chosen['status'] == 'scope_gap' else {_CAUSE_STRUCT},
            flight=chosen.get('flight'), offers=chosen.get('offers'),
        )
        outcome.partial_candidates = recoverable
        outcome.other_scopes = projections
        return outcome

    truncated = pagination != 'complete'
    min_price = None
    offers = []
    had_routings = False
    rejected_prices = None
    saw_prices_list = False
    malformed_routings = 0
    currency_excluded = 0
    unknown_currency = 0
    parse_failed = 0
    malformed_prices = False
    unverified_direct = False
    city_summary = to_minor is not None and not direct_only and (
        origin in _SCOPED_CITY_ALTERNATES or destination in _SCOPED_CITY_ALTERNATES
    )
    for routing in routings:
        if _deadline_reached(deadline):
            return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
        if not isinstance(routing, dict):
            if expansion is not None:
                _discard_expansion(expansion)
            malformed_routings += 1
            continue
        direct = True
        itinerary = None
        if direct_only:
            # Only V3 can retain the actual airport. Require both the normal
            # direct checks and a fully verified itinerary for city expansion.
            city_expansion = to_minor is not None and _uses_city_alternate(routing, origin, destination)
            day = date_obj.strftime('%Y-%m-%d')
            direct = _direct_status(routing, origin, destination, day, scoped=city_expansion)
            if direct and to_minor is not None:
                # Retain verified legs for incomplete direct-search candidates.
                # Only the city expansion requires more than legacy direct proof.
                route = classify_itinerary(routing, origin, destination, day)
                if route['kind'] == 'direct':
                    itinerary = route
                elif city_expansion or not _legacy_route_matches(routing, origin, destination, day, deadline=deadline):
                    direct = _unverified_direct("itinerary")
            if direct is None:
                if catalog is None:
                    return result(False, None, "無法驗證直飛條件", {_CAUSE_STRUCT})
                # The summary must fail, but keep checking later candidates.
                # No new matching work is allowed beyond the original stop.
                unverified_direct = True
                catalog.truncated = True
                matching = None
                continue
        try:
            price_list = routing.get('prices')
        except Exception:
            malformed_routings += 1
            continue
        catalog_itinerary = itinerary
        if direct and isinstance(price_list, list) and to_minor is not None and not direct_only:
            day = date_obj.strftime('%Y-%m-%d')
            route = classify_itinerary(routing, origin, destination, day)
            if route['kind'] != 'unknown':
                catalog_itinerary = route
                # Keep verified primary and alternate legs alike so summary
                # identities match catalog rows before deduplication and ranking.
                if city_summary:
                    itinerary = route
            elif not _legacy_route_matches(routing, origin, destination, day, deadline=deadline, scoped=True):
                if (matching is not None and not matching.disabled and to_minor is not None
                        and price_list):
                    matching.route(payload['data'], routing, eligible=False, itinerary=None)
                _expansion_route(expansion, payload['data'], routing, None)
                rejected_prices = rejected_prices or bool(price_list)
                malformed_routings += 1
                continue
        if (matching is not None and not matching.disabled and to_minor is not None
                and isinstance(price_list, list) and price_list):
            segment = matching.route(payload['data'], routing, eligible=direct, itinerary=catalog_itinerary)
        if not direct or not isinstance(price_list, list):
            _expansion_route(expansion, payload['data'], routing, None)
        if not direct:
            continue
        if not isinstance(price_list, list):
            malformed_routings += 1
            continue
        expanded = _expansion_route(expansion, payload['data'], routing, catalog_itinerary)
        saw_prices_list = True
        if price_list:
            had_routings = True
        for price_info in price_list:
            if _deadline_reached(deadline):
                return _QueryResult(False, None, "工作已逾時", {_CAUSE_OTHER}, deadline_timed_out=True)
            if not isinstance(price_info, dict):
                malformed_prices = True
                parse_failed += 1
                continue
            currency_status = _price_entry_currency_status(price_info)
            if currency_status != 'domestic':
                currency_excluded += 1
                if currency_status == 'unknown':
                    unknown_currency += 1
                continue
            try:
                raw_price = price_info.get('price')
                price = parse_price(raw_price, to_minor=to_minor)
            except Exception:
                malformed_prices = True
                parse_failed += 1
                continue
            if price is not None and price > 0:
                if min_price is None or price < min_price:
                    min_price = price
                # Stable ties follow supplier order. Retain at most three distinct
                # public projections, never tokens or full upstream objects.
                # A late tie may invalidate a match or upgrade a legacy alias.
                capture = matching is not None and not matching.disabled
                rank = to_minor is not None and (
                    len(offers) < 3 or price < offers[-1]['price_minor']
                    or ((capture or city_summary) and price == offers[-1]['price_minor'])
                )
                if rank or catalog is not None:
                    offer = _fare_offer(price_info, routing, resource_type, price, to_minor)
                    if catalog is not None:
                        row = dict(offer, itinerary=catalog_itinerary) if catalog_itinerary else offer
                        catalog.add(row)
                        _expansion_capture(expansion, expanded, row, price_info)
                    if not rank:
                        continue
                    if itinerary is not None:
                        offer['itinerary'] = itinerary
                    if capture:
                        matching.capture(
                            segment, offer, price_info,
                            itinerary=catalog_itinerary,
                        )
                    _rank_summary(offers, offer, collapse_legacy=city_summary)
                continue
            # 無效價格：字串含明確外幣標記者歸幣別排除，其餘歸解析失敗
            if isinstance(raw_price, str):
                try:
                    _is_currency = _has_explicit_foreign_currency_marker(raw_price)
                except Exception:
                    parse_failed += 1
                    continue
                if _is_currency:
                    # Explicit domestic metadata conflicts with a foreign amount.
                    if any(isinstance(price_info.get(k), str) and price_info.get(k).strip()
                           for k in ('currency', 'currencyCode')):
                        unknown_currency += 1
                    currency_excluded += 1
                    continue
            if not _recoverable_missing_price(price_info):
                malformed_prices = True
            parse_failed += 1

    if unverified_direct:
        return result(False, None, "無法驗證直飛條件", {_CAUSE_STRUCT})

    if min_price is not None:
        if malformed_routings:
            _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} 部分 routings 結構異常（{malformed_routings} 筆），已依其餘合法價格取價")
        if currency_excluded > 0:
            _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} 有 {currency_excluded} 筆價格因幣別排除（非 TWD 或無法辨識為 TWD），已依其餘可比較價格取價")
        if parse_failed > 0:
            _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} 有 {parse_failed} 筆價格無法比較（解析失敗或非正數），已依其餘可比較價格取價")
        degraded = set()
        if unknown_currency:
            degraded.add(_CAUSE_CURRENCY)
        if malformed_routings or truncated:
            degraded.add(_CAUSE_STRUCT)
        if parse_failed:
            degraded.add(_CAUSE_PARSE)
        flight = offers[0].get('flight') if offers else None
        outcome = result(True, min_price, None, degraded, flight=flight, offers=offers or None)
        outcome.partial_candidates = bool(
            offers and (parse_failed or truncated) and not malformed_routings and not currency_excluded
            and not malformed_prices and pagination != 'invalid'
        )
        return outcome

    if truncated:
        return result(False, None, "回應清單不完整", {_CAUSE_STRUCT})
    if had_routings:
        _malformed_note = f"，另有結構異常 routings {malformed_routings} 筆" if malformed_routings else ""
        _struct_causes = {_CAUSE_STRUCT} if malformed_routings else set()
        if currency_excluded > 0 and parse_failed == 0:
            _err = (
                f"{_CURRENCY_EXCLUDED_PREFIX}：有航班資料但價格皆因幣別不支援或無法辨識為 TWD 而排除"
                f"（幣別排除 {currency_excluded} 筆），無可比較票價{_malformed_note}"
            )
            _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} {_err}")
            return result(False, None, _err, {_CAUSE_CURRENCY} | _struct_causes)
        if currency_excluded > 0 and parse_failed > 0:
            _err = (
                f"{_CURRENCY_EXCLUDED_PREFIX}：有航班資料但價格無一可比較"
                f"（幣別排除 {currency_excluded} 筆、解析失敗 {parse_failed} 筆），無可比較票價{_malformed_note}"
            )
            _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} {_err}")
            return result(False, None, _err, {_CAUSE_CURRENCY, _CAUSE_PARSE} | _struct_causes)
        _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} 有航班資料但價格全部解析失敗，ezTravel 回應格式可能已變更")
        return result(False, None, f"回應結構異常：有航班資料但價格全部解析失敗（ezTravel 回應格式可能已變更）{_malformed_note}", {_CAUSE_PARSE} | _struct_causes)

    if direct_only and routings and not saw_prices_list:
        _unverified_direct("structure" if malformed_routings else "no_matching_route")
        return result(False, None, "查無可驗證的直飛票價", {_CAUSE_STRUCT})
    if rejected_prices is not None:
        reason = "有 prices 清單" if rejected_prices else "prices 清單為空"
        error = f"回應結構異常：部分 routings {reason}但無法驗證行程"
        _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} {error}")
        return result(False, None, error, {_CAUSE_STRUCT})
    if routings and not saw_prices_list:
        _report(f"警告：{date_obj.strftime('%Y-%m-%d')} {redact(resource_type, 200)} 有 routings 但無任何 prices 清單，ezTravel 回應格式可能已變更")
        return result(False, None, "回應結構異常：routings 無任何 prices 清單（ezTravel 回應格式可能已變更）", {_CAUSE_STRUCT})

    if malformed_routings:
        return result(False, None, "回應結構異常：部分 routings 缺少合法 prices 清單（ezTravel 回應格式可能已變更）", {_CAUSE_STRUCT})

    return result(True, None, None, frozenset())


def query_one_resource(date_obj, resource_type):
    """查詢單一 resourceType；回傳 _QueryResult 三元 tuple (ok, min_price, error_message)。

    直接回傳 query_detail 的結果（不剝除 causes，主流程據此彙總多原因）；
    _RateLimitedError 照常穿透，不在此攔截。
    """
    settings = _settings()
    return query_detail(date_obj, resource_type, origin=settings.FROM_CITY,
                        destination=settings.TO_CITY, redact=sanitize_truncated)


def _acquire_run_lock():
    """取得執行鎖；回傳 (lock_fd, error_code)。

    成功回 (fd, None)；取鎖拋 OSError 回 (None, EXIT_LOCK_ERROR)、
    鎖被占用回 (None, EXIT_SKIPPED_ALREADY_RUNNING)，兩者皆印既有
    訊息且不查詢、不通知、不由呼叫端寫狀態。非同步中斷與 raw fd 跨層
    所有權移交仍有極短殘餘窗口，詳見 `state_util.try_acquire_lock`。
    """
    try:
        lock_fd = try_acquire_lock(_state_path())
    except OSError as e:
        print(f"無法取得執行鎖（{e.__class__.__name__}），本次執行停止")
        return None, EXIT_LOCK_ERROR
    if lock_fd is None:
        print("已有另一個爬蟲執行中，跳過本次執行")
        return None, EXIT_SKIPPED_ALREADY_RUNNING
    return lock_fd, None


def _release_run_lock(lock_fd):
    """釋放執行鎖；None 直接回傳，close 失敗僅印警告不重試、不改回傳值。"""
    if lock_fd is None:
        return
    incoming_exc = sys.exc_info()[0]   # 從 finally 呼叫時即為 body 正在傳播的例外
    try:
        os.close(lock_fd)
    except OSError as e:
        try:
            print(f"警告：執行鎖釋放失敗（{e.__class__.__name__}）")
        except Exception:
            pass                        # 一般警告輸出失敗仍吞沒（原行為）
        except BaseException:
            if incoming_exc is None:
                raise                   # body 正常完成 → 警告階段新取消穿透
            # 已有例外正在傳播 → 吞掉，維持既有例外優先


def _run_scraper_core(start_date_str, end_date_str, *, lock_held=False):
    """實際執行邏輯入口；回傳 (found_flights, exit_code)，不再以 sys.exit 結束。

    執行鎖收進本層：lock_held=True 表示呼叫端（main）已持執行鎖，本層不
    得重複取得（flock 以新 fd 再次非阻塞取得會自我判占用而死結）也不得
    釋放呼叫端的鎖；lock_held=False（run_scraper 與直接呼叫本函式）由本
    層自行取得執行鎖，占用時回 ([], EXIT_SKIPPED_ALREADY_RUNNING)（即
    lock busy 對應碼 5）、取得拋 OSError 時回 ([], EXIT_LOCK_ERROR)，
    兩者皆零查詢且保留與 main 相同訊息；成功取得者以 try/finally 釋放。
    lock_held=True 者須持有 try_acquire_lock(目前 STATE_FILE) 的鎖，且
    core 不代為釋放（由呼叫端持有並釋放）。日期/範圍驗證失敗由本體回
    ([], EXIT_CONFIG_ERROR) 並保留既有訊息。非同步中斷與 raw fd 跨層
    所有權移交仍有極短殘餘窗口，詳見 `state_util.try_acquire_lock`。
    """
    try:
        settings = _settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return [], EXIT_CONFIG_ERROR
    token = _round_settings.set(settings)
    try:
        if lock_held:
            return _run_scraper_core_body(start_date_str, end_date_str)
        lock_fd, error_code = _acquire_run_lock()
        if error_code is not None:
            return [], error_code
        try:
            return _run_scraper_core_body(start_date_str, end_date_str)
        finally:
            _release_run_lock(lock_fd)
    finally:
        _round_settings.reset(token)


def _stop_event(error, fields):
    """Bind the restriction to the actual response, never a fallback clock sample."""
    return dict(
        id=uuid4().hex, reason=f"http_{error.status_code}", source=error.list_source,
        issued=error.retry_after_issued_at,
        until=fields.get("rate_limit_until") if error.retry_after_deadline is not None else None,
        retry_after_evidence=error.retry_after_evidence,
        clamped=error.retry_after_clamped, clock_unavailable=error.clock_unavailable,
    )


def _persist_http_stop(error, stop_date):
    """先保存拒絕或冷卻，再輸出當日結果。僅重試本機寫入，不重送查詢。"""
    stop_status = error.status_code
    stop_retry_after = error.retry_after
    # 只使用已驗證欄位。舊版手建例外可能缺少起算時間或期限，
    # 此時至多取樣一次，不可重新解析已脫敏、截斷的顯示字串。
    deadline = _finite_epoch_number(error.retry_after_deadline)
    issued = _finite_epoch_number(error.retry_after_issued_at)
    seconds = _coerce_verified_retry_after_seconds(error.retry_after_seconds)
    clamped = error.retry_after_clamped is True
    if deadline is not None and seconds is None:
        seconds = 0 if issued is None else max(0, min(
            RATE_LIMIT_MAX_COOLDOWN_SECONDS, math.ceil(deadline - issued)))
    if issued is None:
        try:
            now = _finite_epoch_number(time.time())
        except Exception:
            now = None
        if now is not None and (deadline is None or now <= deadline):
            issued = now
    if deadline is None and issued is not None:
        if seconds is None:
            seconds = RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS
            clamped = False
        deadline = issued + seconds

    # 不可自動重試的拒絕或超長期限與冷卻一起落盤，避免下輪／重啟提前送出。
    payload = {}
    if stop_status in ACCESS_DENIED_STATUSES:
        payload['request_blocked'] = f'http_{stop_status}'
    elif clamped and seconds == RATE_LIMIT_MAX_COOLDOWN_SECONDS:
        payload['request_blocked'] = 'retry_after_out_of_range'
    elif deadline is None or error.clock_unavailable:
        payload['request_blocked'] = 'clock_unavailable'
    if 'request_blocked' in payload:
        payload['blocked_http_status'] = stop_status
    if deadline is not None and math.isfinite(deadline):
        payload['rate_limit_until'] = deadline
        if issued is not None and issued <= deadline <= issued + RATE_LIMIT_MAX_COOLDOWN_SECONDS:
            payload['rate_limit_issued_at'] = issued
            if deadline > issued + LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS:
                payload['rate_limit_extended'] = True
    payload['detail_stop'] = _stop_event(error, payload)
    saved = save_state(payload) or save_state(payload)
    if not saved:
        _emit_stop_reason(STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED)
    if 'request_blocked' in payload:
        # 通知與摘要須區分本輪停查及跨輪停用。
        if saved:
            stop_retry_after = f"{stop_retry_after or '無'}，已停用查詢，須人工確認"
            _report(f"HTTP {stop_status} 查詢已停用，請確認存取權限及冷卻期限後再停機解除 request_blocked。")
        else:
            stop_retry_after = "停用狀態無法確認，請立即停機，避免下輪重試"
    if not saved:
        _report(f"警告：限流冷卻落盤失敗（無法確認 rate_limit_until 已持久保存），下輪可能立即重試；本輪仍停止查詢（HTTP {stop_status}，Retry-After: {stop_retry_after or '無'}，冷卻 {seconds} 秒，日期: {stop_date}）")
    return stop_retry_after


def _run_scraper_core_body(start_date_str, end_date_str):
    """_run_scraper_core 的實際查詢本體；回傳 (found_flights, exit_code)。

    日期/範圍驗證失敗一律回 ([], EXIT_CONFIG_ERROR) 並保留既有錯誤訊息，
    不再以 sys.exit 結束（exit_code 由呼叫端回傳，CLI 邊界再以 sys.exit(main()) 映射為行程退出碼）。
    失敗原因彙總以 _QueryResult.causes 為準（多原因聯集）；僅外部 stub 回純
    tuple 無 causes 時才走 _fallback_causes 字串回退（見該函式 docstring，
    主路徑不用字串判分類）。

    每日請求預算（#6/D3）開輪順序：日期驗證 rc1 > Retry-After 冷卻 rc7 >
    每日帳本預檢 rc7（used + planned > 800 整輪拒絕、零查詢）；查詢迴圈內
    每次實際嘗試前先 record_attempt（見 request_ledger 模組 docstring）。
    """
    settings = _settings()
    try:
        start_date = datetime.strptime(str(start_date_str), '%Y-%m-%d')
        end_date = datetime.strptime(str(end_date_str), '%Y-%m-%d')
    except ValueError:
        if settings.config_name == 'config.json':
            print("config.json 日期格式錯誤：START_DATE/END_DATE 必須是 YYYY-MM-DD")
        else:
            print(f"日期格式錯誤：START_DATE/END_DATE 必須是 YYYY-MM-DD（收到 '{sanitize_truncated(start_date_str, 200)}' ~ '{sanitize_truncated(end_date_str, 200)}'）")
        return [], EXIT_CONFIG_ERROR

    if end_date < start_date:
        print(f"START_DATE ({sanitize_truncated(start_date_str, 200)}) 晚於 END_DATE ({sanitize_truncated(end_date_str, 200)})，請修改 {settings.config_name}")
        return [], EXIT_CONFIG_ERROR

    if end_date.date() < datetime.now().date():
        print(f"END_DATE ({sanitize_truncated(end_date_str, 200)}) 已過期（所有日期皆為過去），ezTravel 對過去日期只會回 data:null。請更新 {settings.config_name}")
        return [], EXIT_CONFIG_ERROR

    today = datetime.now().date()
    if start_date.date() < today:
        print(f"警告：START_DATE ({sanitize_truncated(start_date_str, 200)}) 在過去，已自動裁切至今天 {today.strftime('%Y-%m-%d')}")
        start_date = datetime.combine(today, datetime.min.time())

    n_days = (end_date - start_date).days + 1
    if n_days < 1:
        print("日期範圍裁切後無可查詢日期，已拒絕執行")
        return [], EXIT_CONFIG_ERROR
    n_requests = n_days * len(settings.RESOURCE_TYPES)
    if n_days > 400:
        print(f"日期範圍 {n_days} 天超過 400 天上限（{n_requests} 次請求）：為避免對 ezTravel 造成過大負擔已拒絕執行。")
        print("即使設定環境變數 EZTRAVEL_ALLOW_LONG_RANGE=1，日期範圍仍不得超過 400 天上限。")
        return [], EXIT_CONFIG_ERROR
    if n_days > 62:
        if os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE') != '1':
            print(f"日期範圍 {n_days} 天超過 62 天上限（{n_requests} 次請求）：為避免對 ezTravel 造成過大負擔已拒絕執行。")
            print("若確定要執行，請設環境變數 EZTRAVEL_ALLOW_LONG_RANGE=1 後再試。")
            return [], EXIT_CONFIG_ERROR
        print(f"警告：日期範圍 {n_days} 天偏大（已用 EZTRAVEL_ALLOW_LONG_RANGE=1 放行），請求數會是 {n_requests} 次")
    if n_requests > 800:
        print(f"日期範圍 {n_days} 天 × {len(settings.RESOURCE_TYPES)} 種資源共 {n_requests} 次請求，超過 800 次請求上限：為避免對 ezTravel 造成過大負擔已拒絕執行。")
        return [], EXIT_CONFIG_ERROR
    date_range = [start_date + timedelta(days=x) for x in range(n_days)]

    # 跨輪限流冷卻：日期驗證已通過、且在任何網路查詢之前先查落盤冷卻；
    # 冷卻中直接以 rc7 結束本輪、零查詢（不送通知）。Active cooldown 欄位
    # 必須可驗證：較長期限須有 rate_limit_extended=True 與完整合法 pair；
    # 缺 marker/pair、欄位型別錯誤或任一安全狀態無法驗證時，保留原檔並停止
    # 供人工修復。有限的已過期值不再構成安全阻擋，可照常查詢。
    try:
        _cooldown_state = load_state()
    except StateFileUnverifiableError as e:
        _report(f"警告：狀態檔 {os.path.basename(_state_path())} 無法驗證（{e.__class__.__name__}），請人工修復；本輪停止查詢")
        _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
        return [], EXIT_RATE_LIMITED_INCOMPLETE
    except OSError as e:
        _report(f"警告：無法讀取狀態檔 {os.path.basename(_state_path())}（{e.__class__.__name__}），無法驗證冷卻，本輪停止查詢")
        _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
        return [], EXIT_RATE_LIMITED_INCOMPLETE
    if 'request_blocked' in _cooldown_state:
        _report("查詢已停用，請先確認存取權限與服務方要求的冷卻期限，再停機解除 request_blocked。")
        _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
        return [], EXIT_RATE_LIMITED_INCOMPLETE
    _has_cooldown_fields = any(
        key in _cooldown_state
        for key in ('rate_limit_until', 'rate_limit_issued_at', 'rate_limit_extended'))
    _now_for_cooldown = None
    if _has_cooldown_fields:
        try:
            _now_for_cooldown = float(time.time())
        except Exception:
            _now_for_cooldown = None
        if _now_for_cooldown is None or not math.isfinite(_now_for_cooldown):
            _report("無法確認限流冷卻狀態，本輪停止查詢")
            _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
            return [], EXIT_RATE_LIMITED_INCOMPLETE
        if _active_cooldown_state_unverifiable(_cooldown_state, _now_for_cooldown):
            _report("警告：狀態檔限流冷卻標記或配對無法驗證，為避免提早重試請人工修復；本輪停止查詢")
            _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
            return [], EXIT_RATE_LIMITED_INCOMPLETE
    _rate_limit_until = _finite_epoch_number(_cooldown_state.get('rate_limit_until'))
    _rate_limit_issued_at = _finite_epoch_number(_cooldown_state.get('rate_limit_issued_at'))
    if _rate_limit_until is not None:
        if _valid_cooldown_pair(_rate_limit_until, _rate_limit_issued_at, _cooldown_state):
            # pair 有效
            if _now_for_cooldown < _rate_limit_issued_at:
                _report(f"警告：狀態檔限流冷卻配對時間異常（rate_limit_until={sanitize_truncated(_safe_repr(_rate_limit_until), 120)}，rate_limit_issued_at={sanitize_truncated(_safe_repr(_rate_limit_issued_at), 120)}，現在={sanitize_truncated(_safe_repr(_now_for_cooldown), 120)}），偵測到本機時鐘早於冷卻起算時間（時鐘回撥），本輪不查詢直接結束（exit {EXIT_RATE_LIMITED_INCOMPLETE}）")
                _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
                return [], EXIT_RATE_LIMITED_INCOMPLETE
            if _now_for_cooldown < _rate_limit_until:
                _remaining = _rate_limit_until - _now_for_cooldown
                _report(f"限流冷卻中：Retry-After 冷卻尚未到期，剩餘 {_remaining:.0f} 秒，本輪不查詢直接結束（exit {EXIT_RATE_LIMITED_INCOMPLETE}；冷卻到期後下一輪將自動恢復查詢）")
                _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
                return [], EXIT_RATE_LIMITED_INCOMPLETE
        elif _rate_limit_issued_at is not None:
            # 兩者皆有限（issued 有限）但 pair 無效（duration<0 或超過該版本上限）
            _report(f"警告：狀態檔 rate_limit_until/rate_limit_issued_at 配對無效（rate_limit_until={sanitize_truncated(_safe_repr(_rate_limit_until), 120)}，rate_limit_issued_at={sanitize_truncated(_safe_repr(_rate_limit_issued_at), 120)}），視為壞快照失效，本輪照常查詢")
        elif _now_for_cooldown < _rate_limit_until:
            # legacy：僅 until 有限，沿用既有判定
            _remaining = _rate_limit_until - _now_for_cooldown
            if _remaining > LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS:
                _report(f"警告：狀態檔 rate_limit_until 過遠（收到 {sanitize_truncated(_safe_repr(_rate_limit_until), 120)}，距現在 {_remaining:.0f} 秒超過冷卻上限 {LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS} 秒），視為壞快照失效，本輪照常查詢")
            else:
                _report(f"限流冷卻中：Retry-After 冷卻尚未到期，剩餘 {_remaining:.0f} 秒，本輪不查詢直接結束（exit {EXIT_RATE_LIMITED_INCOMPLETE}；冷卻到期後下一輪將自動恢復查詢）")
                _emit_stop_reason(STOP_REASON_RATE_LIMIT_COOLDOWN)
                return [], EXIT_RATE_LIMITED_INCOMPLETE

    # 每日滾動請求預算（#6/D3）：優先序在日期驗證 rc1（上方，含單輪 62/400 天與
    # 800 次預檢）之後、Retry-After 冷卻 rc7 檢查（上方）之後——冷卻中先回冷卻
    # 訊息，再查今日帳本：effective_used + 本輪計劃 n_requests > 每日上限 800
    # 時整輪拒絕（exit 7 語意、零查詢、零通知），跨日自動重置（見 request_ledger）。
    # 帳本損壞、無法驗證或本地日期取樣失敗時保留原檔，整輪拒絕查詢（exit 7）。
    # 今日日期單次取樣後傳入 check_planned，避免讀帳與訊息跨午夜漂移。
    _ledger_path = None
    try:
        _ledger_path = _request_ledger_path()
        _today_local = request_ledger.local_today_str()
        _ledger_used, _ledger_fits = request_ledger.check_planned(
            _ledger_path, n_requests, today=_today_local, budget='general')
    except request_ledger.UnverifiableClockRollbackError as e:
        _report(f"警告：每日請求預算帳本偵測到時鐘回撥至無可驗證日期（{_ledger_error_class_name(e)}），fail-closed 本輪整輪拒絕執行不查詢（exit {EXIT_RATE_LIMITED_INCOMPLETE}）")
        _emit_stop_reason(STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE)
        return [], EXIT_RATE_LIMITED_INCOMPLETE
    except Exception as e:
        _report(f"警告：每日請求預算帳本讀取失敗（{_ledger_error_class_name(e)}），fail-closed 本輪整輪拒絕執行不查詢（exit {EXIT_RATE_LIMITED_INCOMPLETE}）")
        _emit_stop_reason(STOP_REASON_LEDGER_READ_FAILED)
        return [], EXIT_RATE_LIMITED_INCOMPLETE
    if not _ledger_fits:
        _report(f"每日請求預算不足：今日（{_today_local}，time.localtime 本地日期）已實際嘗試 {_ledger_used} 次，本輪計劃 {n_requests} 次，合計超過一般查價可用額度，本輪整輪拒絕執行不查詢（exit {EXIT_RATE_LIMITED_INCOMPLETE}；請停止查詢，保留帳本 {one_line(os.path.basename(_ledger_path), 100)} 與鎖檔，確認用量並等到跨日後再試）")
        _emit_stop_reason(STOP_REASON_DAILY_BUDGET_EXHAUSTED)
        return [], EXIT_RATE_LIMITED_INCOMPLETE

    found_cheap_flights = []
    exit_code = EXIT_OK
    # B2/F2 結構化涵蓋分類（逐日）：success／partial／failed(fail_days)／incomplete 四類互斥。
    # stopped 且當日無價→incomplete；stopped 且有價→partial（走 day_min 分支，day_errors 含限流）；
    # 有失敗且有成功（有價或空回應）→partial；全資源失敗→failed；其餘→success。
    # 限流停止後未走訪的尾段日期全計 incomplete，維持四類總和 == len(date_range) 不變量。
    success_days = 0
    partial_days = 0
    fail_days = []
    visited_days = 0  # 已分類日期數（供限流停止後補計尾段未走訪日期）
    undelivered_items = 0  # B2/F5：送出失敗批次的件數 + 超限跳過批的件數（>0 → exit 4）
    delivered_items = 0  # 便宜機票批次已送達件數（統計行用）
    dedup_persist_failed_items = 0  # 已送達但去重 delta 落盤失敗件數（已送達子集，統計行另計一段）
    ok_resource_calls = 0  # 成功的 resourceType 請求次數（HTTP ok 且 head.code==0，且 query_one_resource 結構/價格解析通過）
    attempted = 0  # 實際嘗試的請求次數（限流停止時可能小於計劃總數；record 失敗未發出的那次不計）
    stopped = False  # 限流/拒絕停止旗標
    ledger_stopped = False  # 帳本 record 失敗 fail-closed 停輪旗標（與限流 stopped 並列，exit 優先序同為 2/3/4 > 7）
    ledger_stop_error = None  # record 失敗例外類別名（僅顯示，不印例外字串）
    ledger_stop_date = None
    ledger_stop_token = STOP_REASON_LEDGER_RECORD_FAILED
    budget_stopped = False
    budget_stop_date = None
    stop_status = None
    stop_retry_after = None
    stop_date = None
    incomplete_days = 0  # 因限流停止而未完成的日期數（不計成功/失敗）
    real_failure_days = 0  # 至少有一次真實查詢失敗的日期數（供健康 streak；不含純 budget/ledger stop）
    round_causes = set()
    link_base = f"https://flight.eztravel.com.tw/tickets-oneway-{settings.FROM_CITY.lower()}-{settings.TO_CITY.lower()}/"

    for idx, date in enumerate(date_range):
        day_min = None
        day_errors = []
        day_real_failures = 0
        day_degraded_data = False
        day_any_ok = False
        day_causes = set()
        for r_idx, resource_type in enumerate(settings.RESOURCE_TYPES):
            # 每日預算記帳在實際查詢之前（#6）：record 成功才發出本次查詢，
            # 一般失敗與限流停止的那次嘗試亦已計入帳本。record 失敗 fail-closed
            # 停輪（不發出本次查詢）以守每日上限：record 為本機同目錄 flock +
            # 原子寫入，正常僅毫秒級；flock 等待極端情形由排程器子行程逾時兜底
            # 終止本輪，fail-open 續行則可能在帳本不可寫時無上限超額查詢，故不採。
            # KeyboardInterrupt 等 BaseException 不在此攔截、照常向上傳播。
            try:
                request_ledger.record_attempt(_ledger_path, budget='general')
            except request_ledger.BudgetExhausted as e:
                _report(f"每日請求預算不足：鎖內重檢已達每日上限（已用 {e.used} / 上限 {e.budget}），停止本輪後續查詢（exit {EXIT_RATE_LIMITED_INCOMPLETE} 語意；已實際嘗試 {attempted} 次）")
                if attempted == 0:
                    _emit_stop_reason(STOP_REASON_DAILY_BUDGET_EXHAUSTED)
                    return [], EXIT_RATE_LIMITED_INCOMPLETE
                budget_stopped = True
                budget_stop_date = date.strftime('%Y-%m-%d')
                round_causes.add(_CAUSE_BUDGET)
                day_causes.add(_CAUSE_BUDGET)
                day_errors.append(f"{sanitize_truncated(resource_type, 200)}: 每日請求預算已達上限（{e.used}/{e.budget}），停止後續查詢")
                break
            except Exception as e:
                _is_rollback = isinstance(e, request_ledger.UnverifiableClockRollbackError)
                _tok = STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE if _is_rollback else STOP_REASON_LEDGER_RECORD_FAILED
                if _is_rollback:
                    _report(f"警告：系統時鐘回撥至無可驗證日期（{_ledger_error_class_name(e)}），無法安全驗證當日剩餘額度，fail-closed 停止本輪後續查詢（exit {EXIT_RATE_LIMITED_INCOMPLETE} 語意；已實際嘗試 {attempted} 次）")
                else:
                    _report(f"警告：每日請求預算帳本 record_attempt 失敗（{_ledger_error_class_name(e)}），fail-closed 停止本輪後續查詢（exit {EXIT_RATE_LIMITED_INCOMPLETE} 語意；已實際嘗試 {attempted} 次）")
                if attempted == 0:
                    # 尚未發出任何查詢、無已取得結果可保留：直接整輪 rc7 結束，
                    # 不走全部查詢失敗告警（本輪並非查詢失敗，而是未准許查詢）。
                    _emit_stop_reason(_tok)
                    return [], EXIT_RATE_LIMITED_INCOMPLETE
                ledger_stopped = True
                ledger_stop_error = _ledger_error_class_name(e)
                ledger_stop_date = date.strftime('%Y-%m-%d')
                ledger_stop_token = _tok
                _stop_cause = _CAUSE_CLOCK_ROLLBACK if _is_rollback else _CAUSE_LEDGER
                round_causes.add(_stop_cause)
                day_causes.add(_stop_cause)
                if _is_rollback:
                    day_errors.append(f"{sanitize_truncated(resource_type, 200)}: 系統時鐘回撥至無可驗證日期（{ledger_stop_error}），fail-closed 停輪")
                else:
                    day_errors.append(f"{sanitize_truncated(resource_type, 200)}: 每日請求預算帳本 record 失敗（{ledger_stop_error}），fail-closed 停輪")
                break
            # transactionID/clientID 由 query_one_resource 每次呼叫重新產生，避免共用同一交易識別
            attempted += 1
            try:
                result = query_one_resource(date, resource_type)
                ok, min_price, error = result
            except _RateLimitedError as e:
                # 限流/拒絕：記錄後立即停止本輪（不 sleep、不再查詢其餘來源/日期）
                round_causes.add(_CAUSE_RATE)
                day_causes.add(_CAUSE_RATE)
                stop_status = e.status_code
                stop_date = date.strftime('%Y-%m-%d')
                stop_retry_after = _persist_http_stop(e, stop_date)
                stopped = True
                day_errors.append(f"{sanitize_truncated(resource_type, 200)}: {_one_line(sanitize_truncated(e.message, 200), 200)}")
                break
            if ok:
                day_any_ok = True
                ok_resource_calls += 1
                causes = getattr(result, 'causes', frozenset())
                if causes:
                    day_degraded_data = True
                    round_causes.update(causes)
                    day_causes.update(causes)
                    day_real_failures += 1
                    labels = '、'.join(_CAUSE_LABELS[c] for c in _CAUSE_ORDER if c in causes)
                    day_errors.append(f"{sanitize_truncated(resource_type, 200)}: 部分資料異常（{labels}）")
                if min_price is not None:
                    day_min = min_price if day_min is None else min(day_min, min_price)
            else:
                causes = getattr(result, 'causes', None)
                if causes is None:
                    causes = _fallback_causes(error)
                round_causes.update(causes)
                day_causes.update(causes)
                day_real_failures += 1
                day_errors.append(f"{sanitize_truncated(resource_type, 200)}: {error}")
            # 除了整個執行流程的最後一次請求外，每次 API 請求後都要禮貌延遲
            is_last_request = idx == len(date_range) - 1 and r_idx == len(settings.RESOURCE_TYPES) - 1
            if not is_last_request:
                time.sleep(timing_policy.request_delay(settings.REQUEST_DELAY, *settings.request_jitter))

        if day_min is not None:
            # 至少一種 resourceType 成功有價：照常評估門檻；真實來源查詢失敗或限流停止 → partial。
            # 若僅因預算/帳本停輪造成覆蓋不足（無真實查詢失敗、無限流），保留已取得票價但不推進故障 streak。
            if day_real_failures > 0 or stopped:
                partial_days += 1
                _coverage = ("部分查詢或資料失敗（僅依可用資料取價，可能漏掉較便宜的票）"
                             if day_degraded_data
                             else "部分查詢失敗（僅依未失敗的來源取價，可能漏掉較便宜的票）")
                _report(f"警告：{date.strftime('%Y-%m-%d')} {_coverage}: {'; '.join(day_errors)}")
            elif day_errors:
                # 僅預算/帳本停輪造成的覆蓋不足（無真實查詢失敗）：不計入 partial_failure_streak。
                incomplete_days += 1
                _report(f"警告：{date.strftime('%Y-%m-%d')} 因提前停止導致覆蓋不足（已保留已取得票價，不計入失敗計數）: {'; '.join(day_errors)}")
            else:
                success_days += 1
            _report(f"已抓取 {date.strftime('%Y-%m-%d')} 票價，當日最低可比較價: NT$ {day_min:,.0f}")
            if day_min <= settings.TARGET_PRICE:
                found_cheap_flights.append({
                    "date": date.strftime('%Y-%m-%d'),
                    "price": day_min,
                    # strftime 用 %% 跳脫，輸出 literal %2F（連結中的日期分隔符）
                    "link": f"{link_base}?outbounddate={date.strftime('%d%%2F%m%%2F%Y')}"
                })
        elif day_any_ok and not stopped and not ledger_stopped and not budget_stopped:
            # 至少一個來源成功但當日無可比較票價（全成功回空，或部分來源失敗致覆蓋不足）；
            # 若該日另有真實失敗來源 → partial，全部來源成功（無錯誤）→ success。
            # stopped／ledger_stopped／budget_stopped 的無價日（即使有 ok-empty）落入下方 incomplete（B2/F9）。
            if day_real_failures > 0:
                partial_days += 1
                _report(f"警告：{date.strftime('%Y-%m-%d')} 部分來源失敗（失敗來源無可比較票價，覆蓋不足）: {'; '.join(day_errors)}")
                if _CAUSE_CURRENCY in day_causes:
                    _report(f"已抓取 {date.strftime('%Y-%m-%d')} 票價，當日僅就已成功且可比較的來源資料無可比較票價（部分來源幣別排除，覆蓋不足，無法判斷所有航班）")
                else:
                    _report(f"已抓取 {date.strftime('%Y-%m-%d')} 票價，當日僅就已成功且可比較的來源資料無可比較票價（部分來源失敗，覆蓋不足，無法判斷所有航班）")
            elif day_errors:
                incomplete_days += 1
                _report(f"警告：{date.strftime('%Y-%m-%d')} 因提前停止導致覆蓋不足（無真實查詢失敗，不計入失敗計數）: {'; '.join(day_errors)}")
            else:
                success_days += 1
                _report(f"已抓取 {date.strftime('%Y-%m-%d')} 票價，當日無票價資訊")
        elif stopped or ledger_stopped or budget_stopped:
            # 限流停止／帳本 record 失敗停輪／每日預算用盡停輪且當日無價：覆蓋不足，該日計為未完成。
            # 但若已有真實查詢失敗，不可因 stop 掩蓋故障（仍需推進健康 streak）。
            incomplete_days += 1
            if day_real_failures > 0:
                real_failure_days += 1
            if ledger_stopped:
                if ledger_stop_token == STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE:
                    _report(f"警告：{date.strftime('%Y-%m-%d')} 遇系統時鐘回撥至無可驗證日期提前停止（{ledger_stop_error}），該日未完成，不計成功或失敗，請檢查系統時鐘後再試: {'; '.join(day_errors)}")
                else:
                    _report(f"警告：{date.strftime('%Y-%m-%d')} 遇每日請求預算帳本 record 失敗提前停止（{ledger_stop_error}），該日未完成，不計成功或失敗，未完成部分下輪再試: {'; '.join(day_errors)}")
            elif budget_stopped:
                _report(f"警告：{date.strftime('%Y-%m-%d')} 遇每日請求預算已達上限提前停止，該日未完成，不計成功或失敗，未完成部分跨日後再試: {'; '.join(day_errors)}")
            else:
                _report(f"警告：{date.strftime('%Y-%m-%d')} 遇限流/拒絕提前停止（HTTP {stop_status}，Retry-After: {stop_retry_after or '無'}），該日未完成，不計成功或失敗，請確認權限及冷卻期限: {'; '.join(day_errors)}")
        else:
            # 所有來源都失敗
            fail_days.append(date.strftime('%Y-%m-%d'))
            _report(f"查詢 {date.strftime('%Y-%m-%d')} 失敗: {'; '.join(day_errors)}")

        visited_days += 1
        if stopped or ledger_stopped or budget_stopped:
            break

    # 限流／帳本／預算停輪後補計未走訪日期至 incomplete，維持 success+partial+failed+incomplete == len(date_range)
    if stopped or ledger_stopped or budget_stopped:
        incomplete_days += len(date_range) - visited_days
    _report(PRICE_DISCLAIMER_LINE.strip())

    summary_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    reread_failed = False
    try:
        state = load_state()
    except (OSError, StateFileUnverifiableError) as e:
        # Preserve results but never infer new low-price deliveries or reset the
        # streak from a stale snapshot. Still report total failure if applicable.
        _report(f"無法重讀狀態檔（{e.__class__.__name__}），暫停自動查詢，請停機檢查")
        _emit_stop_reason(STOP_REASON_STATE_REREAD_FAILED)
        reread_failed = True
        state = _cooldown_state
    # 防禦（stub 信任域健壯性）：先與已知 label 鍵求交集，未知 cause 常數不入 label/guide 與單ton判斷；交集後為空退回 {OTHER}，避免空白標籤句
    _effective_causes = (round_causes & _CAUSE_LABELS.keys()) or {_CAUSE_OTHER}
    _labels = '、'.join(_CAUSE_LABELS[_c] for _c in _CAUSE_ORDER if _c in _effective_causes)
    _guides = '；'.join(_CAUSE_GUIDES[_c] for _c in _CAUSE_ORDER if _c in _effective_causes)
    # Flight keys are local ISO calendar dates, just like the opening cutoff.
    # Preserve all observed results for callers, but never notify expired ones.
    def _current_flights(flights):
        cutoff = datetime.now().date().isoformat()
        current = [flight for flight in flights if flight['date'] >= cutoff]
        if len(current) < len(flights):
            _report(f"略過 {len(flights) - len(current)} 筆已過出發日的票價通知。")
        return current

    if ok_resource_calls == 0:
        if stopped:
            _stop_suffix = f"，遇限流/拒絕提前停止（HTTP {stop_status}，Retry-After: {stop_retry_after or '無'}，日期: {stop_date}）"
            _stop_line = f"限流/拒絕停止: HTTP {stop_status}，Retry-After: {stop_retry_after or '無'}，日期: {stop_date}\n"
        elif ledger_stopped:
            if ledger_stop_token == STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE:
                _stop_suffix = f"，遇系統時鐘回撥至無可驗證日期提前停止（{ledger_stop_error}，日期: {ledger_stop_date}），剩餘查詢未執行"
                _stop_line = f"本地停止原因: 系統時鐘回撥至無可驗證日期，無法安全驗證當日剩餘額度，剩餘查詢未執行（日期: {ledger_stop_date}）\n"
            else:
                _stop_suffix = f"，遇本地請求帳本寫入失敗提前停止（{ledger_stop_error}，日期: {ledger_stop_date}），剩餘查詢未執行"
                _stop_line = f"本地停止原因: 本地請求帳本寫入失敗，剩餘查詢未執行（日期: {ledger_stop_date}）\n"
        elif budget_stopped:
            _stop_suffix = f"，遇每日請求預算已達上限提前停止（日期: {budget_stop_date}），剩餘查詢未執行"
            _stop_line = f"本地停止原因: 每日請求預算已達上限，剩餘查詢未執行（日期: {budget_stop_date}）\n"
        else:
            _stop_suffix = ''
            _stop_line = ''
        _example_dates = fail_days[:3] or (
            [stop_date] if stop_date else (
                [ledger_stop_date] if ledger_stop_date else (
                    [budget_stop_date] if budget_stop_date else []
                )
            )
        )
        if _effective_causes == {_CAUSE_CURRENCY}:
            _notify_tail = '全部資料皆因幣別不支援或無法辨識為 TWD 而排除，無可比較票價。請檢查 API 幣別欄位與暫定 TWD 假設（見 README）。'
            _report(f"[{summary_time}] 全部查詢失敗（實際嘗試 {attempted} 次請求皆未成功，皆因幣別排除無可比較票價）{_stop_suffix}，請檢查 API 幣別欄位與暫定 TWD 假設")
        elif _effective_causes == {_CAUSE_OTHER} or _effective_causes == {_CAUSE_RATE}:
            _notify_tail = '請檢查網路連線與 ezTravel API 是否變更。'
            _report(f"[{summary_time}] 全部查詢失敗（實際嘗試 {attempted} 次請求皆未成功）{_stop_suffix}，ezTravel API 可能已變更或網路異常")
        else:
            _notify_tail = f"觀察到的失敗原因：{_labels}，無可比較票價。{_guides}。"
            _report(f"[{summary_time}] 全部查詢失敗（實際嘗試 {attempted} 次請求皆未成功；觀察到的失敗原因：{_labels}）{_stop_suffix}，{_guides}")
        last_alert = safe_float(state.get('last_failure_alert', 0))
        _now_total = None
        try:
            _now_total = _valid_partial_failure_alert_ts(time.time())
            if _now_total is None:
                raise ValueError('invalid decision timestamp')
        except Exception as e:
            _report(f"全部查詢失敗時間取得例外（{e.__class__.__name__}），略過本次告警")
        if _now_total is not None and last_alert > _now_total:  # 未來時間戳（VM 快照還原／時鐘跳躍）視為無效，重新計冷卻
            last_alert = 0.0
        if _now_total is None:
            exit_code = EXIT_TOTAL_FAILURE_UNALERTED
        elif _now_total - last_alert >= FAILURE_ALERT_COOLDOWN_SECONDS:  # 恰好到期即送（>=，與排程器 < 略過一致）
            try:
                sent = send_notification_text(
                    f"機票爬蟲任務 - 全部查詢失敗！\n"
                    f"範圍: {date_range[0].strftime('%Y-%m-%d')} ~ {sanitize_truncated(end_date_str, 200)}（{len(date_range)} 個日期）\n"
                    f"失敗範例: {'; '.join(_example_dates)}\n"
                    f"{_stop_line}"
                    f"{_notify_tail}",
                    subject=FAILURE_ALERT_EMAIL_SUBJECT,
                )
            except (Exception, SystemExit) as e:
                _report(f"全部查詢失敗告警送出例外（{e.__class__.__name__}），視為未送出")
                sent = False
            if sent:
                # 僅寫冷卻時間戳 delta，避免全快照以舊 plain streak 復活已歸零計數；persist 失敗仍回 2：告警已送達，僅冷卻未落盤
                _delivered_total = None
                try:
                    _delivered_total = _valid_partial_failure_alert_ts(time.time())
                    if _delivered_total is None:
                        raise ValueError('invalid delivered timestamp')
                except Exception as e:
                    _delivered_total = None
                    _report(f"全部查詢失敗冷卻時間未取得（{e.__class__.__name__}），僅冷卻未落盤")
                if _delivered_total is not None and not reread_failed:
                    save_state({'last_failure_alert': _delivered_total})
                exit_code = EXIT_TOTAL_FAILURE_ALERTED
            else:
                _report("全部查詢失敗告警未能送出（通知管道皆失敗），本次不寫入冷卻，下次執行將再嘗試")
                exit_code = EXIT_TOTAL_FAILURE_UNALERTED
        else:
            _report("（全部查詢失敗告警在冷卻期內，略過本次通知）")
            exit_code = EXIT_TOTAL_FAILURE_ALERTED
    elif reread_failed:
        if found_cheap_flights:
            undelivered_items = len(_current_flights(found_cheap_flights))
            _report("無法核對去重狀態，本輪不送出票價通知")
    elif found_cheap_flights:
        # 去重（航線鍵）：同航線同日期已通知且價格未再跌 → 不重發；legacy 日期鍵不在航線鍵查詢範圍，自然不抑制
        notified = state.get('notified', {}) if isinstance(state.get('notified', {}), dict) else {}
        new_items = []
        eligible = _current_flights(found_cheap_flights)
        for f in eligible:
            _prev = _valid_price(notified.get(dedup_key(f['date'])))
            if _prev is None or f['price'] < _prev:
                new_items.append(f)
        if new_items:
            skipped = len(eligible) - len(new_items)
            suffix = f"（其餘 {skipped} 筆價格未再下跌，已通知過，未重發）\n" if skipped else ''
            batches = chunk_found_flights(new_items, suffix=suffix)
            _report(f"[{summary_time}] Found {len(new_items)} new flights under budget!")
            delivered = []
            persist_failed = False
            batch_number = 0
            for _idx, _batch in enumerate(batches):
                try:
                    _batch = _current_flights(_batch)
                    if not _batch:
                        continue
                    # Later batches may expire before delivery.
                    batch_number += 1
                    if len(batches) > 1:
                        msg = build_found_message(_batch, batch_index=batch_number)
                    else:
                        msg = build_found_message(_batch)
                    if suffix and _idx == len(batches) - 1:
                        msg += suffix
                    if len(msg) > MAX_MESSAGE_CHARS:
                        # 單筆即超限（無法再拆）：不得截斷送出後標記已通知，直接視為未送達（F5 計入 undelivered）
                        undelivered_items += len(_batch)
                        _report(f"警告：便宜機票通知第 {_idx + 1}/{len(batches)} 批訊息超過 {MAX_MESSAGE_CHARS} 字上限，該批視為未送達，不送出也不寫入去重狀態，繼續其餘批次")
                        continue
                    sent = send_notification_text(msg)
                except (Exception, SystemExit) as e:
                    _report(f"便宜機票通知第 {_idx + 1}/{len(batches)} 批送出例外（{e.__class__.__name__}），繼續其餘批次")
                    sent = False
                if sent:
                    delivered_items += len(_batch)
                    delivered.extend(_batch)
                    # 每批送達即落盤該批 delta（同鍵取 MIN，由 save_state 聯集合併），中斷時已送達批次不重發
                    _delta = {}
                    for _f in _batch:
                        _k = dedup_key(_f['date'])
                        if _k not in _delta or _f['price'] < _delta[_k]:
                            _delta[_k] = _f['price']
                    if not save_state({'version': 2, 'notified': _delta}):
                        persist_failed = True
                        dedup_persist_failed_items += len(_batch)
                else:
                    undelivered_items += len(_batch)  # F5：送出失敗批的全部件數計入未送達
                    _report(f"便宜機票通知第 {_idx + 1}/{len(batches)} 批未能送出（通知管道皆失敗），不寫入該批去重狀態")
            if delivered:
                if persist_failed:
                    exit_code = EXIT_CHEAP_UNDELIVERED
            elif undelivered_items:
                _report("便宜機票通知未能送出（通知管道皆失敗），不寫入去重狀態，下次執行將再嘗試")
                exit_code = EXIT_CHEAP_UNDELIVERED
        elif eligible:
            _report(f"[{summary_time}] 便宜機票與先前通知相同（價格未再下跌），略過重複通知。")
    else:
        if partial_days + len(fail_days) + incomplete_days > 0:
            _report(f"[{summary_time}] 已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。")
        else:
            _report(f"[{summary_time}] No flights under target price.")

    failed_days = len(fail_days)
    _report(f"[{summary_time}] 涵蓋統計：成功 {success_days} 天 / 部分失敗 {partial_days} 天 / 失敗 {failed_days} 天 / 未完成 {incomplete_days} 天")
    if fail_days:
        _report(f"[{summary_time}] 失敗日期: {', '.join(fail_days)}")
    if delivered_items or undelivered_items or dedup_persist_failed_items:
        _stats_line = f"[{summary_time}] 通知送達統計：已送達 {delivered_items} 件 / 未送達 {undelivered_items} 件"
        if dedup_persist_failed_items:
            _stats_line += f" / 已送達但去重寫入失敗 {dedup_persist_failed_items} 件"
        _report(_stats_line)

    # B2/F5：便宜機票任一件未送達（送出失敗批或超限跳過批）且無更高優先序的 2/3 時統一 exit 4；
    # 優先序仍高於限流的 7（下方 stopped 轉換只在 exit 仍為 0 時生效）。已送達批次的標記不受影響。
    if undelivered_items > 0 and exit_code not in (EXIT_TOTAL_FAILURE_ALERTED, EXIT_TOTAL_FAILURE_UNALERTED):
        exit_code = EXIT_CHEAP_UNDELIVERED

    _streak_persist_failed = reread_failed
    _partial_time_failed = False
    _partial_alert_delivered_this_run = False

    def _save_streak(payload, label):
        nonlocal _streak_persist_failed
        if save_state(payload):
            return True
        _streak_persist_failed = True
        _report(f"警告：partial_failure_streak（{label}）未落盤，下輪連續性不保證")
        return False

    # B2/F2 連續降級計數（僅就合格輪連續）：全掛輪（ok==0）與早期返回輪（函式開頭日期驗證回 ([], EXIT_CONFIG_ERROR)、尚未走到此處）
    # 一律不異動 streak；降級輪（partial>0 或 failed>0，ok>0）遞增，達門檻且冷卻到期時告警（送達歸零並寫冷卻、未送達保留）；
    # 完全乾淨輪（partial=0、failed=0、incomplete=0）歸零；僅 incomplete（限流中斷且無 partial/failed）為不合格輪，streak 不增不歸零、由非 0 exit（通常 7，便宜票未送達時為 4）排程器通知處理。
    # 告警本身不改 exit code；僅 streak 落盤失敗且本輪 exit 為 0 時回 exit 8（優先序 2/3＞4＞7＞8，8 僅代替 0；告警送達失敗本身若落盤成功不回 8）。時間取得例外本輪亦同樣觸發 exit 8（streak 仍遞增落盤，僅告警略過）。
    if ok_resource_calls > 0 and not reread_failed:
        _loaded_streak = _valid_partial_failure_streak(state.get('partial_failure_streak'))
        _loaded_streak = _loaded_streak if _loaded_streak is not None else 0
        _degraded = partial_days > 0 or failed_days > 0 or real_failure_days > 0
        if _degraded:
            _new_streak = min(_loaded_streak + 1, _PARTIAL_FAILURE_STREAK_MAX)
            _persist_payload = {'_partial_failure_streak_absolute': _new_streak}
            _alert_persist_attempted = False
            _alert_send_failed = False
            _now_partial = None
            if _new_streak >= PARTIAL_FAILURE_ALERT_STREAK_THRESHOLD:
                try:
                    _now_partial = _valid_partial_failure_alert_ts(time.time())
                    if _now_partial is None:
                        raise ValueError('invalid decision timestamp')
                except Exception as e:
                    _report(f"部分失敗告警時間取得例外（{e.__class__.__name__}），略過本輪告警")
                    _partial_time_failed = True
                    _now_partial = None
            if _new_streak >= PARTIAL_FAILURE_ALERT_STREAK_THRESHOLD and _now_partial is not None:
                _last_partial_alert = _valid_partial_failure_alert_ts(
                    state.get('last_partial_failure_alert'))
                if _last_partial_alert is None or _last_partial_alert > _now_partial:
                    _last_partial_alert = 0.0  # 無效／未來時間戳視同無冷卻紀錄
                if _now_partial - _last_partial_alert >= FAILURE_ALERT_COOLDOWN_SECONDS:
                    if stopped:
                        _partial_stop_line = f"本輪並於 {stop_date} 遇限流/拒絕停止（HTTP {stop_status}，Retry-After: {stop_retry_after or '無'}）\n"
                    elif ledger_stopped:
                        if ledger_stop_token == STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE:
                            _partial_stop_line = f"本輪並於 {ledger_stop_date} 因系統時鐘回撥至無可驗證日期提前停止，剩餘查詢未執行\n"
                        else:
                            _partial_stop_line = f"本輪並於 {ledger_stop_date} 因本地請求帳本寫入失敗提前停止，剩餘查詢未執行\n"
                    elif budget_stopped:
                        _partial_stop_line = f"本輪並於 {budget_stop_date} 因每日請求預算已達上限提前停止，剩餘查詢未執行\n"
                    else:
                        _partial_stop_line = ''
                    try:
                        _partial_alert_sent = send_notification_text(
                            f"機票爬蟲任務 - 部分查詢失敗持續！\n"
                            f"航線: {settings.FROM_CITY}->{settings.TO_CITY}\n"
                            f"{_partial_stop_line}"
                            f"範圍: {date_range[0].strftime('%Y-%m-%d')} ~ {sanitize_truncated(end_date_str, 200)}（{len(date_range)} 個日期）\n"
                            f"涵蓋統計：成功 {success_days} 天 / 部分失敗 {partial_days} 天 / 失敗 {failed_days} 天 / 未完成 {incomplete_days} 天\n"
                            f"觀察到的失敗原因：{_labels}\n"
                            f"連續部分失敗輪數: {_new_streak}（門檻 {PARTIAL_FAILURE_ALERT_STREAK_THRESHOLD}）\n"
                            f"{_guides}",
                            subject=PARTIAL_FAILURE_ALERT_EMAIL_SUBJECT,
                        )
                    except (Exception, SystemExit) as e:
                        _report(f"部分失敗告警送出例外（{e.__class__.__name__}），視為未送出")
                        _partial_alert_sent = False
                    if _partial_alert_sent:
                        _partial_alert_delivered_this_run = True
                        _delivered_at = None
                        try:
                            _delivered_at = _valid_partial_failure_alert_ts(time.time())
                            if _delivered_at is None:
                                raise ValueError('invalid delivered timestamp')
                        except Exception as e:
                            _partial_time_failed = True
                            _delivered_at = None
                            _report(f"部分失敗告警已送達，但冷卻時間未取得（{e.__class__.__name__}），遞增計數將落盤，下輪重試")
                        if _delivered_at is not None:
                            _persist_payload = {
                                '_partial_failure_streak_absolute': 0,
                                '_partial_failure_alert_absolute': _delivered_at,
                            }
                            _alert_persist_attempted = True
                            if _save_streak(_persist_payload, '告警送達後歸零與冷卻'):
                                _report("部分失敗告警已送達，連續部分失敗計數歸零")
                            else:
                                _report("部分失敗告警已送達，但冷卻／計數未落盤，下輪可能重複告警")
                    else:
                        _alert_send_failed = True
                else:
                    _report("（連續部分失敗告警在冷卻期內，略過本次通知）")
            if not _alert_persist_attempted:
                _label = '保留' if _alert_send_failed else '遞增'
                if _save_streak(_persist_payload, _label) and _alert_send_failed:
                    _report("部分失敗告警未能送出（通知管道皆失敗），保留連續部分失敗計數，下輪將再嘗試")
        elif partial_days == 0 and failed_days == 0 and incomplete_days == 0:
            # 完全乾淨輪：歸零（已是 0 時免寫，避免干擾逐批落盤等既有存檔流程）
            if _loaded_streak > 0:
                _save_streak({'_partial_failure_streak_absolute': 0}, '歸零')

    if (stopped or ledger_stopped or budget_stopped) and exit_code == EXIT_OK:
        # 限流停輪、帳本 record fail-closed 停輪與每日預算達上限停輪同為 exit 7 語意，仍服從 2/3/4 > 7 優先序
        exit_code = EXIT_RATE_LIMITED_INCOMPLETE
        if stopped or ledger_stopped:
            # 已送達的部分失敗告警含停輪原因，避免排程器再次發送。
            reason = STOP_REASON_RATE_LIMITED_STOP if stopped else ledger_stop_token
            _emit_stop_reason(STOP_REASON_PARTIAL_ALERT_DELIVERED if _partial_alert_delivered_this_run else reason)
        elif budget_stopped:
            _emit_stop_reason(STOP_REASON_DAILY_BUDGET_EXHAUSTED)
    # exit 8 優先序最低（2/3＞4＞7＞8）：僅代替 0；告警送達失敗本身若落盤成功不回 8。時間取得例外本輪亦同樣觸發 exit 8（streak 仍遞增落盤，僅告警略過）。
    if (_streak_persist_failed or _partial_time_failed) and exit_code == EXIT_OK:
        exit_code = EXIT_STREAK_PERSIST_FAILED
    if stopped:
        _planned = len(date_range) * len(settings.RESOURCE_TYPES)
        _report(f"[{summary_time}] 限流/拒絕提前停止：HTTP {stop_status}，Retry-After: {stop_retry_after or '無'}，日期: {stop_date}（實際嘗試 {attempted} / 計劃 {_planned} 次請求，未完成 {incomplete_days} 天，請確認權限及冷卻期限）")
    if ledger_stopped:
        _planned = len(date_range) * len(settings.RESOURCE_TYPES)
        if ledger_stop_token == STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE:
            _report(f"[{summary_time}] 系統時鐘回撥至無可驗證日期 fail-closed 提前停止：{ledger_stop_error}，日期: {ledger_stop_date}（實際嘗試 {attempted} / 計劃 {_planned} 次請求，未完成 {incomplete_days} 天，請檢查系統時鐘後再試）")
        else:
            _report(f"[{summary_time}] 每日請求預算帳本 record 失敗 fail-closed 提前停止：{ledger_stop_error}，日期: {ledger_stop_date}（實際嘗試 {attempted} / 計劃 {_planned} 次請求，未完成 {incomplete_days} 天，未完成部分下輪再試）")
    if budget_stopped:
        _planned = len(date_range) * len(settings.RESOURCE_TYPES)
        _report(f"[{summary_time}] 每日請求預算已達上限提前停止：日期: {budget_stop_date}（實際嘗試 {attempted} / 計劃 {_planned} 次請求，未完成 {incomplete_days} 天，未完成部分跨日後再試）")

    return found_cheap_flights, exit_code


def run_scraper(start_date_str, end_date_str):
    """public 入口：回傳 (found_flights, exit_code) 元組（不再只回 found 清單）。

    經 _run_scraper_core 自行取得執行鎖：鎖占用回 ([], EXIT_SKIPPED_ALREADY_RUNNING)
    （lock busy 對應碼 5）、鎖取得 OSError 回 ([], EXIT_LOCK_ERROR)（6），皆零查詢；
    日期/範圍驗證錯誤回 ([], EXIT_CONFIG_ERROR)（1）而非拋 SystemExit；鎖於
    core 層以 try/finally 釋放。呼叫端應解包元組並依 exit_code 判讀結果。
    非同步中斷與 raw fd 跨層所有權移交仍有極短殘餘窗口，詳見
    `state_util.try_acquire_lock`。
    """
    return _run_scraper_core(start_date_str, end_date_str)


def main():
    """CLI 入口：自行取得執行鎖（lock_held 不重取），結束於 finally 釋放；
    非同步中斷與 raw fd 跨層所有權移交仍有極短殘餘窗口，詳見
    `state_util.try_acquire_lock`。
    """
    try:
        settings = load_cli_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG_ERROR
    token = _round_settings.set(settings)
    try:
        lock_fd, error_code = _acquire_run_lock()
        if error_code is not None:
            return error_code
        try:
            _found, exit_code = _run_scraper_core(settings.START_DATE, settings.END_DATE, lock_held=True)
            return exit_code
        finally:
            _release_run_lock(lock_fd)
    finally:
        _round_settings.reset(token)


if __name__ == "__main__":
    exit_code = main()
    # CPython 結束時會再次 flush，若斷管會把已判定的退出碼改成 120。
    # 僅在獨立 CLI 入口處理失效的標準串流，不變更匯入端的檔案描述符。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (AttributeError, OSError, ValueError):
            try:
                with open(os.devnull, 'wb') as sink:
                    os.dup2(sink.fileno(), stream.fileno())
            except (AttributeError, OSError, ValueError):
                pass
    sys.exit(exit_code)
