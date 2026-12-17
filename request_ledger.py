# -*- coding: utf-8 -*-
"""滾動每日請求預算帳本（#6，決策 D3）：自然日窗口、每日 800 次實際嘗試上限。

本模組只用標準函式庫（與本機 ``state_util`` 共用 flock 鎖模式與原子寫入），
import 時零副作用（不讀寫任何檔案、不印訊息）。

帳本檔案慣例：
- 檔名 ``.request_ledger.json``，與 ``scraper.STATE_FILE`` 同目錄
  （``ledger_path_for_state_file``）；模組預設路徑為本檔同目錄
  （``default_ledger_path``）。手動執行與排程子行程經 scraper 共用同一帳本
  （兩者須在相同系統／環境時區 ``TZ`` 下執行，方對應同一自然日窗口）。
- 權限 0600（經 ``state_util.atomic_write_json`` 的 mkstemp + replace，出生及
  目前權限皆 0600；**僅 POSIX 保證**，原生 Windows 無 POSIX mode／
  ``os.fchmod``，權限由父目錄 ACL 決定）。手動重置方式為**先停止所有執行中
  的爬蟲與排程器實例**後再刪除該檔，且**保留旁邊的 ``.lock``／``.run.lock``
  鎖檔勿刪**（或等待跨日自動重置）。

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
      不重置亦不重發新額度），須修正系統時鐘，或停機刪除帳本（保留
      ``.lock``）後重試。
  - 手動與排程共用帳本時並須維持相同時區（``TZ``）前提。

讀取嚴格性（擇一並測）：
- 核心欄位（``version`` 必須為 int 1、``date_local`` 必須為合法 YYYY-MM-DD、
  ``used`` 必須為非 bool 的非負 int 且 ≤ ``MAX_LEDGER_USED``（1,000,000，
  寬鬆量級：每日上限 800、競態下僅可能略超，單日不可能達此量級且每日
  重置，超過必為損壞／手改巨值））任一不符、根物件非 dict、JSON 損壞、
  已確認之帳本讀取防線不符（symlink／FIFO 等非一般檔案、>64KiB）：
  視同當日 used=0 並印一行警告至 stderr；下一次 ``record_attempt`` 以合法
  schema 覆寫自癒。取捨：損壞期間先前已用次數遺失（每日額度可能因此多放
  一輪），換取不因單檔損壞永久停擺至人工刪檔；本帳本是本機禮貌性節流而非
  安全邊界，故採自癒而非 fail-closed 拒絕整輪。缺檔（首次執行）視同 0 且
  不警告。額外欄位忽略（前向相容）；``updated_at`` 僅資訊欄位，缺失或型別
  錯誤不視為損壞、不重置 used。
- 自癒僅限「已確認檔案型別」：symlink 類 errno（ELOOP 等）須以 ``os.lstat`` 確認
  最後一段為 symlink；``ENXIO``／``EOPNOTSUPP`` 須以 ``os.lstat`` 確認非一般檔案
  且非目錄（FIFO／socket／裝置）才自癒；lstat 失敗或實為一般檔案／目錄則原錯誤
  上拋（不視同 0、不覆寫）。
- 未確認為損壞之暫態／OS／權限／目錄／無效路徑錯誤（``PermissionError``、
  ``EIO``、``EMFILE``、``IsADirectoryError``，以及空字串／含 NUL／指向
  目錄名或尾端分隔符等無效路徑）：絕不視同 0 次或覆寫原帳本，讀取與記帳
  皆直接上拋，由呼叫端 fail-closed（scraper 回 exit 7、零查詢或停止後續查詢）。

預檢與記帳語意：
- ``planned_fits_budget(path, planned)``：``effective_used + planned <= 800``
  才回 True；``planned`` 必須為非 bool 的非負 int，否則 ``ValueError``。
  此預檢不持鎖（原子 replace 保證讀者只見完整新舊檔），兩行程可能同時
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
- 閘門式記帳：``record_attempt(path, budget=N)``（N 為 0..``MAX_LEDGER_USED``
  之非 bool int，否則 ``ValueError``）在鎖內以取樣當下的 effective used
  計算，若 ``used + 1 > N`` 即拋 ``BudgetExhausted``（帶 ``used``／``budget``，
  訊息不含路徑）且**不寫入**，用以涵蓋預檢日期與記帳日期不一致（跨午夜／
  時鐘變動／回撥日已滿）。``budget=None``（預設）維持不設閘門的舊行為；
  I/O 錯誤仍以 ``OSError`` 上拋。
"""

