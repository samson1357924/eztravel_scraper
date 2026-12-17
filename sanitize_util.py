# -*- coding: utf-8 -*-
"""唯一脫敏實作：scraper.py、run_schedule.py 與 notification_util.py 共用同一份遮蔽邏輯。

本模組不 import scraper（scheduler 需在 scraper 壞掉時獨立運作），因此脫敏邏輯
必須獨立成檔，不能從 scraper.py 匯入。

遮蔽層次（由先到後）：
0. 前置重組：先以空字串剝除方向性／格式字元（U+200B-U+200F、
   U+202A-U+202E、U+2028/U+2029、U+2060-U+206F、U+00AD、U+061C、
   U+180E、U+FE00-U+FE0F、U+FEFF），使被這類字元切開的機密
   （如 SECRET<RS>VALUE）能重新組裝後被精確遮蔽。
1. 精確替換：config 內七個機密／識別欄位（LINE_CHANNEL_ACCESS_TOKEN、
   GMAIL_PASSWORD、TELEGRAM_BOT_TOKEN、LINE_USER_ID、TELEGRAM_CHAT_ID、
   GMAIL_USER、TO_EMAIL）的值。比對前做與發送端相同的正規化（str 化後
   strip，跳過 None 與 bool），故帶空白的設定值也能遮；placeholder
   （YOUR_/RECEIVER_ 開頭）略過不遮；長度門檻為 >=3（短於 6 的短機密
   如 5 碼密碼亦遮，代價是長度僅 3 的識別值若恰為常見子字串可能過度
   遮蔽，取捨上偏安全），並以最長者優先替換（避免短前綴先替換後留下
   長機密的後綴），同時遮蔽 urllib.parse.quote(..., safe='') 形式的
   百分號編碼變體（含雙重編碼形式；以大小寫不敏感比對，涵蓋 %xx 與
   字母大小寫的任意混合）。識別欄位（LINE_USER_ID、TELEGRAM_CHAT_ID、
   GMAIL_USER、TO_EMAIL）另加整段小寫／大寫變體；token／密碼類欄位不加。
2. 情境鍵值遮蔽與 Telegram URL 遮蔽（皆在日期暫存之前）：KEY=VALUE /
   KEY: VALUE 形式、鍵名含 TOKEN/PASSWORD/PASSWD/SECRET/API_KEY/APIKEY
   時（鍵名前後允許連字號，鍵名後允許 optional ']'），值直接整段遮蔽；
   值支援雙引號、單引號（可含換行，長度上限 8000），以及未加引號最多
   12 個空白分隔 token（涵蓋未加引號含空格的 Gmail 應用程式密碼，以及
   值內含日期子字串而被日期暫存切斷的 token）。代價：未加引號時同一行
   其後至多 11 個詞可能一併被遮。api.telegram.org/bot<TOKEN> URL 遮蔽
   不依賴 config（大小寫不敏感）、config 損毀時亦遮。
3. 日期暫存：YYYY-MM-DD / DD/MM/YYYY 先換成 placeholder，避免被樣式
   遮蔽誤傷（連結中的日期因此保留）。
4. 樣式遮蔽：URL 帳號密碼（greedy 遮到最後一個 @，含 scheme-relative 與
   裸露形式；scheme 長度上限 32 字元，避免長字串回溯的 ReDoS；密碼含 /
   時 authority 會被 / 切斷，屬已知殘餘）、[=:] 後 24 字元以上 token、
   引號內 12 字元以上內容、Basic/Bearer token（值遮到空白為止，故含
   +/、逗號與分號尾段的值完整遮蔽）。取捨：裸露 userinfo 會誤遮
   '12:30@x' 式時間／文字（over-masking），雙引號內 >=12 字元的內容
   在 JSON／訊息內文裡即使不是機密也會被遮（診斷資訊遺失）；
   兩者皆為偏安全的 fail-safe 取捨，已接受。
5. 控制字元與格式字元剝除：C0/C1、U+2028/U+2029、零寬與方向性格式
   字元（U+200B-U+200F、U+202A-U+202E、U+2060-U+206F、U+00AD、U+061C、
   U+180E、U+FE00-U+FE0F、U+FEFF）以空白取代；保留 LF（\\n），因多行
   通知內文需要換行。

CLI 啟動時由 startup_config() 選擇腳本同目錄的 config.json 或舊版 config.py。
選擇 JSON 後，脫敏、通知與熱重載均使用同一個來源；即使 JSON 不可讀也不執行
Python 設定檔。驗證失敗時，僅脫敏允許退回上次成功的不可變快照。

舊版 config 無法 import 時（例如 config.py 語法錯誤），退回不依賴 config
內容的樣式遮蔽（第 2、4 層），確保脫敏自身不會因設定檔損毀而整個
失效；import 失敗結果會以設定檔的 (path, st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns) 為鍵快取，
檔案未變時不重複執行損毀的 config.py，檔案變更或無 spec 時才重試
（fake module 注入 sys.modules 的測試路徑不受快取影響）。注意：快取鍵含 dev/ino/size/mtime_ns/ctime_ns，僅還原 mtime_ns（同 size）仍會因 ctime_ns 必隨寫入／utime 更新而被偵測；鍵欄位全同的變更仍無法偵測（OS 無法以 utime 設定 ctime，此為已接受的殘餘限制）。成功載入後（success path）若檔案鍵變更，get_config() 以 atomic reload 對齊 config 模組（輪替 token 無需重啟行程）：reload 直接讀取 source 快照執行（以 fd 讀檔並驗證讀取前後 stat 與長度一致，繞過 bytecode cache，故同秒同 size 但 mtime_ns 已變更的內容亦會載入新 source；行程內 reload 不受 bytecode cache 影響，啟動時 plain import 仍可能命中同整數秒的舊 .pyc，輪替後請留意啟動時機）；reload 僅接受一般 .py 檔案且大小 <=1MiB。先在全新 module 上完整執行新檔案，成功後才整份取代舊 module 的 __dict__（成功時舊檔案已刪除的屬性會隨之消失）；任一步失敗時舊 module 的 __dict__ 原封不動，但 get_config() 回傳 None（fail-safe，不以舊／半套值發送或遮蔽），並記住該失敗鍵不再重試。config 頂層拋 SystemExit（含 sys.exit）同樣視為載入失敗（_load_config 與 get_config 及其 reload 路徑、sanitize／sanitize_truncated 外層皆捕捉後回 None／遮蔽失敗字串，不逸出終止行程）；KeyboardInterrupt 例外，仍向上拋。已知真實檔案在成功載入後被刪除、不可讀或 stat 失敗時，get_config() 一律回傳 None fail-closed（fake module 不受影響）；脫敏專用 _config_for_sanitize() 則在 get_config() 成功時記住最後可用模組（_last_good_config_module，pin_loaded_config() 亦記錄），失效時退回該最後可用模組作精確遮蔽——發送端仍以 get_config() 為閘門，不受本退回影響。首次見到某檔案鍵（_config_ok_key 為 None）時同樣以 reload 對齊，除非 plain-import 入口在 import config 後呼叫 pin_loaded_config() 先行釘選（避免重新執行設定檔）。鍵欄位全同的變更仍無法偵測；僅偽造 mtime_ns 會因 ctime_ns 變更被偵測（見上）。
fallback 為最佳努力，不保證涵蓋任意機密形狀；主要防線是明確的
secrets.values 精確替換。

sanitize_truncated(value, limit, config=_UNSET, extra_configs=())：先在
fail-safe 區塊內將 value 轉為 str，再遮蔽帶 headroom 的前綴後截斷至 limit
（window 為 limit + max(8192, min(max_secret_len, 65536))，max_secret_len 為
所有 config 來源中最長精確機密的長度；window 總長以 limit + 65536 為上限），
避免在截斷邊界切開的機密因先截斷後遮蔽而漏出前綴；轉型失敗時回傳遮蔽失敗
字串。config 省略（_UNSET）時沿用 _config_for_sanitize() 的全域來源；顯式
傳入 config 物件時直接使用、不讀全域來源（供呼叫端以送出當下的快照脫敏），
顯式傳入 None 則僅做樣式遮蔽。extra_configs 為額外來源（如輪替後的最新
cfg），所有來源的精確與百分號編碼變體合併後「單一 pass、最長優先」套用，
再跑一般樣式規則；避免分次脫敏時短前綴先被遮，使另一來源的長機密無法完整
比對而漏出後綴。此 headroom 有上限：機密長度超過 64KiB（65536）時仍可能
漏出前綴，此為已接受／已記載的殘餘風險。
"""

