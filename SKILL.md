---
name: eztravel_scraper-cli
slug: eztravel_scraper-cli
description: >
  易遊網機票監控爬蟲工具，使用非公開 API 抓取票價，支援 LINE Messaging API、Telegram、Email 多管道即時通知，自動化抓取票價並監控價格波動。
---

# Easy Travel Scraper CLI

> **回滾前先停機。** 舊版可能忽略 HTTP 401、`request_blocked` 與超過一小時的延長冷卻。存在停查標記、期限未滿或無法驗證狀態時，禁止降版查詢。停止所有排程、CLI 和 worker，備份狀態及當日帳本，確認存取許可、冷卻結束及狀態相容後才能恢復。不可刪檔重置限制。已送達的部分失敗告警即使冷卻寫入失敗，本輪也不重送同一停輪通知，後續輪次仍可能重送。


這是一個專門監控易遊網 (ezTravel) 機票價格的自動化爬蟲工具，支援 LINE、Email 與 Telegram 通知。

> ⚠️ 本工具使用易遊網**非公開、未文件化**的 API 端點，可能隨官網變更而失效；僅供個人學習/使用，價格即時變動請以下單頁為準。

## 使用前

請在已下載的原始碼根目錄依 README 快速開始操作。憑證保護與問題回報方式見 [SECURITY.md](SECURITY.md)，舊設定遷移見 [MIGRATION.md](MIGRATION.md)。

## 自架多航線服務（V3）

- 先讀[架構與舊版遷移](docs/architecture.md)和[部署指南](docs/deploy.md)。使用 Linux、本機磁碟及單一 Worker。V3 在 Python 3.12 與 3.15 驗證，Docker 映像使用 3.15，手動安裝範例使用 3.12。前端建置與測試使用 `frontend/.node-version` 指定的 Node.js 26。
- [瀏覽器工作台](docs/web.md)與[管理命令](docs/worker.md)皆可入隊。預設只讀本機匯出的日曆，啟用明細前須取得許可。與舊 CLI 並行時須設定相同的[請求帳本與鎖](docs/detail.md)。
- 使用獨立的管理密碼與通知設定，無須貼上 Cookie 或提供舊憑證。備份與升級見[資料庫維護](docs/maintenance.md)。V3 比價規則和重試方式見[提醒文件](docs/alerts.md)。
- 驗證 V3 須另外安裝 `requirements-v3.lock.txt` 和 `requirements-v3-test.lock.txt`，執行 `python -m pytest v3_tests -q`。前端與離線瀏覽器測試步驟見[WebUI 文件](docs/web.md)。

## 單航線 CLI 核心功能
1. **票價監控**：自動抓取指定日期範圍與航線的機票價格，預設合併 Ct 和 EzTravel 兩種來源取最低價。供應商標示以各筆報價的 `productDesc` 為準，無法單看來源代碼判定。
2. **多管道通知**：LINE Messaging API、Email（Gmail）、Telegram（選配）；各管道獨立運作。
3. **通知去重**：同一張便宜票不重複發送，只有新日期或價格再跌才通知（去重鍵為航線範圍 `FROM->TO|日期`，詳見下方 invariants）。
4. **自動化排程**：內建排程器（`SCHEDULE_INTERVAL_MINUTES`，建議 ≥ 60），啟動時第一次抓取立即執行，之後才等第一個間隔；執行中修改間隔會由主迴圈每輪以快照偵測並即時重排（新間隔自重排時刻起算、不立即執行，快照失敗或間隔值非法維持原間隔，警告依原因（快照失敗／值非法）各別抑制、原因變更重新警告，同原因警告直至pending清理成功且取得合法間隔後才重置；取消舊 job 失敗而 rollback 亦失敗的新 job 登記 pending；每輪先清理 pending（與快照是否合法分離），清理成功後若新間隔仍不同才註冊新 job，同間隔僅清理，清理失敗期間仍僅 dispatch 已 commit 的舊 job，pending 本身永不執行），單次逾時亦於每次 job 前以快照重算（執行中變更不追溯，快照失敗或推導 fallback 沿用 last-good 且不以 fallback 600 更新之）；排程器為 singleton，在 Unix/fcntl 平台且 `SCHEDULER_STATE_PATH` 相同時，第二個排程器實例會立即退出（此排程器 singleton 鎖與 scraper 執行鎖為不同鎖：前者限排程器行程、後者限單次爬取，不互相取代；fcntl 不可用時僅跨行程 flock 失效、同行程排程器守門仍在；排程器 owner-only 靜默釋放，scraper 執行鎖釋放失敗則警告且不遮蔽原值）。同行程嵌入時，main 期間在共用 registry 快照後新增的 job 會於 main 退出時被摘除；嵌入者請於退出後重註冊或使用自有 registry。失敗時自動發出警報（見下方告警路徑）。
5. **動態連結**：自動生成機票搜尋頁連結（`tickets-oneway-<from>-<to>/?outbounddate=dd%2Fmm%2Fyyyy`）。
6. **日誌輸出**：每日票價輸出至 stdout（排程模式下同時寫入 `schedule_log.log`：1,000,000 bytes 輪替，保留主檔 + 5 個備份 `.1`–`.5`）。
7. **通知觸發**：價格不高於（≤）`TARGET_PRICE` 才通知；Python 最低 3.10+（已測試於 3.15，建議用仍在維護期內的版本）。
8. **每日請求預算（#6／D3）**：獨立帳本 `.request_ledger.json`（與狀態檔同目錄、僅 POSIX 保證 0600，原生 Windows 權限由父目錄 ACL 決定；schema `version=1`，選填 `history` dict 寫入至多保留最近 7 日／讀取至多容許 16 筆且驗證 `key < date_local` 與 `0..MAX_LEDGER_USED`、缺欄位與舊版相容而顯式 `null`/非法值視同損壞）跨輪累計實際嘗試，自然日（`time.localtime` 本地日期，手動與排程共用帳本須同 `TZ`）預設每日 800 次，保留 10% 供通知補查，一般上限為 720 次；以帳本旁的 `.request_ledger.json.policy.json` 調整；開輪預檢「已用 + 計劃 > 一般上限」整輪 exit 7、零查詢，且每次實際嘗試前在鎖內呼叫 `record_attempt(..., budget="general")` 原子閘門記帳（含失敗／限流那次）——若開輪至查詢間跨日或時鐘變動致 `used + 1 > general_limit`，`BudgetExhausted` 不寫入不計次並潔淨停輪（保留已取得便宜票、維持 `2/3/4 > 7 > 8` 優先序，mid-round 停止歸因與 `ledger_record_failed` 分開呈現）；順序為鎖 5/6 > 日期 rc1 > 冷卻 rc7 > 帳本讀取／無歷史回撥 fail-closed rc7 > 預算 rc7；跨日自動重置，額度用盡請等候跨日，保留帳本與鎖檔；正式查詢僅缺檔視為尚未使用額度。既有帳本若為連結、非一般檔、超過 64 KiB、含重複鍵或結構損壞，一律停止查詢並保留原檔。未確認 `OSError`／`lstat` 失敗／權限／I/O／目錄／無效路徑錯則 fail-closed rc7。替換後若目錄同步失敗，須保留已可見用量；時鐘回撥至 `history` 內日期沿用並僅更新 `history[today]`（`date_local`／`used` 單調不倒退），回撥至無可驗證歷史日期則拋 `UnverifiableClockRollbackError` fail-closed（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、不重發額度且不動帳本）；記帳失敗 fail-closed 停輪 rc7（全掛／部分失敗告警附本地停止歸因，不外洩路徑或例外細節）；`stderr` 輸出 7 種 `EZTRAVEL_STOP_REASON=<token>` 之一（`daily_budget_exhausted`、`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`、`partial_failure_alert_delivered`），`run_schedule.py` **僅對** `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不觸發 `notify_failure` 且不消耗告警冷卻，其餘 5 個 token 及未帶／無效標記 rc=7 仍發失敗告警；跨行程不遺失更新以具 `fcntl` 環境為前提，無 `fcntl` 時 singleton 與 `state_lock` 皆退化為 no-op；同使用者行程／惡意 `config.py` 可刪改帳本，非防惡意程式邊界。

