# 單航線 CLI 操作與參考

[回首頁](../README.md) · [設定欄位](cli-settings.md) · [通知設定](cli-notifications.md) · [安全與維護](cli-maintenance.md)

初次使用請先確認資料來源的存取許可。單航線 CLI 會向服務端查詢單程票價，預設不限艙等（`cabinType=Any`），離線檢查設定請使用 `python -m scripts.check_cli_config`。

## 🚀 主要功能

- **自動監控**：支援設定日期範圍與起降城市，自動抓取票價，預設合併 Ct 和 EzTravel 的報價取最低價
- **多管道通知**：LINE Messaging API、Telegram（選配）、Gmail — 各管道獨立運作，單一失敗不影響其他
- **智慧去重（航線範圍鍵 + 分批送達）**：去重鍵為 `FROM->TO|日期`，改航線後舊通知不抑制新航線；通知除單筆航班本身即超限而整批視為未送達（不送出、不標記；計入 `undelivered_items`，任一批未送達即 exit 4）外，每批 <=20 筆且訊息 <=3800 字，只把已送達的批次寫入去重狀態 — 只有新日期或價格再跌才通知（3800 為批次政策上限；adapter 另有各管道傳輸上限與截斷，見「通知與告警路徑」）
- **自動化排程**：內建排程器，預設間隔可透過 `SCHEDULE_INTERVAL_MINUTES` 調整
- **全掛警報**：所有查詢都失敗時會發出通知（6 小時冷卻）；不會靜默停擺的前提是相關路徑上至少有一個已設定且可達的通知管道（見後文「通知與告警路徑」）
- **涵蓋統計與部分失敗告警**：每日依各資源結果分類為成功／部分失敗／失敗／未完成，本輪結束時在 stdout 摘要呈現四類天數；連續部分失敗達 3 輪（`PARTIAL_FAILURE_ALERT_STREAK_THRESHOLD=3`）且 6 小時冷卻到期時發出部分失敗告警，告警本身不改結束碼
- **日誌輸出**：每日票價紀錄寫入 stdout（排程模式下同時寫入 `schedule_log.log`：1,000,000 bytes 輪替，保留主檔 + 5 個備份，即 `.1`–`.5`）

## 票源代碼與海外標示

`Ct` 和 `EzTravel` 是查詢參數 `resourceType` 的值。六組直飛航線的抽樣中，224 筆 Ct 報價的 `productDesc` 均為「由海外供應商提供」，87 筆 EzTravel 報價均為空字串。部分航線只抽查各航班前幾筆。這些結果僅代表該次樣本。

請逐筆核對報價。只有 `productDesc` 明確寫出「由海外供應商提供」才可確認該標示。缺漏、空白或其他文字均視為未知，不能推定為國內供應商。兩種來源都可能使用相同的 `engineType`。引擎、出票速度與來源代碼均不足以判定供應商身分。

## 🛠️ 快速開始

建議使用 Linux 或 WSL 與 Python 3.10–3.15。JSON 範例設定每 1440 分鐘執行一次，舊版 Python 設定預設為 60 分鐘。初次使用請先單次查詢，確認結果後再開啟排程。

### 1. 環境準備
```bash
# 請先下載／解壓原始碼，並在專案根目錄執行以下指令
python3 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements.lock.txt
```
> 上述指令假設 Unix shell（`source .venv/bin/activate`、`umask`）；Windows venv 啟用方式為 `.venv\Scripts\activate`。Windows 無 `fcntl`：fcntl 不可用時鎖退化為 no-op（鎖檔與 fd 仍建立），原子 replace 仍防 torn write，但跨行程 read-modify-write 互斥與跨行程 singleton 保證失效（排程器同行程守門仍在，見下方排程器生命週期），建議使用 Linux 或 WSL。原生 Windows 的 `st_mode` 慣例（通常帶 group/other 讀寫位）亦使 `config.py` 權限檢查恆阻斷通知（`chmod 600` 無效），請使用 WSL/Linux；WSL 下也請將 `config.py` 放在支援 POSIX 權限位元的檔案系統（非 DrvFs/NTFS 掛載權限語意例外情境）。

### 2. 建立設定檔

建議使用 [config.json.example](../config.json.example) 和[單航線設定指南](cli-settings.md)。程式優先讀取同目錄的 `config.json`。舊版 `config.py` 可離線轉換。下文以 Python 格式表示的通知欄位，在 JSON 中請保留相同鍵名並使用雙引號。

若已有 `config.json` 或 `config.py`，請跳過建立步驟，先核對現有設定。僅在首次使用 JSON 且沒有舊設定時，才在專案根目錄執行下列指令，再用文字編輯器填入未來日期、航線和門檻。預設範例是台北到大阪，票價上限為新台幣 4,500 元。日期留空不會執行查詢。

```bash
(test -f config.json.example && umask 077 && set -C && cat config.json.example > config.json)
```

建立失敗時請確認是否留下不完整的新檔，核對後再清理並重試。

#### 相容舊版 Python 設定

沿用舊版時，請先確認同目錄沒有 `config.json`，並只使用可信的本機檔案。**已有 `config.py` 時，請跳過以下建立指令。** 僅在需要全新建立舊格式設定時執行。

```bash
(test -f config.py.template && umask 077 && set -C && cat config.py.template > config.py)
```

先執行 `chmod 600 config.py` 再填入 token：`config.py` 含有 LINE／Telegram／Gmail 憑證，而複製預設可能讓檔案對同機其他使用者可讀；權限過寬（含 group/other 權限）時啟動會在 stderr 印出警告提醒 `chmod 600`，且未開始的通知發送會被阻斷（fail-closed，查詢照常執行；`chmod 600` 後才恢復發送）。`chmod 600` 只會修復後續檔案權限，**不代表先前已可能外洩的憑證重新安全**；若曾以過寬權限存放，請輪換可能外洩的 token/密碼，並檢查本機備份/快取/殼層歷史的權限。原生 Windows 的 `st_mode` 慣例使此權限檢查恆阻斷通知，`chmod 600` 在原生 Windows 無效（無法改成 POSIX 權限位元），請在 WSL/Linux 下執行。然後編輯 `config.py`，至少填入 `START_DATE` / `END_DATE`（`END_DATE` 已過期會拒絕執行；`START_DATE` 過去會警告並自動裁切至今天；範本預設日期未設定，請自行填入有效的未來日期）與 `TARGET_PRICE`，以及你要啟用的通知管道（見[通知設定](cli-notifications.md)）。

用文字編輯器開啟 `config.py`，完成以下設定。無須提供 ezTravel 帳號或 cookies。

1. 填入 `START_DATE` 和 `END_DATE`，格式為 `YYYY-MM-DD`。預設留空會阻止查詢，第一次可把兩者填成同一個未來日期。
2. 確認出發地 `FROM_CITY`、目的地 `TO_CITY` 和票價上限 `TARGET_PRICE`。預設為札幌到台北，門檻為新台幣 4,000 元。
3. 只設定需要啟用的通知管道。請勿把真實設定、通知權杖或收件人貼到 Issue。

### 3. 執行單次查詢

```bash
python3 scraper.py
```

確認結果與收件人無誤後，若要持續監控，再執行以下指令。按 Ctrl+C 停止排程。

```bash
python3 run_schedule.py
```

## 排程器生命週期