import hashlib
import importlib
import importlib.util
import os
import re
import stat
import sys
import threading
import types
import unicodedata
import urllib.parse

SECRET_KEYS = (
    'LINE_CHANNEL_ACCESS_TOKEN',
    'GMAIL_PASSWORD',
    'TELEGRAM_BOT_TOKEN',
    'LINE_USER_ID',
    'TELEGRAM_CHAT_ID',
    'GMAIL_USER',
    'TO_EMAIL',
)
# sanitize_truncated 的模組私有 sentinel：省略 config 參數時才讀全域 config 來源
_UNSET = object()
_PLACEHOLDER_PREFIXES = ('YOUR_', 'RECEIVER_')
_MIN_EXACT_LEN = 3
# 識別欄位另遮蔽整段小寫／大寫變體（token／密碼類欄位不加，避免過度遮蔽常見子字串）
_IDENTIFIER_KEYS = ('LINE_USER_ID', 'TELEGRAM_CHAT_ID', 'GMAIL_USER', 'TO_EMAIL')

# 情境鍵值遮蔽：在日期暫存「之前」執行，故值內含 YYYY-MM-DD 的 token 不會被切斷。
# \b 開頭確保長字串（如 'x' * 40000）只在詞首嘗試匹配，避免 ReDoS；未加引號的值
# 最多 12 個以 [ \t] 分隔的 token（不跨行，避免吞掉下一行的內容；token 字元集
# 不排除逗號，故值內／尾端的逗號一併遮蔽）。引號值可含換行但長度上限 8000。
# 鍵名前綴／後綴各以 {0,64} 有界：界限避免無提示詞長字串的回溯爆炸，
# 又足以涵蓋長鍵名（如 40 字元前綴接 TOKEN）；無界或過小皆不可取。
_SECRET_KEY_VALUE_RE = re.compile(
    r"(?P<key>\b[A-Za-z0-9_-]{0,64}?(?:TOKEN|PASSWORD|PASSWD|SECRET|API[_-]?KEY)[A-Za-z0-9_-]{0,64})"
    r"(?P<sep>['\"]?\]?\s*[:=]\s*)"
    r"(?:\"(?P<dq>[^\"]{0,8000})\"|'(?P<sq>[^']{0,8000})'|(?P<uq>[^\s]+(?:[ \t]+[^\s]+){0,11}))",
    re.IGNORECASE,
)


def _mask_secret_key_value(m):
    value = m.group('dq')
    if value is None:
        value = m.group('sq')
    if value is None:
        value = m.group('uq')
    if not value:
        return m.group(0)
    return f"{m.group('key')}{m.group('sep')}***"