## 安裝步驟
1. **環境準備**：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --require-hashes -r requirements.lock.txt
   # 跑測試另加 dev lock 雙安裝（指令見下方「測試」段）；audit 工具僅 CI audit job 隔離環境，跑測試不需要 pip-audit
   ```
2. **建立設定檔**。若已有 `config.json` 或 `config.py`，請跳過兩個建立指令，先依[JSON 設定與遷移](docs/cli-settings.md)核對現有設定。兩種格式並存時 JSON 優先，失敗不回退。

   全新安裝時，請在私人目錄中使用下列 JSON 範例。

   ```bash
   (test -f config.json.example && umask 077 && set -C && cat config.json.example > config.json)
   ```

   僅在需要新建舊格式設定且目錄中沒有 JSON 時，才改用以下指令。只使用完全可信的 Python 設定檔。

   ```bash
   (test -f config.py.template && umask 077 && set -C && cat config.py.template > config.py)
   ```

   填入憑證前請確認設定檔權限為 `0600`。若沿用舊版設定，請先執行 `chmod 600 config.py`，權限過寬時 CLI 會警告並阻斷尚未發出的通知。指令假設 Unix shell；Windows venv 啟用為 `.venv\Scripts\activate`，但 Windows 無 `fcntl`：fcntl 不可用時鎖退化為 no-op（鎖檔與 fd 仍建立），原子 replace 仍防 torn write，但跨行程 read-modify-write 互斥與跨行程 singleton 保證失效（排程器同行程守門仍在），建議 Linux/WSL。編輯：
   - `START_DATE` / `END_DATE`（`END_DATE` 過期會拒絕執行；`START_DATE` 過去會裁切至今天、不查詢過去日期；裁切後查詢範圍上限 62 天，設 `EZTRAVEL_ALLOW_LONG_RANGE=1` 仍硬上限 400 天，總請求數另有 800 次單輪上限（rc1），跨輪每日滾動預算預設每自然日 800 次，其中一般查詢最多 720 次、超限整輪 rc7（見下方 invariants）；請在執行前填寫未來日期）、`TARGET_PRICE`（價格不高於（≤）門檻才通知；數值、純數字（含千分位）字串、僅接受開頭單一 ASCII NT$/NT/TWD/裸 $ 前綴標記者，或缺 currency/currencyCode 鍵、鍵值 None/正規化後為空（純空白或控制/格式字元），依暫定 TWD 假設以 NT$ 呈現比價；價格字串（含全形/控制字元切斷形，NFKC 正規化後判定）含明確外幣標記（USD/US$/JPY/EUR/GBP/HKD/HK$/CNY/RMB/SGD/AUD/KRW 與 ¥€£￥₹₩₽ 等），或幣別欄位存在且非空、無法辨認為 TWD 同義形（TWD/NTD/NT$/NT/TWD$/NTD$ 含全形/空白/控制字元正規化變體；含未知代碼、數字碼、非字串值、裸 $ 值）者跳過不比價——裸 $ 字串接受、幣別欄位裸 $ 值跳過；僅檢查條目上精確鍵名 currency/currencyCode（其他鍵名變體與 routing 層幣別不檢查，屬殘餘風險）；幣別／含稅／艙等未經 API 證實，通知每批內含聲明、CLI 完成查詢迴圈後每輪印一次聲明，價格以 NT$ 呈現係基於此假設，價格以訂票頁為準）
   - **LINE**（Messaging API，非已終止的 LINE Notify）：`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_USER_ID`（兩者須同時設定，token 含空白/控制字元或非 ASCII 時，警告並略過 LINE 管道；user ID 通常 `U`+32 碼小寫 hex，`C`/`R` 群組/房間 ID 亦接受，格式不符只警告仍嘗試送出）
   - **Email**：`GMAIL_USER`、`GMAIL_PASSWORD`（Gmail 需開兩步驟驗證並使用 App Password）、`TO_EMAIL`（三者須齊備才啟用；`TO_EMAIL` 可逗號分隔多收件人、支援顯示名稱，經 `email.utils.getaddresses` 解析、依地址精確比對去重保序保留首次顯示名稱，大小寫變體為不同地址；實際信封即驗證、去重、過濾佔位符後的清單，以 `to_addrs` 明確傳入 `send_message`，不由原始 `To` 標頭推導而無重複 RCPT；`RECEIVER_` 逐地址略過：混合清單只警告數量並僅送真實地址，全部佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）→ `disabled`，無可解析地址（如 `,`）→ `failed`；通常至少一位被接受即視為送達，但拒收回報含非空鍵卻對不上任何收件人時保守視為失敗；部分拒收警告、全部拒收失敗；尾端逗號在目前 Python 可能解析為零地址而視為設定錯誤）
   - **Telegram**（選配）：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`（留空即停用；兩者須同時設定，token 須為 `數字:secret` 形狀，不符會警告並略過）
   - 以下城市與來源的 fallback 僅適用 `config.py`。JSON 必須指定有效且不同的城市，省略 `RESOURCE_TYPES` 才使用兩種來源，空清單會被拒絕，詳見 [JSON 啟動檢查](docs/cli-settings.md#json-啟動檢查)。
   - `FROM_CITY` / `TO_CITY`（預設 `SPK` / `TPE`；缺欄位、`None`、空字串或純空白字串套用對應預設；其他明確值必須是字串，不會 `str()` 轉型；trim 後字串須先為 ASCII 才轉大寫，並符合 3–4 碼 ASCII 英文字母，型別或格式錯誤均 exit 1 零查詢）、`RESOURCE_TYPES`（預設 `['Ct', 'EzTravel']`，白名單僅此兩者精確字串：格式合法但白名單外 → exit 1 印名稱零查詢，空清單／過濾後無合法項目退回預設）、`REQUEST_DELAY_SECONDS`（預設 `0.7`，夾限 0.3–60，僅 `EZTRAVEL_ALLOW_SHORT_DELAY=1` 時下限 0，非法值退回 0.7）、`SCHEDULE_INTERVAL_MINUTES`（下限 5 分鐘，僅 `EZTRAVEL_ALLOW_SHORT_INTERVAL=1` 時下限 1）；完整設定表與 fallback 以[單航線參考](docs/cli-reference.md) 為準
   - 佔位符判定：LINE 兩欄與 Telegram 兩欄為 `YOUR_`，任一仍為佔位符即視為未設定；`GMAIL_USER`／`GMAIL_PASSWORD` 為 `YOUR_`，任一仍為佔位符即視為未設定；`TO_EMAIL` 為 `RECEIVER_` 但採逐地址判定：每個佔位符地址逐一略過，僅當全部地址皆為佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）時才視為未設定，混合清單仍會送往真實地址（無可解析地址如 `,` 則發送時 `failed`）。
3. **執行**：
   ```bash
   python3 scraper.py      # 單次
   python3 run_schedule.py # 排程
   ```

排程器注意：修改 `SCHEDULE_INTERVAL_MINUTES`、日期、資源類型或延遲後不需重啟——間隔由主迴圈每輪以 `get_config()` 快照檢查，變更即先以新間隔註冊新 job、成功後再取消舊 job（新間隔自重排時刻起算，下次執行為重排時刻 + 新間隔，不立即執行；快照失敗或間隔值非法（含 bool、超大間隔預驗證 Overflow）維持目前有效間隔不重排（0 或負值等低於地板值夾限為地板，預設 5 分鐘，僅 `EZTRAVEL_ALLOW_SHORT_INTERVAL=1` 時下限 1 分鐘，非錯誤），警告依原因（快照失敗／值非法）各別抑制、原因變更重新警告，同原因警告直至pending清理成功且取得合法間隔後才重置；取消舊 job 失敗而 rollback 新 job 亦失敗時登記 pending；每輪先清理 pending（與快照是否合法分離），清理成功後若新間隔仍不同才註冊新 job，同間隔僅清理，清理失敗期間仍僅 dispatch 已 commit 的舊 job，pending 本身永不執行）；單次逾時於每次 job 執行前以快照重算並固定於該次執行（執行中變更不追溯，快照失敗或推導 fallback（日期無法解析、屬性存取例外等）沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新，含合法算出 600，fallback 600 不污染）並警告）；逾時／間隔相關環境變數（`EZTRAVEL_ALLOW_LONG_RANGE`、`EZTRAVEL_ALLOW_SHORT_DELAY`、`EZTRAVEL_ALLOW_SHORT_INTERVAL`）於每次推導／驗證時讀取（延遲地板預設 0.3 秒，僅 `EZTRAVEL_ALLOW_SHORT_DELAY=1` 時下限 0）。在 Unix/fcntl 平台且 `SCHEDULER_STATE_PATH` 相同時，第二個排程器實例會立即退出（singleton 鎖）。`job` 執行期間主迴圈阻塞於子行程，間隔變更於該次 `job` 結束後下一輪才偵測生效。成功重排時舊排程恰於當輪到期，該次到期執行不補跑，下次為重排時刻＋新間隔。

## 測試
在 repo 根目錄，先啟用 venv，runtime 與 dev 依賴皆以 hash lock 安裝（不要只裝浮動的 `requirements-dev.txt`）：

```bash
pip install --require-hashes -r requirements.lock.txt -r requirements-dev.lock.txt
# 或兩步分開安裝亦可（CI 即分開兩步）：
pip install --require-hashes -r requirements.lock.txt
pip install --require-hashes -r requirements-dev.lock.txt
```

`pip-audit` 不裝入主環境：CI 以 Python 3.12 的同一 audit job，分別執行 `pip-audit --strict -r` 掃描 CLI 與 V3 執行期、開發、V3 測試及稽核工具共五份 lock；僅涵蓋該平台適用的 dependency markers。一般跑測試不需要 pip-audit。測試不需 `config.py`；`test_ignore_rules.py` 只需 PATH 中有 git executable（不需 git checkout／.git，tarball/解壓副本亦可：在系統臨時目錄建一次性 repo 驗證）。網路守門是 defense-in-depth 而非 sandbox：pytest session 期間，`tests/conftest.py` 於 import 時即安裝守門（涵蓋 collection／import 期，精確範圍見 [開發指南](docs/development.md)的測試段落：主行程的 `connect`／`connect_ex`／`sendto`／`sendmsg` 與五個 DNS 函式）；經補載 conftest 的直接執行，主行程自 import 起受守門至 process 結束（此路徑無 sessionfinish 還原）；不涵蓋 conftest import 之前的窗口、安裝前已保存的舊參照、subprocess 子行程、ctypes／原生呼叫，proxy 環境變數清除僅在 pytest session 內；經補載 conftest 的直接執行路徑同樣自 import 起清除至 process 結束（與守門範圍一致；無 sessionfinish 還原）。

```bash
python -m pytest tests              # 共 2211 個（test_scraper 426 + test_request_ledger 117 + test_budget_policy 11 + test_run_schedule 241 + test_state_util 52 + test_ignore_rules 7 + test_telegram_flow 6 + test_conftest_network_guard 18 + test_check_lock 57 + test_ci_compileall 4 + test_domain_models 254 + test_settings_loader 655 + test_notification_util 96 + test_sanitize_util 8 + test_price_rules 203 + test_cli_settings 30 + test_doc_test_counts 3 + test_timing_policy 11 + test_jitter_integration 12）
python tests/test_scraper.py        # 或直接執行單檔：426 個
python tests/test_request_ledger.py # 每日請求預算帳本（直接執行（該檔 __main__ 轉交 pytest）；117 個）
python -m pytest tests/test_budget_policy.py # 共用請求額度與通知保留設定（11 個）
python tests/test_run_schedule.py   # 241 個
python tests/test_state_util.py     # 52 個
python tests/test_ignore_rules.py   # 7 個
python tests/test_telegram_flow.py  # 6 個
python tests/test_conftest_network_guard.py # 直接執行（該檔 __main__ 轉交 pytest；18 個）
python tests/test_doc_test_counts.py # 文件測試數守門 meta-test（3 個）
python -m pytest tests/test_check_lock.py   # 需以 pytest 執行（無 __main__ 入口；57 個）
python tests/test_ci_compileall.py    # CI compileall 共用腳本測試（4 個）
python -m pytest tests/test_domain_models.py   # 需以 pytest 執行（254 個；V3 提醒使用的領域模型）
python -m pytest tests/test_cli_settings.py # JSON 與舊格式相容測試（30 個）
python -m pytest tests/test_timing_policy.py # 排程窗口與請求延遲策略（11 個）
python -m pytest tests/test_jitter_integration.py # CLI 排程偏移整合（12 個）
python -m pytest tests/test_settings_loader.py # 需以 pytest 執行（655 個；設定載入與舊任務遷移）
python tests/test_notification_util.py # 共用通知 adapter 測試（96 個）
python tests/test_sanitize_util.py    # 脫敏模組測試（8 個）
python -m pytest tests/test_price_rules.py # 需以 pytest 執行（203 個；V3 價格規則引擎）
```

- 依賴與 lock 檔案：`requirements.txt`／`requirements.lock.txt`（runtime）、`requirements-dev.txt`／`requirements-dev.lock.txt`（dev）、`requirements-audit.txt`／`requirements-audit.lock.txt`（audit，僅隔離環境）；lock 驗證器為 `scripts/check_lock.py`（安裝後 full 模式：runtime 完整閉包以 test job 全矩陣（3.10–3.15）+ audit job（Python 3.12，分別掃描 runtime/dev/audit lock）為準，dev/audit full 為安裝後檢查），其測試為 `tests/test_check_lock.py`。完整說明與 lock 重產指令以[開發指南](docs/development.md) 為準。

## 告警路徑（簡表）
- 爬蟲內通知（便宜機票／全部查詢失敗／部分查詢失敗持續）：所有已設定的 LINE／Email／Telegram。
- 排程器程序失敗通知：LINE／Email／Telegram（與爬蟲共用 `notification_util.py`；只設定 Email 的使用者同樣會收到）。`config.py` 無法 import 時排程器完全不發送、僅記 log；`config.py` 權限不合規（mode & 0o077）或版本漂移/無法確認時兩路徑皆 fail-closed 阻斷未開始的發送（權限/版本檢查在 cfg provider 內逐管道重驗，並在不可逆送出點前由 send_gate 再驗），每次通知呼叫至多印一次阻斷警告；`stopped_early` 時剩餘管道為 `disabled`（未嘗試）；被阻擋的發送不寫入冷卻，除非先前已有管道送達；已在途/已送達的發送無法撤回，已送達管道不回滾（查詢照常，`chmod 600` 後恢復）。#19 閘門阻擋（首查或中途）時只顯示準確的 `chmod`／版本警告，兩句通用設定失效訊息（「通知設定無法使用…」「通知設定已失效…」）皆抑制（以準確警告成功印出／寫入為前提；印出本身失敗時，通用訊息仍作後備顯示），真正設定遺失／刪除仍顯示。`notify_failure` 的脫敏與冷卻檢查在同一錯誤邊界、發送前執行：冷卻檢查失敗 fail-closed 中止（不送、不寫冷卻、只記固定通用錯誤事件、不記例外類別名），一般狀態損毀仍照常發送（`load_alert_ts` 內部回 `0.0`）；`KeyboardInterrupt`／`GeneratorExit` 照常傳播。
- 「不會靜默停擺」前提：相關路徑至少有一個已設定且可達的管道。去重／冷卻僅在至少一個管道送達時才寫入（冷卻錨點為送達後時間）；不按管道分別追蹤，永久失敗的管道本次事件不會再被單獨重試。全部失敗警報僅在所有資源類型都失敗時觸發；部分失敗則逐日分類計數，連續達 3 輪且冷卻到期時發「部分查詢失敗持續」告警（不改 exit）。
- 同一來源同時回傳有效價格與異常航線結構、無法辨識的幣別、無法解析的價格或非正數時，保留有效價並標記當天部分失敗。僅排除明確的外幣報價、仍有有效可比較價格時，不因此累計故障。
- 若限流或帳本錯誤導致本輪提早停止，且爬蟲已送達部分失敗告警，即使冷卻寫入失敗，排程器也會抑制同輪重複通知。若未送達，保留原停止原因供排程器處理。
- 涵蓋分類：停止且當日無價→未完成（含停止後未走訪的其餘日期）、停止且有價→部分失敗、有失敗且有成功（有價或空）→部分失敗、全資源失敗→失敗、其餘→成功；摘要行呈現四類天數。狀態新欄位 `partial_failure_streak`／`last_partial_failure_alert`：降級輪（有部分失敗日或失敗日，ok>0）遞增落盤；`partial_failure_streak` 為全域計數、不分航線。達門檻 3 且 6 小時冷卻到期（沿用 `FAILURE_ALERT_COOLDOWN_SECONDS`）告警，送達歸 0 並寫冷卻、未送達保留重試；冷卻錨點為送達後時間，歸零與冷卻原子落盤（無法取得有效冷卻時間時遞增保留回 exit 8；成對 intent 無效、被判未來或 merge 取時失敗時整筆拒絕、下輪重試）；完全乾淨輪歸 0；僅未完成（限流中斷且無部分失敗/失敗日）不計不歸零，由非 0 exit（通常 7，便宜票未送達時為 4）排程器通知，連續計數僅就合格輪連續；全掛／早期返回不異動；限流冷卻命中輪未查詢直接 rc7、不異動 streak；告警本身不改 exit code，僅 streak 落盤失敗（遞增／保留／歸零（含告警送達後歸零與冷卻）寫入失敗）或告警時間取得例外，且本輪 exit 為 0 時回 exit 8。決策取樣亦驗有限正數，無效時走時間取得失敗路徑（全掛 rc3、部分失敗 rc8）；`run_scraper(start, end)` 回 `(found, exit_code)` 元組且自行取執行鎖（經 `_run_scraper_core(..., lock_held=False)`；`main()` 持鎖時傳 `lock_held=True`），忙碌回 `([], 5)`（支援 flock 的 Unix 環境；無 fcntl 時退化為無互斥，見平台說明）、鎖 OSError 回 `([], 6)`、日期驗證回 `([], 1)`，零查詢不拋 SystemExit（`import scraper` 仍可能因 config 問題 `SystemExit(1)`），streak 安全由同鎖保護（F8）。程式化呼叫應解包元組，勿再當清單直接使用。`found` 含已送達與未送達批次的便宜票，非空仍可回 4/7/8、空亦可回 0，不代表全部來源完整成功或通知已送達。合併取 max，型別無效／streak>1,000,000／未來時間戳視同不存在，合併存檔時自癒。
- 代理：`HTTPS_PROXY` 適用於 ezTravel／LINE／Telegram 的 HTTPS 請求；SMTP 為直接連線。

- **詳細通知結果與送達不確定性**：`scraper.send_notification_text_detailed` 回傳完整 `NotificationResult`；bool 相容包裝 `send_notification_text` 回傳 `.any_sent`。adapter 拋出可捕捉例外（`KeyboardInterrupt`／`GeneratorExit` 除外）或回傳無效值時，`adapter_error_type` 為有界型別名且 `delivery_unknown=True`；管道可能仍是 `disabled`，不得據此判定確定未嘗試或未送達。`KeyboardInterrupt`／`GeneratorExit` 向上傳播，不轉成 fallback。
- **Email 快照與 header 防護**：Email own 欄位 `GMAIL_USER`／`GMAIL_PASSWORD`／`TO_EMAIL` 只快照一次，登入、header 派生值與檢查都使用該快照；GMAIL_USER／TO_EMAIL 的原始與修剪後值均檢查（unstripped／stripped）；主旨則檢查其單次物化值。拒絕 GMAIL_USER／TO_EMAIL／主旨中的 C0/C1/DEL（`[\x00-\x1f\x7f-\x9f]`），拒絕時不建立 SMTP。這與 LINE／Telegram HTTP 憑證快照分開。
## Telegram 設定摘要
1. @BotFather → `/newbot` → 取得 bot token；私聊 bot 傳 `/start`。
2. 取得 `chat_id`：依[通知設定指南](docs/cli-notifications.md)的 Telegram 步驟 2 的 Python 流程（`getpass` → `getWebhookInfo` → 確認後才 `deleteWebhook` → `getUpdates`，同流程可選 `sendMessage`，需真實終端機，該流程為唯一權威路徑）；私聊為正整數、群組為負整數、超級群組／頻道以 `-100` 開頭。
3. 填入 `config.py` 的 `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`。

> ⚠️ **TG token 提醒**：curl／無痕僅為較不建議的替代選項（curl 有 ps argv 殘餘，一般視窗禁止輸入含 token 的 URL，細節見[通知設定指南](docs/cli-notifications.md)）。token 等同密碼，禁止貼到 issue／chat；洩漏應向 @BotFather `/revoke` 輪換。

## 注意事項
- 舊 GUI 的使用者請參考 [遷移指南](MIGRATION.md)，無需提供瀏覽器憑證。
- 請勿提交設定檔或日誌，疑似外洩時依 [安全說明](SECURITY.md) 處理。
- **頻率限制**：勿低於每 60 分鐘一次，否則可能被 ezTravel 限流／風控。
- **免責**：非官方工具，API 隨時可能變更導致失效；違反服務條款的風險請自行評估。
- **LINE Notify 已於 2025-03-31 終止**：請勿設定任何 Notify token。
- **head.code 排解**：非零/無法解析可能只是 API／參數／限流等錯誤，先看 `head.code`／`head.message`；所有查詢持續發生才可能代表格式變更。
- **狀態重置**：刪 `.scraper_state.json` 重置便宜機票去重、全掛冷卻與 Retry-After 冷卻與人工停用記號（不得藉此解除未到期的冷卻或繞過拒絕）與部分失敗連續計數／冷卻（`partial_failure_streak`／`last_partial_failure_alert`）；刪 `.scheduler_state.json` 重置排程器失敗冷卻；請保留 `.request_ledger.json`，刪除會遺失當日用量；旁邊的 `.lock`／`.run.lock` 為 flock 檔，可留置不用刪；停用排程器時刪除無妨；執行中不要刪除 `.lock`／`.run.lock`（可能破壞 flock 互斥、重複執行）。幣別修正版升級若受舊版外幣誤判通知影響，優先「停機 → 備份 → 經 `state_util.update_state_strict` 只刪受影響的 `notified` 單鍵（保留 `version`／`last_failure_alert` 及冷卻／限流鍵；備份不覆寫既有備份、檢查不符即拒絕不寫入）→ 重啟可通知一次」，不要以刪整檔為唯一方案，細節見 [幣別修正版升級備忘](docs/cli-maintenance.md)；執行中刪鍵可能被舊快照經 save_state 聯集合併復活（視寫入路徑而定），故必須停機。
- **排程逾時**：`max(600, int(days × 有效資源數 × (60+有效延遲秒數)) + 300 + ceil(days/20) × per_batch_budget + per_batch_budget)`，`per_batch_budget` 為已啟用管道每批通知預算（LINE 20 + Telegram 20 + Email 120，僅計啟用者，啟用偵測共用 `notification_util.channel_configured`：僅存在性＋對應佔位符），`days` 以原始 config 日期夾於 62／400 天（與裁切後查詢範圍的硬拒絕分開計算）；預設 31 天 4063s（≈68 分鐘）、62 天 7826s（≈130 分鐘）為無已啟用管道時，三管道全啟用時 31 天為 4543s。此公式為估算與強制終止上限，非 wall-clock 保證。Email 120 僅涵蓋前 4 段 SMTP（connect/starttls/login/send）與單一收件者；最壞情況至少 5 段 × 30s（第 5 段 quit 與每位收件者的 RCPT 往返各可再 30s，每段可含多次 socket 操作），僅能靠 300s base buffer 吸收（約 10 批以內）。逾時於每次 job 執行前以 `get_config()` 快照重算並固定於該次執行（執行中變更不追溯；子程序啟動時核對排程器選用的設定版本，不符時停止本輪，建議在兩次 job 之間改 config），快照失敗或推導 fallback（日期無法解析、屬性存取例外等）沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新 last-good，含合法算出 600，fallback 600 不污染）並警告。

## Invariants for maintainers
- Scheduler must NOT import scraper：scheduler 不 import scraper 的理由是 `scraper.py` 無法載入時排程器仍能運作並發通知；而 `config.py` 無法 import 時依既有設計完全放棄發送、僅記 log（防 token 洩漏）。通知不再是兩份實作：LINE／Email／Telegram 由共用 `notification_util.py` 提供，scraper 與 scheduler 各自以 `cfg_provider`／`send_gate` 注入設定與權限閘門，兩者互不 import。
- `API_TIMEOUT=30`（`scraper.py`）與排程器逾時公式中硬編碼的 `60` 必須同步：排程器硬編碼 `60 = 2*scraper.API_TIMEOUT(30)`，保持兩者 2x 關係，改一處要改另一處。逾時公式另含 notify budget：`ceil(days/20)` 批 × per_batch_budget + 一次健康告警 per_batch_budget（LINE 20／Telegram 20／Email 120，僅已啟用管道計入），改各管道 timeout 預算時須同步此處。
- 脫敏只有一份實作：`sanitize_util.py`（scraper、scheduler 與 notification_util 共用），不要複製貼上另一份 `sanitize`。notification_util 不另訂遮蔽規則。直接 adapter 的通知 HTTP 錯誤預設 status-only：只記錄管道、HTTP 狀態碼與固定分類訊息，不將回應內文寫入錯誤訊息、不經脫敏器處理（Telegram HTTP 200 仍解析 JSON 判定 `ok`，該內文不落訊息／log）。排程器兩條路徑的通知 HTTP 錯誤訊息皆 status-only（`notify_failure` 的 message sink；子程序以 `EZTRAVEL_NOTIFY_HTTP_DETAIL=status` downgrade-only 強制降級通知訊息）。子程序其餘 stdout/stderr 行（如票價、ezTravel `head.message`／回應片段、警告）仍經 `sanitize_truncated` 已知憑證脫敏後寫入 `schedule_log.log`，未知伺服器衍生文字仍可能出現，不得宣稱整份 log 絕不含伺服器原文；手動執行之 `masked_body` 摘要若重新導向至 `schedule_log.log` 或其他持久／分享 log 檔亦同。scraper wrapper 僅在環境變數精確設為 `status` 時降級，其餘使用 `masked_body`；HTTP 錯誤內文以送出當下憑證快照（`SECRET_KEYS`）＋最新 cfg 為 extra，經 `sanitize_truncated` 單趟、最長優先脫敏後印到 stdout（已知憑證遮蔽，未知伺服器原文仍可能出現）。LINE／Telegram HTTP 管道憑證快照於發送前單次物化為 plain immutable `str`（送出值即遮罩值，不保留原始物件；Email 使用獨立的 own-fields 快照，見下方通知契約）：本管道 own 欄位失敗 → 該管道失敗，無關 auxiliary 欄位失敗時快照中該欄位降級為 `''` 並繼續快照（live cfg 聯集仍會再讀該欄位；masked 遮罩仍適用快照＋live cfg 聯集），`KeyboardInterrupt`／`GeneratorExit` 照常傳播。
- 測試 patch 點：SMTP 由 `notification_util.smtplib` 使用；out-of-tree 測試若仍 patch `scraper.smtplib` 會失效（scraper 已不直接持有 smtplib），請改 patch `notification_util.smtplib`。
- 通知結果語意：`scraper.send_notification_text_detailed(text, subject=None)` 回傳完整 `NotificationResult`（參數與 bool 版相同、印出與舊版逐字相同故勿再重印 `result.messages`），`scraper.send_notification_text` 僅委派它回 `.any_sent`；`run_schedule.notify_failure` 直接用 adapter 的結構化結果決定冷卻。`NotificationResult` 的 line／email／telegram 為 sent／failed／disabled，any_sent 由三者推導；stopped_early 表示中途 config 失效或 send_gate 阻擋，剩餘管道維持 disabled（未嘗試）；config_unavailable 僅表示首查即不可用。`http_statuses` 僅在 LINE／Telegram 確實取得 HTTP 回應且狀態碼為 plain `int` 時記錄實際狀態碼，非 plain int 不記錄且該管道失敗，Email 永不記錄。若 scraper wrapper 無法取得有效 adapter 結果（adapter 拋例外或回傳無效值），`adapter_error_type` 會記錄經 `one_line` 攤平／有界的 Python 例外類別名（無效 adapter 回傳時亦可能為回傳值的任意型別名；未脫敏，應視為不可信）且 `delivery_unknown=True` 表示無法確認送達；管道可能仍為 disabled，但此 metadata 與真正未設定（None／False）有別，兩欄也由 `to_dict()` 序列化。有效結果取得後若 stdout 訊息呈現失敗，wrapper 仍回傳同一結果並保留 any_sent。
- **NotificationResult 持久化邊界**：`messages`、`error_types`、`provider_error_types`、`adapter_error_type` 不得原樣持久化或分享，可能含未知上游文字或任意例外／型別名稱；`one_line` 只攤平限長、不脫敏。持久化僅白名單化管道狀態、布林欄位與經呼叫端驗證的 HTTP 狀態碼。scraper wrapper 預設 `masked_body`；僅當 `EZTRAVEL_NOTIFY_HTTP_DETAIL` 精確等於 `status` 時才用 status-only，排程器設定此變數啟動 scraper 子程序。status-only 僅省略通知 HTTP body，不清理這些欄位或其他 log。排程器 `notify_failure` message sink 只記固定 channel category、allowlist level 與驗證過的 HTTP 狀態碼；此保證不涵蓋其他 scheduler log。
- 排程器 `notify_failure` 結構化事件持久化邊界：獨立 `event_sink` 只記固定 channel／outcome／allowlisted reason 與 level、經驗證的 HTTP 狀態碼（100–599），以及部分 SMTP 接受的有限收件者數（各 0–10000）；不解析或持久化 adapter message text、`provider_error_types`／`error_types`、例外類別名、HTTP body 或收件地址。此保證僅適用結構化通知事件記錄；其他 logger 與 scraper 子程序 stdout/stderr（含重新導向的輸出）仍可能含不可信文字，不可推廣為整份 log 安全。
- 長度上限分層：adapter 傳輸上限（LINE 4500、Telegram 4000：先截斷本文至上限，再附加 `'\n…(訊息過長已截斷)'`）≠ 排程器 1500 字政策上限 ≠ 爬蟲每批 3800 字政策上限；不要描述成單一上限。
- 設定檔權限過寬時共用 `config_permission_blocked(expected_version)` fail-closed 阻斷所有通知發送（查詢照常；版本漂移/無法確認亦阻斷未開始發送；fake config 無真實路徑放行）。
- 狀態檔只能透過 `state_util.update_state` 寫入（flock + 原子寫入；具 `O_NOFOLLOW` 之平台上，`.lock`（`state_lock`）與 `.run.lock`（`try_acquire_lock`）兩者之最終鎖檔元件皆對預植 symlink fail-closed 拋 ELOOP），不要直接寫狀態 JSON（人工停機維護改用同模組 `update_state_strict` 嚴格入口）。- Exit codes（`scraper.py` 與 `run_schedule.py` 鏡像同一組）：0 正常（部分失敗告警本身不改此碼）、1 設定錯誤、2 全掛告警已送達（或冷卻期內已送達，排程器不重複通知）、3 全掛告警未送出（或時間取得例外略過告警）、4 便宜機票任一批未送達（`undelivered_items`＝送出失敗批件數＋超限跳過件數，>0 且無更高優先序 2/3 時），或已送達但任一批去重狀態寫入失敗（持久性未確認。若檔案已替換，去重可能已生效，請先核對通知與狀態檔，不保證重發；通知送達統計行另加「已送達但去重寫入失敗 N 件」一段）、5 已有另一執行中而跳過（支援 flock 的環境；無 fcntl 時不回 5；排程器視為良性略過，不發通知）、6 鎖取得失敗（OSError，如狀態目錄不可寫；未查詢、未通知、未寫狀態，排程器走一般失敗通知）、7 本輪遇 401/403/429/503 限流/拒絕提前停止（已取得結果保留並通知，未完成部分待解除停用及冷卻後再試；全部查詢失敗時仍為 2/3、便宜機票任一批未送達時仍為 4）、上一輪落盤的 Retry-After 冷卻未到期（冷卻輪僅在經 `main()`／`run_scraper()` 單例鎖路徑且開輪檢查命中時保證爬蟲端零查詢、零通知，並印出剩餘秒數或時鐘回撥警告後結束；`run_scraper()` 經 core 自行取鎖，`main()` 持鎖時傳 `lock_held=True`）、跨輪每日滾動預算已滿，或帳本讀取／記帳／無歷史時鐘回撥 fail-closed 失敗。rc=7 時 `stderr` 會輸出 7 種機器可讀標記 `EZTRAVEL_STOP_REASON=<token>` 之一（`daily_budget_exhausted`、`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`、`partial_failure_alert_delivered`）；`run_schedule.py` **僅對** `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 以 `INFO` 記錄且不觸發 `notify_failure` 亦不消耗告警冷卻，其餘 5 個 token（含 `clock_rollback_unverifiable`）或未帶／無效標記之 rc=7 仍發一般失敗通知。程式化契約：`run_scraper(a, b)` 回 `(found, exit_code)` 元組（成功 0／全掛 2/3／限流 7 等與 main 對映相同），鎖 busy 回 `([], 5)`（支援 flock 的 Unix 環境；無 fcntl 時退化為無互斥，見平台說明）、鎖 OSError 回 `([], 6)`、日期驗證回 `([], 1)`，皆零查詢且不拋 SystemExit（`import scraper` 仍可能因 config 問題 `SystemExit(1)`）；程式化呼叫應解包元組，勿再當清單直接使用。優先序：取鎖5/6優先於日期錯誤1，1優先於冷卻7，冷卻7優先於帳本讀取失敗／無歷史時鐘回撥7與每日預算7。`found` 含已送達與未送達批次的便宜票，非空仍可回 4/7/8、空亦可回 0，不代表全部來源完整成功或通知已送達；CLI 退出碼仍由 `sys.exit(main())` 決定。Retry-After 冷卻：ezTravel查詢採串流方式先處理標頭：收到401/403/429/503時不讀取body即停輪並關閉連線、落盤冷卻；非停輪回應才按需讀取內容。原始標頭在 HTTP 邊界以單次取樣純解析（絕對 deadline），與有界診斷顯示分離（只含狀態/有無標頭/套用秒數/夾限或無法驗證，片段固定***，原始標頭與 body 不回顯），生產查詢/落盤路徑永不重解析顯示值（例外：舊手建 shim 在全部已驗證欄位未提供且顯示值 <50 字時推導，生產路徑不觸及；顯示參數若含以空白/tab/LF 切分的已知機密，不再刪空白重組遮蔽，屬既有 sanitize 取捨，生產路徑不傳原文、不依賴此）；delta/HTTP-date（`parsedate` 解析較寬容，結果仍受夾限/預設約束）合法值、`0` 與過去日期（→0）依實際等待時間落盤，缺失、負數、無效或 strip 後超過 256 字元的非數字標頭預設等待 300 秒。`rate_limit_until` 和 `rate_limit_issued_at` 成對落盤，舊配對上限 3600 秒，帶 `rate_limit_extended` 的配對可延長至 365 天。遇到 HTTP 401/403、無法取得冷卻起算時間或有效等待時間超過 365 天，會把停用原因寫入 `request_blocked`。後續每輪在查詢前以 exit 7 停止。先停掉所有排程與爬蟲，確認服務方允許且等待期已過，備份私有狀態檔後移除該鍵及本次已使用的 `detail_stop` 證據，保留其他冷卻與去重資料。停用狀態若補寫一次後仍失敗，下輪可能再次查詢，請立即停機並修復寫入問題。開輪讀取狀態檔遇到權限或磁碟錯誤而無法驗證冷卻時也會停止查詢，與停用期間同樣回傳 exit 7 及 `rate_limit_cooldown`。鎖內重讀遇到 I/O 錯誤時保留原檔，首次執行缺檔可正常初始化。持有執行鎖期間若查詢後重讀失敗，通知仍依開輪快照判斷，請勿在線修改狀態檔，否則可能重複通知。回撥至 issued 前保守 rc7 且不改狀態，前跳可能提早到期；legacy 單鍵僅存於舊檔且有回撥 remaining>3600 誤判放行之殘餘，生產路徑新寫入皆配對。檢查端：日期驗證後、查詢前以配對優先判讀（二者有限但 duration 越界為壞快照警告後照常、自癒留待 merge）；`rate_limit_until` 鍵存在但型別/有限性無效時僅印型別名稱警告（不印原值），缺鍵不警告。一致 pair 若三時間戳差距異常大而自鎖，警告含三時間戳，運維應檢查 wall clock 並刪除/修正兩鍵恢復。`save_state` merge 整對取捨：有效 pair 不受 now 距過濾（回撥存活），無效 pair 無候選，legacy 沿用 now>3600 遠期過濾（恰上限有效）；贏家取 until 最大、平手 paired 優先再 issued 較大，paired 贏家同步兩鍵、legacy 贏家 pop issued、無候選 pop 兩鍵。冷卻不保證條件：狀態讀取損毀、落盤失敗、標頭到達前即逾時/中斷而無從判讀狀態（仍走一般失敗、不停輪冷卻）、無法寫入時鐘異常的停用記號時下輪可能立即重試（exit 優先序 2/3/4>7>8 不變）、8 部分失敗連續計數無法落盤（遞增／保留／歸零（含告警送達後歸零與冷卻）寫入失敗，或告警時間取得例外）且無更高優先序時（排程器一般失敗通知）。每日預算（#6／D3，`request_ledger.py`）：自然日以 `time.localtime` 本地日期為準（手動與排程須同 `TZ`），預設每日 800 次，保留 10% 供通知補查，CLI 一般查詢最多 720 次；檢查在冷卻之後、查詢之前，無歷史時鐘回撥（`UnverifiableClockRollbackError` → `clock_rollback_unverifiable`）與讀取失敗（`ledger_read_failed`）皆 fail-closed rc7，`used + planned > general_limit` 整輪 rc7 零查詢零通知（`daily_budget_exhausted`，單輪 62/400/800 預檢 rc1 在先、不變）；每次實際嘗試前鎖內 `record_attempt(..., budget="general")` 原子閘門記帳 +1（含失敗／限流那次，僅 POSIX 保證 0600 原子寫入）：若開輪至查詢間時鐘／日期變動致 `used + 1 > general_limit`，`BudgetExhausted` 不寫入不計次並潔淨停輪（保留已取得便宜票、維持 `2/3/4 > 7 > 8` 優先序，mid-round `daily_budget_exhausted` 與 `ledger_record_failed` 分開歸因，並輸出 `EZTRAVEL_STOP_REASON=daily_budget_exhausted`）；帳本與狀態檔同目錄 `.request_ledger.json`（schema `version=1`，含 `date_local`/`used`/`updated_at` 與選填 `history` dict：寫入至多保留最近 7 個日期、讀取至多容許 16 筆且驗證 `key < date_local` 與 `0..MAX_LEDGER_USED`；缺失相容舊版，顯式 `null` 或非法條目視同損壞），手動與排程共用；跨日自動重置，額度用盡請等候跨日，保留帳本與鎖檔；缺檔 0 不警告，正式查詢僅缺檔視為尚未使用額度。既有帳本若為連結、非一般檔、超過 64 KiB、含重複鍵或結構損壞，一律停止查詢並保留原檔。未確認 `OSError`／`lstat` 失敗與暫態／OS／權限／目錄／無效路徑錯（`PermissionError`、`EIO`、`EMFILE`、`IsADirectoryError`、空／NUL／尾端分隔符）則上拋 fail-closed rc7。替換後若目錄同步失敗，須保留已可見用量；時鐘回撥分兩路：可驗證回撥（`today in history`）沿用並僅更新 `history[today]`（`date_local`／`used` 單調不倒退），無可驗證歷史回撥（`today not in history`）拋 `UnverifiableClockRollbackError` fail-closed 不寫入亦不重發額度（須先停機核對帳本與系統時鐘）；記帳失敗 fail-closed 不發該次查詢並停輪 rc7（`ledger_record_failed`，`2/3/4 > 7 > 8` 優先不變，未發任何查詢時直接 rc7 不走全掛告警，已發部分查詢且觸發全掛／部分失敗告警時附本地停止歸因不外洩路徑或例外細節；flock 等待由排程逾時兜底）；一般查價預檢在帳本鎖內完成，預檢結束後即釋放鎖，不保留額度 TOCTOU 與平台鎖前提：跨行程不遺失更新僅於具 `fcntl` 環境成立；官方 `main`／`run_scraper` 由 singleton 鎖緩解。生產路徑 `scraper` 每次查詢前以 `record_attempt(..., budget=...)` 在同一帳本鎖內原子閘門記帳（超限不寫入、不計次），具 `fcntl` 且使用該閘門時同帳本同日總量不超 budget；「K×800」僅是各行程使用未傳 `budget` 的舊式呼叫、且各自通過未鎖預檢時的近似；停用 singleton 本身不會突破具 `fcntl` 時的閘門。無 `fcntl` 時 singleton 與 `state_lock` 兩者皆退化為 no-op（單一執行者前提；多行程並發時閘門也沒有可靠互斥，可能超過 budget，K×800 非可靠上界；原子 replace 僅防 torn write、不防並發 lost updates，亦無法保證準確計數）；同使用者行程或惡意 `config.py` 可刪改帳本重置預算，非防惡意程式邊界。
- Batching／dedup v2：去重鍵為航線範圍 `FROM->TO|日期`（改航線不被舊鍵抑制）；通知除單筆航班本身即超限而整批視為未送達（不送出、不標記；計入 `undelivered_items`，任一批未送達即 exit 4）外，每批 <=20 筆且訊息 <=3800 字，只標記已送達批次；舊版日期鍵捨棄後可能重發一次；保存合併同鍵取 MIN 並 pruning 過期鍵。
- 價格查詢：同一來源有可比較票價時，仍成功回傳最低正數價格；若另有無法比較項目，警告只列筆數（解析失敗或非正數），不輸出原始 API 價格；既有幣別與回應結構警告維持不變。
- Coverage／partial streak（B2）：逐日四類分類與摘要見「告警路徑」；`partial_failure_streak` plain save 合併取 max（無效自癒），主流程遞增／歸零以 absolute intent 鍵經 `save_state` 合併落盤（intent 不落盤）——因 plain 0 在 max 語意下無法重置；`last_partial_failure_alert` 沿用全掛 6 小時冷卻秒數但獨立欄位，intent 寫入仍與 current 有效值取 max。成對 payload 例外：alert intent 無效或被判未來（含 merge 取時失敗）時整筆拒絕。
- **輪中換檔**：請在兩次工作之間更新設定。單航線查詢與排程失敗通知會核對本輪設定版本，檔案變更時不將舊結果轉寄給新收件者。已送出的通知無法撤回。從符號連結啟動時，預設狀態目錄與子程式位置依腳本實體路徑決定。若先前在連結目錄另有帳本或停查紀錄，請先停止所有程序，核對兩處用量及拒絕狀態，確認共用的私有資料目錄後再執行。
- 設定檔生命週期：排程器於主迴圈每輪輪詢、每次 `job` 前推導逾時、發失敗通知及脫敏時偵測到檔案變更（檔案鍵 dev/ino/size/mtime_ns/ctime_ns，僅偽造 mtime_ns 亦會因 ctime_ns 變更被偵測），憑證＋脫敏清單熱重載（建議於兩次 job 之間輪替），重載直接讀 source 快照不受 bytecode cache 影響（首次載入也直接讀取 Python 原始碼，避免同秒等長改寫沿用舊快取），已載入後刪除／不可讀會 fail-closed 停止對外通知（log 仍保留；脫敏退回最後可用模組精確遮蔽）；`SCHEDULE_INTERVAL_MINUTES` 會即時重排（主迴圈每輪快照檢查，變更即先以新間隔註冊新 job、成功後再取消舊 job，新間隔自重排時刻起算、不立即執行，快照失敗或間隔值非法維持目前間隔，警告依原因各別抑制、原因變更重新警告，同原因警告直至pending清理成功且取得合法間隔後才重置；取消舊 job 與 rollback 新 job 皆失敗時新 job 登記 pending；每輪先清理 pending（與快照是否合法分離），清理成功後若新間隔仍不同才註冊新 job，同間隔僅清理，清理失敗期間仍僅 dispatch 已 commit 的舊 job，pending 本身永不執行），逾時於每次 job 前以快照重算（執行中不追溯，快照失敗或推導 fallback 沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新、含合法 600，fallback 600 不污染））；`scraper.py` 的 `TARGET_PRICE` 門檻在每輪開始時固定，中途輪替不會改變該次門檻；檔案鍵欄位全同的變更無法偵測。`config.py` 等同可執行程式：須與腳本同屬受信任 owner、目錄私有；編輯後閒置時約 1 秒內於排程器行程執行頂層程式碼，不應授予不受信任帳號寫入。
- 平台：Windows 無 `fcntl`：fcntl 不可用時 singleton 鎖與 `state_util.state_lock` 兩者皆退化為 no-op（鎖檔與 fd 仍建立），原子 replace 仍防 torn write，但跨行程 read-modify-write 互斥（含請求帳本不遺失更新）與跨行程 singleton 保證失效（單一執行者前提；排程器同行程守門仍在），優先 Linux/WSL。
- 單航線 CLI 以 `config.json` 優先，讀取後保留版本與通知權限檢查。可設 `EZTRAVEL_REQUIRE_JSON=1` 禁用傳統載入。共用設定邏輯位於 `cli_policy.py`。
- `price_rules.py` 由 V3 的 `backend.alerts` 使用。單航線 CLI 保留原來的門檻與去重方式。

## Changelog
- **Unreleased**。V3 新增[背景服務與額度狀態](docs/web.md)（#11）、[資料保留與離線復原](docs/maintenance.md)（#12）及[發行版本驗證](docs/release.md)（#13）。升級前請備份並演練還原，遷移至 0010 後同步更新 Web 和 Worker。
- **Unreleased (2026-12-16)**: 每日滾動請求預算（#6／決策 D3）：新增 `request_ledger.py` 獨立帳本 `.request_ledger.json`（與狀態檔同目錄、schema `version=1`、選填 `history` dict 寫入至多保留 7 日／讀取至多 16 筆且 `key < date_local` 與 `0..MAX_LEDGER_USED`、缺欄位與舊版相容而顯式 `null`/非法值視同損壞；POSIX 0600、經 `state_util.state_lock` 鎖內累計 + 原子寫入，自然日以 `time.localtime` 為準、手動與排程須同 `TZ`，預設每日 800 次，一般上限 720 次）；`scraper` 開輪順序為鎖 5/6 > 日期 rc1（含單輪 62/400/800 預檢）> 冷卻 rc7 > 帳本讀取／無歷史時鐘回撥 fail-closed rc7 > 預算 rc7（超限整輪 rc7、零查詢），每次實際嘗試前鎖內 `record_attempt(..., budget="general")` 原子閘門記帳（含失敗／限流那次；若開輪至查詢間跨日或時鐘變動致 `used + 1 > general_limit`，`BudgetExhausted` 不寫入不計次並潔淨停輪，保留已取得便宜票、維持 `2/3/4 > 7 > 8` 優先序且將 mid-round `daily_budget_exhausted` 與 `ledger_record_failed` 分開歸因）、記帳失敗 fail-closed 停輪（全掛／部分失敗告警附本地停止歸因不外洩路徑或例外細節）；跨日自動重置，額度用盡請等候跨日，保留帳本與鎖檔；正式查詢僅缺檔視為尚未使用額度。既有帳本若為連結、非一般檔、超過 64 KiB、含重複鍵或結構損壞，一律停止查詢並保留原檔。未確認 `OSError`／`lstat` 失敗／權限／I/O／目錄／無效路徑錯 fail-closed rc7。替換後若目錄同步失敗，須保留已可見用量；時鐘回撥至 `history` 內日期沿用並僅更新 `history[today]`（`date_local`/`used` 單調不倒退），無歷史可驗證之回撥拋 `UnverifiableClockRollbackError` fail-closed（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、不重發額度且不動帳本）；跨行程不遺失更新以具 `fcntl` 環境為前提，無 `fcntl` 時 singleton 與 `state_lock` 皆為 no-op；`stderr` 輸出 7 種 `EZTRAVEL_STOP_REASON=<token>` 之一（`daily_budget_exhausted`、`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`、`partial_failure_alert_delivered`），`run_schedule.py` **僅對** `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不觸發 `notify_failure` 亦不消耗告警冷卻，其餘 5 個 rc=7 token（`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`）與未帶／無效標記 rc=7 仍發失敗告警。測試共 2211 個（`test_scraper` 426、`test_request_ledger` 117、`test_run_schedule` 241、`test_state_util` 52、`test_price_rules` 203 等）。
- **Unreleased (2026-12-16)**: 新增 `#3 階段一純規則引擎`（`price_rules.py`，未接線、不改主路徑；`WatchRule`/`AlertEvent`/`evaluate_rule`/`evaluate_rules`/`is_in_cooldown`/`should_rearm`，支援目標價、歷史新低、相對跌價、區間最低與多規則合併，歷史由 W7 資料層提供、警報狀態持久化留待後續）；`run_scraper()` 改回 `(found, exit_code)` 元組（破壞性變更，呼叫端須解包並依 code 分流）且經 `_run_scraper_core(..., lock_held=False)` 自行取得執行鎖（取鎖 5/6 優先於日期錯誤 1、1 優先於冷卻 7，日期驗證回 `([], 1)` 不再拋 `SystemExit`）；取鎖/釋鎖抽為共用 helper，釋放失敗僅印警告不遮蔽原例外或回傳值，並修復取鎖中斷 fd 清理、symlink 鎖檔防護、日期拒絕路徑隔離與部分失敗告警例外對齊等問題。
- **Unreleased (2026-12-16)**: Python 3.15 CI 支援（Refs #11）：CI test job 矩陣新增 Python 3.15（3.10–3.15），README／SKILL／`requirements-dev.txt` 版本宣稱同步；`tests/test_price_rules.py` 兩處 50000 位尾隨零 Decimal 改以 tuple 建構，避免純 Python `_pydecimal` 3.15 建置的 4300 位數上限；產品邏輯與 lock 檔案不變。
- **Unreleased**: 通知結果詳細化與標頭加固（#10 前置切片）：`scraper.send_notification_text_detailed` 回傳完整 `NotificationResult`（bool 版委派回 `.any_sent`、印出行爲不變；排程器原已直接用 adapter 結構化結果）；Email 憑證以同一快照機制只快照 own 欄位一次、全部用途（含 unstripped 原值 header 檢查）由快照派生；Email header 拒絕 `[\x00-\x1f\x7f-\x9f]`；`FROM_CITY`／`TO_CITY` 格式不符改 exit 1 零查詢。
- **V2.3 (2026-12-16)**: 共用通知 adapter（`notification_util.py`，LINE→Email→Telegram；`scraper.send_notification_text` 相容包裝、排程器 `notify_failure` 同路徑）與排程器 Email 管道；整合 #19 權限/版本閘門（cfg provider 逐管道重驗 + `send_gate` 於不可逆送出點再驗；`stopped_early` 時剩餘管道 `disabled`、被阻擋不寫冷卻除非先前已送達）；`TO_EMAIL` 多收件人（逗號分隔/顯示名稱、去重；通常至少一位接受即送達，但拒收回報對不上任何收件人時保守視為失敗，部分拒收警告、全部拒收失敗；尾端逗號可能為零地址）；多層長度上限（adapter LINE 4500／Telegram 4000 截斷後加後綴、排程器 1500、爬蟲分批 3800）；脫敏仍為 `sanitize_util.py` 唯一實作；scraper wrapper 預設以 masked_body 呼叫 notification_util（CLI 與程式化呼叫皆然，排程器以精確設定 status 降級），內文以憑證快照＋最新 cfg 單趟脫敏（已知憑證遮蔽，未知伺服器原文仍可能出現）；通知 HTTP 錯誤訊息改為 status-only 預設（只留管道、HTTP 狀態碼與固定分類訊息，`http_statuses` 僅 plain `int` 驗證者；排程器兩條路徑的通知 HTTP 錯誤訊息皆 status-only：`notify_failure` sink、及以 `EZTRAVEL_NOTIFY_HTTP_DETAIL=status` downgrade-only 啟動的 scraper 子程序通知訊息皆然；子程序其餘 stdout/stderr 行經已知憑證脫敏後仍寫入 `schedule_log.log`，未知伺服器衍生文字仍可能出現，不得宣稱整份 log 絕不含伺服器原文，手動 `masked_body` 摘要若導向持久／分享 log 亦同；Telegram HTTP 200 仍解析 JSON 判定 `ok`，該內文不落訊息／log；scraper wrapper 除精確設定 status-only 外皆輸出 masked 摘要至 stdout（已知憑證遮蔽，未知伺服器原文仍可能出現））；LINE／Telegram HTTP 管道憑證快照單次物化為 plain immutable `str` 並隔離跨管道欄位失敗（own 失敗 → 該管道失敗，auxiliary 失敗時快照中該欄位降級 `''`、live cfg 聯集仍會再讀該欄位，masked 聯集仍適用）；Email 實際信封改以去重、過濾後的 `to_addrs` 傳入 `send_message`（不由原始 `To` 推導、無重複 RCPT）、`RECEIVER_` 逐地址略過（混合僅送真實地址、全部佔位符 `disabled`、零地址 `failed`）；`notify_failure` 脫敏／冷卻檢查納入同一錯誤邊界（冷卻檢查失敗 fail-closed 不送、不寫冷卻，一般損毀仍送，KI/GE 傳播），#19 首查／中途阻擋時抑制兩句通用設定失效訊息、只留準確警告（以準確警告成功印出為前提，印出失敗時通用訊息仍作後備；真實遺失仍顯示通用訊息）；V2.3 時點共 2051 個測試。
- **V2.2 (2026-12-15)**: 組合 pytest 修復（共 162 個測試：112+43+7；此為 V2.2 時點數值，已由現行 2211 個取代）、sanitize 加固、state flock/原子寫入、查詢 fail-closed、通知憑證驗證、逾時公式 400 天對齊與排程器韌性（singleton、啟動即執行、config 壞掉僅記 log）。
- **V2.1 (2026-11-17)**: 複審修復——送達閘（送不出去不寫入去重/冷卻）、sanitize 抽取為唯一模組（sanitize_util.py）、TO_EMAIL 檢查、LINE 改 raw HTTPS 去掉 line-bot-sdk、62 天上限與送達閘回歸測試（共 49 個測試為當時數值；V2.2 時點 162 個見 V2.2，兩者均已由現行 2211 個取代）、全掛偵測修補（價格解析全滅改判失敗）、脫敏終端防護（sanitize 統一剝離 C0/C1/U+2028/U+2029）。- **V2 (2026-11-17)**: 適配 ezTravel 新版 API 封包（不需 cookies）、LINE Messaging API、Telegram 管道、通知去重、全掛警報（判「所有來源 0 次成功」）、統一脫敏、62 天日期上限（`EZTRAVEL_ALLOW_LONG_RANGE=1` 放行）、通知冷卻持久化（`.scraper_state.json`／`.scheduler_state.json`）、log 0600 輪替、依賴與版控清理、新增單元測試。
- **V1 (2026-04-06)**: SDK 升級（linebot.v3）、日期範圍移入 config、動態連結、即時回報、`.gitignore`。
- **V0**: 初始版本。
