# -*- coding: utf-8 -*-
"""滾動每日請求預算帳本（#6，決策 D3）：自然日窗口、預設每日 800 次實際嘗試上限。

本模組只用標準函式庫（與本機 ``state_util`` 共用 flock 鎖模式與原子寫入），
import 時零副作用（不讀寫任何檔案、不印訊息）。

帳本檔案慣例：
- 檔名 ``.request_ledger.json``，與 ``scraper.STATE_FILE`` 同目錄
  （``ledger_path_for_state_file``）；模組預設路徑為本檔同目錄
  （``default_ledger_path``）。手動執行與排程子行程經 scraper 共用同一帳本
  （兩者須在相同系統／環境時區 ``TZ`` 下執行，方對應同一自然日窗口）。
- 權限 0600（經 ``state_util.atomic_write_json`` 的 mkstemp + replace，出生及
  目前權限皆 0600；**僅 POSIX 保證**，原生 Windows 無 POSIX mode／
  ``os.fchmod``，權限由父目錄 ACL 決定）。跨日自動重置。無法確認當日用量時，先停止所有相關程序，
  備份並核對帳本，勿刪除帳本或鎖檔。

Schema（版本化）::

    {"version": 1, "date_local": "YYYY-MM-DD", "used": <int>, "updated_at": <epoch float>,
     "history": {"YYYY-MM-DD": <int>, ...}}

``history`` 為選填（缺失視同空；舊格式帳本完全相容，version 仍為 1）：有界的
近期各日用量（至多保留最近 7 個日期、讀取時至多容許 16 筆），用來在
「跨日已記帳後時鐘回撥」時還原較早日期的真實用量。嚴格驗證（dict、鍵為合法
YYYY-MM-DD、值為非 bool 且 0..MAX_LEDGER_USED 的 int、≤ 16 筆），不符視同損壞。

日期窗口：
- 以 ``time.localtime`` 的本地日期為「今日」（不用 UTC、不用 ``datetime.now``），
  並寫入 ``date_local``。本模組封裝日期推導，故 scraper 的 ``time`` 測試替身
  不影響帳本日期。
- ledger date < today（跨日，即本地日期**超過**／大於 ``date_local`` 的帳本日期次日）：
  effective used 視為 0（自動重置，免人工刪檔）。
- 歷史（history）與時鐘回撥（ledger date > today）：
  - ``record_attempt`` 於本地日期新於帳本 ``date_local`` 時，先把舊的
    ``date_local``／``used`` 推入 ``history`` 再寫入新日（寫入時至多保留
    最近 7 個日期、讀取時至多容許 16 筆，鍵須嚴格小於 ``date_local``）。
  - 當偵測到本機時鐘回撥（``today < date_local``）：
    - **可驗證回撥（``today`` 在 ``history`` 中）**：印回撥警告至 ``stderr``，
      以 ``history[today]`` 為該日 effective used；回撥期間 ``record_attempt``
      僅更新 ``history[today]``，磁碟 ``date_local``／``used`` 維持最新日不變
      （單調不倒退，寫回後 ``history`` 仍嚴格不超過 7 筆）。
    - **無可驗證用量的回撥（``today`` 不在 ``history`` 中，含舊版無
      ``history`` 帳本或已被修剪淘汰之更早日期）**：印診斷警告至 ``stderr``
      並拋出 ``UnverifiableClockRollbackError``（fail-closed 不寫入帳本，
      不重置亦不重發新額度），請先核對系統時鐘與當日用量。
  - 手動與排程共用帳本時並須維持相同時區（``TZ``）前提。

讀取嚴格性：
- 僅在父目錄存在且帳本缺檔時允許從 0 起計。既有帳本無法讀取、非一般檔案、
  超過 64 KiB、JSON 損壞（含重複鍵）、未知版本或核心欄位錯誤時，保留原檔並
  上拋 OSError，呼叫端停止查詢。已存在的檔案在開啟前消失也視為讀取失敗。
- 必要欄位為整數版本 1、合法日期 date_local 與 0..MAX_LEDGER_USED 的整數 used，
  不接受 bool。額外欄位忽略，updated_at 僅供參考，不以其值決定用量。

預檢與記帳語意：
- 正式查價傳入 budget="general"（總額扣除無條件捨去的保留筆數）或
  budget="notification"（總額）。兩者在帳本鎖內讀取 .policy.json，
  再扣除 holdback，最低為零。首次設定後帳本記錄 policy_required=true，
  缺少設定即停止查價。數字相容介面直接使用指定上限，不套用保留比例。
- ``planned_fits_budget(path, planned)``：``effective_used + planned <= 上限（數字預設 800）``
  才回 True；``planned`` 必須為非 bool 的非負 int，否則 ``ValueError``。
  以數字指定預算的相容介面預檢不持鎖（原子 replace 保證讀者只見完整新舊檔），兩行程可能同時
  通過預檢，屬刻意取捨（見下）。TOCTOU 量化與平台鎖前提：跨行程序列化
  記帳（不遺失更新）僅在具可靠互斥鎖之環境成立（Unix 具 ``fcntl`` 之
  flock）；官方 ``main``／``run_scraper`` 路徑由 singleton 執行鎖緩解
  （同時僅一輪，預檢後記帳串行）。生產路徑 ``scraper`` 每次查詢前會以
  ``record_attempt(..., budget=...)`` 在同一帳本鎖內原子閘門記帳（超限
  則不寫入、不計次、停止後續查詢），因此在具 ``fcntl`` 且使用該閘門的
  路徑下，同帳本同日本輪實際嘗試總量不會超過 budget；「K 行程合計接近
  K×800 次」僅是各行程使用未傳 ``budget`` 的舊式呼叫、且各自通過未鎖
  預檢時的近似，不是硬上界。停用 singleton 本身不會突破具 ``fcntl`` 時
  的閘門；無 ``fcntl`` 之平台（如原生 Windows）上
  singleton 鎖與 ``state_util.state_lock`` **兩者皆退化為 no-op**（為
  單一執行者前提；多行程並發時即使使用閘門也沒有可靠互斥，可能超過
  budget，且 K×800 不是可保證的上界；原子 replace 僅防半成品撕裂寫入
  torn write，**無法防止**並發讀-改-寫的更新遺失 lost updates，亦無法
  保證準確計數）。
  同使用者其他行程或惡意 ``config.py``（import 即執行頂層程式）可刪改
  帳本重置預算——本帳本是本機禮貌性節流而非防惡意程式邊界（0600 與鎖防
  誤覆寫／竊讀，不防同使用者惡意程式）。
- ``record_attempt(path)``：在 ``state_util.state_lock`` 內重讀帳本並累計 +1
  後原子寫回，回傳新的 effective used。record 是記帳不是閘門：即使已超限
  仍累計（實際已發出的嘗試不得漏記，競態下 used 可超過 800，由下一輪
  預檢拒絕）。呼叫端若 record 失敗應 fail-closed 停輪（見 scraper 接線）。
- 使用 general（一般查詢）或 notification（通知補查）時，預檢與記帳各自在帳本鎖內
  重新讀取預算設定。一般查詢扣除保留額度，通知補查可用全部剩餘額度，兩者再
  扣除呼叫端的 holdback。
- 閘門式記帳：``record_attempt(path, budget=N)``（N 為 0..``MAX_LEDGER_USED``
  之非 bool int，否則 ``ValueError``）在鎖內以取樣當下的 effective used
  計算，若 ``used + 1 > N`` 即拋 ``BudgetExhausted``（帶 ``used``／``budget``，
  訊息不含路徑）且**不寫入**，用以涵蓋預檢日期與記帳日期不一致（跨午夜／
  時鐘變動／回撥日已滿）。``budget=None``（預設）維持不設閘門的舊行為；
  I/O 錯誤仍以 ``OSError`` 上拋。
"""