# config import 失敗快取鍵：僅在取得檔案 stat 時才快取，無 spec/stat 時不快取，
# 以免影響以 sys.modules 注入的 fake module 測試路徑。
_config_fail_key = None
# 成功路徑追蹤鍵與 reload 失敗鍵：檔案鍵變更（或首次見到該鍵）時 atomic reload；
# reload 失敗記住該鍵不再重試。plain-import 入口以 pin_loaded_config() 釘選已載入鍵，
# _load_config() fresh-import 成功路徑亦自行釘選，皆避免首次 get_config() 重新執行。
_config_ok_key = None
_config_reload_fail_key = None
# 已知真實 config 來源（path 與 module 參照）：檔案被刪除／不可讀／stat 失敗時
# 據此 fail-closed 回 None，而非誤判為 fake module 回傳舊模組。
_config_origin = None
_config_origin_module = None
# 脫敏專用最後可用模組：_config_for_sanitize() 成功呼叫 get_config() 時記錄、
# pin_loaded_config() 釘選時記錄；get_config() 失效回 None 時 sanitize() 退回
# 本模組作精確遮蔽（發送端不經本路徑，仍以 get_config() None 為閘門）。
_last_good_config_module = None
CONFIG_MAX_BYTES = 1024 * 1024


# JSON 一旦選定即固定來源，包括首次讀取失敗；快照和版本一併替換。
REQUIRE_JSON_ENV = 'EZTRAVEL_REQUIRE_JSON'
REQUIRE_LEGACY_ENV = 'EZTRAVEL_REQUIRE_LEGACY'
EXPECTED_VERSION_ENV = 'EZTRAVEL_EXPECT_CONFIG_VERSION'
_legacy_json_path = None
_legacy_changed = False
SOURCE_CHANGED_MESSAGE = 'config.json 來源與原設定不符或無法確認，請確認設定後重新啟動'
_json_path = None
_json_snapshot = (None, None)


class JsonConfigError(ValueError):
    """CLI 可安全顯示的 JSON 設定錯誤。"""


def using_json_config():
    return _json_path is not None


def using_legacy_config():
    return _legacy_json_path is not None


def _json_present(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except (Exception, SystemExit):
        # 斷鏈或無法確認是否存在時亦不能降級。
        return True
    return True


def config_source_changed(*, child_reported=False):
    """舊版 CLI 或子行程一旦發現 JSON 就停止讀取與發送，須重啟才能切換。"""
    global _legacy_changed
    _select_source()
    if using_legacy_config() and (child_reported or _json_present(_legacy_json_path)):
        _legacy_changed = True
    return _legacy_changed


_source_lock = threading.Lock()


def _injected_config():
    # 明確注入的記憶體模組（離線測試）不探查使用者的真實設定檔。
    module = sys.modules.get('config')
    return (isinstance(module, types.ModuleType)
            and not vars(module).get('__file__') and vars(module).get('__spec__') is None)


def _select_source(script_file=__file__):
    """Pin the source before even a standalone sanitizer, notifier or job can load config."""
    global _json_path, _legacy_json_path, _legacy_changed
    if using_json_config() or using_legacy_config():
        return
    require_json = os.environ.get(REQUIRE_JSON_ENV) == '1'
    require_legacy = os.environ.get(REQUIRE_LEGACY_ENV) == '1'
    if not require_json and not require_legacy and _injected_config():
        return
    with _source_lock:
        if using_json_config() or using_legacy_config():
            return
        path = os.path.join(os.path.dirname(os.path.realpath(script_file)), 'config.json')
        if not require_legacy and (require_json or _json_present(path)):
            _json_path = path
        else:
            _legacy_changed = require_legacy and require_json  # 互斥的子行程要求一律拒絕。
            _legacy_json_path = path


def startup_config(script_file):
    """CLI 入口優先採用腳本同目錄的 JSON。只有確定不存在時才 import 舊設定。"""
    _select_source(script_file)
    if using_json_config():
        return default_config()

    global _last_good_config_module
    injected = _injected_config()
    # First load and reload both use the source snapshot. A timestamp-based
    # .pyc may have the same size and whole-second mtime as a different file.
    if injected:
        config = default_config()
        pin_loaded_config()
    else:
        config = _load_config(startup=True)
        if config is None:
            raise RuntimeError("config.py 無法載入")
        _last_good_config_module = config
    if not injected:
        print('警告：config.py 已棄用，請遷移至 config.json', file=sys.stderr)
    return config


def default_config():
    """重新確認 JSON 快照；舊版沿用 import 快取，避免重複執行 config.py。"""
    global _json_snapshot, _last_good_config_module
    _select_source()
    if not using_json_config():
        if config_source_changed():
            raise JsonConfigError(SOURCE_CHANGED_MESSAGE)
        import config
        return config

    try:
        # 過渡期舊版 CLI 仍可在沒有 settings_loader 的環境執行。
        import settings_loader
    except (Exception, SystemExit):
        raise JsonConfigError('config.json 無法載入，請確認 settings_loader.py') from None
    try:
        version = settings_loader.private_json_version(_json_path)
        previous, snapshot = _json_snapshot
        if version != previous:
            snapshot = settings_loader.load_private_json(_json_path, version)
            _json_snapshot = (version, snapshot)
            _last_good_config_module = snapshot
        return snapshot
    except settings_loader.SettingsError as exc:
        # SettingsError 只含固定說明、欄位名稱與行欄位置。
        message = str(exc)
        if not message.startswith('config.json'):
            message = f'config.json 格式錯誤：{message}'
        raise JsonConfigError(message) from None
    except (Exception, SystemExit):
        raise JsonConfigError('config.json 無法載入，請確認格式與權限') from None


def _json_permission_check(expected_version=None):
    """每次送出前重查擁有者、權限、連結數和版本；不在閘門內切換快照。"""
    try:
        import settings_loader
        live = settings_loader.private_json_version(_json_path)
    except (Exception, SystemExit):
        return True, '警告：config.json 無法確認檔案或權限，請檢查檔案並執行 chmod 600 config.json'
    if live != config_version() or (expected_version is not None and live != expected_version):
        return True, '警告：config.json 已變更或無法確認版本，請確認檔案後再試'
    return False, None


def _module_origin(module):
    """Resolve a module's file origin.

    Returns a non-empty string origin when found, or None when there is genuinely
    no usable __file__/__spec__.origin. Resolution/access failures (including
    ordinary Exception and SystemExit from hostile module attributes) propagate to
    the caller so permission checks can fail closed instead of treating the case as
    a clean no-origin fake module. KeyboardInterrupt propagates naturally.
    """
    file_value = getattr(module, '__file__', None)
    if isinstance(file_value, str) and file_value:
        return file_value
    spec = getattr(module, '__spec__', None)
    if spec is not None:
        spec_origin = getattr(spec, 'origin', None)
        if isinstance(spec_origin, str) and spec_origin:
            return spec_origin
    return None


def _stat_key(path):
    try:
        st = os.stat(path)
        return (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except Exception:
        return None


def _config_file_key():
    try:
        spec = importlib.util.find_spec('config')
        if spec is None or not spec.origin:
            return None
        return _stat_key(spec.origin)
    except Exception:
        return None


def _exec_config_snapshot(path, spec, install, expected_key):
    """以 fd 讀取 source 快照後 compile+exec（繞過 bytecode cache）。

    讀取前後以 fstat 驗證 (dev, ino, size, mtime_ns, ctime_ns) 與讀到的
    長度一致、且須為一般檔案 <=CONFIG_MAX_BYTES，否則拋 OSError。
    install=True 時成功後將 fresh module 留在 sys.modules（initial-load）；
    install=False 時僅暫時安裝供 exec 期間參照，成功後還原先前模組，
    由呼叫端將 fresh.__dict__ 整份換入舊模組。exec 失敗時還原先前模組
    （先前不存在則刪除）並向上拋，原模組未被觸碰。"""
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0))
    with os.fdopen(fd, 'rb') as f:
        st1 = os.fstat(f.fileno())
        if not stat.S_ISREG(st1.st_mode):
            raise OSError('config is not a regular file')
        # mode 讀位（0o444）：root／CAP_DAC_OVERRIDE 對 chmod 000 仍能成功
        # open，須以 fstat mode fail-closed——本函式同時供 reload 與初始
        # snapshot 載入使用，與 uid 無關，不得僅依賴 open 失敗。
        if st1.st_mode & 0o444 == 0:
            raise OSError('config has no read permission bits')
        if st1.st_size > CONFIG_MAX_BYTES:
            raise OSError('config exceeds size limit')
        data = f.read(CONFIG_MAX_BYTES + 1)
        if len(data) > CONFIG_MAX_BYTES:
            raise OSError('config exceeds size limit')
        st2 = os.fstat(f.fileno())
        key1 = (st1.st_dev, st1.st_ino, st1.st_size, st1.st_mtime_ns, st1.st_ctime_ns)
        key2 = (st2.st_dev, st2.st_ino, st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns)
        if expected_key != (path, *key1) or key1 != key2 or len(data) != st1.st_size:
            raise OSError('config changed during read')
    if config_source_changed():
        raise JsonConfigError(SOURCE_CHANGED_MESSAGE)
    code = compile(data, path, 'exec', flags=0, dont_inherit=True)
    if spec is not None:
        fresh = importlib.util.module_from_spec(spec)
    else:
        fresh = types.ModuleType('config')
        fresh.__file__ = path
        fresh.__package__ = ''
    try:
        fresh.__cached__ = None
    except Exception:
        pass
    _sentinel = object()
    prev = sys.modules.get('config', _sentinel)
    sys.modules['config'] = fresh
    try:
        exec(code, fresh.__dict__)
    except BaseException:
        if prev is _sentinel:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = prev
        raise
    if not install:
        if prev is _sentinel:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = prev
    return fresh