- 若冷卻狀態連續兩次寫入失敗，排程器會停止此行程的後續查詢。此保護不跨重啟，請先檢查資料目錄、權限與服務端冷卻期限再手動啟動。
- 啟動後**第一次抓取立即執行**，不需等第一個間隔。
- `SCHEDULE_INTERVAL_MINUTES` 與單次逾時推導涉及的日期範圍／資源類型／延遲等值：啟動 CLI 時先讀一次作為初始值，之後**不需重啟即熱生效**——排程間隔由主迴圈每輪以 `get_config()` 快照檢查，變更即先以新間隔註冊新排程、成功後再取消舊排程（新間隔自重排時刻起算，下次執行為重排時刻 + 新間隔，不立即執行；快照取得失敗或間隔值非法（含 bool、超大間隔預驗證 Overflow）時維持目前有效間隔、不重排，警告依原因（快照失敗／值非法）各別抑制、原因變更重新警告，同原因警告直至pending清理成功且取得合法間隔後才重置；取消舊排程失敗而 rollback 新排程亦失敗時，新排程登記 pending；每輪先清理 pending（與快照是否合法分離），清理成功後若新間隔仍不同才註冊新 job，同間隔僅清理，清理失敗期間仍僅 dispatch 已 commit 的舊 job，pending 本身永不執行）；單次逾時於每次 job 執行前以最新快照重算並傳入本次執行，執行中變更不追溯，快照失敗或推導 fallback（日期無法解析、屬性存取例外等）時沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新，含合法算出 600，fallback 600 不污染 last-good）並警告。逾時／間隔相關環境變數（`EZTRAVEL_ALLOW_LONG_RANGE`、`EZTRAVEL_ALLOW_SHORT_DELAY`、`EZTRAVEL_ALLOW_SHORT_INTERVAL`）仍於每次推導／驗證時讀取（間隔地板預設 5 分鐘、延遲地板預設 0.3 秒，各僅該 env 精確 `'1'` 時放寬為 1 分鐘／0 秒）。`job` 執行期間主迴圈阻塞於子行程，間隔變更於該次 `job` 結束後下一輪才偵測生效。成功重排時舊排程恰於當輪到期，該次到期執行不補跑，下次為重排時刻＋新間隔。
- 排程器是 singleton：在 Unix/fcntl 平台且 `SCHEDULER_STATE_PATH` 相同時，第二個排程器實例會立即退出（狀態鎖），不會重複排程。此排程器 singleton 鎖與 scraper 單次執行的執行鎖是兩把不同的鎖（前者限同一狀態路徑的排程器行程、後者限同一時間僅一次爬取），不互相取代；fcntl 不可用時僅跨行程 flock 失效，同行程排程器守門仍在。釋放語意亦不同：排程器採 owner-only 靜默釋放（token/fd 不符即 no-op、不 log），scraper 執行鎖釋放失敗則印警告且不遮蔽原例外或回傳值。同行程嵌入時，main 期間在共用 registry 快照後新增的 job 會於 main 退出時被摘除；嵌入者請於退出後重註冊或使用自有 registry。
- 設定檔生命週期（熱重載）：排程器於主迴圈每輪輪詢、每次 `job` 前推導逾時、發失敗通知及脫敏時若偵測到 `config.py` 檔案變更（檔案鍵 dev/ino/size/mtime_ns/ctime_ns），會重新載入憑證與遮蔽清單（credentials + sanitize hot-reload），建議在兩次 job 之間輪替 token；`scraper.py` 的票價門檻 `TARGET_PRICE` 在每輪開始時固定，執行中途輪替憑證不會改變該次門檻。排程間隔會即時重排：主迴圈每輪以快照檢查 `SCHEDULE_INTERVAL_MINUTES`，變更即先以新間隔註冊新 job、成功後再取消舊 job，新間隔自重排時刻起算（下次執行 = 重排時刻 + 新間隔，不立即執行，以避免縮短間隔時與上次執行背靠背觸發限流；快照失敗或間隔值非法（含 bool、超大間隔預驗證 Overflow）則維持目前有效間隔不重排，警告依原因（快照失敗／值非法）各別抑制、原因變更重新警告，同原因警告直至pending清理成功且取得合法間隔後才重置；取消舊 job 失敗而 rollback 新 job 亦失敗時，新 job 登記 pending；每輪先清理 pending（與快照是否合法分離），清理成功後若新間隔仍不同才註冊新 job，同間隔僅清理，清理失敗期間仍僅 dispatch 已 commit 的舊 job，pending 本身永不執行）；單次逾時於每次 job 執行前以快照重算並固定於該次執行（執行中變更不追溯至執行中 job），快照失敗或推導 fallback（日期無法解析、屬性存取例外等）沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新，含合法算出 600，fallback 600 不污染 last-good）並警告。已載入後刪除／不可讀的 `config.py` 會停止對外通知（fail-closed，log 仍保留；脫敏則退回最後可用模組精確遮蔽）；`config.py` 權限過寬（mode & 0o077）時亦 fail-closed 阻斷未開始的發送（含發送前再驗證），每次通知呼叫至多印一次阻斷警告（多批次便宜機票可能每批各一次）；已在途/已送達的發送無法撤回，已送達管道不回滾（查詢照常，`chmod 600` 後恢復）；config 頂層 `sys.exit` 載入期間視同載入失敗回 None、不終止行程（KeyboardInterrupt 除外）；重載直接讀取 source 快照執行（行程內 reload 不受 bytecode cache 影響；首次載入也直接讀取 Python 原始碼，避免同秒等長改寫沿用舊快取；同秒同 size 但 mtime_ns 變更、或僅偽造 mtime_ns 回原值（ctime_ns 必變）亦可載入新內容），且僅接受一般 `.py` 檔案（<=1MiB）。`config.py` 等同可執行程式：須與腳本同屬受信任 owner、目錄私有；編輯後閒置時約 1 秒內於排程器行程執行頂層程式碼，不應授予不受信任帳號寫入。檔案鍵欄位全同的內容變更無法被偵測，此為已知殘餘限制。

## 結束碼與程式化呼叫

`scraper.py` 執行結束碼（`run_schedule.py` 鏡像同一組常數）：