import errno
import math
import os
import stat
import sys
import time
from datetime import datetime

import state_util

__all__ = [
    'DAILY_REQUEST_BUDGET',
    'LEDGER_FILENAME',
    'LEDGER_SCHEMA_VERSION',
    'MAX_LEDGER_BYTES',
    'MAX_LEDGER_USED',
    'MAX_POLICY_VERSION',
    'BudgetExhausted',
    'PolicyConflict',
    'read_policy',
    'read_budget_snapshot',
    'repair_first_policy_offline',
    'update_policy',
    'general_limit',
    'InvalidLedgerError',
    'UnverifiableClockRollbackError',
    'MAX_LEDGER_HISTORY_READ',
    'MAX_LEDGER_HISTORY_KEEP',
    'default_ledger_path',
    'ledger_path_for_state_file',
    'local_today_str',
    'read_used',
    'check_planned',
    'planned_fits_budget',
    'record_attempt',
]

DAILY_REQUEST_BUDGET = 800
LEDGER_FILENAME = '.request_ledger.json'
LEDGER_SCHEMA_VERSION = 1
# 容許舊版已超額的計數，拒絕不合理巨值。
MAX_LEDGER_USED = 1_000_000
MAX_POLICY_VERSION = 2**53 - 1  # JavaScript Number.MAX_SAFE_INTEGER
MAX_LEDGER_BYTES = 64 * 1024
# history 有界：寫入至多保留最近 7 個日期；讀取至多容許 16 筆，超過視同損壞。
MAX_LEDGER_HISTORY_KEEP = 7
MAX_LEDGER_HISTORY_READ = 16