def pin_loaded_config():
    """釘選目前已載入 config 的檔案鍵與來源（best-effort，不得因設定檔/模組屬性存取而終止行程）。

    提供給既有程式自行載入 config 後呼叫，
    使首次 get_config() 不重新執行設定檔（避免設定檔頂層程式被重複執行）。
    無真實檔案鍵（如 fake module）時僅記錄最後可用模組供脫敏退回。
    例外範圍：吞下 SystemExit/Exception 以維持啟動流程；KeyboardInterrupt 仍向上拋。"""
    global _config_ok_key, _config_reload_fail_key, _config_origin, _config_origin_module
    global _last_good_config_module
    try:
        if using_json_config():
            return
        module = sys.modules.get('config')
        if module is None:
            return
        _last_good_config_module = module
        origin = _module_origin(module)
        key = _stat_key(origin) if origin else _config_file_key()
        if key is not None:
            _config_ok_key = key
            if origin:
                _config_origin = origin
            else:
                _config_origin = key[0]
            _config_origin_module = module
            if _config_reload_fail_key == key:
                _config_reload_fail_key = None
    except SystemExit:
        # 與 docstring 對齊：模組屬性存取等期間的 sys.exit 亦吞下，避免終止啟動流程；
        # KeyboardInterrupt 非 SystemExit 子類別，仍向上拋
        pass
    except Exception:
        pass


def _atomic_reload_config(module, key):
    """以 source 快照在全新 module 上完整執行目前檔案，成功後才整份取代舊 module 的 __dict__。

    新 module 執行失敗時例外向外拋、舊 module 未被觸碰（不經 loader 載入執行，
    故不受 bytecode cache 影響）；成功時 clear + update 使舊檔案已刪除的屬性一併消失。
    模組物件身分不變，故所有持有同一參照者同步看到新值。"""
    spec = getattr(module, '__spec__', None) or importlib.util.spec_from_file_location('config', key[0])
    fresh = _exec_config_snapshot(key[0], spec, install=False, expected_key=key)
    module.__dict__.clear()
    module.__dict__.update(fresh.__dict__)


