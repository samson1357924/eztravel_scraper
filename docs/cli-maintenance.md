# 單航線 CLI 安全與維護

[回首頁](../README.md) · [單航線 CLI](cli-reference.md) · [通知設定](cli-notifications.md) · [V3 維護](maintenance.md)

> **回滾前先停機。** 舊版可能忽略 HTTP 401、`request_blocked` 與超過一小時的延長冷卻。存在停查標記、期限未滿或無法驗證狀態時，禁止降版查詢。停止所有排程、CLI 和 worker，備份狀態及當日帳本，確認存取許可、冷卻結束及狀態相容後才能恢復。不可刪檔重置限制。已送達的部分失敗告警即使冷卻寫入失敗，本輪也不重送同一停輪通知，後續輪次仍可能重送。

## ⚠️ 安全注意事項

- **設定檔與憑證**：請將 `config.json`、`config.py` 保留在本機。若曾提交、分享或以過寬權限保存，請撤銷並重新簽發相關憑證，詳見 [安全說明](../SECURITY.md)。
- **合法 fixture 被 `.gitignore` 攔截時**：先 `git check-ignore -v <path>` 查決定 pattern，合法檔案用 `git add -f <path>`（`git add -f` 僅限確認無秘密的合法 fixture）或在最末命中行（`git check-ignore -v` 顯示的 deciding pattern）之後加例外規則提交；已追蹤檔案不受 ignore 影響。pattern 大小寫敏感，檔名請用小寫（見 `.gitignore` 頂部警語）。
- **頻率禮儀**：JSON 範例設定每 1440 分鐘執行一次，舊版 Python 設定預設為 60 分鐘。ezTravel 對頻繁請求會啟動風控（Incapsula）；不會自動重試，並會在全部失敗時發出「全部查詢失敗」警報（須至少一個相關管道已設定且可達），請改以人工方式確認價格。
- **日期範圍上限 62 天**：裁切後的查詢範圍超過 62 天會拒絕執行（對 ezTravel 負擔過大）；確定要放行請設 `EZTRAVEL_ALLOW_LONG_RANGE=1`，但即使放行仍硬上限 400 天；總請求數（天數 × 資源數）超過 800 次也會拒絕執行（單輪 rc1）。排程器逾時推導則用原始 config 日期、夾於 62／400 天計算（見下）。
- **每日滾動請求預算（#6／D3）**：跨輪累計的自然日（`time.localtime` 本地日期，手動與排程須同 `TZ`）預設每日 800 次，保留 10% 供通知補查，CLI 一般上限為 720 次，依帳本旁的 `.request_ledger.json.policy.json` 調整；開輪預檢「已用 + 計劃 > 一般上限」整輪 rc7 拒絕、零查詢，且每次查詢前鎖內呼叫 `record_attempt(..., budget="general")` 原子閘門記帳——若跨午夜／時鐘變動致 `used + 1 > general_limit`，`BudgetExhausted` 不寫入不計次並潔淨停輪（保留已取得便宜票、維持 `2/3/4 > 7 > 8` 優先序，mid-round 停止歸因與 `ledger_record_failed` 分開呈現）；順序為鎖 5/6 > 日期錯誤 rc1 > Retry-After 冷卻 rc7 > 帳本讀取／無歷史回撥 fail-closed rc7 > 預算 rc7；帳本 `.request_ledger.json`（與狀態檔同目錄、僅 POSIX 保證 0600，schema `version=1` 含選填 `history` 最近 7 日／讀取至多 16 筆且 `key < date_local`，缺欄位與舊版相容、顯式 `null`／非法值視同損壞）跨日自動重置。帳本缺檔時可初始化，既有帳本損壞、重複鍵、未知版本、超過 64 KiB、非一般檔案或讀取錯誤時保留原檔並停止查詢。時鐘回撥至 `history` 內日期沿用並僅更新 `history[today]`（`date_local`/`used` 單調不倒退），回撥至無可驗證歷史日期則拋 `UnverifiableClockRollbackError` fail-closed（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、不重發額度亦不動帳本，並觸發排程器失敗通知）；無 `fcntl` 平台下 singleton 與 `state_lock` 皆為 no-op；排程器僅對 `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不發失敗通知且不消耗告警冷卻（後者表示爬蟲端已送達部分失敗告警），其餘 5 個 `EZTRAVEL_STOP_REASON` token（`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`）與未帶／無效標記 rc=7 仍發失敗通知（詳見[每日請求預算](cli-reference.md#每日請求預算)）。
- **非官方端點隨時會變**：API 回 `head.code` 非零或無法解析時，可能是 API／參數／限流等錯誤——先檢查 `head.code`／`head.message`；若所有查詢都持續出現此錯誤，才可能代表回應格式已變更、本工具需要更新。
- **憑證不共用**：LINE token、Gmail App Password、Telegram token 長期儲存於你本機的 `config.json` 或舊版 `config.py`（Telegram 查詢時可暫時互動輸入、不落盤，見[通知設定](cli-notifications.md)的 Telegram 步驟 2），不要貼到 issue / chat。
- **狀態檔重置**：幣別修正版升級若受舊版外幣誤判通知影響，優先採下方「幣別修正版升級備忘」的「停機 → 只刪單鍵」處置（維護寫入僅限停機下經 `state_util.update_state_strict` 嚴格入口，檢查不符即拒絕不寫入），不要以刪除整份狀態檔為唯一方案——刪整檔會讓去重全失而重發洗版，並重置 `last_failure_alert` 冷卻；與 #16/#17 合併後還連帶重置 `rate_limit_*` 配對與部分失敗連續計數／冷卻（`partial_failure_streak`／`last_partial_failure_alert`）。刪除 `.scraper_state.json` 會重置便宜機票去重、全掛警報冷卻與 Retry-After 冷卻與人工停用記號（不得藉此解除未到期的冷卻或繞過拒絕）；刪除 `.scheduler_state.json` 會重置排程器失敗通知冷卻；請保留 `.request_ledger.json`，刪除帳本會遺失當日用量。額度用盡時請等待跨日自動重置。狀態檔旁的 `.lock`／`.run.lock` 是 flock 鎖檔，可留置不用刪；停用排程器時刪除無妨；執行中不要刪除 `.lock`／`.run.lock`（可能破壞 flock 互斥、重複執行）。
- **測試注入點**：`SCHEDULER_LOG_PATH`／`SCHEDULER_STATE_PATH` 可改寫排程器的 log／狀態檔位置（測試隔離用，對正式行為無影響）。
- **執行目錄權限**：script/state/log 目錄須為受信任的私有目錄（同使用者），路徑會跟隨 symlink（state 寫入本身經 mkstemp+replace 免疫）。在具 `O_NOFOLLOW` 之平台上，`.lock`（`state_lock`）與 `.run.lock`（`try_acquire_lock`）兩者之最終鎖檔元件皆不得為 symlink（預植 symlink 會以 ELOOP fail-closed，不跟隨至目標；無 `O_NOFOLLOW` 的平台無此保證）。既有以 symlink 配置鎖檔者，請先停止所有爬蟲／排程器執行後再調整鎖檔配置；執行中勿變更 `.lock`／`.run.lock`（仍須維持上方受信任私有目錄前提）。
- **排程逾時**：`run_schedule.py` 單次執行逾時依 config 日期範圍動態推導，公式為 `max(600, int(days × 有效資源數 × (60+有效延遲秒數)) + 300 + ceil(days/20) × per_batch_budget + per_batch_budget)`，其中 `per_batch_budget = (LINE 啟用 ? 20 : 0) + (Telegram 啟用 ? 20 : 0) + (Email 啟用 ? 120 : 0)`（LINE／Telegram 各 20 = 2×10s connect/read；Email 120 = 前 4 段 × 30s SMTP：connect/starttls/login/send），末項 `+ per_batch_budget` 為一次健康告警（部分失敗/落盤失敗等）預算（未啟用任何管道時為 0，不加無謂時間），啟用偵測由 `notification_util.channel_configured` 提供（`run_schedule.py` 直接呼叫；`scraper.py` 不直接呼叫，adapter 內以等價邏輯判斷）：欄位齊備且非對應佔位符（僅存在性＋佔位符，不做格式驗證）。`days` 用原始 config 日期計算並夾於 62 天（設 `EZTRAVEL_ALLOW_LONG_RANGE=1` 時夾於 400 天），有效延遲與有效資源數鏡像 `scraper.py` 的實際值（延遲夾限 0.3–60、非法退回 0.7，`EZTRAVEL_ALLOW_SHORT_DELAY=1` 時下限 0；資源數為過濾、去重後的數量）。白名單外格式合法項目仍計入逾時推導（保守高估）。預設值（延遲 0.7、2 種資源）下，無已啟用管道：31 天 = 4063s（≈ 68 分鐘）、62 天 = 7826s（≈ 130 分鐘，不變）；三管道全啟用：31 天 = int(3763) + 300 + 2×160 + 160 = 4543s。此公式為估算與強制終止上限，非 wall-clock 保證（requests timeouts 為 per-phase，通知字元上限可拆出更多批次）。Email 最壞情況至少是 5 段 × 30s（connect/starttls/login/send/quit；每段可含多次 socket 操作，故為下界）再加上每位收件者一次 RCPT 往返（各受 30s 上限）；120s 只涵蓋前 4 段、單一收件者，quit 與額外收件者僅能靠 300s base buffer 吸收（約 10 批以內），故是估算、不是保證。超時會強制終止並發失敗通知（LINE／Email／Telegram）。逾時於每次 job 執行前以 `get_config()` 快照重算並固定於該次執行（執行中變更不追溯；子程序啟動時核對排程器選用的設定版本，不符時停止本輪，建議在兩次 job 之間改 config），快照失敗或推導 fallback（日期無法解析、屬性存取例外等）沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新 last-good，含合法算出 600，fallback 600 不污染 last-good）並警告。

