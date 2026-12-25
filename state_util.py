# -*- coding: utf-8 -*-
"""共用狀態檔讀寫基礎：跨行程鎖 + 原子寫入（scraper.py 與 run_schedule.py 共用）。

本模組刻意獨立成檔且只用標準函式庫（不 import config／scraper／
run_schedule），與 sanitize_util 相同的理由：scheduler 必須能在 config
損毀時獨立運作、發出失敗通知。

設計：
- state_lock(path)：以 ``<path>.lock`` 檔的 flock(LOCK_EX) 做行程間互斥，
  讓「讀-改-寫」成為一體、避免兩個行程各持舊快照互相覆蓋。鎖檔寫完不
  刪除（刪除會與等待者競爭而破壞鎖正確性）；它由 .gitignore 忽略。
  fcntl 不可用（非 Unix 平台）時退化為無鎖 no-op（目標平台皆為 Unix）。
- atomic_write_json(path, data)：以 tempfile.mkstemp 在同目錄建立隨機
  臨時檔（O_EXCL、0600），寫入後 flush + fsync、close，再 os.replace
  原子換名。臨時名不可預測，故預先植入 ``<path>.tmp`` 的 symlink 無法
  被跟隨截斷（舊寫法的 F7 攻擊）；0600 由 mkstemp 保證、replace 後保留。
- update_state(path, mutator)：在鎖內重讀目前狀態（預設沿用舊容錯：缺檔／
  損毀／非 dict 視為 {}；scraper 以 fail_on_io_error=True 時，僅缺檔視為 {}，
  現存檔案不可讀、JSON 損毀或根物件非 dict 皆上拋）、讓 mutator（收 dict 副本、必須回傳
  完整的新 dict，不得回傳 None）依最新內容計算新狀態，最後原子寫回並
  回傳新狀態。因為在鎖內才讀，mutator 永遠看到最新資料，舊快照蓋掉
  新資料的競態（C5）不再發生。
- update_state_strict(path, mutator)：維護操作專用的嚴格版讀-改-寫。與
  update_state 相同走鎖內重讀 + 原子寫回，但讀取不吞錯：缺檔／壞 JSON／
  非 dict 根一律拋例外且不寫入，並驗證 mutator 回傳值必須為 dict。
  JSON 語意亦嚴格：拒絕非標準常數（NaN／Infinity）、重複鍵、非有限
  數值（含 1e400 溢位）、非字串鍵與過深巢狀（讀取期由 json hooks +
  深度掃描攔截、寫入期由 _validate_strict_json_value 驗證 mutator
  結果），任一不符皆 raise ValueError 且不寫入。供人工停機維護
  （如刪單一去重鍵）使用，避免讀取失敗被誤寫成空狀態；一般運行時
  路徑使用 update_state，scraper 以 fail_on_io_error=True 防止安全狀態讀取
  不完整時被誤當空物件覆寫；scheduler 的獨立通知時間戳沿用預設舊式自癒。
- backup_state(path)：在同目錄以 mkstemp（O_EXCL、隨機後綴）建立不覆寫
  任何既有檔的備份，回傳備份路徑。複製原始位元組（不驗 JSON 語意），
  出生即 0600；任一步失敗即清掉半成品並上拋（目錄 fsync 除外）。不自動清理舊備份。
- try_acquire_lock(path)：singleton 用非阻塞鎖（``<path>.run.lock``，
  LOCK_EX|LOCK_NB）。搶到回傳 fd（呼叫端須持有 fd 存活於行程期間，
  關閉／釋放即解鎖），被搶走回傳 None。

讀取端（load_state／load_alert_ts）不加鎖：atomic replace 保證讀者
只會看到完整的新檔或舊檔，不會讀到寫一半的內容。
"""

import errno
import json
from decimal import Decimal, InvalidOperation
import math
import os
import stat
from pathlib import Path
import tempfile
import time
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # 非 Unix 平台無 fcntl：鎖退化為 no-op（目標平台皆為 Unix）
    fcntl = None

__all__ = ['state_lock', 'atomic_write_json', 'update_state', 'update_state_strict',
           'backup_state', 'try_acquire_lock', 'try_acquire_state_lock', 'release_pending']