import errno
import json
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
    'BudgetExhausted',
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
# used 合理上限（寬鬆量級）：每日上限僅 800、競態下僅可能略超，跨日即重置，
# 單日實際嘗試不可能達 1,000,000；超過視同損壞（警告＋自癒），避免手改巨值
# （如 10**30）被保守保留而永久拒絕整輪。
MAX_LEDGER_USED = 1_000_000
# 帳本讀取大小上限：合法帳本僅百餘位元組，64KiB 已寬鬆；超限視同損壞，
# 不讀入內容（警告亦不回顯內容）。
MAX_LEDGER_BYTES = 64 * 1024
# history 有界：寫入至多保留最近 7 個日期；讀取至多容許 16 筆，超過視同損壞。
MAX_LEDGER_HISTORY_KEEP = 7
MAX_LEDGER_HISTORY_READ = 16

_SYMLINK_ERRNOS = frozenset(
    e for e in (errno.ELOOP, getattr(errno, 'EMLINK', None), getattr(errno, 'EFTYPE', None))
    if e is not None
)
_NON_REGULAR_OPEN_ERRNOS = frozenset(
    e for e in (getattr(errno, 'ENXIO', None), getattr(errno, 'EOPNOTSUPP', None))
    if e is not None
)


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
    return os.path.join(os.path.dirname(os.path.abspath(os.fspath(state_file))), LEDGER_FILENAME)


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


def _parse_ledger(raw_text):
    """解析帳本原文：回傳 (data 或 None, corrupt_reason 或 None)。

    核心欄位嚴格把關；updated_at 不把關（僅資訊欄位，見模組 docstring）。
    """
    try:
        data = json.loads(raw_text)
    except Exception:
        return None, 'JSON 損壞'
    if not isinstance(data, dict):
        return None, '根物件非 dict'
    version = data.get('version')
    if isinstance(version, bool) or not isinstance(version, int) or version != LEDGER_SCHEMA_VERSION:
        return None, '未知或不符的 schema version'
    date_local = data.get('date_local')
    try:
        _validate_today(date_local)
    except Exception:
        return None, 'date_local 不合法'
    used = data.get('used')
    if isinstance(used, bool) or not isinstance(used, int) or used < 0:
        return None, 'used 不合法'
    if used > MAX_LEDGER_USED:
        return None, 'used 超過合理上限'
    if 'history' not in data:
        data['history'] = {}
        return data, None
    history = data['history']
    if not isinstance(history, dict) or len(history) > MAX_LEDGER_HISTORY_READ:
        return None, 'history 不合法'
    for key, value in history.items():
        try:
            _validate_today(key)
        except Exception:
            return None, 'history 日期不合法'
        if key >= date_local:
            return None, 'history 日期不合法'
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 0 or value > MAX_LEDGER_USED:
            return None, 'history 用量不合法'
    return data, None


def _read_raw(path):
    """讀帳本原文（bytes）：缺檔回 (None, None)；可自癒非一般檔／超限回 (None, reason)。

    讀取防線（僅本函式）：以 O_NOFOLLOW（平台無此旗標時 getattr 降級為 0）開啟，
    遇到 symlink errnos（``_SYMLINK_ERRNOS``）須先以 ``os.lstat`` 確認最後一段
    為符號連結（``stat.S_ISLNK``），遇到 ``ENXIO``／``EOPNOTSUPP``
    （``_NON_REGULAR_OPEN_ERRNOS``）須先以 ``os.lstat`` 確認既非一般檔案亦非目錄
    （``not stat.S_ISREG and not stat.S_ISDIR``）才視同可自癒異常；若 ``os.lstat``
    失敗或未確認為上述型別，原 ``OSError`` 直接上拋（不視同 0、不覆寫）。
    目錄（IsADirectoryError / S_ISDIR）與其餘 OSError（權限不足、EIO、EMFILE 等）
    直接上拋，不可吞成 0 次或由 record 覆寫。併以 O_NONBLOCK 開啟避免對 FIFO 的
    阻塞 open，再以 fstat 確認一般檔案且大小 ≤ MAX_LEDGER_BYTES，超限或非一般
    檔案不讀入內容、直接視同異常（警告不回顯內容）。讀後再以實際讀回長度複驗
    大小上限，防 fstat 後檔案增長。
    """
    flags = (os.O_RDONLY
             | getattr(os, 'O_NOFOLLOW', 0)
             | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_BINARY', 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, None
    except IsADirectoryError:
        raise
    except OSError as e:
        if e.errno in _SYMLINK_ERRNOS or e.errno in _NON_REGULAR_OPEN_ERRNOS:
            # 僅在已確認檔案型別時自癒；無法確認則原樣上拋（不視同 0、不覆寫）。
            try:
                mode = os.lstat(path).st_mode
            except OSError:
                raise e from None
            if e.errno in _SYMLINK_ERRNOS:
                if stat.S_ISLNK(mode):
                    return None, '符號連結'
            elif not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
                return None, '非一般檔案'
        raise
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, '帳本路徑為目錄', path)
        if not stat.S_ISREG(st.st_mode):
            return None, '非一般檔案'
        if st.st_size > MAX_LEDGER_BYTES:
            return None, '超過大小上限'
        with os.fdopen(fd, 'rb') as f:
            fd = None  # fd 已由 with 接管，finally 不再關閉
            data = f.read(MAX_LEDGER_BYTES + 1)
        if len(data) > MAX_LEDGER_BYTES:
            return None, '超過大小上限'
        return data, None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _load_ledger_state(path, today_str, *, for_record=False):
    """讀取並依日期窗口換算狀態 dict；無可驗證歷史之時鐘回撥拋出 UnverifiableClockRollbackError。

    鍵：``used``（今日 effective used）、``date``（帳本最新日 date_local；損壞／
    缺檔為 today）、``latest_used``（最新日 used）、``history``（dict 副本）、
    ``rollback``（today < date_local 且 today 在 history 中）。
    """
    raw, read_corrupt_reason = _read_raw(path)
    suffix = '起計並自癒覆寫' if for_record else '（下次 record 將自癒）'
    fresh = {'used': 0, 'date': today_str, 'latest_used': 0, 'history': {}, 'rollback': False}
    if raw is None:
        if read_corrupt_reason is not None:
            _warn(f"警告：請求預算帳本 {os.path.basename(path)} 異常（{read_corrupt_reason}），"
                  f"視同當日已用 0 次{suffix}")
        return fresh
    data, parse_corrupt_reason = _parse_ledger(raw)
    if data is None:
        _warn(f"警告：請求預算帳本 {os.path.basename(path)} 損壞（{parse_corrupt_reason}），"
              f"視同當日已用 0 次{suffix}")
        return fresh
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