### 幣別修正版升級備忘（舊版外幣誤判通知受影響時）

背景：舊版曾把外幣數值（例如 USD 100）當台幣通知，並經同鍵 MIN 合併把 `100` 持久化在 `.scraper_state.json` 的 `notified`；新版查到真 TWD 3,200 時，因 `3200 < 100` 為假而被抑制。此為條件式風險：需要舊版曾通知外幣數值，且僅數值型歷史寫入有此問題。

處置步驟（必須停機執行，且請在 repo 目錄下執行。先核對實際生效的設定，`config.json` 存在時優先於 `config.py`。確認 CLI 使用的狀態檔位置，預設為 repo 下 `.scraper_state.json`，若設定 `EZTRAVEL_DATA_DIR` 則為該目錄下的同名檔案。修改範例中的 `STATE` 指向實際檔案，勿操作舊副本。維護寫入只能透過 `state_util.update_state_strict` 嚴格入口，不得直接改寫 JSON 檔案內容，也不得改用 `save_state`——其聯集合併會把已刪鍵從現行狀態復活）：

- (a) 停止排程器與手動爬蟲，確認無執行中行程。執行中刪鍵可能被舊快照經 `save_state` 聯集合併復活（視寫入路徑而定）；且 `run_scraper()` 現已自行取 singleton 鎖（回 `(found, exit_code)`；占用回 `([], 5)`、OSError 回 `([], 6)`、日期錯誤回 `([], 1)` 而非拋 `SystemExit`），手動／程式化呼叫與另一執行並發時後者會零查詢直接回 busy 碼（支援 flock 的 Unix 環境；無 fcntl 時退化為無互斥，見平台說明）。不要刪 `.lock`／`.run.lock`（維持上方 flock 警告）。
- (b) 備份：不另用 shell 複製檔案；下方同一指令碼會先呼叫 `state_util.backup_state` 建立備份（同目錄以不覆寫既有備份的方式新建、出生權限即 0600；備份失敗時指令碼即中止，不會執行後續刪除）。後續刪除若被拒絕，備份仍會保留、原狀態檔不變；舊備份不會被自動清理，請自行保留或處理。

