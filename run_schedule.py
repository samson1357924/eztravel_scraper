# -*- coding: utf-8 -*-
"""機票爬蟲排程器：每 N 分鐘執行一次 scraper.py（預設 60，可用 config.SCHEDULE_INTERVAL_MINUTES 調整）。"""

import os
import sys
import json
import subprocess
import math
import re
import stat
import threading
import time
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timedelta

import schedule

import cli_policy
import timing_policy
import notification_util
import sanitize_util
from sanitize_util import sanitize_truncated, config_permission_warning
from state_util import _read_dict_strict, atomic_write_json, try_acquire_lock, update_state

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
SCRAPER_PATH = os.path.join(SCRIPT_DIR, 'scraper.py')
LOG_PATH = os.environ.get('SCHEDULER_LOG_PATH') or os.path.join(SCRIPT_DIR, 'schedule_log.log')  # 測試可注入替代路徑（對行為無影響）


def _interval_floor_minutes():
    """N3 地板：5 分鐘；僅 EZTRAVEL_ALLOW_SHORT_INTERVAL 精確 '1' 時放寬為 1。
    PR #29 hot-reload 合併時，_interval_from_snapshot() 須呼叫本 helper（勿恢復舊硬編 1）。"""
    return 1 if os.environ.get('EZTRAVEL_ALLOW_SHORT_INTERVAL') == '1' else 5


def _validate_schedule_interval(raw):
    """驗證排程間隔（分鐘）：bool 拋 TypeError（先於 int）、max(_interval_floor_minutes(), int(raw))、datetime+timedelta 預驗證溢位；成功回傳 interval。
    本函式不吞任何例外（含 KeyboardInterrupt），由呼叫端決定 fallback：啟動端僅舊版 config.py 失敗回退 60 分鐘、
    熱重排端（_interval_from_snapshot）失敗轉為 None 維持目前間隔。"""
    if isinstance(raw, bool):
        raise TypeError('SCHEDULE_INTERVAL_MINUTES 不接受 bool 值')
    interval = max(_interval_floor_minutes(), int(raw))
    datetime.now() + timedelta(minutes=interval)  # 超大間隔預驗證：與 schedule 註冊相同的 datetime+timedelta
    return interval


EXIT_CONFIG_ERROR = 1
INTERVAL_MINUTES = 60
_config_name = 'config.py'
_initialized = False


_initial_jitter = (False, 0.025, 120)