def get_config():
    """回傳目前 JSON 快照或舊版 config 模組（檔案鍵變更時重新載入），
    reload 失敗、已知真實檔案刪除／不可讀／stat 失敗或無法取得時回傳 None。
    config 頂層 SystemExit（含 sys.exit）視為載入失敗回 None、不逸出；
    KeyboardInterrupt 仍向上拋。"""
    global _config_ok_key, _config_reload_fail_key, _config_origin, _config_origin_module
    global _config_fail_key
    try:
        _select_source()
        if using_json_config():
            return default_config()
        if config_source_changed():
            return None
        if 'config' not in sys.modules:
            return _load_config()
        module = sys.modules['config']
        if module is None:
            return None
        origin = _module_origin(module)
        if origin:
            _config_origin = origin
            _config_origin_module = module
        key = _stat_key(origin) if origin else None
        if key is None:
            real_known = origin is not None or (
                _config_origin is not None and module is _config_origin_module)
            if real_known:
                return None  # 已知真實檔案刪除／不可讀／stat 失敗：fail-closed
            return module  # fake module 路徑（無真實來源）：原樣回傳
        if _config_reload_fail_key == key:
            return None  # 此鍵 reload 已失敗，不重試
        if _config_ok_key == key:
            # 鍵未變但檔案可能被 chmod 000 或換成非一般檔案（stat 本身不需讀權限，
            # 故須另驗可讀一般檔案）：不可讀時暫時 fail-closed 回 None，但保留
            # ok 鍵——權限恢復（mtime/size 未變）後即可原樣回傳模組、不需重讀。
            # 另驗 mode 讀位（0o444）：root 的 os.access(R_OK) 永遠為 True，
            # 無讀位的檔案仍須 fail-closed，不得靠 root 繞過。
            try:
                st = os.stat(origin)
                if not stat.S_ISREG(st.st_mode) or not os.access(origin, os.R_OK) or (st.st_mode & 0o444 == 0):
                    return None
            except Exception:
                return None
            return module
        # 檔案鍵變更，或首次見到此鍵（_config_ok_key 為 None、未經 pin）：
        # 一律 atomic reload 對齊磁碟內容，不再假設手邊模組即目前檔案
        try:
            _atomic_reload_config(module, key)
        except SystemExit:
            # config 頂層 sys.exit：視同載入失敗（快照 helper 已還原 sys.modules、舊模組未動），
            # 記住失敗鍵不再重試，不得逸出終止行程；KeyboardInterrupt 不在此捕捉、仍向上拋
            _config_reload_fail_key = key
            return None
        except Exception:
            _config_reload_fail_key = key
            return None
        _config_ok_key = key
        _config_reload_fail_key = None
        _config_origin = key[0]
        _config_origin_module = module
        return module
    except SystemExit:
        # 載入執行期 sys.exit（含 _load_config 初始快照路徑）：fail-safe 回 None，
        # 並比照 _load_config 外層以已知檔案鍵設定失敗鍵不再重試；
        # KeyboardInterrupt 非 SystemExit 子類別，仍向上拋
        try:
            _known_key = _config_file_key()
            if _known_key is not None:
                _config_reload_fail_key = _known_key
                _config_fail_key = _known_key
        except (Exception, SystemExit):
            pass
        return None
    except Exception:
        return None


def _config_for_sanitize():
    """脫敏用 config 來源：get_config() 成功時更新最後可用模組並回傳之；
    失效（None）時退回 _last_good_config_module（可能為 None＝樣式遮蔽）。
    發送路徑不經本 helper，仍以 get_config() None 為硬閘門。"""
    global _last_good_config_module
    cfg = get_config()
    if cfg is not None:
        _last_good_config_module = cfg
        return cfg
    return _last_good_config_module


def _config_permission_check():
    """權限警告／阻斷的共用 stat／路徑解析（單一實作，避免兩處漂移）：
    回傳 (blocked, warning)。路徑解析順序：先以 _module_origin() 取目前
    sys.modules['config'] 的 __file__（優先於 __spec__.origin，與 get_config
    既有順序一致），其次為已記錄來源 _config_origin（僅當目前模組即配對的
    _config_origin_module 時採用，比照 get_config 的 real_known 身分判定，
    避免舊來源被誤套到新 fake 模組）。find_spec('config') 僅在「無 in-memory
    模組」或「目前模組即已記錄的真實來源模組」時作 fallback；若存在未被辨識的
    fake/測試 in-memory 模組且無可解析真實來源（非 _config_origin_module），不查
    find_spec，視為明確 fake/test-module 路徑，回 (False, None)。
    mode & 0o077 時阻斷。解析/路徑/basename/stat 期間的 SystemExit 或其他未預期
    Exception 一律 fail-closed 阻斷（固定警告、不洩漏路徑/例外訊息）；KeyboardInterrupt
    向上拋。合規權限（如 0600）或完全無真實檔案路徑可查時放行。原生 Windows 的
    st_mode 慣例通常帶 group/other 位元，使此檢查恆阻斷通知（chmod 600 無效），
    須用 WSL/Linux。"""
    if config_source_changed():
        return True, f'警告：{SOURCE_CHANGED_MESSAGE}'
    try:
        module = sys.modules.get('config')
        origin = _module_origin(module)
        if origin is None and module is not None and module is _config_origin_module:
            if isinstance(_config_origin, str) and _config_origin:
                origin = _config_origin
        if origin is None:
            if module is None or (module is _config_origin_module):
                spec = importlib.util.find_spec('config')
                if spec is not None:
                    spec_origin = getattr(spec, 'origin', None)
                    if isinstance(spec_origin, str) and spec_origin:
                        origin = spec_origin
            else:
                # fake/unrecognized in-memory module (no real-file origin, not recorded): explicit test path
                return (False, None)
    except KeyboardInterrupt:
        raise
    except BaseException:
        # 解析期間（含 module 查找/_module_origin/__getattr__/find_spec/spec 存取）的
        # SystemExit 或未預期例外：無法確認權限，fail-closed 阻斷（不洩漏路徑/例外）
        return True, "警告：config.py 無法確認權限，含機密設定，請執行 chmod 600 config.py 僅供擁有者讀寫"
    if not origin:
        return False, None
    basename = 'config.py'
    try:
        basename = os.path.basename(origin) or 'config.py'
        mode = os.stat(origin).st_mode & 0o7777
    except KeyboardInterrupt:
        raise
    except BaseException:
        # origin 已知但 basename/stat 失敗或拋 SystemExit：無法確認合規，fail-closed 阻斷
        try:
            safe_basename = os.path.basename(origin) or 'config.py'
        except BaseException:
            safe_basename = basename
        return True, f"警告：{safe_basename} 無法確認權限，含機密設定，請執行 chmod 600 {safe_basename} 僅供擁有者讀寫"
    if not mode & 0o077:
        return False, None
    return True, f"警告：{basename} 權限過於寬鬆（{oct(mode)}），含機密設定，請執行 chmod 600 {basename} 僅供擁有者讀寫"