- (c) 停機狀態下執行下方單一指令碼刪鍵：請在 repo 目錄將區塊程式碼以 `python3 - <<'PY'`（heredoc 內容即區塊程式，`__name__` 為 `__main__`）執行。指令碼先備份、再經 `state_util.update_state_strict` 在鎖內嚴格讀取（根物件須為 JSON 物件，缺檔／壞 JSON 一律拒絕）並檢查 `notified` 型別與目標鍵存在性，任一不符即 `raise` 拒絕且不寫入；mutator 只移除 `notified` 內單一 `"FROM->TO|YYYY-MM-DD"` 鍵，其餘鍵原樣保留。範例鍵用 `SPK->TPE` 與一個未來日期，請改為實際受影響航線／日期——航線取生效設定的 `FROM_CITY`／`TO_CITY`：

```python
import sys

import state_util

STATE = '.scraper_state.json'
KEY = 'SPK->TPE|2027-01-15'  # 改為實際鍵：FROM_CITY->TO_CITY|YYYY-MM-DD（航線取生效設定的 FROM_CITY/TO_CITY）
MODE = 'remove-one-key'  # 次選清空 notified 時改為 'clear-notified'
REMOVED = []


def remove_key(state):
    notified = state.get('notified')
    if not isinstance(notified, dict):
        raise ValueError('notified 缺失或非物件，拒絕修改（未寫入）')
    if KEY not in notified:
        raise ValueError(f'目標鍵不存在，未執行刪除: {KEY}')
    notified = dict(notified)
    del notified[KEY]
    REMOVED.append(KEY)
    return {**state, 'notified': notified}


def clear_notified(state):
    notified = state.get('notified')
    if not isinstance(notified, dict):
        raise ValueError('notified 缺失或非物件，拒絕修改（未寫入）')
    if not notified:
        raise ValueError('notified 原已為空，無可清除，未執行')
    REMOVED.append(len(notified))
    return {**state, 'notified': {}}


def main():
    # MODE 白名單分派（fail-closed）：未知模式在備份之前直接拒絕，零副作用
    if MODE == 'remove-one-key':
        mutator = remove_key
    elif MODE == 'clear-notified':
        mutator = clear_notified
    else:
        print(f"拒絕：未知 MODE {MODE!r}，僅允許 'remove-one-key' 或 'clear-notified'（未執行，備份與狀態檔均未建立或寫入）", file=sys.stderr)
        raise SystemExit(1)
    backup = state_util.backup_state(STATE)
    print(f'備份已建立: {backup}')
    try:
        state_util.update_state_strict(STATE, mutator, indent=1)
    except OSError:
        print(f'寫入結果未確認，請保持停機並比對狀態檔及備份 {backup}', file=sys.stderr)
        raise SystemExit(1)
    except ValueError as e:
        print(f'拒絕：{e}（狀態檔未寫入；備份已保留: {backup}）', file=sys.stderr)
        raise SystemExit(1)
    if not REMOVED:
        raise SystemExit('未實際刪除任何鍵，拒絕視為成功')
    if mutator is remove_key:
        print(f'已實際刪除 {REMOVED[0]}；備份：{backup}')
    elif mutator is clear_notified:
        print(f'已實際清除 {REMOVED[0]} 個 notified 鍵；備份：{backup}')


if __name__ == '__main__':
    main()
```

  保留清單明寫：`version`、`last_failure_alert`，以及合併 #16/#17 後的 `rate_limit_until`／`rate_limit_issued_at`、`partial_failure_*`／`last_partial_failure_alert` 等冷卻／限流鍵都不要刪；上列檢查由程式強制執行（根物件、`notified` 型別、目標鍵存在、非標準 JSON 常數（NaN/Infinity）／重複鍵／非有限數值（含溢位）／非字串鍵／過深巢狀，任一不符即拒絕不寫入且原檔不變，不再只是操作者自律），mutator 只動 `notified` 內的單一鍵（清空模式僅將 `notified` 整體設為 `{}`，其餘鍵原樣保留）。