def initialize_cli():
    """Pin the scheduler's source and initial timeout at startup only."""
    global INTERVAL_MINUTES, JOB_TIMEOUT_SECONDS, _LAST_GOOD_JOB_TIMEOUT_SECONDS
    global _config_name, _initialized, _initial_jitter
    if _initialized:
        return EXIT_OK
    interval = 60
    config = None
    try:
        config = sanitize_util.startup_config(__file__)
        interval = _validate_schedule_interval(getattr(config, 'SCHEDULE_INTERVAL_MINUTES', 60))
    except (Exception, SystemExit) as e:
        if sanitize_util.config_source_changed():
            print(sanitize_util.SOURCE_CHANGED_MESSAGE, file=sys.stderr)
            return EXIT_CONFIG_ERROR
        if sanitize_util.using_json_config():
            if isinstance(e, sanitize_util.JsonConfigError):
                print(e, file=sys.stderr)
            else:
                print("config.json 格式錯誤: SCHEDULE_INTERVAL_MINUTES 超出可排程範圍", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        # 舊版 config.py 載入錯誤（含 sys.exit）沿用預設值，只印類別名以免外洩敏感資訊。
        print(f"警告：讀取 config.py 的 SCHEDULE_INTERVAL_MINUTES 失敗（{e.__class__.__name__}），改用預設 {interval} 分鐘",
              file=sys.stderr)

    _config_name = 'config.json' if sanitize_util.using_json_config() else 'config.py'

    # 設定檔權限過寬時提醒（啟動時僅警告、不退出；實際發送時由 notify_failure fail-closed 阻斷）
    if _perm_warning := config_permission_warning():
        print(_perm_warning, file=sys.stderr)
    try:
        _initial_jitter = cli_policy.schedule_jitter(config)
        cli_policy.request_jitter(config)
    except (TypeError, ValueError, OverflowError):
        print("排程偏移或請求延遲設定無效，請檢查比例與秒數範圍", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    INTERVAL_MINUTES = interval
    JOB_TIMEOUT_SECONDS = _compute_job_timeout_seconds(config)
    _LAST_GOOD_JOB_TIMEOUT_SECONDS = JOB_TIMEOUT_SECONDS
    _configure_logging()
    _initialized = True
    return EXIT_OK


class SecureRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler 讓每次輪替後新建的 log 檔維持 0600。"""

    def _open(self):
        fd = _private_log_fd(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            return os.fdopen(fd, 'a', encoding=self.encoding, errors=self.errors)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise


def _private_log_fd(path, flags):
    # Check and restrict the opened file itself, including after rollover.
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise PermissionError("expected a private regular log file")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _configure_logging():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[
            SecureRotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=5, encoding='utf-8'),
            logging.StreamHandler(),
        ],
    )
    # range(1, 6) 對應上方 SecureRotatingFileHandler 的 backupCount=5（備份檔 .1–.5）
    for _backup_index in range(1, 6):
        _backup_path = f"{LOG_PATH}.{_backup_index}"
        try:
            _backup_lstat = os.lstat(_backup_path)
        except OSError:
            continue  # 不存在等：無備份可處理，靜默跳過
        if not stat.S_ISREG(_backup_lstat.st_mode):
            continue  # symlink／目錄／其他非一般檔：不經 symlink chmod，靜默跳過
        try:
            os.close(_private_log_fd(_backup_path, os.O_RDONLY))  # 既有輪替備份同樣僅擁有者可讀
        except OSError as e:
            print(f"警告：備份 log 檔權限設定失敗（{e.__class__.__name__}），log 檔可能不是 0600", file=sys.stderr)


logger = logging.getLogger('run_schedule')

STATE_PATH = os.environ.get('SCHEDULER_STATE_PATH') or os.path.join(SCRIPT_DIR, '.scheduler_state.json')  # 測試可注入替代路徑（對行為無影響）

# 通知 HTTP 詳情降級環境變數：排程器啟動 scraper 子程序時設定此變數為
# 'status'（見 run_script），使子程序的通知錯誤只印狀態碼，避免其 stdout
# 內的未知伺服器片段經脫敏後寫入 schedule_log.log。
# 名稱鏡像 scraper.py 的 NOTIFY_HTTP_DETAIL_ENV_VAR（scheduler 不得
# import scraper），改名須兩處同步；值引用 adapter 常數 ('status')。
NOTIFY_HTTP_DETAIL_ENV_VAR = 'EZTRAVEL_NOTIFY_HTTP_DETAIL'

# scraper CLI exit codes 鏡像：must mirror scraper.py（scheduler 不得 import scraper），改值須兩處同步。
EXIT_OK = 0
EXIT_TOTAL_FAILURE_ALERTED = 2
EXIT_TOTAL_FAILURE_UNALERTED = 3
EXIT_CHEAP_UNDELIVERED = 4
EXIT_SKIPPED_ALREADY_RUNNING = 5
EXIT_LOCK_ERROR = 6
EXIT_RATE_LIMITED_INCOMPLETE = 7
EXIT_STREAK_PERSIST_FAILED = 8

# 機器可判讀停輪原因標記鏡像：must mirror scraper.py（scheduler 不得 import scraper），改值須兩處同步。
STOP_REASON_PREFIX = 'EZTRAVEL_STOP_REASON='
STOP_REASON_DAILY_BUDGET_EXHAUSTED = 'daily_budget_exhausted'
STOP_REASON_PARTIAL_ALERT_DELIVERED = 'partial_failure_alert_delivered'
STOP_REASON_LEDGER_READ_FAILED = 'ledger_read_failed'
STOP_REASON_LEDGER_RECORD_FAILED = 'ledger_record_failed'
STOP_REASON_RATE_LIMIT_COOLDOWN = 'rate_limit_cooldown'
STOP_REASON_RATE_LIMITED_STOP = 'rate_limited_stop'
STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE = 'clock_rollback_unverifiable'
STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED = 'cooldown_state_persist_failed'
STOP_REASON_STATE_REREAD_FAILED = 'state_reread_failed'

# Process-local safety latch: a failed cooldown persistence stops this scheduler instance only.
_SAFETY_STOPPED = False


def _extract_stop_reason(stderr_text):
    """從子程序 stderr 擷取最後一個合法的停輪原因標記（僅接受 [a-z0-9_]+），否則 None。"""
    last_reason = None
    for line in (stderr_text or '').splitlines():
        if line.startswith(STOP_REASON_PREFIX):
            token = line[len(STOP_REASON_PREFIX):]
            if re.fullmatch(r'[a-z0-9_]+', token):
                last_reason = token
    return last_reason


def _latch_cooldown_persistence_failure(stderr):
    """辨識安全停止訊號；逾時輸出可為 bytes，但原始 stderr 不會寫入日誌。"""
    global _SAFETY_STOPPED
    if isinstance(stderr, bytes):
        stderr = stderr.decode('utf-8', errors='replace')
    if not isinstance(stderr, str):
        return

    signal = f"{STOP_REASON_PREFIX}{STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED}"
    lines = stderr.splitlines()
    if STOP_REASON_PREFIX + STOP_REASON_STATE_REREAD_FAILED in lines:
        _SAFETY_STOPPED = True
        logger.error("查詢後無法核對狀態，已停止後續排程，請停機檢查後再啟動")
    if signal not in lines:
        return

    _SAFETY_STOPPED = True
    logger.error(
        "冷卻狀態連續兩次無法寫入，已暫停本行程後續爬蟲執行；"
        "此暫停不會跨排程器重啟保留，須人工介入確認狀態檔後再重啟"
    )


_CONFIG_SNAPSHOT_UNSET = object()  # 未傳快照時讀取啟動時選定的來源，None 表示快照失敗


def _compute_job_timeout_seconds_with_status(config_snapshot=_CONFIG_SNAPSHOT_UNSET):
    """依 config 計算單次執行的逾時上限：max(600, int(days_capped × 資源數 ×（60s 請求預算 + 有效間隔）) + 300 + ceil(days_capped/20) × per_batch_budget + per_batch_budget)。
    請求預算 60 = 2×scraper.API_TIMEOUT（30）：requests timeout 分別作用於 connect/read 階段。
    有效間隔／來源數與 scraper 共用 cli_policy；+300s base buffer 保留，涵蓋查詢結束後的基本通知餘裕。
    + 一次健康告警（部分失敗/落盤失敗等）預算 per_batch_budget（未啟用任何管道時 per_batch_budget 為 0，不加無謂時間）。
    Notify budget = ceil(days/20) batches × per_batch_budget（已啟用管道才計入）：
    LINE 20（2×10s connect/read）、Telegram 20（2×10s connect/read）、Email 120（4 stages × 30s SMTP：connect/starttls/login/send）。
    Email 的 send_message 對每位收件者各做一次 RCPT 往返（每次亦受 30s 上限），多收件人時最壞情況隨人數放大；
    第 5 段 quit 另最多 30s，300s base buffer 僅在約 10 批以內足以吸收。
    管道啟用偵測共用 notification_util.channel_configured（僅存在性＋佔位符語意，不做格式 regex）：
    各欄位 safe str()+strip 後非空、且非 YOUR_ 佔位符；收件人 TO_EMAIL 採逐地址語意，
    任一非 RECEIVER_ 地址存在即視為已設定（全部皆佔位符或無可解析地址時未設定）；
    單一欄位轉型失敗僅停用該管道，不讓整個推導退回 600。
    此公式是估算與強制終止上限，非 wall-clock 保證：requests timeouts are per-phase（connect/read 分別計時），
    且通知字元上限可讓實際批數多於 ceil(days/20)（20 筆/批假設），實際耗時可能超出估算。config 或日期無法解析時退回 600。
    快照語意（N2 熱重載）：傳入 config_snapshot 時以該快照純推導（不經 import config，利於測試）；
    未傳參數時讀取啟動時選定的來源（啟動常數 JOB_TIMEOUT_SECONDS 與既有呼叫相容）；
    傳入 None 時本純函式仍退回 600（相容既有直接呼叫，警告由取快照的呼叫端負責，本函式不記 log）；
    但 _resolve_job_timeout_seconds 於快照失敗時不呼叫本函式，改沿用 last-good 逾時（見該函式）。
    成功旗標（F2）：回傳 (seconds, ok)——合法推導（含合法算出 600）ok=True；日期解析失敗、反向日期
    範圍（end < start）、屬性存取例外、SystemExit、傳入 None 等 fallback 路徑 ok=False 且
    seconds=600。單一欄位轉型失敗僅停用該管道／退回該欄位有效值仍屬合法推導（ok=True），
    不讓整個推導變 fallback。
    對外相容包裝 _compute_job_timeout_seconds 僅回傳 seconds（行為不變）。"""
    try:
        if config_snapshot is _CONFIG_SNAPSHOT_UNSET:
            config = sanitize_util.default_config()
        elif config_snapshot is None:
            return 600, False
        else:
            config = config_snapshot
        start = datetime.strptime(str(getattr(config, 'START_DATE', '')), '%Y-%m-%d')
        end = datetime.strptime(str(getattr(config, 'END_DATE', '')), '%Y-%m-%d')
        if end < start:
            # 反向日期範圍視為推導失敗（顯式回 fallback，不夾限為 1 天）：回 (600, False)
            # 使 _resolve 沿用 last-good 而不被污染；同日（end == start）仍為合法 1 天推導。
            return 600, False
        days = max((end - start).days + 1, 1)
        raw_types = getattr(config, 'RESOURCE_TYPES', cli_policy.DEFAULT_RESOURCE_TYPES)
        resource_types, _ = cli_policy.normalize_resource_types(raw_types)
        n_rt = len(resource_types)
        delay, _ = cli_policy.request_delay_seconds(config)
        enabled, _, upper = cli_policy.request_jitter(config)
        if enabled:
            delay = max(delay, upper)
        override = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE') == '1'
        days = min(days, 400 if override else 62)  # 與 scraper 的 62 天上限（override 時 400 天硬上限）對齊
        # Notify budget：與 scraper／adapter 共用存在性＋佔位符語意（不做格式驗證）；
        # per-field 轉型失敗只停用該管道（由 channel_configured 內部吸收）。
        per_batch_budget = 0
        if notification_util.channel_configured(config, 'line'):
            per_batch_budget += 20  # LINE：2×10s connect/read
        if notification_util.channel_configured(config, 'telegram'):
            per_batch_budget += 20  # Telegram：2×10s connect/read
        if notification_util.channel_configured(config, 'email'):
            per_batch_budget += 120  # Email：4 stages × 30s SMTP（send 每位收件者一次 RCPT、各受 30s；quit 第 5 段另最多 30s，base buffer 僅約 10 批內可吸收）
        notify_budget = ((days + 19) // 20) * per_batch_budget  # ceil(days/20) batches
        return max(600, int(days * n_rt * (60 + delay)) + 300 + notify_budget + per_batch_budget), True
    except SystemExit:
        # config 頂層 sys.exit（含啟動段失敗後再次 import）：比照其他載入失敗回預設 600，
        # 不得逸出終止排程器；KeyboardInterrupt 不在此捕捉、仍向上拋
        return 600, False
    except Exception:
        return 600, False


def _compute_job_timeout_seconds(config_snapshot=_CONFIG_SNAPSHOT_UNSET):
    """相容包裝：僅回傳推導秒數（fallback 仍為 600），成功旗標見 _compute_job_timeout_seconds_with_status。"""
    seconds, _ok = _compute_job_timeout_seconds_with_status(config_snapshot)
    return seconds


# 此值僅為啟動推導初值（last-good 初值），執行期生效值見 _resolve_job_timeout_seconds()
JOB_TIMEOUT_SECONDS = 600

_LAST_GOOD_JOB_TIMEOUT_SECONDS = JOB_TIMEOUT_SECONDS  # last-good 逾時：初值為啟動推導值，每次快照推導成功（ok=True）後更新，fallback 不更新


def _safe_warn(message):
    """best-effort 安全警告：logger.warning 拋 Exception/SystemExit 時吞掉，
    此兩處（_resolve 逾時警告）失敗不阻斷逾時解析與本次 job 啟動；
    KeyboardInterrupt 不在捕捉範圍、仍向上拋。
    比照 _warn_reschedule_suppressed 的吞例外慣例，但不含重複警告抑制邏輯。"""
    try:
        logger.warning(message)
    except (Exception, SystemExit):
        pass


def _job_snapshot():
    try:
        return sanitize_util.get_config()
    except KeyboardInterrupt:
        raise
    except BaseException:
        return None


def _resolve_job_timeout_seconds(snapshot=_CONFIG_SNAPSHOT_UNSET):
    """每次 job 執行前呼叫：以 sanitize_util.get_config() 快照重算單次逾時（N2 熱重載）。

    快照成功且推導成功（ok=True，含合法算出 600）：以該快照推導本次逾時，並更新 last-good
    （_LAST_GOOD_JOB_TIMEOUT_SECONDS）。
    快照失敗（get_config 回 None 或其期間拋 Exception/SystemExit），或快照可得但推導走 fallback
    （ok=False：日期解析失敗、反向日期範圍、屬性存取例外等）：比照快照失敗警告並沿用 last-good 逾時，
    fallback 的 600 不更新 last-good，不再硬退回 600 秒；last-good 初值為啟動常數
    JOB_TIMEOUT_SECONDS，故首次執行前尚無成功快照時沿用啟動推導值（啟動常數僅保留啟動時
    推導值供相容/檢視）。
    本函式只在 job 啟動前取一次值，交給 run_script 後固定，執行中 config 變更不追溯；
    兩處警告皆經 _safe_warn best-effort 發出：logger.warning 拋 Exception/SystemExit 時
    吞掉並仍回傳 last-good（此兩處警告失敗不阻斷逾時解析與本次 job 啟動）；
    KeyboardInterrupt 仍向上拋。"""
    global _LAST_GOOD_JOB_TIMEOUT_SECONDS
    if snapshot is _CONFIG_SNAPSHOT_UNSET:
        snapshot = _job_snapshot()
    if snapshot is None:
        _safe_warn(f"無法取得 {_config_name} 快照，本次執行逾時沿用上一次成功推導值 {_LAST_GOOD_JOB_TIMEOUT_SECONDS} 秒")
        return _LAST_GOOD_JOB_TIMEOUT_SECONDS
    timeout_seconds, ok = _compute_job_timeout_seconds_with_status(snapshot)
    if not ok:
        _safe_warn(f"無法依 {_config_name} 快照推導本次逾時，本次執行逾時沿用上一次成功推導值 {_LAST_GOOD_JOB_TIMEOUT_SECONDS} 秒")
        return _LAST_GOOD_JOB_TIMEOUT_SECONDS
    _LAST_GOOD_JOB_TIMEOUT_SECONDS = timeout_seconds
    return timeout_seconds


def _interval_from_snapshot(snapshot):
    """純函式：由 config 快照推導排程間隔（分鐘），經 _validate_schedule_interval 驗證（與啟動端共用）。

    缺鍵預設 60；除 KeyboardInterrupt 外的 BaseException 皆回傳 None（bool／轉型失敗／超大溢位、
    屬性存取拋 RuntimeError／SystemExit 等皆然），由呼叫端 _maybe_reschedule 維持目前間隔
    （不再退回 60）；KeyboardInterrupt 向上拋。例外：property getter 拋 AttributeError 時，
    getattr(..., 60) 的預設值語意將其視為缺鍵而回 60，不經本函式的 except。
    快照為 None 的失敗語意亦由呼叫端處理，不經本函式。"""
    try:
        return _validate_schedule_interval(getattr(snapshot, 'SCHEDULE_INTERVAL_MINUTES', 60))
    except KeyboardInterrupt:
        raise
    except BaseException:
        return None


_RESCHEDULE_SNAPSHOT_FAILED = False  # 相容旗標：True 表示警告抑制作用中（原因見下行），快照恢復成功後重置為 False
_RESCHEDULE_LAST_WARNING_REASON = None  # 上次警告原因：None（無抑制）/ 'snapshot'（快照失敗）/ 'invalid'（間隔值非法）；原因變更重新警告、同原因抑制
_PENDING_ROLLBACK_JOBS = []  # rollback cancel 失敗而仍留在 registry 的新 job：每輪重排檢查最先逐一清理（與快照合法性分離，見 _maybe_reschedule）（F1）
_MAIN_RESCHEDULE_LAST_ERROR_CLASS = None  # main 主迴圈上次 _maybe_reschedule 失敗的例外類別名：同類別連續失敗僅警告一次，成功一輪後重置為 None（避免每秒洗 log）


def _warn_reschedule_suppressed(reason, message):
    """依上次警告原因抑制重複警告：同原因不重複 log，原因變更重新警告；旗標先轉態再 log，
    logger.warning 拋 Exception/SystemExit 時吞掉（旗標已正確轉態，同原因下輪不再嘗試警告）。
    相容舊慣例：外部以 _RESCHEDULE_SNAPSHOT_FAILED=False 手動重置旗標時，一併視為原因重置。"""
    global _RESCHEDULE_SNAPSHOT_FAILED, _RESCHEDULE_LAST_WARNING_REASON
    if _RESCHEDULE_SNAPSHOT_FAILED is False:
        _RESCHEDULE_LAST_WARNING_REASON = None
    if _RESCHEDULE_LAST_WARNING_REASON == reason:
        return
    _RESCHEDULE_LAST_WARNING_REASON = reason
    _RESCHEDULE_SNAPSHOT_FAILED = True
    try:
        logger.warning(message)
    except (Exception, SystemExit):
        pass


def _reset_reschedule_warning_state():
    """快照恢復成功（取得合法間隔）後重置警告抑制狀態，下次失敗可重新警告。"""
    global _RESCHEDULE_SNAPSHOT_FAILED, _RESCHEDULE_LAST_WARNING_REASON
    _RESCHEDULE_LAST_WARNING_REASON = None
    _RESCHEDULE_SNAPSHOT_FAILED = False


def _cleanup_pending_rollback_jobs(scheduler):
    """逐一 cancel _PENDING_ROLLBACK_JOBS 殘留的新 job：成功才 pop(0)，任一失敗例外上拋、
    失敗筆保留清單頭待下輪重試（不吞例外、不走警告抑制路徑，由呼叫端容錯）。與
    _discard_jobs_added_since 差異：本函式遇 KeyboardInterrupt 即時穿透、失敗筆逐 tick 重試
    （discard 則登記 pending 並延遲首個 KI 至全數處理完畢）。"""
    while _PENDING_ROLLBACK_JOBS:
        scheduler.cancel_job(_PENDING_ROLLBACK_JOBS[0])
        _PENDING_ROLLBACK_JOBS.pop(0)


def _discard_jobs_added_since(known_jobs):
    """摘除快照後新增的 job（首次註冊防禦清理）：known_jobs 是註冊前快照持有的 job
    引用清單（含 fallback 成功路徑額外保留的 scheduled_job），以 identity
    (any(job is known_job)) 判定不屬已知者。雙失敗路徑與 fallback 成功路徑皆呼叫本
    helper 清理（不清空整表）：cancel 成功才以 identity 就地自 _PENDING_ROLLBACK_JOBS 移除
    該筆；cancel 拋 (Exception, SystemExit) 時吞掉該例外並將該筆以 identity 登記至
    _PENDING_ROLLBACK_JOBS（逐項 is 查重、不在才 append，已在則保留位置不重複），與
    _cleanup_pending_rollback_jobs「成功才 pop、失敗保留待下輪重試」invariant 一致——
    registry 殘留待後續 _cleanup_pending_rollback_jobs 每輪重試，main 亦因 pending 非空改走
    targeted 分流，殘留永不經 run_pending 執行。cancel 拋 KeyboardInterrupt 時比照
    (Exception, SystemExit) 以 identity 登記 pending 並記下第一個 KI 實例、繼續處理其餘
    筆，全數處理完畢後才延遲穿透 raise 該 KI 實例（不即時中斷清理、也不重複登記）。
    真實 schedule 1.2.2 無 append-then-raise 語意，此為防禦未來版本／stub。"""
    pending_keyboard_interrupt = None
    for added_job in [job for job in schedule.jobs
                      if not any(job is known_job for known_job in known_jobs)]:
        try:
            schedule.cancel_job(added_job)
        except KeyboardInterrupt as exc:
            if pending_keyboard_interrupt is None:
                pending_keyboard_interrupt = exc
            if not any(pending_job is added_job for pending_job in _PENDING_ROLLBACK_JOBS):
                _PENDING_ROLLBACK_JOBS.append(added_job)
        except (Exception, SystemExit):
            if not any(pending_job is added_job for pending_job in _PENDING_ROLLBACK_JOBS):
                _PENDING_ROLLBACK_JOBS.append(added_job)
        else:
            for pending_index in range(len(_PENDING_ROLLBACK_JOBS) - 1, -1, -1):
                if _PENDING_ROLLBACK_JOBS[pending_index] is added_job:
                    del _PENDING_ROLLBACK_JOBS[pending_index]
    if pending_keyboard_interrupt is not None:
        raise pending_keyboard_interrupt


def _dispatch_committed_job_if_due(committed_job):
    """僅 pending 非空期間由 main 分流呼叫：以 schedule 原生 should_run/run 語意只執行
    已 commit 的 scheduled_job，pending 與未註冊 job 不跑；CancelJob 比照
    Scheduler._run_job 取消。例外不吞，由 main dispatch try 處理。"""
    if committed_job is None:
        return False
    if any(pending_job is committed_job for pending_job in _PENDING_ROLLBACK_JOBS):
        return False
    if not any(job is committed_job for job in schedule.jobs):
        return False
    if not committed_job.should_run:
        return False
    ret = committed_job.run()
    if ret is schedule.CancelJob or isinstance(ret, schedule.CancelJob):
        schedule.cancel_job(committed_job)
    return True


def _warn_main_reschedule_error_once(exc):
    """main 主迴圈 _maybe_reschedule 拋 (Exception, SystemExit) 時只記例外類別名（不印原始訊息）；
    同例外類別連續失敗僅警告一次，避免每秒 tick 洗 log，成功一輪後由 _reset_main_reschedule_error
    重置。旗標先轉態再 log，logger.error 拋 (Exception, SystemExit) 時吞掉（同類別下輪不再嘗試）；
    logger.error 拋 KeyboardInterrupt 不在此吞，由 main 呼叫處攔截轉 sys.exit(0) 優雅退出。"""
    global _MAIN_RESCHEDULE_LAST_ERROR_CLASS
    error_class = exc.__class__.__name__
    if _MAIN_RESCHEDULE_LAST_ERROR_CLASS == error_class:
        return
    _MAIN_RESCHEDULE_LAST_ERROR_CLASS = error_class
    try:
        logger.error(f"重排檢查失敗（{error_class}），本輪維持目前排程並依 pending 狀態分流（同類別持續失敗不再重複警告）")
    except (Exception, SystemExit):
        pass


def _reset_main_reschedule_error():
    """_maybe_reschedule 成功一輪後重置主迴圈重排錯誤警告抑制，下次同類失敗可重新警告。

    此處「成功」＝_maybe_reschedule 未拋例外（含壞快照／非法間隔早退輪次：helper 內部警告後
    原樣回傳、未拋錯），與 _RESCHEDULE_* 抑制狀態「cleanup 成功且取得合法間隔後」才重置的
    定義不同（後者見 _reset_reschedule_warning_state）。"""
    global _MAIN_RESCHEDULE_LAST_ERROR_CLASS
    _MAIN_RESCHEDULE_LAST_ERROR_CLASS = None


def _maybe_reschedule(current_interval, scheduled_job=None, *, scheduler=None, job_func=None,
                      snapshot=_CONFIG_SNAPSHOT_UNSET):
    """檢查 config 快照間隔並（必要時）即時重排，回傳 (生效間隔, 已註冊 job)。

    主迴圈每輪呼叫本 helper（抽出以利以假 registry／假 job 測試，避免主迴圈不可測）：
    - 取得 scheduler/job_func 預設值後最先清理 _PENDING_ROLLBACK_JOBS（_cleanup_pending_rollback_jobs）：
      pending 清理已與快照合法性分離、先清後判——置於快照取得與快照失敗／間隔非法早退路徑「之前」，
      故壞快照（None）或非法間隔的輪次也會先清 pending（不變量：清理不再依賴快照合法性）；
      snapshot=_CONFIG_SNAPSHOT_UNSET 時亦先 cleanup 再 get_config（順序不影響正確性，如此最一致）。
      清理逐一 cancel、成功才出清單，任一失敗例外直接上拋（不吞、不走警告抑制路徑，
      失敗筆保留清單頭待下輪重試），本輪不註冊新 job，避免 registry 累積殘留。
    - 快照失敗（None 或取得期間例外/SystemExit，原因 'snapshot'）或間隔值非法（轉型失敗、bool、
      超大間隔預驗證失敗，原因 'invalid'）時警告並維持 current_interval 與 scheduled_job 不動
      （不 cancel 舊 job、不重註冊；pending 已先清理）。警告依上次警告原因抑制：同原因僅首次警告、
      原因變更重新警告；警告抑制狀態於「cleanup 成功且取得合法間隔後」重置（合法路徑上、
      同間隔早退之前）；旗標先轉態再 log，logger.warning 例外不外拋（見 _warn_reschedule_suppressed）。
    - 快照間隔與 current_interval 相同：原樣回傳，不 cancel、不重註冊（pending 已先清理）。
    - 快照間隔不同：先以 scheduler.every(新間隔).minutes.do(job_func) 註冊新 job，註冊成功後
      才 cancel 舊 job（存在時）——註冊失敗時舊 job 不遺失、例外上拋由主迴圈容錯後下輪重試；
      cancel 失敗時 rollback（cancel 新 job）再拋出原始例外；rollback 本身失敗的新 job 登記至
      _PENDING_ROLLBACK_JOBS 待下輪清理（不重複登記）。rollback cancel 的捕捉範圍比照專案慣例
      except (Exception, SystemExit)：rollback 拋 SystemExit 亦被捕捉並登記 pending，原始 cancel
      例外照常傳播（不被遮蔽為 SystemExit 路徑），主迴圈下輪再清理 pending（外層對任一原始
      cancel 例外（含 KeyboardInterrupt）皆先嘗試 rollback 再原樣拋出）；register/cancel
      皆成功後才記 log，捕捉範圍 (Exception, SystemExit)：log 失敗（含 SystemExit）不外拋，
      成功重排必回傳新 (間隔, job) tuple，避免 tuple/registry 漂移的孤兒 job 或下輪重複註冊。
    - 主迴圈分流語意：本 helper 例外由主迴圈容錯且不阻斷 dispatch——pending 為空時照常
      run_pending（舊 job 仍可執行）、pending 非空（清理/rollback 失敗殘留）時僅 targeted
      執行已 commit 的 scheduled_job（pending 本身不執行，避免雙跑）。

    next_run 計算選擇：新間隔自「重排時刻」起算（重排時刻 + 新間隔），不自上次執行起算。
    理由：(1) schedule 庫重註冊本即以 now + 新間隔計算 next_run，沿用此語意不需另行追蹤
    last_run（跨啟動首跑與 cancel 後該基準即遺失）；(2) 若縮短間隔且自上次執行起算，上次執行
    可能已超過新間隔而立即重跑，與剛結束的 job 背靠背觸發 ezTravel 限流；自重排時刻起算保證
    變更後至少再等一個新間隔；(3) 不比照「重啟排程器即立即執行」造成驚訝的立即執行。
    此選擇由假 registry 與真實 schedule 兩類測試釘選，下次執行為重排時刻 + 新間隔。"""
    if scheduler is None:
        scheduler = schedule
    if job_func is None:
        job_func = job
    # pending 清理前移：取得預設值後最先清理（快照取得／合法性判斷之前）；清理失敗例外
    # 直接上拋（不吞、不走警告抑制路徑），主迴圈另以 targeted dispatch 分流（僅 committed）。
    _cleanup_pending_rollback_jobs(scheduler)
    if snapshot is _CONFIG_SNAPSHOT_UNSET:
        try:
            snapshot = sanitize_util.get_config()
        except KeyboardInterrupt:
            raise
        except BaseException:
            snapshot = None
    if snapshot is None:
        _warn_reschedule_suppressed(
            'snapshot',
            f"無法取得 {_config_name} 快照，維持目前排程間隔 {current_interval} 分鐘不重排（持續失敗期間不再重複警告）")
        return current_interval, scheduled_job
    new_interval = _interval_from_snapshot(snapshot)
    if new_interval is None:
        _warn_reschedule_suppressed(
            'invalid',
            f"無法取得 {_config_name} 快照間隔值，維持目前排程間隔 {current_interval} 分鐘不重排（持續失敗期間不再重複警告）")
        return current_interval, scheduled_job
    # cleanup 已成功（本函式最先執行且未拋錯）且已取得合法間隔：此時才重置警告抑制狀態，
    # 並置於同間隔早退之前（快照恢復成功不再重複警告，下次失敗可重新警告）。
    _reset_reschedule_warning_state()
    options = cli_policy.schedule_jitter(snapshot)
    if new_interval == current_interval:
        if isinstance(scheduled_job, schedule.Job):
            scheduled_job.jitter_options = options
        return current_interval, scheduled_job
    # 原子順序：先註冊新 job（失敗時舊 job 不動、例外上拋），成功後再 cancel 舊 job；
    # cancel 失敗 rollback 新 job 再拋出原始例外，rollback 失敗則登記 pending 待下輪清理；
    # 皆成功後才記 log 且 log 失敗不外拋。
    new_job = scheduler.every(new_interval).minutes.do(job_func)
    if isinstance(new_job, schedule.Job):
        new_job.jitter_options = options
    if scheduled_job is not None:
        try:
            scheduler.cancel_job(scheduled_job)
        except BaseException:
            try:
                scheduler.cancel_job(new_job)
            except (Exception, SystemExit):
                if not any(p is new_job for p in _PENDING_ROLLBACK_JOBS):
                    _PENDING_ROLLBACK_JOBS.append(new_job)  # rollback 失敗：登記 pending，不遮蔽原始 cancel 例外
            raise
    try:
        logger.info(f"排程間隔已變更：{current_interval} -> {new_interval} 分鐘，已取消舊排程並以新間隔重排；"
                    f"新間隔自重排時刻起算，下次執行約 {new_interval} 分鐘後")
    except (Exception, SystemExit):
        pass  # log 失敗（含 SystemExit）不外拋：成功重排仍須回傳新 tuple，避免 tuple/registry 漂移孤兒 job
    return new_interval, new_job


def load_alert_ts():
    try:
        with open(STATE_PATH, 'r', encoding='utf-8') as f:
            state = json.load(f)
        try:
            v = float(state.get('scheduler_last_failure_alert', 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if not math.isfinite(v):
            return 0.0
        if v > time.time():  # 未來時間戳（VM 快照還原／時鐘跳躍）視為無效
            return 0.0
        return v
    except Exception:
        return 0.0


def save_alert_ts(ts):
    try:
        # 在 state_util 的行程鎖內重讀最新狀態後只更新冷卻時間戳，保留其他鍵
        def _set_alert(current):
            current['scheduler_last_failure_alert'] = ts
            return current

        update_state(STATE_PATH, _set_alert)
    except Exception as e:
        logger.warning(f"無法更新失敗通知冷卻狀態: {e.__class__.__name__}")


# 連續失敗通知的冷卻時間（避免排程每輪失敗就轟炸使用者的 LINE/Email/Telegram）
FAILURE_ALERT_COOLDOWN_SECONDS = 6 * 3600

# 排程失敗通知的 Email 主旨（與便宜機票通知的預設主旨區分，經共用 adapter 的 subject 參數送出）
FAILURE_ALERT_EMAIL_SUBJECT = '【爬蟲失敗通知】易遊網排程執行失敗'

_ADAPTER_LOG_LEVELS = {'info': logging.INFO, 'warning': logging.WARNING, 'error': logging.ERROR}

_ADAPTER_EVENT_CHANNELS = {'line', 'email', 'telegram', 'config'}
_ADAPTER_EVENT_OUTCOMES = {
    'sent', 'failed', 'disabled', 'partial', 'warning', 'unavailable', 'stopped',
}
_ADAPTER_EVENT_REASONS = {
    'not_configured', 'incomplete_configuration', 'invalid_recipient_format',
    'invalid_token', 'invalid_header', 'invalid_recipient_list',
    'placeholder_recipients_skipped', 'placeholder_configuration',
    'smtp_response_invalid', 'smtp_refusal_unmatched', 'smtp_all_refused',
    'http_error', 'transport_error', 'configuration_error', 'smtp_close_error',
    'provider_unavailable',
}
_ADAPTER_EVENT_FIELDS = {
    'channel', 'outcome', 'reason', 'http_status', 'accepted', 'refused',
}
_ADAPTER_EVENT_COUNT_LIMIT = 10000


def _log_adapter_event(level, event):
    """Persist only validated structured event fields; never parse diagnostic text."""
    if type(event) is not dict:
        return
    for key in dict.keys(event):
        if type(key) is not str or key not in _ADAPTER_EVENT_FIELDS:
            return

    channel = dict.get(event, 'channel')
    outcome = dict.get(event, 'outcome')
    reason = dict.get(event, 'reason')
    if (type(channel) is not str or channel not in _ADAPTER_EVENT_CHANNELS
            or type(outcome) is not str or outcome not in _ADAPTER_EVENT_OUTCOMES):
        return
    if reason is not None and (type(reason) is not str or reason not in _ADAPTER_EVENT_REASONS):
        return

    if channel == 'config':
        if outcome not in {'unavailable', 'stopped', 'warning'}:
            return
    elif outcome in {'unavailable', 'stopped'}:
        return
    if outcome == 'partial' and channel != 'email':
        return

    http_status = dict.get(event, 'http_status')
    if http_status is not None:
        if (channel not in {'line', 'telegram'} or outcome != 'failed'
                or type(http_status) is not int or not 100 <= http_status <= 599):
            return

    accepted = dict.get(event, 'accepted')
    refused = dict.get(event, 'refused')
    has_counts = 'accepted' in event or 'refused' in event
    if has_counts:
        if (channel != 'email' or outcome != 'partial'
                or 'accepted' not in event or 'refused' not in event
                or type(accepted) is not int or type(refused) is not int
                or not 0 <= accepted <= _ADAPTER_EVENT_COUNT_LIMIT
                or not 0 <= refused <= _ADAPTER_EVENT_COUNT_LIMIT):
            return

    safe_level = level if type(level) is str and level in _ADAPTER_LOG_LEVELS else 'info'
    fields = [f'channel={channel}', f'outcome={outcome}', f'level={safe_level}']
    if reason is not None:
        fields.append(f'reason={reason}')
    if http_status is not None:
        fields.append(f'HTTP {http_status}')
    if has_counts:
        fields.extend((f'accepted={accepted}', f'refused={refused}'))
    logger.log(_ADAPTER_LOG_LEVELS[safe_level], '通知 adapter event: %s', ' '.join(fields))


def notify_failure(job_name, detail, *, expected_version=None):
    """爬蟲執行失敗時，盡力經共用 adapter 發出通知（LINE + Email + Telegram）。任何 Exception/SystemExit 失敗都只記 log、不外拋；KeyboardInterrupt/GeneratorExit 向上拋出，其他 BaseException 子類亦不捕捉（不擴大為 except BaseException）。

    硬性前提：config 無法匯入時，絕對不能嘗試發送——detail 裡可能含 token 原值
    （traceback 會印出引發例外的原始碼行）。此時直接放棄發送，只記 log。
    設定檔權限過寬（mode & 0o077）或版本漂移時 fail-closed：provider 於首查與每管道前
    重驗權限（與 adapter 的重驗同步），阻斷未開始的發送；每次通知呼叫至多記一次阻斷警告、
    不寫入冷卻（視為未送達，下次事件仍可重試）；已在途／已送達的發送無法撤回，
    已送達管道不回滾；查詢流程照常。
    前置動作失敗的安全語意（fail-closed，整體中止發送）：detail 脫敏與冷卻檢查
    （time.time() 與 load_alert_ts()）皆在 try 之內、發送之前。若這些前置動作拋出
    Exception/SystemExit（例如敵意 patch 的 sanitize_truncated、time 或
    load_alert_ts，或自 load_alert_ts 內部逸出的 SystemExit），不以未脫敏內容或
    未知冷卻狀態繼續發送：直接中止本次通知、只記固定通用錯誤事件、不寫冷卻時間戳；
    此時 result 仍為 None，故 except 處理器不會嘗試保存冷卻。反之，一般狀態檔損毀
    仍照常發送：load_alert_ts 對 Exception 內部回傳 0.0（冷卻視為已到期），只有逸出
    其內部處理的失敗（SystemExit 或敵意 patch）才會觸發上述中止。KeyboardInterrupt
    與 GeneratorExit 在任何階段都向上拋出，不得被本邊界吞沒。
    回傳維持 None；僅在至少一個管道送達時寫入冷卻時間戳。
    HTTP 錯誤詳情明確使用 adapter 的 status 模式：event_sink 只持久化固定的
    adapter channel／outcome／allowlisted reason、allowlisted level、驗證後的
    HTTP 狀態碼及有界 SMTP 部分接受計數；不持久化原始 adapter 訊息或例外類別名。
    這只描述結構化通知事件記錄，不代表其他 stdout/stderr 或 log 通道沒有不可信文字。
    本函式同步執行：Email 的 SMTP 階段最壞情境為 connect/starttls/login/send 各 30 秒，
    且 send_message 對每位收件者各做一次 RCPT 往返（每次亦受 30 秒上限），多收件人時
    再放大；quit 為第 5 段、另最多 30 秒。這些都會延後 Telegram 送出與下一個排程 tick；
    JOB_TIMEOUT_SECONDS 的推導已為每批通知計入 120 秒 Email 預算（前 4 段、單一收件人），
    第 5 段 quit 的 30 秒由 300 秒 base buffer 吸收，但僅在約 10 批以內足夠，
    故不需在此另設等待或縮短 timeout。
    """
    result = None
    _perm_blocked = False
    _perm_blocked_warned = False
    try:
        # 對外送內容脫敏：stdout/stderr 可能含 config 語法錯誤行（含 token 原值）或代理憑證
        detail = sanitize_truncated(detail, 1500)  # 先遮蔽（帶 headroom）再截斷至 1500，避免邊界切開機密；內容上限與下方傳送上限一致
        if time.time() - load_alert_ts() < FAILURE_ALERT_COOLDOWN_SECONDS:  # 恰好到期即送（elapsed == cooldown 不滿足 <，照常發送）
            logger.warning("失敗通知在冷卻期內，略過（避免洗版）")
            return
        text = f"機票爬蟲任務 - 執行失敗！\n{sanitize_truncated(job_name, 200)}\n{detail}\n價格警報可能已靜默停止，請於執行目錄檢查 schedule_log.log"
        text = text[:1500]  # 控制長度，避免 LINE/Telegram 因訊息過長拒收而整個送不出去（Email 內文同此上限）

        def _expected_ver():
            # 獨立呼叫時才採用首次載入的設定。子程序告警一律核對啟動快照。
            nonlocal expected_version
            if expected_version is None:
                expected_version = sanitize_util.config_version()
            return expected_version

        # 權限閘門放在 provider 內：adapter 首查與每管道前各呼叫一次，故每次發送前都會
        # 以同一版本鍵重驗（#19 語意）；blocked 回 None 使 adapter 停止後續管道，
        # 已送達管道結果保留。不可只在 wrapper 入口檢查一次。
        def _warn_blocked(perm_warning):
            nonlocal _perm_blocked, _perm_blocked_warned
            # 警告旗標只在發出成功後才記、阻斷旗標亦在發出後才設：發出失敗時兩者
            # 維持 False，下個 provider 呼叫會重試發出；重試仍失敗則由 adapter
            # _call_provider 吞下並浮現通用訊息（後備訊號），重試成功才正確略過
            # 通用訊息。成功發出後絕不重複發出。
            if not _perm_blocked_warned:
                logger.warning(f"{perm_warning}，阻斷失敗通知發送（查詢照常）")
                _perm_blocked_warned = True
            _perm_blocked = True

        def _cfg_provider():
            cfg = sanitize_util.get_config()
            if cfg is None:
                return None
            blocked, perm_warning = sanitize_util.config_permission_blocked(_expected_ver())
            if blocked:
                _warn_blocked(perm_warning)
                return None
            return cfg

        def _send_gate():
            # 不可逆送出點前再驗一次（SMTP login／send_message、各 HTTP POST），
            # 補足 provider 只在管道邊界檢查的空窗。
            blocked, perm_warning = sanitize_util.config_permission_blocked(_expected_ver())
            if blocked:
                _warn_blocked(perm_warning)
                return False
            return True

        # event sink 只接受 adapter 明確提供的固定結構事件；診斷訊息只留在
        # result.messages，不持久化。權限／版本閘門已寫出準確警告時，略過
        # adapter 的通用 config unavailable/stopped 事件；真正 config 遺失仍記錄。
        def _event_sink(level, event):
            if (_perm_blocked and type(event) is dict
                    and event.get('channel') == 'config'
                    and event.get('outcome') in {'unavailable', 'stopped'}):
                return
            _log_adapter_event(level, event)

        result = notification_util.send_notification(
            _cfg_provider, text, subject=FAILURE_ALERT_EMAIL_SUBJECT,
            send_gate=_send_gate,
            http_error_detail=notification_util.HTTP_ERROR_DETAIL_STATUS,
            event_sink=_event_sink)

        if result.config_unavailable and not _perm_blocked:
            logger.error(f'無法讀取 {_config_name}，警報管道可能已癱瘓，請人工檢查排程 log')
            return

        if result.any_sent:
            save_alert_ts(time.time())
        elif not _perm_blocked:
            logger.error("失敗通知未能送出（LINE/Telegram/Email 皆未成功），價格警報可能已靜默停止")
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except (Exception, SystemExit):
        # 任一管道已確認送達時，即使後續以 SystemExit/Exception 中止，仍保存冷卻
        # （已送達不回滾/不重複告警）；零送達時不寫入冷卻。
        if result is not None and result.any_sent:
            try:
                save_alert_ts(time.time())
            except (Exception, SystemExit):
                pass
        # Exception class names are untrusted too; keep this fallback diagnostic fixed.
        try:
            logger.error('發送失敗通知時發生錯誤')
        except (KeyboardInterrupt, GeneratorExit):
            raise
        except BaseException:
            pass

def _notify_job_failure(job_name, detail, expected_version):
    if expected_version is None:
        return notify_failure(job_name, detail)
    if sanitize_util.config_permission_blocked(expected_version)[0]:
        logger.error("設定版本或權限已變更或無法確認，略過失敗通知")
        return
    notify_failure(job_name, detail, expected_version=expected_version)


def _log_and_notify_system_error(job_name, exc, *, expected_version=None):
    # 只記例外類別、不記原始訊息：原始訊息可能含 config 值／路徑等敏感內容；通知內文經 notify_failure 脫敏
    logger.error(f"❌ {job_name} 發生系統錯誤: {exc.__class__.__name__}")
    try:
        _notify_job_failure(job_name, f"系統錯誤: {exc.__class__.__name__}", expected_version)
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        # notify_failure 本應絕不拋例外；此處縱深防禦，避免其逸出造成重複通知嘗試或中斷排程迴圈
        logger.error(f"通知失敗: {e.__class__.__name__}")


# --- 通用執行函式 ---
def run_script(script_name, job_name, timeout_seconds=None, *, expected_version=_CONFIG_SNAPSHOT_UNSET):
    global _SAFETY_STOPPED
    if _SAFETY_STOPPED:
        return

    # timeout_seconds 未傳時於啟動前以 _resolve_job_timeout_seconds 以快照重算；
    # job() 會在執行前重算並傳入。本次值在此固定，執行中 config 變更不追溯至本輪。
    if sanitize_util.config_source_changed():
        logger.error(sanitize_util.SOURCE_CHANGED_MESSAGE)
        return EXIT_CONFIG_ERROR
    if expected_version is _CONFIG_SNAPSHOT_UNSET:
        snapshot = _job_snapshot()
        expected_version = sanitize_util.snapshot_version(snapshot)
        if timeout_seconds is None:
            timeout_seconds = _resolve_job_timeout_seconds(snapshot)
    elif timeout_seconds is None:
        timeout_seconds = _resolve_job_timeout_seconds()
    logger.info(f"⏳ 正在執行：{job_name}...")

    try:
        # 子程序環境：在父行程環境上加入通知降級變數（'status'）。scraper 的
        # send_notification_text 平時以 masked_body 印脫敏摘要供互動診斷，但
        # 其 stdout 在此被擷取並脫敏寫入 schedule_log.log，未知伺服器片段會
        # 存活於已知憑證遮蔽之外而落盤；設定此變數使其只印 HTTP 狀態碼。
        child_env = {**os.environ, NOTIFY_HTTP_DETAIL_ENV_VAR: notification_util.HTTP_ERROR_DETAIL_STATUS,
                     'PYTHONIOENCODING': 'utf-8'}
        if expected_version is not None:
            child_env[sanitize_util.EXPECTED_VERSION_ENV] = sanitize_util.version_fingerprint(expected_version)
        if sanitize_util.using_json_config():
            # 設定檔在排程期間被移除，子程序也不得改為執行 config.py。
            child_env[sanitize_util.REQUIRE_JSON_ENV] = '1'
        elif sanitize_util.using_legacy_config():
            # 父程序檢查後才出現 JSON 時，子程序拒絕切換來源。
            child_env[sanitize_util.REQUIRE_LEGACY_ENV] = '1'
        result = subprocess.run(
            [sys.executable, script_name],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout_seconds,
            env=child_env,
        )

        _latch_cooldown_persistence_failure(getattr(result, "stderr", None))
        # 子程序啟動時才發現來源變更，也不能使用舊收件者發送失敗通知。
        child_reported = (result.returncode == EXIT_CONFIG_ERROR
                          and any(sanitize_util.SOURCE_CHANGED_MESSAGE in (stream or '').splitlines()
                                  for stream in (result.stdout, getattr(result, 'stderr', None))))
        if sanitize_util.config_source_changed(child_reported=child_reported):
            logger.error(sanitize_util.SOURCE_CHANGED_MESSAGE)
            return EXIT_CONFIG_ERROR
        if expected_version is not None and sanitize_util.config_version_blocked(expected_version)[0]:
            logger.error("設定版本或權限已變更或無法確認，略過子程序輸出及失敗通知")
            return EXIT_CONFIG_ERROR

        finish_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        if result.returncode == EXIT_OK:
            logger.info(f"{job_name} 完成時間：{finish_time}")
            # 把爬蟲輸出帶入 log，保留每日票價紀錄（脫敏後寫入）
            for line in (result.stdout or '').strip().splitlines():
                logger.info(f"  {sanitize_truncated(line, 500)}")
            stderr_text = (getattr(result, 'stderr', '') or '').strip()
            if stderr_text:
                # 與 rc=0 stdout 路徑相同逐行記錄：每行各自經 logger 格式化（帶時間戳），
                # 避免子程序輸出中的換行偽造出一行看似有時間戳的 log 紀錄
                logger.warning("子程序 stderr（尾行）:")
                for line in stderr_text.splitlines()[-20:]:
                    logger.warning(f"  {sanitize_truncated(line, 500)}")
        elif result.returncode == EXIT_TOTAL_FAILURE_ALERTED:
            logger.error(f"❌ {job_name} 全部查詢失敗（爬蟲告警已送出，exit code={result.returncode}）(時間：{finish_time})")
            stdout_tail = (result.stdout or '').strip().splitlines()[-20:]
            stderr_tail = (result.stderr or '').strip().splitlines()[-20:]
            if stdout_tail:
                logger.error("標準輸出（最後 20 行）:")
                for line in stdout_tail:
                    logger.error(f"  {sanitize_truncated(line, 500)}")
            if stderr_tail:
                logger.error("錯誤訊息（最後 20 行）:")
                for line in stderr_tail:
                    logger.error(f"  {sanitize_truncated(line, 500)}")
        elif result.returncode == EXIT_SKIPPED_ALREADY_RUNNING:
            logger.info(f"{job_name} 已有另一次執行進行中，跳過本次執行 (時間：{finish_time})")
            stdout_tail = (result.stdout or '').strip().splitlines()[-20:]
            stderr_tail = (result.stderr or '').strip().splitlines()[-20:]
            if stdout_tail:
                logger.info("標準輸出（最後 20 行）:")
                for line in stdout_tail:
                    logger.info(f"  {sanitize_truncated(line, 500)}")
            if stderr_tail:
                logger.info("錯誤訊息（最後 20 行）:")
                for line in stderr_tail:
                    logger.info(f"  {sanitize_truncated(line, 500)}")
        elif (result.returncode == EXIT_RATE_LIMITED_INCOMPLETE
              and _extract_stop_reason(getattr(result, 'stderr', '')) == STOP_REASON_DAILY_BUDGET_EXHAUSTED):
            logger.info(f"{job_name} 今日請求預算已達上限，停止剩餘查詢（exit code={result.returncode}）(時間：{finish_time})")
            stdout_tail = (result.stdout or '').strip().splitlines()[-20:]
            stderr_tail = (result.stderr or '').strip().splitlines()[-20:]
            if stdout_tail:
                logger.info("標準輸出（最後 20 行）:")
                for line in stdout_tail:
                    logger.info(f"  {sanitize_truncated(line, 500)}")
            if stderr_tail:
                logger.info("錯誤訊息（最後 20 行）:")
                for line in stderr_tail:
                    logger.info(f"  {sanitize_truncated(line, 500)}")
        elif (result.returncode == EXIT_RATE_LIMITED_INCOMPLETE
              and _extract_stop_reason(getattr(result, 'stderr', '')) == STOP_REASON_PARTIAL_ALERT_DELIVERED):
            logger.info(f"{job_name} 子程序已送達部分失敗告警，排程器不重複通知（exit code={result.returncode}）(時間：{finish_time})")
            stdout_tail = (result.stdout or '').strip().splitlines()[-20:]
            stderr_tail = (result.stderr or '').strip().splitlines()[-20:]
            if stdout_tail:
                logger.info("標準輸出（最後 20 行）:")
                for line in stdout_tail:
                    logger.info(f"  {sanitize_truncated(line, 500)}")
            if stderr_tail:
                logger.info("錯誤訊息（最後 20 行）:")
                for line in stderr_tail:
                    logger.info(f"  {sanitize_truncated(line, 500)}")
        else:
            logger.error(f"❌ {job_name} 執行失敗 (時間：{finish_time})")
            stdout_tail = (result.stdout or '').strip().splitlines()[-20:]
            stderr_tail = (result.stderr or '').strip().splitlines()[-20:]
            if stdout_tail:
                # 與 rc=0 路徑相同逐行記錄：每行各自經 logger 格式化（帶時間戳），
                # 避免子程序輸出中的換行偽造出一行看似有時間戳的 log 紀錄
                logger.error("標準輸出（最後 20 行）:")
                for line in stdout_tail:
                    logger.error(f"  {sanitize_truncated(line, 500)}")
            if stderr_tail:
                logger.error("錯誤訊息（最後 20 行）:")
                for line in stderr_tail:
                    logger.error(f"  {sanitize_truncated(line, 500)}")
            try:
                _notify_job_failure(job_name, f"exit code={result.returncode}\n" + "\n".join(stdout_tail + stderr_tail),
                                    expected_version)
            except KeyboardInterrupt:
                raise
            except BaseException as e:
                logger.error(f"通知失敗: {e.__class__.__name__}")

    except subprocess.TimeoutExpired as exc:
        _latch_cooldown_persistence_failure(getattr(exc, 'stderr', None))
        logger.error(f"❌ {job_name} 執行逾時（超過 {timeout_seconds} 秒），已強制終止")
        try:
            _notify_job_failure(job_name, f"執行逾時（超過 {timeout_seconds} 秒）已強制終止", expected_version)
        except KeyboardInterrupt:
            raise
        except BaseException as e:
            logger.error(f"通知失敗: {e.__class__.__name__}")
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        _log_and_notify_system_error(job_name, e, expected_version=expected_version)


# --- 定義任務 ---
def job():
    # 每次執行前以 get_config 快照重算逾時並傳入 run_script（執行中變更不追溯本輪，見 run_script）；
    # 執行統一的 scraper.py；run_script 內部已攔截子程序例外並發送失敗通知，
    # 此處僅作最後防線：確保任何逸出 run_script 的例外也不會中斷排程迴圈
    snapshot = _job_snapshot()
    expected_version = sanitize_util.snapshot_version(snapshot)
    try:
        run_script(SCRAPER_PATH, "機票爬蟲任務", timeout_seconds=_resolve_job_timeout_seconds(snapshot),
                   expected_version=expected_version)
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        _log_and_notify_system_error("機票爬蟲任務", e, expected_version=expected_version)


# singleton 鎖 fd（raw int，無 GC destructor）：必須存活於行程期間，
# 存放在模組全域且行程存活期間不關閉它，否則失去互斥（不是回收問題，是沒人關它）；
# main 退出時由取得鎖的呼叫經 _release_run_lock 於 finally 釋放。
_RUN_LOCK_FD = None
_RUN_LOCK_OWNER_TOKEN = None
# 同行程 mutex guard：只保護 _RUN_LOCK_FD/_RUN_LOCK_OWNER_TOKEN 各臨界區（檢查／發布靠
# flock＋mutex 內複查，非 mutex 單一原子）；非跨行程 flock 的取代——跨行程 singleton
# 互斥仍由 try_acquire_lock 的 flock 負責。
_RUN_LOCK_MUTEX = threading.Lock()


def _release_run_lock(acquired_fd, owner_token):
    """owner-only 釋鎖：owner token identity 與 fd 數值相等雙防線，雙雙符合才重置
    全域（fd 與 token 皆設 None）並關閉 fd。

    只關閉 fd（flock 隨 fd 關閉解除），不刪鎖檔、不重算路徑；token 不符（同號碼的
    新 owner fd）或 fd 不符一律 no-op，避免誤關號碼重用的新 fd。不 log、不拋例外
    （close 的 (Exception, SystemExit) 吞掉，含 OverflowError）；例外：KeyboardInterrupt
    （KI 除外）不在吞沒範圍，mutex 取得或 close 期間的第二下 KI 仍穿透（可能取代原
    例外或回傳值），比照 state_util 不宣稱任意時點絕對安全。
    驗證、雙重置與 close 全部在 _RUN_LOCK_MUTEX 內完成（同行程 guard）：呼叫時點
    mutex 須空閒（main 本體期間不持 mutex、finally 呼叫時亦然；本函式不可重入）。"""
    global _RUN_LOCK_FD, _RUN_LOCK_OWNER_TOKEN
    with _RUN_LOCK_MUTEX:
        if type(acquired_fd) is not int or type(_RUN_LOCK_FD) is not int or owner_token is None:
            return
        if _RUN_LOCK_FD != acquired_fd or _RUN_LOCK_OWNER_TOKEN is not owner_token:
            return
        _RUN_LOCK_FD = None
        _RUN_LOCK_OWNER_TOKEN = None
        try:
            os.close(acquired_fd)
        except (Exception, SystemExit):
            pass


class NominalSchedule:
    """Advance before launching a child, under the scheduler's singleton lock."""

    def __init__(self, path, sampler=None):
        self.path = path
        self.sampler = sampler or timing_policy.SlotSampler()
        self.nominal = None
        self.target = None
        self.interval = None
        self.width = None
        self.last_dispatch = None

    def _save(self, nominal, interval, *, dispatched=None):
        # Commit deduplication and the next anchor together, never the random draw.
        last = self.last_dispatch if dispatched is None else dispatched
        state = {"nominal": nominal, "minutes": interval, "last_dispatch": last}
        atomic_write_json(self.path, state, require_dir_sync=os.name == "posix")
        self.last_dispatch = last
        self.nominal, self.interval = nominal, interval
        self.target = None
        self.sampler.discard("cli")

    def start(self, now, interval, enabled):
        try:
            stored = _read_dict_strict(self.path, max_bytes=1024)
        except FileNotFoundError:
            if enabled:
                self._save(now + interval * 60, interval, dispatched=now)
            else:
                self.last_dispatch = now
            return True
        if (set(stored) != {"nominal", "minutes", "last_dispatch"} or type(stored["minutes"]) is not int
                or stored["minutes"] < 1):
            raise ValueError("invalid schedule state")
        nominal = stored["nominal"]
        if type(nominal) not in (int, float) or not math.isfinite(nominal) or nominal <= 0:
            raise ValueError("invalid nominal slot")
        datetime.fromtimestamp(nominal)  # Reject unusable timestamps before dispatch.
        last = stored["last_dispatch"]
        if type(last) not in (int, float) or not math.isfinite(last) or last <= 0:
            raise ValueError("invalid dispatch time")
        datetime.fromtimestamp(last)
        self.last_dispatch = last
        if stored["minutes"] == interval:
            self.nominal, self.interval = nominal, interval
        else:
            self._save(now + interval * 60, interval)
        return False

    def claim(self, now, interval, options, first_due):
        enabled, ratio, cap = options
        step = interval * 60
        width = timing_policy.window_seconds(interval, ratio, cap) if enabled else 0
        if self.interval != interval:
            self._save(first_due, interval)
        earliest = self.last_dispatch + _interval_floor_minutes() * 60
        late = now - self.nominal
        # Keep a live draw until the next nominal. If spacing reaches
        # that window, a late poll may consume both without a second draw.
        elapsed = max(0, math.floor(late / step))
        current = self.nominal + elapsed * step
        pending = self.target is not None and (
            not elapsed or (self.target == earliest and earliest >= current - width)
        )
        if width and not pending and late > width and now > earliest:
            self._save(self.nominal + math.ceil((late - width) / step) * step, interval)
            current = self.nominal
        elif not width and elapsed:
            self._save(current, interval)
        if self.target is None or self.width != width:
            self.width = width
            self.target = max(earliest, self.nominal + self.sampler.offset("cli", width))
            # The file logger must never persist a sampled target.
            if sys.stderr.isatty():
                print(f"原訂 {datetime.fromtimestamp(self.nominal)}，偏移 ±{width:g} 秒，"
                      f"預計 {datetime.fromtimestamp(self.target)}", file=sys.stderr)
        if now < max(self.target, earliest):
            return False
        self._save(current + step, interval, dispatched=now)
        return True


def main():
    global _RUN_LOCK_FD, _RUN_LOCK_OWNER_TOKEN
    if initialize_cli() != EXIT_OK:
        return EXIT_CONFIG_ERROR
    owner_token = object()  # 預建：try_acquire_lock 之前即備妥發布時的 owner token
    # 同行程 guard：mutex 內僅檢查全域是否已被持有（重入路徑）；實際 flock 取得在
    # mutex 外以 local 暫存進行，發布回全域亦在 mutex 內（見下），避免併發啟動的
    # 敗者以 None／其 fd 覆寫勝者的全域。跨行程互斥仍由 flock 負責，mutex 不取代之。
    # mutex 臨界區內禁止 logger／任意 callback IO：僅就地檢查並設旗標，log 一律在
    # with 區塊外執行（重入出口見下、防禦佔用出口見發布段，三出口 log 原文不變）。
    reentry_contended = False
    with _RUN_LOCK_MUTEX:
        if _RUN_LOCK_FD is not None:
            reentry_contended = True
    if reentry_contended:
        logger.error("排程器已在執行（重入 main()）")
        return 1
    acquired_fd = None
    published = False
    local_fd_released = False
    # published／local_fd_released 僅供本 thread 的本次 main 呼叫就地讀寫（local
    # 旗標，不跨 thread 共享）。殘餘窗口：try_acquire_lock 回傳→acquired_fd local
    # 指派之間若 KI 落入，本段 handler 尚未接手 local fd（移交前清理已由
    # state_util.try_acquire_lock 結束、呼叫端 local 尚未建立）；handler 取得
    # mutex／close 期間的第二下 KI 同為固有非同步窗口——比照 state_util 的殘餘
    # 窗口聲明，不宣稱任意時點絕對安全。
    try:
        try:
            acquired_fd = try_acquire_lock(STATE_PATH)
        except OSError as e:
            logger.error(f"無法取得 singleton 鎖（{e.__class__.__name__}），本次啟動退出")
            return 1
        if acquired_fd is None or type(acquired_fd) is not int:
            # contended／型別守門：非 int（含 bool）視同取鎖失敗，絕不寫全域（避免覆寫勝者已發布的 fd）、不 close 本值
            logger.error("已有另一個排程器在執行（singleton 鎖被持有），本次啟動退出，不重複執行排程")
            return 1
        contended_defensive = False
        with _RUN_LOCK_MUTEX:
            if _RUN_LOCK_FD is not None:
                # 防禦：發布時全域已被佔（例如無 fcntl 退化路徑兩呼叫者皆取得 fd），
                # 只關閉自己 local 的 fd 並以 contended 出口退出，不覆寫既有全域；
                # 臨界區內只關 local fd 並設旗標，log 移至 mutex 外（見下）。
                # 旗標先於 close 設定：close 失敗至多洩漏本 local fd，不誤關號碼重用後的他人 fd
                local_fd_released = True
                try:
                    os.close(acquired_fd)
                except OSError:
                    pass
                contended_defensive = True
            else:
                _RUN_LOCK_FD = acquired_fd
                _RUN_LOCK_OWNER_TOKEN = owner_token
                published = True
        if contended_defensive:
            logger.error("已有另一個排程器在執行（singleton 鎖被持有），本次啟動退出，不重複執行排程")
            return 1
        # known_jobs 取點置於本 try 內、仍在啟動 job 後與首次註冊前（None 表示尚未
        # 取快照，body finally 不清理）：使 publish 完成後、進 body try 前的窗口
        # （含本指派行）亦在本段統一 handler 涵蓋範圍內，body 的 try/finally 另行
        # 負責進 body 之後的釋鎖，兩段不重疊接管。
        known_jobs = None
    except BaseException:
        # acquire→publish（含 publish 後至 known_jobs 取點）統一清理：本 thread 已
        # 發布者身分以全域 fd 與本 local fd 數值相等判定（type is int 雙守衛；local
        # fd 尚開啟時號碼不會被他方重用，全域值相等即本 thread 所發布）。取鎖中
        # 尚未移交所有權的中斷已由 state_util.try_acquire_lock 的移交前清理涵蓋；
        # 此段涵蓋回傳之後、進 body try 之前。
        with _RUN_LOCK_MUTEX:
            if (not local_fd_released and type(_RUN_LOCK_FD) is int and type(acquired_fd) is int
                    and _RUN_LOCK_FD == acquired_fd):
                _RUN_LOCK_FD = None
                _RUN_LOCK_OWNER_TOKEN = None
                try:
                    os.close(acquired_fd)
                except (Exception, SystemExit):
                    pass
            elif (not published and not local_fd_released and acquired_fd is not None
                    and type(acquired_fd) is int):
                # 尚未發布（或發布中途全域仍非本 fd）：只關本 local fd，不動全域。
                try:
                    os.close(acquired_fd)
                except (Exception, SystemExit):
                    pass
            # 全域為他人 fd（已發布且已被他人取代）→ 不重置全域、不關他人 fd。
        raise
    try:
        logger.info(f"🚀 排程系統已啟動 (每 {INTERVAL_MINUTES} 分鐘執行一次) ...")

        anchor = NominalSchedule(os.fspath(STATE_PATH) + ".slots")
        try:
            first_launch = anchor.start(time.time(), INTERVAL_MINUTES, _initial_jitter[0])
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            logger.error("無法確認原訂排程，停止以避免重複查價")
            return 1
        try:
            if first_launch:
                job()
        except KeyboardInterrupt:
            logger.info("排程已停止（使用者中斷）")
            sys.exit(0)
        except Exception as e:
            logger.error(f"啟動時執行任務失敗: {e.__class__.__name__}（繼續進入排程迴圈）")

        # Startup safety stop is process-local: do not register a recurring scraper job.
        if _SAFETY_STOPPED:
            return 0

        current_interval = INTERVAL_MINUTES
        known_jobs = list(schedule.jobs)
        try:
            scheduled_job = schedule.every(current_interval).minutes.do(job)
        except (Exception, SystemExit) as e:
            # 防禦式容錯：首次註冊失敗（Exception 與 SystemExit 皆 fallback；驗證器已預驗證間隔，
            # 仍防 schedule 庫側意外）只記類別名並以 60 重註冊；重註冊再拋 (Exception, SystemExit)
            # 時只記類別名後 return 1 乾淨退出（不印 traceback／原始訊息）。
            # KeyboardInterrupt 不在此捕捉、自然穿出。暫時失敗時下一輪 _maybe_reschedule 可能改回
            # 快照間隔（自癒），此 60 僅為保證註冊的基線。
            try:
                logger.error(f"排程首次註冊失敗（{e.__class__.__name__}），改以預設 60 分鐘註冊")
            except (Exception, SystemExit):
                pass
            current_interval = 60
            try:
                scheduled_job = schedule.every(current_interval).minutes.do(job)
            except (Exception, SystemExit) as e2:
                try:
                    logger.error(f"排程首次註冊失敗後以預設 60 分鐘重註冊亦失敗（{e2.__class__.__name__}），退出")
                except (Exception, SystemExit):
                    pass
                _discard_jobs_added_since(known_jobs)
                return 1
            # fallback 成功路徑：雙失敗與 fallback 成功兩路徑皆清理首次 append-then-raise
            # 殘留；known_jobs+[scheduled_job] 保留既有 job 與本次 scheduled 本身。
            _discard_jobs_added_since(known_jobs + [scheduled_job])

        while True:
            # 每輪（約每秒）以 get_config 快照檢查間隔：變更即先以新間隔註冊新 job、成功後
            # 再 cancel 舊 job（新間隔自重排時刻起算，見 _maybe_reschedule）；快照或間隔值
            # 失敗維持目前有效間隔不重排。helper 抽出以利測試，主迴圈僅負責接線與容錯。
            # 第一個 try 只包重排檢查：失敗（Exception/SystemExit）只記例外類別名（同類別連續
            # 失敗僅警告一次、成功後重置，見 _warn_main_reschedule_error_once），不 continue
            # 跳過本輪 dispatch；KeyboardInterrupt 直接優雅退出（含 _warn 內 logger.error 拋 KI
            # 時於下方呼叫處攔截、比照既有 log+exit 模式轉 sys.exit(0)，不以 traceback 退出）。
            try:
                if sanitize_util.config_source_changed():
                    logger.error(sanitize_util.SOURCE_CHANGED_MESSAGE)
                    return EXIT_CONFIG_ERROR
                # Capture the ordinary job before hot reload can replace it.
                # schedule records completion, a conservative dispatch floor.
                if anchor.nominal is None and (last_run := getattr(scheduled_job, "last_run", None)) is not None:
                    anchor.last_dispatch = max(anchor.last_dispatch, last_run.timestamp())
                current_interval, scheduled_job = _maybe_reschedule(current_interval, scheduled_job)
            except KeyboardInterrupt:
                logger.info("排程已停止（使用者中斷）")
                sys.exit(0)
            except (Exception, SystemExit) as e:
                try:
                    _warn_main_reschedule_error_once(e)
                except KeyboardInterrupt:
                    logger.info("排程已停止（使用者中斷）")
                    sys.exit(0)
            else:
                _reset_main_reschedule_error()
            # dispatch 分流取捨：pending 為空才 run_pending。pending 非空代表 rollback/清理失敗的
            # 未 commit 新 job 仍留在 registry，改 targeted：只以原生 should_run 語意執行已 commit
            # 的 scheduled_job，pending 本身永不執行（避免雙跑，舊 job 到期照常執行不延遲）。
            # time.sleep(1) 留在本 try 內：兩路徑皆睡 1 秒不忙轉，
            # 且其 KeyboardInterrupt/Exception 沿用既有處理。
            try:
                options = getattr(scheduled_job, "jitter_options", _initial_jitter)
                if options[0] or anchor.nominal is not None:
                    if anchor.claim(time.time(), current_interval, options, scheduled_job.next_run.timestamp()):
                        job()
                elif not _PENDING_ROLLBACK_JOBS:
                    schedule.run_pending()
                else:
                    _dispatch_committed_job_if_due(scheduled_job)
                if _SAFETY_STOPPED:
                    break
                wait = 1 if anchor.target is None else max(0, min(1, anchor.target - time.time()))
                time.sleep(wait)
            except KeyboardInterrupt:
                logger.info("排程已停止（使用者中斷）")
                sys.exit(0)
            except Exception as e:
                logger.error(f"排程迴圈發生錯誤: {e.__class__.__name__}（5 秒後繼續）")
                try:
                    time.sleep(5)
                except KeyboardInterrupt:
                    logger.info("排程已停止（使用者中斷）")
                    sys.exit(0)
                except Exception as e2:
                    logger.error(f"等待重試時發生錯誤: {e2.__class__.__name__}")
                continue

        return 0  # 型別完整性：while True 僅經 KeyboardInterrupt 的 sys.exit(0) 離開，此行不可達，保留以明確回傳型別
    finally:
        # 退出仍持鎖時先摘除本次新增 job、再重置警告抑制、最後釋鎖；釋鎖置於最內 finally，
        # 使重置任一行被第二下 KeyboardInterrupt 打斷仍釋鎖（原例外／回傳僅此情形被 KI 穿透取代）；
        # 殘餘窗口仍受 _release_run_lock 內部聲明限制（其 mutex／close 期間第二下 KI 仍穿透）。
        # snapshot-diff 邊界：known_jobs 為啟動 job 後、首次註冊前所取快照，快照後
        # 出現在 registry 者一律摘除（快照內既有 job 不動）。
        # 雙失敗路徑已先 discard 一次，finally 二次 discard 冪等：成功筆已離 registry
        # 不重複 cancel、失敗筆再重試一次（pending 以 identity 查重不重複登記）。
        try:
            if known_jobs is not None:
                _discard_jobs_added_since(known_jobs)
        finally:
            try:
                _reset_reschedule_warning_state()
                _reset_main_reschedule_error()
            finally:
                _release_run_lock(acquired_fd, owner_token)


if __name__ == "__main__":
    sys.exit(main() or 0)