def config_version():
    """回傳目前已釘選/載入成功的真實 config 檔案版本鍵（stat key tuple），
    無真實檔案版本時回傳 None（例如 fake in-memory module 測試路徑）。"""
    if using_json_config():
        return _json_snapshot[0]
    return _config_ok_key


def snapshot_version(snapshot):
    """只接受該快照本身的版本。空 tuple 表示無法核對，不能改用下一份設定。"""
    if snapshot is None:
        return ()
    if using_json_config():
        version, current = _json_snapshot
        return version if snapshot is current and version is not None else ()
    if snapshot is sys.modules.get('config') and _injected_config():
        return None
    if using_legacy_config() and (snapshot is not _config_origin_module or _config_ok_key is None):
        return ()
    return config_version()


def version_fingerprint(version):
    """父子行程核對相同 stat 快照，避免將設定路徑或設定值放進環境。"""
    return hashlib.sha256(repr(version).encode('utf-8')).hexdigest()


def config_permission_warning():
    """設定檔權限過寬或 JSON 來源無法確認時回傳警告字串，否則 None。"""
    if using_json_config():
        return _json_permission_check()[1]
    return _config_permission_check()[1]


def config_permission_blocked(expected_version=None):
    """設定檔權限過寬（mode & 0o077）或 origin 已知卻 stat 失敗時回傳
    (True, 警告字串)，供發送端 fail-closed 阻斷通知發送（查詢照常）；
    合規權限或 fake config（無真實檔案路徑）回傳 (False, None)。
    expected_version 非 None 時，額外要求目前真實 config 版本鍵與 expected_version
    一致（且可即時確認）；版本不一致/無法確認（原子替換、輪替、刪除、不可讀、reload
    造成版本漂移）時 fail-closed 阻斷未開始的發送。與 config_permission_warning()
    共用同一權限解析，警告字串一致。"""
    if using_json_config():
        return _json_permission_check(expected_version)
    blocked, warning = _config_permission_check()
    if blocked:
        return blocked, warning
    return config_version_blocked(expected_version)


def config_version_blocked(expected_version):
    """驗證子程序輸出對應的設定版本。通知另須通過權限檢查。"""
    if using_json_config():
        return _json_permission_check(expected_version)
    if expected_version is not None:
        try:
            current = config_version()
            live = _config_file_key()
            if live is None and isinstance(_config_origin, str) and _config_origin:
                live = _stat_key(_config_origin)
        except KeyboardInterrupt:
            raise
        except BaseException:
            return True, "警告：config.py 已變更或無法確認版本，含機密設定，請確認檔案後再試"
        if current is None or live is None or current != expected_version or live != expected_version:
            return True, "警告：config.py 已變更或無法確認版本，含機密設定，請確認檔案後再試"
    return False, None


def _load_config(*, startup=False):
    global _config_fail_key, _config_ok_key, _config_reload_fail_key
    global _config_origin, _config_origin_module
    try:
        if config_source_changed():
            return None
        if using_json_config() or 'config' in sys.modules:
            # 含 None（模擬 import 失敗）與 fake module：沿用 get_config 的成功路徑語意
            return get_config()
        try:
            spec = importlib.util.find_spec('config')
        except Exception:
            return None
        if startup and spec is None:
            raise ModuleNotFoundError('config')
        if spec is None or not getattr(spec, 'origin', None):
            return None  # 無 spec/來源：不設定失敗快取
        origin = spec.origin
        if startup and not origin.endswith('.py'):
            raise ImportError('config.py source required')
        key = _stat_key(origin)
        if key is not None and _config_fail_key == key:
            return None  # 檔案未變：重用失敗結果，不再執行損毀的 config.py
        if isinstance(origin, str) and origin.endswith('.py'):
            try:
                fresh = _exec_config_snapshot(origin, spec, install=True, expected_key=key)
            except (SystemExit, Exception):
                if key is not None:
                    _config_fail_key = key
                if startup:
                    raise
                return None
            _config_fail_key = None
            if key is not None:
                _config_ok_key = key
                if _config_reload_fail_key == key:
                    _config_reload_fail_key = None
            _config_origin = origin
            _config_origin_module = fresh
            return fresh
        else:
            try:
                import config
            except SystemExit:
                # 非 .py 來源 plain import 期間的 sys.exit：同視為載入失敗、快取失敗鍵；
                # KeyboardInterrupt 不在此捕捉、仍向上拋
                if key is not None:
                    _config_fail_key = key
                return None
            except Exception:
                if key is not None:
                    _config_fail_key = key
                return None
            _config_fail_key = None
            _fresh_key = _stat_key(origin) or key
            _module = sys.modules.get('config', config)
            if _fresh_key is not None:
                _config_ok_key = _fresh_key
                if _config_reload_fail_key == _fresh_key:
                    _config_reload_fail_key = None
            _config_origin = origin
            _config_origin_module = _module
            return _module
    except SystemExit:
        if startup:
            raise
        # 載入期間逸出的 sys.exit（含內層未捕捉路徑）：fail-safe 回 None 並快取失敗鍵，
        # 不得讓脫敏因設定檔頂層 sys.exit 而終止行程；KeyboardInterrupt 仍向上拋
        try:
            _known_key = _config_file_key()
            if _known_key is not None:
                _config_fail_key = _known_key
        except (Exception, SystemExit):
            pass
        return None
    except Exception:
        if startup:
            raise
        # 快取邏輯任何錯誤都不得讓脫敏拋出（fail-safe 回 None）；已知鍵時快取失敗
        try:
            _known_key = _config_file_key()
            if _known_key is not None:
                _config_fail_key = _known_key
        except (Exception, SystemExit):
            pass
        return None