- (d) 驗證並重啟：只有指令碼 exit 0 且印出「已實際刪除」（或「已實際清除」）訊息，才算修復成功。若出現 I/O 錯誤，檔案可能已替換但目錄未同步。請保持停機，核對目前檔案、備份及冷卻欄位後再決定如何恢復。若驗證被拒絕（印出「拒絕：…（狀態檔未寫入；備份已保留…）」且 exit 1），原狀態檔不變、備份已保留——不要宣稱已修復，也不要就此重啟批次，請依拒絕訊息與備份路徑判讀（例如核對目標鍵是否打錯、是否在 repo 目錄執行）後再行處置。成功後可做重啟前語法健全性檢查（僅證明 JSON 合法，不能證明修復成功）：

  ```bash
  python3 -m json.tool .scraper_state.json > /dev/null && echo OK
  ```

  該日期若有真便宜 TWD 會通知一次並重新落盤，其他去重／冷卻狀態不變。

若無法判斷受影響鍵，次選是將上方程式的 `MODE` 改為 `'clear-notified'` 後以同一區塊執行（同備份、同 `update_state_strict` 嚴格入口、同拒絕規格：`notified` 缺失／非物件或原已為空即拒絕、不寫入），只清空 `notified` 對照、保留其他所有鍵；代價是現行便宜票可能重發一次，仍優於刪整檔。

不做自動遷移的原因：舊值無幣別來源、無法區分毒化鍵與合法低價，全量清除等於強制重發，留待 #9 有 schema 證據時再議。