| code | 意義 |
|---|---|
| 0 | 正常完成（無便宜票或已通知）；含未達門檻的部分失敗輪，部分失敗告警本身不改此碼 |
| 1 | 設定錯誤：`config.json` 或 `config.py` 無法載入、日期格式錯誤、範圍／單輪請求預算拒絕（在查詢前以此碼結束；跨輪累計的每日滾動預算拒絕改以 exit 7，見下表 7 與「每日請求預算」段） |
| 2 | 全部查詢失敗，告警已送達（或冷卻期內、先前已送達而略過）；排程器視為已通知，不重複發送 |
| 3 | 全部查詢失敗，告警未能送出（所有已設定管道皆失敗，或時間取得例外時略過告警，本次不寫冷卻，下次再試） |
| 4 | 便宜機票任一批未送達（`undelivered_items`＝送出失敗批件數＋超限跳過件數，>0 且無更高優先序 2/3 時），或已送達但任一批去重狀態寫入失敗（持久性未確認。若檔案已替換，去重可能已生效，請先核對通知與狀態檔，不保證重發；通知送達統計行另加「已送達但去重寫入失敗 N 件」一段） |
| 5 | 已有另一個 `scraper.py` 執行中，本次跳過（支援 flock 的環境；無 fcntl 時不回 5）；排程器記為 info、視為良性略過，不發失敗通知 |
| 6 | 鎖取得失敗（OSError，如狀態目錄不可寫）：未查詢、未通知、未寫狀態；排程器走一般失敗通知 |
| 7 | 本輪遇 401/403/429/503 限流/拒絕提前停止、上一輪落盤的 Retry-After 冷卻尚未到期、跨輪累計的每日滾動請求預算已滿，或帳本讀取／記帳／無歷史時鐘回撥 fail-closed 失敗（見「每日請求預算」段）：限流停輪與中途中止（含鎖內 `BudgetExhausted` 與帳本失敗）之已取得結果仍保留並通知（若全掛／便宜票未送達仍依優先序回 2/3/4 > 7 > 8；全掛／部分失敗告警附本地停止歸因——將 mid-round 每日預算達上限與帳本寫入失敗分開標示，不外洩路徑或例外細節）、未完成部分須等解除停用及冷卻後再試（預算已滿則跨日後再試）；開輪檢查命中冷卻、預算超限、帳本讀取失敗／無歷史時鐘回撥，或首次記帳即失敗／命中預算時，爬蟲端零查詢、零通知並以 7 結束。`stderr` 會輸出 7 種機器可讀標記 `EZTRAVEL_STOP_REASON=<token>` 之一（`daily_budget_exhausted`、`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`、`partial_failure_alert_delivered`）；`run_schedule.py` **僅對** `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 以 `INFO` 記錄、不觸發 `notify_failure` 且不消耗告警冷卻；其餘 5 個 token（`ledger_read_failed`／`ledger_record_failed`／`clock_rollback_unverifiable`／`rate_limit_cooldown`／`rate_limited_stop`）或未帶／無效標記之 rc=7 仍觸發排程器失敗通知 |
| 8 | 部分失敗連續計數無法落盤（遞增／保留／歸零（含告警送達後歸零與冷卻）寫入失敗，或告警時間取得例外）且本輪無更高優先序（2/3/4/7）時；排程器走一般失敗通知 |

程式化呼叫契約：`scraper.run_scraper(start_date, end_date)` 回傳 `(found_flights, exit_code)` 元組（不再只回清單），exit_code 與 CLI/main 對映相同（成功 0、全掛 2/3、限流 7 等）；它經 `_run_scraper_core(..., lock_held=False)` 自行取得執行鎖，鎖占用回 `([], 5)`（`EXIT_SKIPPED_ALREADY_RUNNING`，lock busy 對應碼，支援 flock 的 Unix 環境；無 fcntl 時退化為無互斥，見平台說明）、鎖取得 OSError 回 `([], 6)`、日期/範圍驗證錯誤回 `([], 1)`，三者皆零查詢且不拋 `SystemExit`，訊息輸出不變，鎖以 try/finally 釋放。`main()` 已持鎖時以 `lock_held=True` 呼叫 core 避免重複取得而自我判占用；CLI 行程退出碼仍由 `sys.exit(main())` 決定，排程器子行程路徑不變。優先序：取鎖5/6優先於日期錯誤1，1優先於冷卻7，冷卻7優先於每日預算7（同為 rc7，冷卻中先回冷卻訊息）。`found` 含已送達與未送達批次的便宜票，非空仍可回 4/7/8、空亦可回 0，不代表全部來源完整成功或通知已送達。另 `import scraper` 仍可能因 config 問題 `SystemExit(1)`，為既有行為，不在本次不拋 `SystemExit` 保證範圍。

遷移示意：

```python
found, code = scraper.run_scraper(start, end)
if code == 0:
    ...  # 依 code 分流處理（5/6/1 為早期返回，4/7/8 另行判斷）