class InvalidLedgerError(OSError):
    """帳本存在但無法驗證用量。不可覆寫或繼續查詢。"""


class BudgetExhausted(Exception):
    """``record_attempt(budget=N)`` 於鎖內發現 used + 1 > budget；未寫入帳本。"""

    def __init__(self, used, budget):
        self.used = used
        self.budget = budget
        super().__init__(f'每日請求預算已用盡（used={used}, budget={budget}）')


class UnverifiableClockRollbackError(Exception):
    """本機時鐘回撥至無可驗證用量的歷史日期（today < date_local 且不在 history）；fail-closed 不寫入。"""

    def __init__(self, today_local, ledger_date):
        self.today_local = today_local
        self.ledger_date = ledger_date
        super().__init__(
            f'本機時鐘回撥至無可驗證用量的歷史日期（today={today_local}, ledger_date={ledger_date}）'
        )


def _normalize_path(path):
    """驗證並正規化帳本路徑：拒絕 bytes、空字串、NUL 或指向目錄名。"""
    raw = os.fspath(path)
    if not isinstance(raw, str):
        raise TypeError(f'path 必須為 str 或 PathLike[str]（型別 {type(raw).__name__}）')
    if not raw or '\x00' in raw or os.path.basename(raw) in ('', '.', '..'):
        raise ValueError('帳本路徑不可為空、含 NUL 或指向目錄名')
    return raw


def _validate_now_ts(value):
    """驗證時間戳必須為有限數字（非 bool），否則 ValueError。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'now_ts 必須為有限數字（型別 {type(value).__name__}）')
    try:
        updated_at = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('now_ts 必須為有限數字') from None
    if not math.isfinite(updated_at):
        raise ValueError('now_ts 必須為有限數字')
    return updated_at


def ledger_path_for_state_file(state_file):
    """與 STATE_FILE 同目錄的帳本路徑（STATE_FILE 每次呼叫時的當前目錄為準）。"""
    return os.path.join(state_util.state_directory(state_file), LEDGER_FILENAME)


def default_ledger_path():
    """本模組同目錄的預設帳本路徑（與 scraper.STATE_FILE 預設同目錄一致）。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), LEDGER_FILENAME)


def _validate_today(today):
    """注入用 today 字串把關：合法 YYYY-MM-DD 才接受，否則 ValueError。"""
    if not isinstance(today, str):
        raise ValueError(f'today 必須為 YYYY-MM-DD 字串（型別 {type(today).__name__}）')
    try:
        parsed = datetime.strptime(today, '%Y-%m-%d')
    except ValueError:
        raise ValueError(f'today 必須為 YYYY-MM-DD（收到 {today[:32]!r}）') from None
    if f'{parsed.year:04d}-{parsed.month:02d}-{parsed.day:02d}' != today:
        raise ValueError(f'today 必須為 YYYY-MM-DD（收到 {today[:32]!r}）')
    return today


def local_today_str(now_ts=None):
    """今日本地日期字串（YYYY-MM-DD）：以 time.localtime() 為準（窗口定義）。"""
    if now_ts is None:
        tm = time.localtime()
    else:
        validated = _validate_now_ts(now_ts)
        try:
            tm = time.localtime(validated)
        except (OverflowError, OSError):
            raise ValueError('now_ts 超出平台本地時間可表示範圍') from None
    return f'{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}'


def _resolve_today(today):
    """今日日期字串：注入 today 優先，否則以 time.localtime() 本地日期為準。"""
    if today is not None:
        return _validate_today(today)
    return local_today_str()


def _warn(message):
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