def one_line(value, limit=200):
    """強制單行 + 去控制字元（含 ANSI ESC）+ 長度上限（防 log 注入）。"""
    try:
        text = str(value)
    except Exception:
        return '***'
    return re.sub(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2028\u2029\u2066-\u2069\ufeff]', ' ', text[:limit])


def sanitize(text):
    """遮蔽對外訊息中的機密：config 內的 token/密碼，以及 scheme://user:pass@host、Bearer 等樣式。

    取捨（偏安全、fail-safe）：雙引號內 >=12 字元內容一律遮蔽，即使是
    JSON／訊息字串而非機密，診斷資訊遺失已接受；裸露 userinfo 對
    '12:30@x' 式文字亦過度遮蔽，已接受。config 檔案鍵變更時以 atomic
    reload 對齊（成功時已刪除屬性消失、失敗時舊模組未被改動，脫敏改以
    最後可用模組精確遮蔽、或無 config 的樣式遮蔽回退）；細節見模組 docstring。"""
    try:
        config = _config_for_sanitize()
        s = _sanitize_impl(str(text), config)
    except SystemExit:
        # config 載入或轉型期間的 sys.exit：回遮蔽失敗字串、不逸出終止行程
        # （get_config 一般已先行吞下並退回樣式遮蔽，此為縱深防禦）；
        # KeyboardInterrupt 不在此捕捉、仍向上拋
        return '***（脫敏失敗）'
    except Exception:
        # 脫敏自身失敗時，寧可遮掉整個訊息（fail-safe），也不能讓呼叫端崩潰
        return '***（脫敏失敗）'
    return s


def sanitize_truncated(value, limit, config=_UNSET, extra_configs=()):
    """先遮蔽再截斷至 limit：str() 轉型在 fail-safe 區塊內，遮蔽對象為帶
    headroom 的前綴（window = limit + max(8192, min(max_secret_len, 65536))，
    max_secret_len 為所有 config 來源中最長精確機密的長度、無機密時為 0），
    故跨越 limit 邊界的機密能整段遮蔽、不漏前綴；window 總長以
    limit + 65536 為上限。機密長度超過 64KiB（65536）時仍可能漏出前綴，
    此為已接受／已記載的殘餘風險。任何失敗（含 __str__ 拋例外）回傳
    '***（脫敏失敗）'，絕不拋出（SystemExit 亦同、回遮蔽失敗字串；KeyboardInterrupt 仍向上拋）。

    config 省略（_UNSET）時沿用 _config_for_sanitize() 的全域來源，行為與
    舊呼叫端完全相同；顯式傳入 config 物件時直接使用、不讀全域來源（供
    呼叫端以送出當下的憑證快照脫敏）；顯式傳入 None 則僅做樣式遮蔽。
    extra_configs 為額外 config 來源（如輪替後的最新 cfg），與 config 的
    所有精確／編碼變體合併後「單一 pass、最長優先」套用，避免分次脫敏時
    短前綴先遮而讓另一來源的長機密無法完整比對。"""
    try:
        if config is _UNSET:
            config = _config_for_sanitize()
        extra_configs = tuple(extra_configs)
        s = str(value)
        configs = ([config] if config is not None else []) + [
            c for c in extra_configs if c is not None]
        max_secret_len = max(
            (len(v) for c in configs for v in _exact_secret_values(c)),
            default=0,
        )
        window = limit + max(8192, min(max_secret_len, 65536))
        sanitized = _sanitize_impl(s[:window], config, extra_configs)
    except SystemExit:
        return '***（脫敏失敗）'
    except Exception:
        return '***（脫敏失敗）'
    return sanitized[:limit]


def _normalized_secret_entries(config):
    """(key, 正規化值) 清單：與發送端相同地 str 化後 strip，跳過 None 與 bool、
    長度不足門檻與 YOUR_/RECEIVER_ 佔位符。"""
    entries = []
    for key in SECRET_KEYS:
        try:
            raw = getattr(config, key, '')
        except Exception:
            continue
        if raw is None or isinstance(raw, bool):
            continue
        try:
            v = raw.strip() if isinstance(raw, str) else str(raw).strip()
            v = unicodedata.normalize('NFC', v)
        except Exception:
            continue
        if len(v) < _MIN_EXACT_LEN or v.startswith(_PLACEHOLDER_PREFIXES):
            continue
        entries.append((key, v))
    return entries


def _exact_secret_values(config):
    """精確比對（大小寫敏感）的變體：原始值，識別欄位另加整段小寫／大寫變體。
    百分號編碼變體不在此列，改由 _quoted_secret_forms 以大小寫不敏感正則遮蔽。"""
    variants = []
    for key, v in _normalized_secret_entries(config):
        variants.append(v)
        if key in _IDENTIFIER_KEYS:
            for _to_lower in (True, False):
                try:
                    variant = v.lower() if _to_lower else v.upper()
                    changed = variant != v
                except Exception:
                    continue
                if changed:
                    variants.append(variant)
    # 最長優先：短前綴是長機密的前綴時，先替換長者才不會留下後綴
    return sorted(set(variants), key=len, reverse=True)