```

排程器對 rc=2、rc=5，以及 rc=7 且 `stderr` 帶有 `EZTRAVEL_STOP_REASON=daily_budget_exhausted` 或 `EZTRAVEL_STOP_REASON=partial_failure_alert_delivered` 不再發送失敗通知（rc=2 已在爬蟲端告警、rc=5 為良性跳過；兩個 rc=7 標記皆僅以 `INFO` 記錄且不消耗告警冷卻；`partial_failure_alert_delivered` 表示子程序已送達部分失敗告警）；其餘非零結束碼（含 `ledger_read_failed`／`ledger_record_failed`／`clock_rollback_unverifiable`／`rate_limit_cooldown`／`rate_limited_stop` 或未帶標記／無效標記之 rc=7）才會觸發排程器失敗通知（受冷卻限制）。

## 限流與冷卻

限流行為：遇 401/403/429/503 時立即停止本輪後續查詢，已取得的便宜機票仍照常通知並標記去重；停止日當日無價計「未完成」（不計成功；含限流停止後未走訪的其餘日期）、有價計「部分失敗」（exit 7；全部查詢失敗時仍為 exit 2/3，便宜機票任一批未送達時仍為 exit 4）。ezTravel查詢採串流方式先處理標頭：收到401/403/429/503時不讀取body即停輪並關閉連線、落盤冷卻；非停輪回應才按需讀取內容。`Retry-After` 原始標頭在 HTTP 邊界以單次取樣時間純解析，解析結果只以有界診斷顯示（HTTP 狀態、是否有標頭、套用秒數、是否夾限或無法驗證，`片段: ***`），原始標頭與回應 body 原文一律不顯示、不進例外訊息/stdout/通知，生產查詢/落盤路徑永不以顯示字串重解析（例外：舊手建 shim 在全部已驗證欄位未提供且顯示值 <50 字時才由顯示值推導，生產路徑不觸及該路徑；舊手建路徑的顯示參數若含以空白/tab/LF 切分的已知機密，不再刪空白重組遮蔽，屬既有 sanitize 取捨，生產路徑不傳原文、不依賴此）：支援 delta-seconds 與 HTTP-date（`parsedate` 解析較寬容，結果仍受夾限/預設約束），HTTP-date 保留絕對 `deadline` epoch。缺失、無效、負數或去除首尾空白後超過 256 字元的非數字標頭預設等待 300 秒。合法的零秒與過去日期不另加等待。冷卻以 `rate_limit_until` 和 `rate_limit_issued_at` 兩個 epoch 秒數寫入狀態檔，無須持鎖等待。舊版配對仍以 3600 秒為上限，伺服器要求更久時以 `rate_limit_extended` 標記延長的配對，最長支援 365 天。遇到 HTTP 401/403、無法取得冷卻起算時間或有效等待時間超過 365 天，會把停用原因寫入 `request_blocked`。後續每輪在查詢前以 exit 7 停止。先停掉所有排程與爬蟲，確認服務方允許且等待期已過，備份私有狀態檔後移除該鍵及本次已使用的 `detail_stop` 證據，保留其他冷卻與去重資料。停用狀態若補寫一次後仍失敗，下輪可能再次查詢，請立即停機並修復寫入問題。開輪讀取狀態檔遇到權限或磁碟錯誤而無法驗證冷卻時也會停止查詢，與停用期間同樣回傳 exit 7 及 `rate_limit_cooldown`。鎖內重讀遇到 I/O 錯誤時保留原檔，首次執行缺檔可正常初始化。持有執行鎖期間若查詢後重讀失敗，通知仍依開輪快照判斷，請勿在線修改狀態檔，否則可能重複通知。

壁鐘回撥到冷卻起算時間之前時，CLI 以 exit 7 暫停。既有狀態檔無法讀取、格式損壞、鍵名重複、冷卻欄位互相矛盾，或舊版只有截止時間且剩餘超過一小時時，都會保留原檔並停止查詢。請停掉排程，核對系統時間、備份與服務端限制後再修復。狀態檔首次不存在時可正常初始化。

## 每日請求預算

每日請求預算（#6／D3，`request_ledger.py`）：自然日窗口以 `time.localtime` 的本地日期為準（不用 UTC；手動執行與排程子行程共用帳本時須在相同時區 `TZ` 下執行），預設每日 800 次實際嘗試，保留 10% 供通知補查，CLI 一般上限為 720 次。一般上限等於每日額度減去保留筆數（無條件捨去小數），設定存放於帳本旁的 `.request_ledger.json.policy.json`，與既有單輪預檢（62／400 天、單輪 800 次、rc1）疊加而不取代——單輪次數本身超過 800 仍先以 rc1 拒絕。每一次實際查詢嘗試發出前，皆在帳本鎖內呼叫 `record_attempt(..., budget="general")` 原子閘門記帳 +1（一般失敗與限流停止那次亦計入；僅 `query_one_resource` 實際呼叫點計數，通知等其他 HTTP 不計）：若開輪預檢至查詢之間發生跨午夜／時鐘變動或進入已滿之回撥日，鎖內發現 `used + 1 > budget` 會立即拋出 `BudgetExhausted` 且**不寫入、不計入該次嘗試**、潔淨停止後續查詢——尚未嘗試任何查詢（`attempted == 0`）直接 rc7 零查詢結束，已發部分查詢時則保留已取得便宜機票並照常通知、維持 `2/3/4 > 7 > 8` 優先序、在全掛／部分失敗告警與摘要中將 mid-round `daily_budget_exhausted` 與 `ledger_record_failed` 分開歸因，並輸出 `EZTRAVEL_STOP_REASON=daily_budget_exhausted`。開輪順序固定為：取鎖 5/6 > 日期驗證錯誤 1（含單輪預檢）> Retry-After 冷卻中 7（`EZTRAVEL_STOP_REASON=rate_limit_cooldown`）> 無可驗證歷史之時鐘回撥 7（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`）或帳本讀取 fail-closed 7（`EZTRAVEL_STOP_REASON=ledger_read_failed`）> 每日預算 7（`EZTRAVEL_STOP_REASON=daily_budget_exhausted`）；預檢以「今日已用 + 本輪計劃總次數（天數 × 資源數）> 一般上限」整輪拒絕（exit 7、零額外查詢、零通知，`run_schedule.py` **僅對** `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 以 `INFO` 記錄，不發失敗通知亦不消耗告警冷卻）。帳本獨立持久化於與 `.scraper_state.json` 同目錄的 `.request_ledger.json`（schema `version` 維持 `1`，含 `version`/`date_local`/`used`/`updated_at` 與選填 `history` dict `{"YYYY-MM-DD": <int>}`——寫入時至多保留最近 7 個日期、讀取時至多容許 16 筆且驗證 `key < date_local` 與 `0..MAX_LEDGER_USED`；缺失 `history` 與舊版帳本完全相容，顯式 `null` 或不合法條目視同損壞；**僅 POSIX 保證 0600**、原生 Windows 權限由父目錄 ACL 決定；經 `state_util.state_lock` 鎖內累計 + 原子寫入），手動執行與排程子行程共用同一檔；跨日（即本地日期超過／大於 `date_local` 的帳本日期次日）將舊 `date_local`/`used` 推入 `history` 並自動重置新日歸 0。**僅父目錄存在且帳本缺檔時，才允許從 0 開始記帳。** 既有帳本若有重複鍵、JSON 或欄位損壞、版本不符、超過 64 KiB、非一般檔案（含符號連結）、權限或讀取錯誤，CLI 與 Worker 會停止後續查詢並保留原檔。CLI 預檢失敗回報 `ledger_read_failed`，鎖內重讀失敗回報 `ledger_record_failed`。請停止所有共用帳本的程序，備份並核對時區、當日用量與限流期限，再從可信紀錄修復。請勿刪除帳本或鎖檔來重設額度。本機時鐘回撥（`today < date_local`）分兩路處理：**可驗證回撥**（`today` 存在於 `history` 中）印警告至 stderr、以 `history[today]` 作為該日 effective used，且 `record_attempt` 僅更新 `history[today]` 並維持磁碟 `date_local`／`used` 單調不倒退（`history` 寫回後仍至多 7 筆）；**無可驗證用量的回撥**（`today` 不在 `history` 中，含無 `history` 舊帳本或已被淘汰之更早日期）印診斷警告並拋出 `UnverifiableClockRollbackError` **fail-closed 拒絕執行且不寫入帳本（不重發幽靈額度）**，`scraper.py` 輸出 `EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、觸發 `run_schedule.py` 失敗告警，須核對系統時鐘與當日用量後恢復。記帳寫入失敗採 fail-closed：不發出該次查詢並停輪（`EZTRAVEL_STOP_REASON=ledger_record_failed`，exit 7 語意，仍服從 2/3/4 > 7 > 8 優先序；尚未發出任何查詢時直接 rc7、不走全掛告警；已發部分查詢且後續觸發全掛或部分失敗告警時，告警內文附本地請求帳本寫入失敗之停止歸因，不外洩檔案路徑或例外細節），理由是帳本不可寫時 fail-open 續行可能無上限超額查詢；記帳僅本機同目錄寫入，flock 等待的極端情形由排程器子行程逾時兜底終止。`stderr` 的 `EZTRAVEL_STOP_REASON=<token>` 另有 `rate_limited_stop` 對應 401/403/429/503 限流停輪；`run_schedule.py` 僅對 `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不觸發失敗通知亦不消耗告警冷卻；其餘 5 個 token（`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`）及未帶／無效標記之 rc=7 仍觸發失敗通知。一般查價預檢在帳本鎖內完成，預檢結束後即釋放鎖，不保留額度（TOCTOU 與平台鎖前提）：跨行程序列化記帳（不遺失更新）僅在具可靠互斥鎖之環境成立（Unix 具 `fcntl` 之 flock）；官方 `main`／`run_scraper` 路徑由 singleton 執行鎖緩解（同時僅一輪）。生產路徑 `scraper` 每次查詢前以 `record_attempt(..., budget="general")` 在同一帳本鎖內原子閘門記帳（超限不寫入、不計次），因此在具 `fcntl` 且使用該閘門的路徑下同帳本同日本輪實際嘗試總量不會超過 budget；「K 行程合計接近 K×800 次」僅是各行程使用未傳 `budget` 的舊式呼叫、且各自通過未鎖預檢時的近似；停用 singleton 本身不會突破具 `fcntl` 時的閘門。無 `fcntl` 之平台（如原生 Windows）singleton 鎖與 `state_util.state_lock` **兩者皆退化為 no-op**（單一執行者前提；多行程並發時即使使用閘門也可能超過 budget，且 K×800 不是可靠上界；原子 replace 僅防半成品撕裂寫入 torn write，**無法防止**並發讀-改-寫的更新遺失 lost updates，亦無法保證準確計數）。同使用者其他行程或惡意 `config.py`（import 即執行頂層程式）可刪改帳本重置預算，本帳本非防惡意程式邊界。

## 🔧 設定檔說明（`config.py`）

`config.py` 已加入 `.gitignore`（未追蹤狀態下 `git add .` 預設不會納入；但 gitignore 不是強制防護，已追蹤或 `git add -f` 仍可提交，也不是 secret scanning 的保證）。`config.py.template` 是範本，內容可直接複製。

| 鍵 | 說明 | 格式 |
|---|---|---|
| `START_DATE` / `END_DATE` | 監控日期範圍 | `YYYY-MM-DD`；`END_DATE` 整體為過去會拒絕執行；`START_DATE` 過去則裁切至今天、不查詢過去日期；裁切後的查詢範圍上限 62 天（超過需設環境變數 `EZTRAVEL_ALLOW_LONG_RANGE=1`，且即使放行仍硬上限 400 天），總請求數（天數 × 資源數）另有 800 次單輪上限，超過拒絕執行（rc1）；跨輪累計的每日滾動預算預設每自然日 800 次，其中一般查詢最多 720 次（`time.localtime` 本地日期，超限整輪 rc7，見「每日請求預算」段） |
| `TARGET_PRICE` | 票價門檻（價格不高於（≤）門檻才通知；數值、純數字（含千分位）字串、僅接受開頭單一 ASCII NT$/NT/TWD/裸 $ 前綴標記者，或條目缺 currency/currencyCode 鍵、鍵值 None/正規化後為空（純空白或控制/格式字元），依暫定 TWD 假設以 NT$ 比價；價格字串（含全形/控制字元切斷形，NFKC 正規化後判定）含明確外幣標記（USD/US$/JPY/EUR/GBP/HKD/HK$/CNY/RMB/SGD/AUD/KRW 與 ¥€£￥₹₩₽ 等），或幣別欄位存在且非空、無法辨認為 TWD 同義形（TWD/NTD/NT$/NT/TWD$/NTD$ 含全形/空白/控制字元正規化變體；含未知代碼、數字碼、非字串值、裸 $ 值）者跳過不比價——裸 $ 字串接受、幣別欄位裸 $ 值跳過；僅檢查條目上精確鍵名 currency/currencyCode（其他鍵名變體與 routing 層幣別不檢查，屬殘餘風險）；幣別／含稅／艙等未經 API 證實，通知每批內含聲明、CLI 完成查詢迴圈後每輪印一次聲明，價格以訂票頁為準；同一來源若同時有可比較與無法比較價格，仍成功回傳最低可比較價，並以僅含筆數、不含原始 API 價格的警告標示解析失敗或非正數項目） | 數字，如 `4000`；`<=0` 或 bool 只警告，門檻幾乎永遠不會觸發 |
| `FROM_CITY` / `TO_CITY` | 起降城市 IATA 代碼 | 字串 trim 後須先為 ASCII，再轉大寫並符合 3–4 碼 ASCII 英文字母，如 `SPK`、`TYO`、`TPE`；缺欄位、`None`、空字串或純空白字串分別套用預設 `SPK` / `TPE`；其他明確值必須是字串 |
| `SCHEDULE_INTERVAL_MINUTES` | 排程間隔（分鐘，僅排程器使用） | 預設 `60`，實際下限 5（0 或負值等低於地板值夾限為 5 分鐘，僅 `EZTRAVEL_ALLOW_SHORT_INTERVAL=1` 時下限 1；非錯誤）；執行中修改後主迴圈每輪以快照偵測並即時重排（新間隔自重排時刻起算、不立即執行，快照失敗或間隔值非法維持原間隔）；**不建議低於 60**（ezTravel 會擋頻繁請求） |
| `SCHEDULE_JITTER_ENABLED` | 排程雙向偏移開關 | 預設 `false`；JSON 設定用 `true`／`false`，Python 設定用 `True`／`False` |
| `SCHEDULE_JITTER_RATIO` / `SCHEDULE_JITTER_MAX_SECONDS` | 排程偏移比例／上限 | 預設 `0.025`／`120` 秒；比例範圍 0–0.25，上限範圍 0–3600 秒，非法值拒絕設定 |
| `LINE_CHANNEL_ACCESS_TOKEN` | LINE Messaging API 長效 Channel Access Token | `LINE Developers` 發行，約 170 碼；須與 `LINE_USER_ID` 同時設定才啟用；token 含空白/控制字元或非 ASCII 時，警告並略過 LINE 管道 |
| `LINE_USER_ID` | LINE User ID | 通常 `U` + 32 碼小寫 hex；`C`/`R` 開頭的群組/房間 ID 亦接受；格式不符只警告、仍嘗試送出 |
| `GMAIL_USER` / `GMAIL_PASSWORD` / `TO_EMAIL` | Gmail 寄件帳號 / App Password / 收件人 | 三者缺一即不啟用 Email；見 Email 設定 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Telegram bot（**選配**） | 留空即停用；兩者必須同時設定；token 須為 `數字:secret` 形狀（如 `123456789:AAxxxx...`），不符會警告並略過 |
| `RESOURCE_TYPES` | 訂票來源（進階） | 預設 `['Ct', 'EzTravel']`（兩種來源的報價可能不同）；白名單僅 `Ct`、`EzTravel`（精確字串），格式合法但白名單外項目 → exit 1 並印出不合法項目名稱、零查詢；空清單或過濾後無合法項目則退回預設（維持既有行為） |
| `REQUEST_DELAY_SECONDS` | API 請求間隔秒數（進階） | 預設 `0.7`，夾限 0.3–60（僅 `EZTRAVEL_ALLOW_SHORT_DELAY=1` 時下限 0）；非法值退回 `0.7` |
| `REQUEST_JITTER_ENABLED` | 是否啟用請求延遲隨機化 | 預設 `false`；JSON 設定用 `true`／`false`，Python 設定用 `True`／`False` |
| `REQUEST_DELAY_MIN_SECONDS` / `REQUEST_DELAY_MAX_SECONDS` | 啟用請求延遲隨機化時的上下限 | 預設 `0.7` / `1.2` 秒，各須在 0.3–60 秒內；啟用時每次延遲均勻抽取於 `max(REQUEST_DELAY_SECONDS, min)` 至 `max(REQUEST_DELAY_SECONDS, max)` |

匯入 `scraper` 或 `run_schedule` 不會載入使用者設定、建立日誌或結束行程。`scraper.main()` 與 `run_scraper()` 在每輪開始時呼叫 `load_cli_settings()` 取得不可變的查詢設定快照。`run_schedule.main()` 則在啟動時呼叫 `initialize_cli()` 讀取設定並初始化日誌。

設定值 fallback（`scraper.py` 於載入設定時處理）：
- `RESOURCE_TYPES`：非清單/空清單、或元素非法（非字串、空白、非英文字母、重複）時，先過濾非法與重複元素；過濾後為空則退回預設 `['Ct', 'EzTravel']`。清洗後再驗白名單：僅允許 `Ct`、`EzTravel` 精確字串（strip 後比對），含任何格式合法但白名單外項目 → 設定錯誤 exit 1（印出不合法項目名稱本身），零查詢；空清單維持既有退回預設行為、不 exit。
- `REQUEST_DELAY_SECONDS`：非法/非有限值退回 `0.7`；低於下限夾至 `0.3`（含負值、`0`、`0.1`，除非環境變數 `EZTRAVEL_ALLOW_SHORT_DELAY=1` 精確值 `'1'` 時維持原下限 `0`，此時負值改為 `0`）；超過 `60` 夾限為 `60`。排程器逾時推導鏡像同一地板語意。
- `SCHEDULE_JITTER_ENABLED` 開啟時，每輪在原訂時間前後各 `min(SCHEDULE_INTERVAL_MINUTES × 60 × SCHEDULE_JITTER_RATIO, SCHEDULE_JITTER_MAX_SECONDS)` 秒內均勻抽樣。互動式終端顯示原訂時間、範圍和預計時間。第一次啟動立即查詢，之後以原訂時刻推算下一輪。預設狀態檔 `.scheduler_state.json.slots` 保存下次原訂時刻、間隔及上次派送時刻，不保存抽樣值。自動派送仍受 5 分鐘下限保護（明確允許短間隔時為 1 分鐘）。重啟可以重抽，偏移範圍大於零時會跳過過期窗口，但若仍須等待最短間隔，當輪可延後至下限到達時派送。寬度為零時，會在原訂時間後首次輪詢派送，錯過多輪只保留最近一輪。同一程序已抽樣的輪次若因子程序執行而延遲，在下一個原訂時間前仍可派送。若最短間隔延伸至下一輪偏移窗口，跨過下一個原訂時間才喚醒時會合併兩輪派送一次。關閉偏移後仍照已保存的原訂時刻續行。為避免重抓，啟動子程序前先推進原訂時刻。若此時程序崩潰，該輪可能未執行。
  - 程序重啟的去重保證以單一排程器、原狀態檔完整且沒有回退或降版為前提。缺檔會被視為首次啟動，還原舊檔可能重複派送。曾啟用偏移但狀態不明時，請保持停機並先核對可信的派送紀錄，勿刪檔重跑。Windows 不強制同步目錄，斷電後不能保證保留最新狀態。
- `REQUEST_JITTER_ENABLED` 開啟時每次均勻抽取請求間隔。上下限須為 0.3 至 60 秒內的有限數值，下限不可大於上限。即使開關關閉，JSON 和 Python 設定仍驗證兩組偏移參數的範圍及上下限順序。抽樣不會縮短 `REQUEST_DELAY_SECONDS`，也不改變 Retry-After 或每日請求預算。
- `FROM_CITY` / `TO_CITY`：缺欄位、明確 `None`、空字串或純空白字串套用各自預設 `SPK` / `TPE`；其他明確值必須是字串，不會以 `str()` 轉型（例如 bool、數字、清單等非字串值為設定錯誤）。字串先 strip，確認修剪後內容為 ASCII 才轉大寫，並須符合 3–4 碼 ASCII 大寫英文字母城市碼；型別或格式錯誤均 exit 1 並拒絕執行、零查詢，錯誤訊息有界且不輸出非字串原值（比照 `RESOURCE_TYPES` 白名單的 fail-closed；不合法值會流入 Referer 標頭／訂票連結／通知航線，故不再 warn-continue）。
- `TARGET_PRICE`：`<=0` 或 bool 只警告（不改值、不退出），門檻幾乎永遠不會觸發；金額不高於（≤）門檻才會通知。票價在輸出與通知中以 `NT$` 呈現：價格為數值、純數字（含千分位）字串、僅含 ASCII NT$/NT/TWD/裸 $ 標記者，或條目缺少 currency/currencyCode 鍵、鍵值為 None/正規化後為空（純空白或控制/格式字元）者，依暫定 TWD 假設以 NT$ 比價。價格字串（含全形/控制字元切斷形，NFKC 正規化後判定）含明確外幣標記（USD/US$/JPY/EUR/GBP/HKD/HK$/CNY/RMB/SGD/AUD/KRW 與 ¥€£￥₹₩₽ 等）者，或幣別欄位存在且非空、無法辨認為 TWD 同義形（TWD/NTD/NT$/NT/TWD$/NTD$ 含全形/空白/控制字元正規化變體；含未知代碼、數字碼、非字串值、裸 $ 值）者，跳過不比價（裸 $：價格字串接受、幣別欄位值跳過，兩者不同）。目前僅檢查條目上精確鍵名 currency/currencyCode（其他鍵名變體與 routing 層幣別不檢查，屬殘餘風險）。CHF、CA$ 未列入 marker 清單：價格字串靠嚴格數字文法拒絕，幣別欄位則因非 TWD 同義形跳過。幣別／含稅／艙等未經 API 證實，通知每批內含聲明、CLI 完成查詢迴圈後每輪印一次聲明，價格以訂票頁為準。另：價格/幣別字串長度上限 128（超長價格回不可解析、超長幣別欄位跳過）；NT/TWD/$ 標記僅剔除字串開頭單一錨定前綴，標記插入數字中間、重複或後綴出現時由嚴格數字文法拒絕回不可解析，不再被拼接為另一金額。
- `SCHEDULE_INTERVAL_MINUTES`：僅 `run_schedule.py` 使用，實際下限為 5 分鐘（0 或負值等低於地板值夾限為 5 分鐘，非錯誤；除非環境變數 `EZTRAVEL_ALLOW_SHORT_INTERVAL=1` 精確值 `'1'`，此時下限為 1 分鐘）；啟動先讀一次作為初始值，執行中變更由主迴圈每輪快照檢查後，先以新間隔註冊新 job、成功後再取消舊 job（自重排時刻起算），快照失敗或間隔值非法維持目前有效間隔。

管道啟用語意：LINE 須同時設定 token 與 user ID；Gmail 須同時設定帳號、App Password 與收件人（三者）；Telegram 須同時設定 token 與 chat ID。佔位符判定為值先 `str()`＋strip 後比對開頭：`LINE_CHANNEL_ACCESS_TOKEN`／`LINE_USER_ID` 與 `TELEGRAM_BOT_TOKEN`／`TELEGRAM_CHAT_ID` 為 `YOUR_`；`GMAIL_USER`／`GMAIL_PASSWORD` 為 `YOUR_`，`TO_EMAIL` 收件地址為 `RECEIVER_`。LINE／Telegram 任一欄位仍保留 `YOUR_`、或 `GMAIL_USER`／`GMAIL_PASSWORD` 任一仍保留 `YOUR_`，即視為未設定而略過該管道；`TO_EMAIL` 例外採逐地址判定：清單中每個 `RECEIVER_` 地址逐一略過，僅當全部地址皆為佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）時才視為未設定而略過 Email，無任何可解析地址（如 `,`）則於發送時視為失敗（混合清單、全部佔位符等細節見「通知與告警路徑」）。

## 🔔 通知與告警路徑

| 路徑 | 觸發時機 | 使用管道 |
|---|---|---|
| 爬蟲內通知（`scraper.py`） | 便宜機票（價格不高於（≤）門檻）、「全部查詢失敗」警報與「部分查詢失敗持續」警報（連續部分失敗達 3 輪且冷卻到期） | 所有已設定的 LINE／Email／Telegram |
| 排程器程序失敗通知（`run_schedule.py`） | 子程序非零結束（rc=2 全掛告警已處理、rc=5 已在執行跳過、rc=7 且 `stderr` 含 `EZTRAVEL_STOP_REASON=daily_budget_exhausted` 或 `EZTRAVEL_STOP_REASON=partial_failure_alert_delivered` 除外）、逾時或系統錯誤 | 所有已設定的 LINE／Email／Telegram（共用 `notification_util.py`；Email 主旨為失敗通知專用） |

### 管道與憑證檢查

- **共用通知 adapter**：`notification_util.py` 是 LINE → Email → Telegram 的唯一發送實作，`scraper.send_notification_text_detailed`（回傳 `NotificationResult`，參數與 bool 版相同、印出行為與舊版逐字相同故呼叫端勿再重印 `result.messages`）為爬蟲路徑的單一實作入口，`scraper.send_notification_text` 僅委派它並回傳 `.any_sent`（相容 bool 包裝），`run_schedule.notify_failure` 則直接呼叫 adapter 並以結構化結果（`any_sent`／`config_unavailable`）決定冷卻；log 透過獨立 `event_sink` 記固定 adapter channel／outcome 事件，不記 `provider_error_types`，三者都經同一 adapter；排程器失敗通知亦含 Email，只設定 Email 的使用者同樣會收到。
- **回傳語意**：`NotificationResult` 的 `line`／`email`／`telegram` 各為 `sent`／`failed`／`disabled`，`any_sent` 由三者即時推導；`config_unavailable` 表示首查即無法取得設定；`stopped_early` 表示發送中途 config 失效或 send gate 阻擋而停止後續管道，此時剩餘管道維持 `disabled`（未嘗試，不是失敗）。config 於首查即不可用時 `config_unavailable` 為真、`stopped_early` 恆為 False（`send_notification` 直接返回，不進入任何管道）。`http_statuses` 另記錄管道實際收到的 HTTP 狀態碼（僅 LINE／Telegram 確實取得回應、且狀態碼通過 plain `int` 型別驗證時才有項目；非 plain int 直接判該管道失敗且不記錄，Email 永不記錄）。若 `scraper.send_notification_text_detailed` 無法取得有效 adapter 結果（adapter 拋例外或回傳無效值），回傳結果的 `adapter_error_type` 為經 `one_line` 攤平／有界的 Python 例外類別名（無效 adapter 回傳時亦可能為回傳值的任意型別名；未脫敏，應視為不可信）、`delivery_unknown=True`，代表無法確認是否送達；管道可維持 `disabled`，但此 metadata 可與真正未設定（`adapter_error_type=None`、`delivery_unknown=False`）區分，且兩欄都包含於 `to_dict()`。取得有效結果後若 stdout 訊息呈現失敗，仍回傳原結果，不改變其送達狀態。
- **輪中換檔**：請在兩次工作之間更新設定。單航線查詢與排程失敗通知會核對本輪設定版本，檔案變更時不將舊結果轉寄給新收件者。已送出的通知無法撤回。從符號連結啟動時，預設狀態目錄與子程式位置依腳本實體路徑決定。若先前在連結目錄另有帳本或停查紀錄，請先停止所有程序，核對兩處用量及拒絕狀態，確認共用的私有資料目錄後再執行。
- **權限與版本閘門（#19）**：權限／版本檢查住在 `cfg_provider` 內，adapter 首查與每管道前各重驗一次；`send_gate` 另在不可逆送出點前（HTTP POST、SMTP login／send）再驗一次。被阻擋的發送不寫入冷卻，除非先前已有管道送達（已送達管道不回滾；去重／冷卻僅在至少一個管道送達時寫入）。#19 閘門阻擋時（首查或發送中途）：只顯示準確的 `chmod`／版本阻斷警告，adapter 的兩句通用訊息（「通知設定無法使用…」「通知設定已失效…」）皆抑制（抑制以準確警告成功印出為前提；印出本身失敗時，通用訊息仍作後備顯示），避免誤導為設定檔損毀；真正的設定遺失／刪除／不可讀（未被權限閘門阻擋）仍照常顯示通用訊息。
- **長度上限（多層，非單一上限）**：adapter 套用各管道傳輸上限：LINE／Telegram 訊息本文超過 4500／4000 字時，先截斷本文至上限，再附加 `'\n…(訊息過長已截斷)'`（前置換行；後綴不計入上限；Email 無此傳輸上限）；排程器另在送出前套用 1500 字政策上限（失敗通知內文）；`scraper.py` 的便宜機票分批則以每批 <=20 筆且 <=3800 字為政策上限。三層獨立，實際訊息可能先被政策上限裁剪，再受管道傳輸上限約束。
- **TO_EMAIL 多收件人與實際信封**：支援逗號分隔地址與顯示名稱（如 `A <a@x>`），經 `email.utils.getaddresses` 解析，並依地址**精確比對**（大小寫變體視為不同地址）去重保序、保留首次顯示名稱；實際 SMTP 信封即此驗證、去重、過濾佔位符後的地址清單，明確以 `to_addrs` 傳入 `send_message`，不由原始 `To` 標頭推導，不會因原始標頭產生重複 RCPT 或把已過濾地址再送一次（`To` 標頭由同一批保留收件人重建）。`RECEIVER_` 佔位符採逐地址語意（先去重、再逐位過濾，見上方「設定檔說明」）：混合清單 → 只含數量（不含任何地址）的警告後略過佔位符、僅送往真實地址；全部地址皆佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）→ Email 視為未設定（`disabled`、不建立 SMTP）；無任何可解析地址（如 `,`）→ `failed`、不建立 SMTP。通常至少一位收件者被 SMTP 接受即視為 `sent`，但若拒收回報含非空鍵、卻與任何已解析收件人都對不上，即使 `refused_count` 為 0 也會保守視為 `failed`（不宣稱 sent）；部分拒收另發含數量的警告（不宣稱所有人都收到），全部拒收為 `failed`。注意尾端逗號（如 `a@b.com,`）在目前 Python 可能解析為零地址，會視為設定錯誤（固定訊息、Email 管道 `failed`、不建立 SMTP）。

### 錯誤診斷與紀錄

- **通知 HTTP 錯誤診斷（status-only 預設）**：直接 adapter 呼叫預設 `http_error_detail='status'`，LINE／Telegram 通知 HTTP 錯誤訊息只記錄管道、HTTP 狀態碼與固定分類訊息（`Failed to send …: HTTP <status> (response body omitted)`），不將伺服器回應內文寫入錯誤訊息／log（Telegram HTTP 200 仍解析 JSON 判定 `ok`，但該內文不落訊息／log）；實際狀態碼另存 `NotificationResult.http_statuses`（僅 plain `int` 通過驗證者，見「回傳語意」）。排程器兩條路徑的通知 HTTP 錯誤訊息皆 status-only：`notify_failure` 經 message sink 即時寫入 `schedule_log.log` 的通知錯誤訊息只留狀態碼，且排程器以子程序啟動 `scraper.py` 時強制環境變數 `EZTRAVEL_NOTIFY_HTTP_DETAIL=status`（downgrade-only，不得升級），使子程序的通知 HTTP 錯誤訊息亦降級。子程序其餘 stdout/stderr 行（如票價、ezTravel `head.message`／回應片段、警告）仍經 `sanitize_truncated` 已知憑證脫敏後寫入 `schedule_log.log`，未知伺服器衍生文字仍可能出現，不得宣稱整份 log 絕不含伺服器原文；任何 scraper wrapper 的 `masked_body` 摘要若重新導向至 `schedule_log.log` 或其他持久／分享 log 檔亦同。wrapper 預設以 `masked_body` 輸出經已知憑證脫敏的 HTTP 錯誤摘要至 stdout；未知伺服器原文仍可能出現，因此不可視為安全日誌；排程器則為 scraper 子程序設定 status-only。
- **詳細通知結果與送達不確定性**：`scraper.send_notification_text_detailed` 回傳完整 `NotificationResult`；相容包裝 `scraper.send_notification_text` 僅委派並回傳 `.any_sent`。adapter 拋出可捕捉例外（`KeyboardInterrupt`／`GeneratorExit` 除外）或回傳無效值時，wrapper 以 `adapter_error_type` 記錄有界型別名並設 `delivery_unknown=True`；管道可能仍為 `disabled`，這不代表確定未嘗試或未送達。`KeyboardInterrupt`／`GeneratorExit` 向上傳播，不轉成 fallback。`config_unavailable` 則表示首查設定即不可用、尚未進入管道。
- **NotificationResult 持久化邊界**：`messages`、`error_types`、`provider_error_types`、`adapter_error_type` 均不可原樣持久化或分享；其中可有未知 provider／上游文字或任意例外／型別名稱，`one_line` 僅攤平及限長，不會脫敏。持久化只應白名單化管道狀態、布林欄位及經呼叫端驗證的 HTTP 狀態碼。直接 adapter 呼叫用 `http_error_detail='status'`；scraper wrapper 預設 `masked_body`，僅當 `EZTRAVEL_NOTIFY_HTTP_DETAIL` 精確等於 `status` 時才用 status-only，排程器設定此變數啟動 scraper 子程序；status-only 僅省略通知 HTTP 回應內文，不會清理上述欄位或其他 stdout／log。排程器 `notify_failure` 的 message sink 僅持久化固定 channel category、allowlist level 及驗證過的 HTTP 狀態碼，不保存原始 adapter 訊息或錯誤類別；此保證只適用該 sink，不代表其他 scheduler log 安全。
- **排程器 `notify_failure` 結構化事件持久化邊界**：獨立 `event_sink` 只記固定 adapter channel／outcome／allowlisted reason 與 level、經驗證的 HTTP 狀態碼（100–599），以及部分 SMTP 接受的有界收件者數（各 0–10000）；不解析或持久化原始 adapter message text、`provider_error_types`／`error_types`、例外類別名、HTTP body 或收件地址。此保證僅適用結構化通知事件記錄；其他 logger 與 scraper 子程序 stdout/stderr（含重新導向的輸出）仍可能含不可信文字，不可推廣為整份 log 安全。
- **憑證快照隔離**：LINE／Telegram HTTP 管道憑證快照於發送前單次物化為 plain immutable `str` 快照（送出值即遮罩值，不保留原始物件、不再重複轉型，`str` 子類別與有狀態物件不致 split-brain）；本管道 own 欄位轉型／讀取失敗 → 該管道 `failed`；無關 auxiliary（僅供遮罩）欄位失敗時，快照中該欄位降級為 `''` 並繼續快照（live cfg 聯集仍會再讀該欄位；masked 模式仍以快照＋最新 cfg 聯集遮罩，輪替情境仍適用）；`KeyboardInterrupt`／`GeneratorExit` 照常傳播。Email 管道同樣先快照 own 欄位（`GMAIL_USER`／`GMAIL_PASSWORD`／`TO_EMAIL`）一次，登入憑證、From／To 派生值與 header 檢查一律由該次快照派生（只快照 own 欄位，不消耗其他管道的狀態化值；快照失敗 → Email `failed`、其他管道照常）；header 檢查同時看 unstripped 原值與 stripped 派生值，拒絕 CR/LF 與其餘 C0/C1/DEL 控制字元（`[\x00-\x1f\x7f-\x9f]`）於 `GMAIL_USER`／`TO_EMAIL`／主旨，拒絕時不建立 SMTP。
- **Email 憑證快照與標頭驗證**：Email 一次快照 own 欄位 `GMAIL_USER`／`GMAIL_PASSWORD`／`TO_EMAIL`，登入、From／To 派生值及驗證都由同一快照產生；header 對 GMAIL_USER／TO_EMAIL 的原始與修剪後值均檢查；主旨則檢查其單次物化值。拒絕 GMAIL_USER／TO_EMAIL／主旨中的 C0/C1/DEL 控制字元（`[\x00-\x1f\x7f-\x9f]`），拒絕時不建立 SMTP。這是 Email own-fields 快照，與 LINE／Telegram HTTP 管道憑證快照分開。
- **脫敏單一實作**：`sanitize_util.py` 是唯一脫敏實作；`notification_util.py` 不另訂遮蔽規則。notification_util 直接 adapter 預設 status-only，通知 HTTP 錯誤訊息不寫入伺服器回應內文，故不經脫敏器（Telegram HTTP 200 仍解析 JSON 判定 `ok`，該內文不落訊息／log）；scraper wrapper 預設 `masked_body`（或 adapter 呼叫端明確選用 masked_body）時，HTTP 錯誤內文以送出當下憑證快照（`SECRET_KEYS`，plain `str`）加最新 cfg 聯集，經 `sanitize_truncated` 單趟、最長優先脫敏（見上方「通知 HTTP 錯誤診斷」）。
- **排程器 `notify_failure` 邊界**：detail 脫敏與冷卻檢查（`time.time()`／`load_alert_ts()`）皆在同一錯誤邊界內、發送之前執行；冷卻檢查失敗 fail-closed 中止本次發送（不送、不寫冷卻、只記固定通用錯誤事件、不記例外類別名），一般狀態檔損毀仍照常發送（`load_alert_ts` 對一般損毀內部回 `0.0`，視為冷卻到期；只有逸出其內部處理的失敗，如 `SystemExit`／敵意 patch，才觸發中止）；`KeyboardInterrupt`／`GeneratorExit` 照常向上傳播，不被邊界吞沒。
- 排程器的失敗通知在 `config.py` 無法 import 時會**完全放棄發送、僅記 log**（避免未脫敏內容外洩）；`config.py` 權限不合規（mode & 0o077）時，爬蟲通知與排程器失敗通知**皆阻斷未開始的發送（含發送前再驗證），每次通知呼叫至多印一次阻斷警告**（多批次便宜機票可能每批各一次；#19 阻斷時僅顯示此準確警告，兩句通用設定失效訊息抑制，真實設定遺失／刪除仍顯示，見上方「權限與版本閘門」）；**已在途/已送達的發送無法撤回，已送達管道不回滾**（查詢照常，`chmod 600` 後恢復）。
- 「不會靜默停擺」的前提：相關路徑上至少有一個已設定且可達的管道；若所有相關管道都未設定或不可達，仍可能無告警，請以 log 為準。

### 送達、去重與部分失敗

- 送達語意：便宜機票去重與各路徑冷卻時間戳（錨點為送達後時間；送出期間時鐘回撥並於送達後穩定時，以回撥後送達時刻為錨），僅在**至少一個已設定管道送達成功**時才寫入狀態；系統不按管道分別追蹤——某管道永久失敗時，本次事件不會再單獨重試該管道，要等下一個新事件（新日期/更低價格，或冷卻期過後的新失敗事件）。
- 分批與去重鍵：便宜機票通知分批送出，除單筆航班本身即超限而整批視為未送達（不送出、不標記；計入 `undelivered_items`）外，每批 <=20 筆且實際組出訊息 <=3800 字，**只把已送達批次**寫入去重狀態（某批失敗不影響其他批標記，但任一批未送達即 exit 4，失敗批下次執行重發）；去重鍵為航線範圍的 `FROM->TO|YYYY-MM-DD`，改航線後舊鍵不抑制新航線，舊版無航線的日期鍵（legacy）保存時一律捨棄（之後可能重發一次，屬可接受的遷移成本）；保存合併時同鍵取兩側有效價格的 MIN 並 pruning 過期日期鍵。
- 同一來源同時回傳有效價格與異常航線結構、無法辨識的幣別、無法解析的價格或非正數時，保留有效價並標記當天部分失敗。僅排除明確的外幣報價、仍有有效可比較價格時，不因此累計故障。
- 若限流或帳本錯誤導致本輪提早停止，且爬蟲已送達部分失敗告警，即使冷卻寫入失敗，排程器也會抑制同輪重複通知。若未送達，保留原停止原因供排程器處理。
- 涵蓋分類與部分失敗計數：每日依各資源結果分類——限流/帳本/預算停止且當日無價→未完成（含停止後未走訪的其餘日期；若該日已有真實查詢失敗仍計入健康 degraded 判準）、停止且有價：有真實查詢失敗→部分失敗，僅停止造成覆蓋不足且無真實查詢失敗→未完成（保留已取得票價，不推進健康 streak）、有失敗且有成功（有價或空回應）→部分失敗、全資源失敗→失敗、其餘→成功；摘要行在 stdout 呈現四類天數。狀態檔新欄位 `partial_failure_streak`（連續部分失敗輪數）與 `last_partial_failure_alert`（部分失敗告警冷卻時間戳，沿用全掛警報的 6 小時冷卻秒數、二欄獨立）：降級輪（有部分失敗日或失敗日，ok>0）遞增並落盤；`partial_failure_streak` 為全域計數、不分航線。達門檻 3 輪且冷卻到期時發告警（內容含涵蓋統計與連續輪數），送達→streak 歸 0 並寫冷卻時間戳、未送達→保留 streak 下輪重試；冷卻錨點為送達後時間，歸零與冷卻原子落盤（無法取得有效冷卻時間時遞增保留回 exit 8；成對 intent 無效、被判未來或 merge 取時失敗時整筆拒絕、下輪重試）；完全乾淨輪（部分失敗／失敗／未完成皆 0）→streak 歸 0；僅未完成（限流中斷且無部分失敗/失敗日）不計不歸零，由非 0 exit（通常 7，便宜票未送達時為 4）排程器通知，連續計數僅就合格輪連續；全掛輪與設定錯誤等早期返回輪不異動 streak；限流冷卻命中輪未查詢直接 rc7、不異動 streak；部分失敗告警本身不改 exit code；僅 streak 落盤失敗（遞增／保留／歸零（含告警送達後歸零與冷卻）寫入失敗）或告警時間取得例外，且本輪 exit 為 0 時回 exit 8。決策取樣亦驗有限正數，無效時走時間取得失敗路徑（全掛 rc3、部分失敗 rc8）；`run_scraper(start, end)` 回傳 `(found, exit_code)` 元組且自行取得執行鎖（經 `_run_scraper_core(..., lock_held=False)`；`main()` 已持鎖時傳 `lock_held=True` 避免重複取得），鎖占用回 `([], 5)`（支援 flock 的 Unix 環境；無 fcntl 時退化為無互斥，見平台說明）、鎖取得 OSError 回 `([], 6)`、日期/範圍驗證錯誤回 `([], 1)`，皆零查詢、不拋 `SystemExit` 且保留既有訊息，併發下 streak 安全由同一執行鎖保護（F8）。程式化呼叫應解包元組，勿再當清單直接使用。`found` 含已送達與未送達批次的便宜票，非空仍可回 4/7/8、空亦可回 0，不代表全部來源完整成功或通知已送達。主流程遞增／歸零走 absolute intent 鍵例外（合併時消費、intent 本身不落盤），與 plain 欄位 max 合併不同（plain 0 在 max 語意下無法重置）。新欄位合併時兩側取 max（型別無效視同不存在、streak 超過 1,000,000 視為損壞歸 0、未來時間戳視同無效，合併存檔時自癒）。
- 代理：`HTTPS_PROXY` 環境變數適用於 ezTravel／LINE／Telegram 的 HTTPS 請求；SMTP（Gmail）為直接連線，不經代理。