# strict 入口可接受的最大巢狀深度（合法狀態檔深度僅個位數；超過即拒絕，
# 亦使循環參照的 mutator 結果必然觸頂被拒，不會無限掃描）
_STRICT_MAX_DEPTH = 100


@contextmanager
def state_lock(path):
    """取得 ``<path>.lock`` 的獨占 flock，離開區塊時解鎖並關閉。

    在具 ``O_NOFOLLOW`` 之平台上，鎖檔以 ``O_NOFOLLOW`` 開啟：預植 symlink 的
    鎖檔會以 ELOOP 的 OSError fail-closed，不跟隨 symlink 進而鎖定其目標檔；
    在不具 ``O_NOFOLLOW`` 之平台上則無此保證。
    開啟鎖檔失敗時 OSError 直接往上拋（呼叫端自行決定吞或警告）。
    fcntl 不可用時仍建立鎖檔但不實際上鎖。
    """
    lock_path = os.fspath(path) + '.lock'
    fd = os.open(lock_path,
                 os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def state_directory(path):
    """Keep symlink/.. traversal consistent with the OS when locating sibling files."""
    parent = os.path.dirname(os.fspath(path)) or '.'
    if '..' in Path(parent).parts:
        # abspath and mkstemp would otherwise collapse .. before following links.
        return os.path.realpath(parent, strict=True)
    return os.path.abspath(parent)


def atomic_write_json(path, data, *, indent=None, require_dir_sync=False):
    """把 data 以 JSON 原子寫入 path，並保證目的檔權限為 0600。

    在目的檔同目錄用 mkstemp 建立隨機臨時檔（O_EXCL 建立、0600，
    symlink 攻擊無法預測／跟隨此路徑），flush + fsync 後 os.replace。
    任一例外都清掉臨時檔並重新拋出（呼叫端決定吞或警告）。indent 預設
    None（不縮排；scraper 保留舊有 indent=1 格式）。require_dir_sync=True 時，
    目錄同步失敗也會拋錯，此時新檔已發布但持久性未確認。
    """
    path = os.fspath(path)
    directory = state_directory(path)
    fd, tmp_path = tempfile.mkstemp(
        dir=directory, prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            fd = None  # fdopen 成功：fd 已由 with 接管，except 不再自行關閉
            json.dump(data, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        # 目錄 fsync：讓 rename 本身（目錄項變更）在崩潰後仍存活
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            if require_dir_sync:
                raise
    except BaseException:
        if fd is not None:  # fdopen 本身失敗：fd 尚未接管，先關閉避免洩漏
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _open_regular_state_file(path):
    """Open a state path without following symlinks or blocking on special files."""
    path = os.fspath(path)
    path_stat = os.lstat(path)
    if not stat.S_ISREG(path_stat.st_mode):
        raise ValueError('狀態檔路徑必須是一般檔案')

    nofollow = getattr(os, 'O_NOFOLLOW', 0)
    flags = (os.O_RDONLY
             | nofollow
             | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_CLOEXEC', 0)
             | getattr(os, 'O_BINARY', 0))
    fd = os.open(path, flags)
    try:
        opened_stat = os.fstat(fd)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise ValueError('狀態檔路徑必須是一般檔案')
        if not nofollow:
            # Retain symlink protection on platforms without O_NOFOLLOW: compare the
            # opened inode with the path entry after opening, and reject any link/race.
            current_stat = os.lstat(path)
            if (not stat.S_ISREG(current_stat.st_mode)
                    or (current_stat.st_dev, current_stat.st_ino)
                    != (opened_stat.st_dev, opened_stat.st_ino)):
                raise ValueError('狀態檔路徑無法安全驗證')
        stream = os.fdopen(fd, 'r', encoding='utf-8')
        fd = None
        return stream
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_dict(path, *, fail_on_io_error=False):
    """缺檔／壞內容依模式回 {}；嚴格模式拒絕現存檔案的讀取或驗證錯誤。"""
    try:
        stream = (_open_regular_state_file(path) if fail_on_io_error
                  else open(path, 'r', encoding='utf-8'))
        with stream as f:
            if fail_on_io_error:
                data = json.load(f, object_pairs_hook=_object_pairs_no_duplicates)
            else:
                data = json.load(f)
        if isinstance(data, dict):
            return data
        if fail_on_io_error:
            raise ValueError(f'狀態檔根物件必須為 JSON 物件（型別 {type(data).__name__}）')
        return {}
    except OSError as exc:
        if not fail_on_io_error:
            return {}
        if exc.errno == errno.ENOENT:
            try:
                os.lstat(path)
            except FileNotFoundError:
                return {}
            except OSError:
                raise
            raise ValueError('狀態檔路徑存在但無法讀取') from None
        if fail_on_io_error:
            raise
        return {}
    except Exception:
        if fail_on_io_error:
            raise
        return {}


def _validate_strict_json_value(value, *, allow_decimal=False):
    """深度掃描驗證值層級可無損 round-trip 為標準 JSON（strict 寫前／讀後共用；str/int/dict 子類別 reload 後為原生型別，屬維護 mutator 同行程信任域）。

    迭代式 stack（不遞迴，深度炸彈由 _STRICT_MAX_DEPTH 觸頂拒絕）：
    dict 鍵必須為 str、float 必須有限、僅允許 dict／list／str／int／
    bool／float／None 等 JSON-native 型別（tuple 等 dump 後型別會變者
    一律拒絕）。任何不符 raise ValueError（訊息只報型別名/截斷字面，
    不回顯完整原值）。循環參照靠深度遞增必然觸頂。
    """
    stack = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > _STRICT_MAX_DEPTH:
            raise ValueError('巢狀層級過深，拒絕修改（未寫入）')
        if isinstance(current, dict):
            for k, sub in current.items():
                if not isinstance(k, str):
                    raise ValueError(f'鍵必須為字串（型別 {type(k).__name__}），拒絕修改（未寫入）')
                stack.append((sub, depth + 1))
        elif isinstance(current, list):
            stack.extend((item, depth + 1) for item in current)
        elif allow_decimal and isinstance(current, Decimal) and current.is_finite():
            pass
        elif isinstance(current, float):
            if not math.isfinite(current):
                raise ValueError('非有限數值，拒絕修改（未寫入）')
        elif current is None or isinstance(current, (str, int, bool)):
            pass
        else:
            raise ValueError(f'非 JSON 型別（{type(current).__name__}），拒絕修改（未寫入）')


def _reject_json_constant(value):
    """parse_constant hook：NaN／Infinity／-Infinity 字面一律拒絕（標準 JSON 無此常數）。"""
    raise ValueError(f'非標準 JSON 常數（{value}），拒絕修改')


def _parse_finite_float(text):
    """parse_float hook：字面值轉 float 後須有限（攔截 1e400 等溢位為 inf 者）。"""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f'數值溢位為非有限值（{text[:32]}），拒絕修改')
    return value


def _object_pairs_no_duplicates(pairs):
    """object_pairs_hook：JSON 物件任一層含重複鍵即拒絕（解析後塌縮不可逆，須在解析期攔截）。"""
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f'JSON 物件含重複鍵（{k[:50]!r}），拒絕修改')
        obj[k] = v
    return obj


def _parse_exact_decimal(text):
    _parse_finite_float(text)  # Preserve the strict reader’s overflow rejection.
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("invalid decimal") from exc


def _read_dict_strict(path, *, exact_decimal=False, max_bytes=None):
    """嚴格讀回 JSON dict（維護用）：任何讀取失敗都不吞錯，語意亦嚴格。

    缺檔的 FileNotFoundError、壞 JSON 的 json.JSONDecodeError、壞 UTF-8 的
    UnicodeDecodeError 皆照常上拋；根物件非 dict 時 raise ValueError。
    另拒絕非標準常數（NaN／Infinity）、重複鍵（任一巢狀層級，含同值
    重複）與非有限數值（1e400 溢位），並以 _validate_strict_json_value
    攔截過深巢狀（解析期 RecursionError 亦轉譯為 ValueError）。
    與 _read_dict（容錯版）語意相反，exact_decimal 僅供唯讀匯入保留小數精度。
    """
    with _open_regular_state_file(path) as f:
        try:
            if max_bytes is not None:
                if type(max_bytes) is not int or max_bytes < 0 or os.fstat(f.fileno()).st_size > max_bytes:
                    raise ValueError('狀態檔大小超過限制')
                raw = f.buffer.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError('狀態檔大小超過限制')
                source = raw.decode('utf-8')
            else:
                source = f.read()
            data = json.loads(source, object_pairs_hook=_object_pairs_no_duplicates,
                             parse_constant=_reject_json_constant,
                             parse_float=_parse_exact_decimal if exact_decimal else _parse_finite_float)
        except RecursionError:
            raise ValueError('巢狀層級過深，拒絕修改') from None
    if not isinstance(data, dict):
        raise ValueError(f'狀態檔根物件必須為 JSON 物件（型別 {type(data).__name__}）: {path}')
    _validate_strict_json_value(data, allow_decimal=exact_decimal)
    return data


def update_state(path, mutator, *, indent=None, fail_on_io_error=False):
    """在行程間鎖內讀-改-寫狀態檔，回傳寫入的新 dict。

    mutator 收到目前狀態的 dict 副本，必須回傳完整的新 dict（不可
    回傳 None；回傳 None 會寫出 JSON null）。因在鎖內重讀，mutator
    永遠看到最新內容，不會以舊快照覆蓋他人在等待期間寫入的值。
    寫入失敗／開鎖失敗的例外往上拋；預設保留舊式容錯，將讀取失敗／壞 JSON／
    非 dict 根視為空狀態。fail_on_io_error=True 時只有真正缺檔可初始化為空；
    現存狀態的讀取或驗證錯誤均上拋、不執行 mutator 或寫入。
    此模式和 update_state_strict 在 POSIX 上要求目錄同步，失敗時新檔可能已發布。
    """
    with state_lock(path):
        current = _read_dict(path, fail_on_io_error=fail_on_io_error)
        new = mutator(dict(current))
        atomic_write_json(path, new, indent=indent,
                          require_dir_sync=fail_on_io_error and os.name == 'posix')
        return new


def update_state_strict(path, mutator, *, indent=None):
    """嚴格版在鎖內讀-改-寫狀態檔，回傳寫入的新 dict（維護操作專用）。

    與 update_state 的差異：讀取走 _read_dict_strict——缺檔／壞 JSON／
    非 dict 根一律拋例外、絕不寫入（不會把讀取失敗誤當空狀態覆寫原檔，
    亦不會在錯誤路徑新建狀態檔）；JSON 語意亦嚴格——非標準常數／
    重複鍵／非有限數值／非字串鍵／過深巢狀皆拒絕。且 mutator 回傳值
    必須為 dict、並通過 _validate_strict_json_value 深度驗證（鍵皆為
    字串、數值皆有限、型別 JSON-native），否則 raise ValueError 且在
    進入 atomic_write_json 之前即拒絕。mutator 本身拋例外時沿用
    update_state 控制流：不進入 atomic_write_json、鎖正常釋放、例外
    照常上拋。
    一般運行時呼叫端使用可容忍格式錯誤的
    update_state，scraper.save_state 另啟用 fail_on_io_error。
    """
    with state_lock(path):
        current = _read_dict_strict(path)
        new = mutator(dict(current))
        if not isinstance(new, dict):
            raise ValueError(f'mutator 必須回傳 dict（型別 {type(new).__name__}）')
        _validate_strict_json_value(new)
        atomic_write_json(path, new, indent=indent, require_dir_sync=os.name == 'posix')
        return new


def backup_state(path):
    """在同目錄建立不覆寫任何既有檔的狀態備份，回傳備份路徑（str）。

    先在 state_lock 內 open 來源（缺檔在此拋 FileNotFoundError，備份尚未
    建立），再以 tempfile.mkstemp 在同目錄建檔：O_EXCL + 隨機後綴保證不
    覆寫先前備份（時戳 + pid 前綴僅供人類排序），mkstemp 出生權限即 0600，
    無需事後 chmod。複製原始位元組（不驗 JSON 語意——壞檔也要原樣保全
    以供人工還原），寫入後 flush + fsync；任一步失敗刪半成品並上拋，不
    留殘檔。目錄 fsync 比照 atomic_write_json best-effort。不自動清理
    任何舊備份（保留與清理由操作者決定）。呼叫端已持有
    state_lock(path) 時不可再呼叫本函式（flock 雙取會阻塞，與
    update_state 的巢狀限制同構）。
    """
    path = os.fspath(path)
    directory = state_directory(path)
    prefix = f"{os.path.basename(path)}.bak.{time.strftime('%Y%m%dT%H%M%S')}.{os.getpid()}."
    with state_lock(path):
        with open(path, 'rb') as src:
            fd, backup_path = tempfile.mkstemp(dir=directory, prefix=prefix)
            try:
                with os.fdopen(fd, 'wb') as dst:
                    fd = None  # fdopen 成功：fd 已由 with 接管，except 不再自行關閉
                    while True:
                        chunk = src.read(64 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
            except BaseException:
                if fd is not None:  # fdopen 本身失敗：fd 尚未接管，先關閉避免洩漏
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    os.unlink(backup_path)
                except OSError:
                    pass
                raise
        # 目錄 fsync：讓備份目錄項在崩潰後仍存活（同 atomic_write_json）
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    return backup_path


RELEASE_PENDING_SUFFIX = '.release-pending'


def release_pending(path):
    """A durable interlock survives interruption between state and audit writes."""
    try:
        os.lstat(os.fspath(path) + RELEASE_PENDING_SUFFIX)
    except FileNotFoundError:
        return False
    return True


def try_acquire_lock(path):
    """非阻塞取得 ``<path>.run.lock`` 獨占 flock（singleton 用）。

    搶到回傳 fd（呼叫端必須持有它，行程存活期間不可關閉；關閉或
    行程結束即解鎖）；已被他人持有時關閉 fd 並回傳 None。
    fcntl 不可用時退化為直接回傳 fd（無實際互斥）。開啟鎖檔失敗
    的 OSError 往上拋；非 EAGAIN／EACCES 的 flock 錯誤亦往上拋。

    所有權移交前統一清理：fd 取得後、回傳給呼叫端（移交）之前，
    任何離開路徑（包括 KeyboardInterrupt 等 BaseException、RuntimeError
    或其他 flock 例外）都經 finally 清理尚未移交的 fd；移交後 fd
    所有權歸呼叫端，finally 不關閉。清理時 os.close 的 OSError 一律
    吞沒，不得遮蔽原例外（Busy 的 EAGAIN/EACCES → None 映射）或
    BaseException 傳遞。在具 O_NOFOLLOW 之平台上，鎖檔以 O_NOFOLLOW
    開啟：預植 symlink 的鎖檔會以 ELOOP 的 OSError fail-closed，不跟隨
    symlink 進而鎖定其目標檔；在不具 O_NOFOLLOW 之平台上則無此保證。
    殘餘窗口：非同步中斷與 raw fd 跨層所有權移交（open 回傳→進入本函式
    保護區→交給 `_acquire_run_lock` 呼叫端→再交給 main/core 並建立
    finally）仍有極短殘餘窗口；此窗口內 fd 可能尚未受下一層完整保護，
    長駐行程須知此為持有 raw fd 的 API 固有風險，不宣稱任意時點絕對安全。
    CLI 路徑於行程結束時由 OS 回收。
    """
    return _try_lock(path, round_lock=True)


def try_acquire_state_lock(path):
    """Nonblocking state_lock. The caller must close the returned fd."""
    return _try_lock(path, round_lock=False)


def _try_lock(path, *, round_lock):
    lock_path = os.fspath(path) + ('.run.lock' if round_lock else '.lock')
    fd = os.open(lock_path,
                 os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    handed_off = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno in (errno.EACCES, errno.EAGAIN):
                    return None
                raise
        # Check under the same round lock used by online release, including
        # non-Worker clients (CLI and scheduler) that never read stops.current.
        if round_lock and release_pending(path):
            raise OSError("unconfirmed stop release")
        handed_off = True
        return fd
    finally:
        if not handed_off:
            try:
                os.close(fd)
            except OSError:
                pass