def _validate_budget(budget):
    """驗證 budget 必須為 0..MAX_LEDGER_USED 的 int（非 bool），否則 ValueError。"""
    if (isinstance(budget, bool) or not isinstance(budget, int)
            or budget < 0 or budget > MAX_LEDGER_USED):
        raise ValueError(
            f'budget 必須為 0..{MAX_LEDGER_USED} 的 int（型別 {type(budget).__name__}）'
        )


def read_used(path, *, today=None):
    """回傳今日 effective used（缺檔 0 不警告；損壞／未知 schema 0 並警告；I/O／權限／目錄錯及無歷史回撥上拋）。"""
    path = _normalize_path(path)
    today_str = _resolve_today(today)
    return _load_ledger_state(path, today_str, for_record=False)['used']


def check_planned(path, planned, *, today=None, budget=DAILY_REQUEST_BUDGET):
    """單次讀帳預檢：回傳 (effective_used, fits)，fits 為 used + planned <= budget。"""
    path = _normalize_path(path)
    if isinstance(planned, bool) or not isinstance(planned, int) or planned < 0:
        raise ValueError(f'planned 必須為非負 int（型別 {type(planned).__name__}）')
    _validate_budget(budget)
    used = read_used(path, today=today)
    return used, used + planned <= budget


def planned_fits_budget(path, planned, *, today=None, budget=DAILY_REQUEST_BUDGET):
    """預檢：effective_used + planned <= budget 才回 True（整輪拒絕語意由呼叫端執行）。"""
    return check_planned(path, planned, today=today, budget=budget)[1]


def record_attempt(path, *, today=None, now_ts=None, budget=None):
    """在帳本鎖內累計一次實際嘗試並原子寫回（POSIX 0600），回傳新的 effective used。

    在具可靠 ``fcntl`` flock 之 Unix 環境，鎖內單次取樣時鐘並重讀帳本以最新
    內容累計（沿用 state_util.state_lock 的 flock 模式），兩行程同時 record
    不遺失（無 fcntl 時退化為 no-op，僅原子 replace 防 torn write、不防並發
    遺失更新，見模組 docstring）。已確認損壞帳本在鎖內視同當日 0 起計並以合法
    schema 覆寫自癒；暫態 I/O／權限／目錄／無效路徑錯與無可驗證歷史之時鐘
    回撥（``UnverifiableClockRollbackError``）直接上拋且不寫入；可驗證回撥
    維持單調最大日期 ``date_local`` 不倒退；used 上限鉗制於 MAX_LEDGER_USED。

    ``budget`` 為 0..MAX_LEDGER_USED 之 int 時為閘門：鎖內 effective used + 1
    > budget 即拋 ``BudgetExhausted`` 且不寫入；None 則僅記帳。近期各日用量存於
    ``history``（寫入至多保留 7 筆，見模組 docstring），回撥期間僅遞增
    ``history[today]``。
    """
    path = _normalize_path(path)
    if budget is not None:
        _validate_budget(budget)
    validated_today = _validate_today(today) if today is not None else None
    validated_now_ts = _validate_now_ts(now_ts) if now_ts is not None else None
    with state_util.state_lock(path):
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
        state = _load_ledger_state(path, today_str, for_record=True)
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
        if history:
            payload['history'] = history
        state_util.atomic_write_json(path, payload, indent=1)
        return new_used