def _quoted_secret_forms(config):
    """quote(v, safe='')、quote_plus(v)、quote(v, safe='/') 與各自雙重編碼形式
    （去重、略過與原值相同者）；逐鍵以 try/except 守 quote 失敗（如含孤立
    surrogate 的機密無法編碼時略過該鍵）。比對時以 re.IGNORECASE 正則執行，
    涵蓋 %xx 與字母大小寫的任意混合。"""
    forms = set()
    _encoders = (
        lambda x: urllib.parse.quote(x, safe=''),
        urllib.parse.quote_plus,
        lambda x: urllib.parse.quote(x, safe='/'),
    )
    for _key, v in _normalized_secret_entries(config):
        candidates = []
        for enc in _encoders:
            try:
                q = enc(v)
            except Exception:
                continue
            candidates.append(q)
            try:
                candidates.append(enc(q))  # 雙重編碼形式（同編碼再編一次）
            except Exception:
                pass
        for q in candidates:
            if q != v:
                forms.add(q)
    # 最長優先：雙重編碼形式較長，先遮蔽才不會被單重形式部分命中
    return sorted(forms, key=len, reverse=True)


def _masking_entries(configs):
    """聯集多個 config 的精確與編碼變體，統一以長度由長到短排序。

    回傳 (value, is_regex) 清單：is_regex=False 為大小寫敏感字串替換，
    True 為大小寫不敏感正則（百分號編碼形式）。統一排序（而非先套用全部
    精確值、再套用全部編碼形式）可避免跨 config 的前綴關係：短值先套用會
    把較長的機密切成片段，使長者之後無法完整比對而漏出後綴。
    逐 config 以 try/except 防禦，任何異常都不讓脫敏拋出。"""
    entries = set()
    for config in configs:
        if config is None:
            continue
        try:
            for value in _exact_secret_values(config):
                entries.add((value, False))
            for value in _quoted_secret_forms(config):
                entries.add((value, True))
        except Exception:
            continue
    return sorted(entries, key=lambda item: (-len(item[0]), item[0], item[1]))


def _sanitize_impl(s, config, extra_configs=()):
    s = unicodedata.normalize('NFC', s)
    # 先以空字串剝除方向性／格式字元，使被切開的機密重組後能被精確遮蔽；
    # 此字元集不含 \x00，日期暫存 placeholder 不受影響（暫存亦在稍後執行）
    s = re.sub(r'[\u200b-\u200f\u202a-\u202e\u2028\u2029\u2066-\u2069\u2060-\u206f\u00ad\u061c\u180e\ufe00-\ufe0f\ufeff]', '', s)
    # 精確比對前先以空字串清除其餘控制字元與 NBSP（保留 \t \n），使被切開的機密重組
    s = re.sub(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u00a0]', '', s)
    configs = ([config] if config is not None else []) + [c for c in extra_configs if c is not None]
    if configs:
        # 單一 ordered pass：精確值大小寫敏感、編碼形式大小寫不敏感；
        # 所有來源合併後最長優先，避免短前綴先遮而破壞較長機密。
        for value, is_regex in _masking_entries(configs):
            if is_regex:
                s = re.sub(re.escape(value), '***', s, flags=re.IGNORECASE)
            else:
                s = s.replace(value, '***')
    # 情境鍵值遮蔽必須在日期暫存之前（值內含日期子字串時整段遮蔽）；無任何提示詞時跳過（效能）
    if any(hint in s.upper() for hint in ('TOKEN', 'PASSWORD', 'PASSWD', 'SECRET', 'API')):
        s = _SECRET_KEY_VALUE_RE.sub(_mask_secret_key_value, s)
    # 與 config 無關的 Telegram URL 遮蔽：設定檔損毀時 bot<TOKEN> 亦遮
    s = re.sub(r"(api\.telegram\.org/bot)[^/\s'\"\]]+", r'\1***', s, flags=re.IGNORECASE)
    # 先暫存日期（YYYY-MM-DD / DD/MM/YYYY），避免被下面的樣式遮蔽誤傷
    dates = []

    def keep_date(m):
        dates.append(m.group(0))
        return f'\x00{len(dates) - 1}\x00'

    s = re.sub(r'\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4}', keep_date, s)
    # scheme://user:pass@host → scheme://***@host（貪婪遮到最後一個 @，scheme 長度上限避免 ReDoS）
    s = re.sub(r"([a-z][a-z0-9+.\-]{0,31}://)[^/\s]*@", r"\1***@", s, flags=re.IGNORECASE)
    s = re.sub(r"(//)[^/\s]*@", r"\1***@", s)
    # 裸露 userinfo：使用者／密碼各上限 128 字元，避免 'a:'*20000 式輸入的二次回溯；
    # 密碼段允許 ':'（[^/\s@] 不排除冒號），故 password-colon 形式仍完整遮蔽
    s = re.sub(r"\b[^/\s:@]{1,128}:[^/\s@]{1,128}@", "***@", s)
    # 設定檔無法 import 時（語法錯誤）的樣式遮蔽（引號可有可無、可不閉合），(?!//) 保護連結
    s = re.sub(r"([=:]\s*['\"]?)(?!//)[A-Za-z0-9_\-/+=.\-]{24,}", r"\1***", s)
    # 含空格的引號內容（如 'abcd efgh ijkl mnop'）→ 引號完整與未閉合各遮一次
    s = re.sub(r"'[^'\n]{12,}'", "'***'", s)
    s = re.sub(r'"[^"\n]{12,}"', '"***"', s)
    s = re.sub(r"([=:]\s*['\"])[^'\n]{12,}", r"\1***", s)
    s = re.sub(r"Basic\s+[A-Za-z0-9+/=_-]+", "Basic ***", s, flags=re.IGNORECASE)
    s = re.sub(r"Bearer\s+\S+", "Bearer ***", s, flags=re.IGNORECASE)
    # 還原日期（越界索引回退為空字串）
    s = re.sub(r'\x00(\d+)\x00', lambda m: dates[int(m.group(1))] if int(m.group(1)) < len(dates) else '', s)
    return re.sub(r'[\x00-\x09\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2028\u2029\u2066-\u2069\u2060-\u206f\u00ad\u061c\u180e\ufe00-\ufe0f\ufeff]', ' ', s)