def _read_ledger(path):
    """Only absence at the initial lookup permits a new ledger."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        # A missing data directory is not a fresh ledger.
        os.stat(os.path.dirname(path) or '.')
        return None
    if stat.S_ISDIR(info.st_mode):
        raise IsADirectoryError(errno.EISDIR, '帳本路徑為目錄', path)

    try:
        data = state_util._read_dict_strict(path, max_bytes=MAX_LEDGER_BYTES)
        if type(data.get('version')) is not int or data['version'] != LEDGER_SCHEMA_VERSION:
            raise ValueError
        if data.get('policy_required', True) is not True:
            raise ValueError
        date_local = _validate_today(data.get('date_local'))
        used = data.get('used')
        if type(used) is not int or not 0 <= used <= MAX_LEDGER_USED:
            raise ValueError
        history = data.setdefault('history', {})
        if not isinstance(history, dict) or len(history) > MAX_LEDGER_HISTORY_READ:
            raise ValueError
        for day, count in history.items():
            if (_validate_today(day) >= date_local or type(count) is not int
                    or not 0 <= count <= MAX_LEDGER_USED):
                raise ValueError
    except ValueError:
        # Never include parser errors, keys or paths in diagnostics.
        raise InvalidLedgerError('無法驗證請求預算帳本，請停機核對') from None
    return data


def _resolve_ledger_state(data, today_str):
    """Resolve usage for the local date without discarding newer history."""
    if data is None:
        return {'used': 0, 'date': today_str, 'latest_used': 0, 'history': {}, 'rollback': False}
    date_local = data['date_local']
    history = dict(data['history'])
    state = {'used': data['used'], 'date': date_local, 'latest_used': data['used'],
             'history': history, 'rollback': False}
    if date_local < today_str:
        state['used'] = 0
    elif date_local > today_str:
        if today_str in history:
            _warn(
                f"警告：請求預算帳本 date_local 為未來日期（{date_local} > 今日 {today_str}），"
                "偵測到本機時鐘回撥，依歷史紀錄沿用該日已用次數"
            )
            state['rollback'] = True
            state['used'] = history[today_str]
        else:
            _warn(
                f"警告：請求預算帳本偵測到時鐘回撥至無可驗證用量的歷史日期"
                f"（{today_str} < 帳本最新日 {date_local}），fail-closed 停止查詢以防重發額度"
            )
            raise UnverifiableClockRollbackError(today_str, date_local)
    return state


class PolicyConflict(Exception):
    """管理者送出的設定版本已過期。"""


def _validate_policy(policy, *, persisted):
    if policy.keys() != {'version', 'daily_limit', 'warning_percent', 'reserve_percent'}:
        raise ValueError('預算設定欄位錯誤')
    if (any(type(value) is not int for value in policy.values())
            or policy['version'] < (1 if persisted else 0)
            or policy['version'] > MAX_POLICY_VERSION
            or not 1 <= policy['daily_limit'] <= 100_000
            or not 1 <= policy['warning_percent'] <= 100
            or not 0 <= policy['reserve_percent'] <= 99):
        raise ValueError('預算設定必須為範圍內的整數')


def read_policy(path):
    """讀取帳本旁的預算設定。僅未標記 policy_required 且查無設定檔時採用版本 0。"""
    path = _normalize_path(path)
    return _read_policy(path, _read_ledger(path))


def _read_policy(path, data):
    target = path + '.policy.json'
    try:
        os.lstat(target)
    except FileNotFoundError:
        if data and data.get('policy_required'):
            raise OSError('帳本所需的請求預算設定遺失，請停機核對') from None
        os.stat(os.path.dirname(target) or '.')
        return dict(version=0, daily_limit=DAILY_REQUEST_BUDGET,
                    warning_percent=80, reserve_percent=10)
    if data is None:
        raise OSError('請求預算設定所需的帳本遺失，請停機核對')
    if not data.get('policy_required'):
        raise OSError('請求預算設定與未標記的帳本不相符，請停機核對')
    try:
        policy = state_util._read_dict_strict(target, max_bytes=MAX_LEDGER_BYTES)
        _validate_policy(policy, persisted=True)
    except ValueError:
        raise OSError('無法驗證請求預算設定，請停機核對') from None
    return policy


def read_budget_snapshot(path):
    """同一把鎖內取得今日用量及其適用的設定。"""
    path = _normalize_path(path)
    if state_util.fcntl is None:
        raise OSError('無法鎖定帳本以核對用量與設定')
    with state_util.state_lock(path):
        data = _read_ledger(path)
        policy = _read_policy(path, data)
        return _resolve_ledger_state(data, local_today_str())['used'], policy


def repair_first_policy_offline(path, *, daily_limit, warning_percent, reserve_percent,
                                confirmed_first_write):
    """僅限停機並確認首次設定中斷後使用。無法自動區分既有設定遺失。"""
    path = _normalize_path(path)
    if confirmed_first_write is not True:
        raise ValueError('須先確認首次設定中斷，詳見 docs/recovery.md')
    policy = dict(version=1, daily_limit=daily_limit, warning_percent=warning_percent,
                  reserve_percent=reserve_percent)
    _validate_policy(policy, persisted=True)
    if state_util.fcntl is None:
        raise OSError('缺少檔案鎖，無法修復預算設定')
    with state_util.state_lock(path):
        data = _read_ledger(path)
        if not data or not data.get('policy_required'):
            raise OSError('缺少已標記的帳本，無法修復預算設定')
        target = path + '.policy.json'
        try:
            os.lstat(target)
        except FileNotFoundError:
            state_util.atomic_write_json(target, policy, indent=1, require_dir_sync=True)
        else:
            raise FileExistsError('設定檔已存在，請先核對')
        return _read_policy(path, data)


def update_policy(path, *, version, daily_limit, warning_percent, reserve_percent):
    """與記帳共用鎖，版本相符才標記帳本並原子替換設定，保留既有用量。"""
    path = _normalize_path(path)
    policy = dict(version=version, daily_limit=daily_limit,
                  warning_percent=warning_percent, reserve_percent=reserve_percent)
    _validate_policy(policy, persisted=False)
    if state_util.fcntl is None:
        raise OSError('缺少檔案鎖，無法更新預算設定')
    with state_util.state_lock(path):
        data = _read_ledger(path)
        if version != _read_policy(path, data)['version']:
            raise PolicyConflict('請求預算設定版本已變更')
        if version == MAX_POLICY_VERSION:
            raise ValueError('預算設定版本已達上限')
        # 先標記帳本，避免設定遺失時靜默恢復預設額度。
        if data is None or not data.get('policy_required'):
            now = _validate_now_ts(time.time())
            if data is None:
                data = dict(date_local=local_today_str(now), used=0)
            # As in record_attempt, omit ignored fields so adding the marker
            # cannot push a valid legacy ledger over MAX_LEDGER_BYTES.
            data = dict(version=LEDGER_SCHEMA_VERSION, date_local=data['date_local'],
                        used=data['used'], history=data.get('history', {}),
                        updated_at=now, policy_required=True)
            state_util.atomic_write_json(path, data, indent=1, require_dir_sync=os.name == 'posix')
        policy['version'] += 1
        state_util.atomic_write_json(path + '.policy.json', policy, indent=1,
                                     require_dir_sync=os.name == 'posix')
    return policy


def general_limit(policy):
    """保留筆數無條件捨去，通知補查可使用全部剩餘額度。"""
    total = policy['daily_limit']
    return total - total * policy['reserve_percent'] // 100


def _effective_limit(budget, holdback, policy=None):
    if isinstance(budget, str):
        budget = general_limit(policy) if budget == 'general' else policy['daily_limit']
    return max(0, budget - holdback)


def _validate_budget(budget, holdback):
    if type(holdback) is not int or holdback < 0:
        raise ValueError('holdback 必須為非負整數')
    if isinstance(budget, str) and budget in ('general', 'notification'):
        return
    if (isinstance(budget, bool) or not isinstance(budget, int)
            or budget < 0 or budget > MAX_LEDGER_USED):
        raise ValueError(
            f'budget 必須為 0..{MAX_LEDGER_USED} 的 int（型別 {type(budget).__name__}）'
        )


def read_used(path, *, today=None):
    """回傳今日 effective used（缺檔為 0，既有帳本異常及無歷史回撥上拋）。"""
    path = _normalize_path(path)
    today_str = _resolve_today(today)
    data = _read_ledger(path)
    _read_policy(path, data)
    return _resolve_ledger_state(data, today_str)['used']


def check_planned(path, planned, *, today=None, budget=DAILY_REQUEST_BUDGET, holdback=0):
    """單次讀帳預檢：回傳 (effective_used, fits)，fits 為 used + planned <= budget。"""
    path = _normalize_path(path)
    if isinstance(planned, bool) or not isinstance(planned, int) or planned < 0:
        raise ValueError(f'planned 必須為非負 int（型別 {type(planned).__name__}）')
    _validate_budget(budget, holdback)
    if isinstance(budget, str):
        with state_util.state_lock(path):
            data = _read_ledger(path)
            limit = _effective_limit(budget, holdback, _read_policy(path, data))
            used = _resolve_ledger_state(data, _resolve_today(today))['used']
            return used, used + planned <= limit
    limit = _effective_limit(budget, holdback)
    used = read_used(path, today=today)
    return used, used + planned <= limit


def planned_fits_budget(path, planned, *, today=None, budget=DAILY_REQUEST_BUDGET, holdback=0):
    """預檢：effective_used + planned <= budget 才回 True（整輪拒絕語意由呼叫端執行）。"""
    return check_planned(path, planned, today=today, budget=budget, holdback=holdback)[1]


def record_attempt(path, *, today=None, now_ts=None, budget=None, holdback=0):
    """在帳本鎖內累計一次實際嘗試並原子寫回（POSIX 0600），回傳新的 effective used。

    在具可靠 ``fcntl`` flock 之 Unix 環境，鎖內單次取樣時鐘並重讀帳本以最新
    內容累計（沿用 state_util.state_lock 的 flock 模式），兩行程同時 record
    不遺失（無 fcntl 時退化為 no-op，僅原子 replace 防 torn write、不防並發
    遺失更新，見模組 docstring）。I/O 錯誤會上拋。若替換後目錄同步失敗，新用量可能已可見，
    呼叫端不得送出請求或退回該筆用量。損壞帳本與無可驗證歷史之時鐘
    回撥（``UnverifiableClockRollbackError``）直接上拋且不寫入；可驗證回撥
    維持單調最大日期 ``date_local`` 不倒退；used 上限鉗制於 MAX_LEDGER_USED。

    ``budget`` 指定 general、notification 或 0..MAX_LEDGER_USED 之 int 時為閘門：鎖內 effective used + 1
    > budget 即拋 ``BudgetExhausted`` 且不寫入；None 則僅記帳。近期各日用量存於
    ``history``（寫入至多保留 7 筆，見模組 docstring），回撥期間僅遞增
    ``history[today]``。
    """
    path = _normalize_path(path)
    if budget is not None:
        _validate_budget(budget, holdback)
    elif type(holdback) is not int or holdback != 0:
        raise ValueError('未指定 budget 時 holdback 必須為 0')
    validated_today = _validate_today(today) if today is not None else None
    validated_now_ts = _validate_now_ts(now_ts) if now_ts is not None else None
    with state_util.state_lock(path):
        data = _read_ledger(path)
        policy = _read_policy(path, data)
        if budget is not None:
            budget = _effective_limit(budget, holdback, policy)
        if validated_now_ts is None:
            sampled_ts = _validate_now_ts(time.time())
            updated_at = sampled_ts
        else:
            sampled_ts = None
            updated_at = validated_now_ts
        if validated_today is not None:
            today_str = validated_today
        elif sampled_ts is not None:
            today_str = local_today_str(sampled_ts)
        else:
            today_str = local_today_str()
        state = _resolve_ledger_state(data, today_str)
        base_used = state['used']
        if budget is not None and base_used + 1 > budget:
            raise BudgetExhausted(base_used, budget)
        new_used = min(base_used + 1, MAX_LEDGER_USED)
        history = state['history']
        if state['rollback']:
            history[today_str] = new_used
            stored_date = state['date']
            stored_used = state['latest_used']
        else:
            if state['date'] < today_str:
                history[state['date']] = state['latest_used']
            stored_date = today_str
            stored_used = new_used
        keep_list = sorted(history, reverse=True)[:MAX_LEDGER_HISTORY_KEEP]
        if state['rollback'] and today_str not in keep_list:
            keep_list[-1] = today_str
        history = {k: history[k] for k in sorted(keep_list)}
        payload = {
            'version': LEDGER_SCHEMA_VERSION,
            'date_local': stored_date,
            'used': stored_used,
            'updated_at': updated_at,
        }
        if policy['version']:
            payload['policy_required'] = True
        if history:
            payload['history'] = history
        state_util.atomic_write_json(path, payload, indent=1, require_dir_sync=os.name == 'posix')
        return new_used
