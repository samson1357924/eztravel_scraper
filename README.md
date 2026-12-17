# ✈️ 易遊網機票監控爬蟲 (eztravel_scraper)

> **回滾前先停機。** 舊版可能忽略 HTTP 401、`request_blocked` 與超過一小時的延長冷卻。存在停查標記、期限未滿或無法驗證狀態時，禁止降版查詢。停止所有排程、CLI 和 worker，備份狀態及當日帳本，確認存取許可、冷卻結束及狀態相容後才能恢復。不可刪檔重置限制。已送達的部分失敗告警即使冷卻寫入失敗，本輪也不重送同一停輪通知，後續輪次仍可能重送。


> 自動化監控易遊網 (ezTravel) 單程機票價格，支援 LINE Messaging API、Telegram、Email 多管道通知。

[![Python Version](https://img.shields.io/badge/Python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

## ⚠️ 免責聲明

- 本工具使用易遊網 **非公開、未文件化** 的 `/apiv2/flight/list` 端點，官網隨時可能變更或封鎖，作者**不保證可用性**。
- 抓取行為可能違反易遊網服務條款，頻率與用量請自行評估風險。建議降低執行頻率（`SCHEDULE_INTERVAL_MINUTES` 預設 60；甚至每日 1–2 次）。
- 本工具為非官方工具，與易遊網 (ezTravel)、LINE、Telegram、Google 無任何關係，價格即時變動，**請以下單頁顯示為準**。

## 🔐 安全與遷移

憑證請妥善保管，勿提交 `config.json`、`config.py` 或將 token 貼到公開討論區；若懷疑外洩，立即撤銷並重新簽發。詳見 [SECURITY.md](SECURITY.md) 與 [MIGRATION.md](MIGRATION.md)。
- **勿在一般視窗網址列輸入 Telegram bot token**：查詢用 token 請依步驟 2 的 Python 流程，在程序內以 `getpass` 互動輸入（不回顯、不進子程序 argv、不入 history）；curl／無痕僅為較不建議的替代選項（curl 仍有 ps argv 殘餘，同機其他使用者執行期間可由 ps/proc 讀到完整 token URL，多用戶主機請留意），一般視窗禁止輸入含 token 的 URL。token 等同密碼，禁止貼到 issue／chat；疑似洩漏應向 @BotFather `/revoke` 輪換。

## 📌 簡介

監控設定檔指定的單程航線（cabinType=Any，未限制艙等）在一段日期範圍內的票價，當當日最低可比較價不高於（≤）你設定的門檻時，透過 LINE / Email / Telegram 發出通知，幫助你抓住最優惠的機票價格。

> Python 版本：最低需求 3.10+，已測試於 3.15；建議使用仍在維護期內的 Python 版本。

## 自架監控服務（V3，選用）

希望用電腦或手機管理多條航線，可依[部署指南](docs/deploy.md)選擇 Docker Compose 或 systemd。先設定管理密碼，再啟動網站和一個背景服務。預設僅開放本機，查價使用獲准匯出的離線資料。從舊版轉移前請先閱讀[資料流與遷移順序](docs/architecture.md)。

### 本機 Python 安裝

既有單次及排程 CLI 沿用下方安裝方式。V3 採獨立的 Linux、Python 3.12 環境，使用本機磁碟上的 SQLite 與 WAL。請勿放在 NFS 或多主機共用目錄。以下命令僅適用首次安裝及建立空資料庫。既有部署請依[安全遷移步驟](docs/maintenance.md)先停 Web 與 Worker、備份、演練還原並在副本測試升級。請同步升級兩者，先核對[收件設定變更](docs/alerts.md#收件設定變更)，舊版未綁定的排隊通知不會補送。

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock.txt -r requirements-v3.lock.txt
python -m backend.maintenance migrate monitor-data/monitor.sqlite3
```

要從瀏覽器操作，請依[繁中 WebUI](docs/web.md)建置介面、設定管理密碼，再啟動 [API](docs/api.md) 和獨立 Worker。

V3 通知管道須在 WebUI 設定，管理命令的 `test-channel` 會排入實際投遞。完成初始化後，使用 [Worker 與 CLI](docs/worker.md) 管理任務，並參閱[價格規則與通知](docs/alerts.md)。V3 預設只讀離線日曆。啟用明細前，請先確認取得服務方許可並依[共用請求上限](docs/detail.md)讓所有程序使用同一份帳本與鎖檔。

[任務、佇列與觀測資料](docs/store.md)按來源保存所有有效觀測，包括高於門檻的票價。資料庫中的 TWD 金額為新台幣百分之一元整數。查詢日曆會依任務目前航線和來源分開列出最近一次查詢狀態及完整資料的歷史低價。失敗與缺漏不填零，也不以舊價格冒充現價。日曆模式只讀取[獲准匯出的雙月資料](docs/calendar.md)，不連線推測未公開的日曆端點。

開發環境另安裝 `python -m pip install --require-hashes -r requirements-dev.lock.txt -r requirements-v3-test.lock.txt`，以 `python -m pytest v3_tests -q` 驗證 V3。本機預設 `python -m pytest` 保留 CLI 測試集，CI 會分別執行兩組。重新產生 V3 依賴鎖的命令位於 `requirements-v3.lock.txt` 開頭，更新後須在乾淨環境以 `python scripts/check_lock.py --manifest requirements-v3.txt --lock requirements-v3.lock.txt` 驗證。

## 🚀 主要功能

- **自動監控**：支援設定日期範圍與起降城市，自動抓取票價（直營 + 聯營兩種來源合併取價）
- **多管道通知**：LINE Messaging API、Telegram（選配）、Gmail — 各管道獨立運作，單一失敗不影響其他
- **智慧去重（航線範圍鍵 + 分批送達）**：去重鍵為 `FROM->TO|日期`，改航線後舊通知不抑制新航線；通知除單筆航班本身即超限而整批視為未送達（不送出、不標記；計入 `undelivered_items`，任一批未送達即 exit 4）外，每批 <=20 筆且訊息 <=3800 字，只把已送達的批次寫入去重狀態 — 只有新日期或價格再跌才通知（3800 為批次政策上限；adapter 另有各管道傳輸上限與截斷，見「通知與告警路徑」）
- **自動化排程**：內建排程器，預設間隔可透過 `SCHEDULE_INTERVAL_MINUTES` 調整
- **全掛警報**：所有查詢都失敗時會發出通知（6 小時冷卻）；不會靜默停擺的前提是相關路徑上至少有一個已設定且可達的通知管道（見後文「通知與告警路徑」）
- **涵蓋統計與部分失敗告警**：每日依各資源結果分類為成功／部分失敗／失敗／未完成，本輪結束時在 stdout 摘要呈現四類天數；連續部分失敗達 3 輪（`PARTIAL_FAILURE_ALERT_STREAK_THRESHOLD=3`）且 6 小時冷卻到期時發出部分失敗告警，告警本身不改結束碼
- **日誌輸出**：每日票價紀錄寫入 stdout（排程模式下同時寫入 `schedule_log.log`：1,000,000 bytes 輪替，保留主檔 + 5 個備份，即 `.1`–`.5`）

## 🛠️ 快速開始

建議使用 Linux 或 WSL 與 Python 3.10–3.15。初次使用請先單次查詢，確認結果後再開啟排程。

### 1. 環境準備
```bash
# 請先下載／解壓原始碼，並在專案根目錄執行以下指令
python3 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements.lock.txt
```
> 上述指令假設 Unix shell（`source .venv/bin/activate`、`cp`）；Windows venv 啟用方式為 `.venv\Scripts\activate`。Windows 無 `fcntl`：fcntl 不可用時鎖退化為 no-op（鎖檔與 fd 仍建立），原子 replace 仍防 torn write，但跨行程 read-modify-write 互斥與跨行程 singleton 保證失效（排程器同行程守門仍在，見下方排程器生命週期），建議使用 Linux 或 WSL。原生 Windows 的 `st_mode` 慣例（通常帶 group/other 讀寫位）亦使 `config.py` 權限檢查恆阻斷通知（`chmod 600` 無效），請使用 WSL/Linux；WSL 下也請將 `config.py` 放在支援 POSIX 權限位元的檔案系統（非 DrvFs/NTFS 掛載權限語意例外情境）。

### 2. 建立設定檔

建議使用 [config.json.example](config.json.example) 和[單航線設定指南](docs/cli-settings.md)。程式優先讀取同目錄的 `config.json`。舊版 `config.py` 可離線轉換。下文以 Python 格式表示的通知欄位，在 JSON 中請保留相同鍵名並使用雙引號。

首次使用可在專案根目錄執行下列指令，再用文字編輯器填入未來日期、航線和門檻。預設範例是台北到大阪，票價上限為新台幣 4,500 元。日期留空不會執行查詢。

```bash
(umask 077 && set -C && cat config.json.example > config.json)
```

#### 相容舊版 Python 設定

若需執行既有的 Python 設定，請先確認沒有 JSON，並只使用可信的本機檔案。以下僅供舊格式安裝。

```bash
cp config.py.template config.py
chmod 600 config.py
```
先執行 `chmod 600 config.py` 再填入 token：`config.py` 含有 LINE／Telegram／Gmail 憑證，而複製預設可能讓檔案對同機其他使用者可讀；權限過寬（含 group/other 權限）時啟動會在 stderr 印出警告提醒 `chmod 600`，且未開始的通知發送會被阻斷（fail-closed，查詢照常執行；`chmod 600` 後才恢復發送）。`chmod 600` 只會修復後續檔案權限，**不代表先前已可能外洩的憑證重新安全**；若曾以過寬權限存放，請輪換可能外洩的 token/密碼，並檢查本機備份/快取/殼層歷史的權限。原生 Windows 的 `st_mode` 慣例使此權限檢查恆阻斷通知，`chmod 600` 在原生 Windows 無效（無法改成 POSIX 權限位元），請在 WSL/Linux 下執行。然後編輯 `config.py`，至少填入 `START_DATE` / `END_DATE`（`END_DATE` 已過期會拒絕執行；`START_DATE` 過去會警告並自動裁切至今天；範本預設日期未設定，請自行填入有效的未來日期）與 `TARGET_PRICE`，以及你要啟用的通知管道（見下文設定各管道）。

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

排程器生命週期：
- 若冷卻狀態連續兩次寫入失敗，排程器會停止此行程的後續查詢。此保護不跨重啟，請先檢查資料目錄、權限與服務端冷卻期限再手動啟動。
- 啟動後**第一次抓取立即執行**，不需等第一個間隔。
- `SCHEDULE_INTERVAL_MINUTES` 與單次逾時推導涉及的日期範圍／資源類型／延遲等值：啟動 CLI 時先讀一次作為初始值，之後**不需重啟即熱生效**——排程間隔由主迴圈每輪以 `get_config()` 快照檢查，變更即先以新間隔註冊新排程、成功後再取消舊排程（新間隔自重排時刻起算，下次執行為重排時刻 + 新間隔，不立即執行；快照取得失敗或間隔值非法（含 bool、超大間隔預驗證 Overflow）時維持目前有效間隔、不重排，警告依原因（快照失敗／值非法）各別抑制、原因變更重新警告，同原因警告直至pending清理成功且取得合法間隔後才重置；取消舊排程失敗而 rollback 新排程亦失敗時，新排程登記 pending；每輪先清理 pending（與快照是否合法分離），清理成功後若新間隔仍不同才註冊新 job，同間隔僅清理，清理失敗期間仍僅 dispatch 已 commit 的舊 job，pending 本身永不執行）；單次逾時於每次 job 執行前以最新快照重算並傳入本次執行，執行中變更不追溯，快照失敗或推導 fallback（日期無法解析、屬性存取例外等）時沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新，含合法算出 600，fallback 600 不污染 last-good）並警告。逾時／間隔相關環境變數（`EZTRAVEL_ALLOW_LONG_RANGE`、`EZTRAVEL_ALLOW_SHORT_DELAY`、`EZTRAVEL_ALLOW_SHORT_INTERVAL`）仍於每次推導／驗證時讀取（間隔地板預設 5 分鐘、延遲地板預設 0.3 秒，各僅該 env 精確 `'1'` 時放寬為 1 分鐘／0 秒）。`job` 執行期間主迴圈阻塞於子行程，間隔變更於該次 `job` 結束後下一輪才偵測生效。成功重排時舊排程恰於當輪到期，該次到期執行不補跑，下次為重排時刻＋新間隔。
- 排程器是 singleton：在 Unix/fcntl 平台且 `SCHEDULER_STATE_PATH` 相同時，第二個排程器實例會立即退出（狀態鎖），不會重複排程。此排程器 singleton 鎖與 scraper 單次執行的執行鎖是兩把不同的鎖（前者限同一狀態路徑的排程器行程、後者限同一時間僅一次爬取），不互相取代；fcntl 不可用時僅跨行程 flock 失效，同行程排程器守門仍在。釋放語意亦不同：排程器採 owner-only 靜默釋放（token/fd 不符即 no-op、不 log），scraper 執行鎖釋放失敗則印警告且不遮蔽原例外或回傳值。同行程嵌入時，main 期間在共用 registry 快照後新增的 job 會於 main 退出時被摘除；嵌入者請於退出後重註冊或使用自有 registry。
- 設定檔生命週期（熱重載）：排程器於主迴圈每輪輪詢、每次 `job` 前推導逾時、發失敗通知及脫敏時若偵測到 `config.py` 檔案變更（檔案鍵 dev/ino/size/mtime_ns/ctime_ns），會重新載入憑證與遮蔽清單（credentials + sanitize hot-reload），建議在兩次 job 之間輪替 token；`scraper.py` 的票價門檻 `TARGET_PRICE` 在每輪開始時固定，執行中途輪替憑證不會改變該次門檻。排程間隔會即時重排：主迴圈每輪以快照檢查 `SCHEDULE_INTERVAL_MINUTES`，變更即先以新間隔註冊新 job、成功後再取消舊 job，新間隔自重排時刻起算（下次執行 = 重排時刻 + 新間隔，不立即執行，以避免縮短間隔時與上次執行背靠背觸發限流；快照失敗或間隔值非法（含 bool、超大間隔預驗證 Overflow）則維持目前有效間隔不重排，警告依原因（快照失敗／值非法）各別抑制、原因變更重新警告，同原因警告直至pending清理成功且取得合法間隔後才重置；取消舊 job 失敗而 rollback 新 job 亦失敗時，新 job 登記 pending；每輪先清理 pending（與快照是否合法分離），清理成功後若新間隔仍不同才註冊新 job，同間隔僅清理，清理失敗期間仍僅 dispatch 已 commit 的舊 job，pending 本身永不執行）；單次逾時於每次 job 執行前以快照重算並固定於該次執行（執行中變更不追溯至執行中 job），快照失敗或推導 fallback（日期無法解析、屬性存取例外等）沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新，含合法算出 600，fallback 600 不污染 last-good）並警告。已載入後刪除／不可讀的 `config.py` 會停止對外通知（fail-closed，log 仍保留；脫敏則退回最後可用模組精確遮蔽）；`config.py` 權限過寬（mode & 0o077）時亦 fail-closed 阻斷未開始的發送（含發送前再驗證），每次通知呼叫至多印一次阻斷警告（多批次便宜機票可能每批各一次）；已在途/已送達的發送無法撤回，已送達管道不回滾（查詢照常，`chmod 600` 後恢復）；config 頂層 `sys.exit` 載入期間視同載入失敗回 None、不終止行程（KeyboardInterrupt 除外）；重載直接讀取 source 快照執行（行程內 reload 不受 bytecode cache 影響；啟動時 plain import 仍可能命中同整數秒的舊 `.pyc`，輪替後請留意啟動時機；同秒同 size 但 mtime_ns 變更、或僅偽造 mtime_ns 回原值（ctime_ns 必變）亦可載入新內容），且僅接受一般 `.py` 檔案（<=1MiB）。`config.py` 等同可執行程式：須與腳本同屬受信任 owner、目錄私有；編輯後閒置時約 1 秒內於排程器行程執行頂層程式碼，不應授予不受信任帳號寫入。檔案鍵欄位全同的內容變更無法被偵測，此為已知殘餘限制。

`scraper.py` 執行結束碼（`run_schedule.py` 鏡像同一組常數）：

| code | 意義 |
|---|---|
| 0 | 正常完成（無便宜票或已通知）；含未達門檻的部分失敗輪，部分失敗告警本身不改此碼 |
| 1 | 設定錯誤：`config.json` 或 `config.py` 無法載入、日期格式錯誤、範圍／單輪請求預算拒絕（在查詢前以此碼結束；跨輪累計的每日滾動預算拒絕改以 exit 7，見下表 7 與「每日請求預算」段） |
| 2 | 全部查詢失敗，告警已送達（或冷卻期內、先前已送達而略過）；排程器視為已通知，不重複發送 |
| 3 | 全部查詢失敗，告警未能送出（所有已設定管道皆失敗，或時間取得例外時略過告警，本次不寫冷卻，下次再試） |
| 4 | 便宜機票任一批未送達（`undelivered_items`＝送出失敗批件數＋超限跳過件數，>0 且無更高優先序 2/3 時），或已送達但任一批去重狀態寫入失敗（該批未落盤，下次執行再試；已送達批次仍標記，失敗批下次執行重發；通知送達統計行另加「已送達但去重寫入失敗 N 件」一段） |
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

限流行為：遇 401/403/429/503 時立即停止本輪後續查詢，已取得的便宜機票仍照常通知並標記去重；停止日當日無價計「未完成」（不計成功；含限流停止後未走訪的其餘日期）、有價計「部分失敗」（exit 7；全部查詢失敗時仍為 exit 2/3，便宜機票任一批未送達時仍為 exit 4）。ezTravel查詢採串流方式先處理標頭：收到401/403/429/503時不讀取body即停輪並關閉連線、落盤冷卻；非停輪回應才按需讀取內容。`Retry-After` 原始標頭在 HTTP 邊界以單次取樣時間純解析，解析結果只以有界診斷顯示（HTTP 狀態、是否有標頭、套用秒數、是否夾限或無法驗證，`片段: ***`），原始標頭與回應 body 原文一律不顯示、不進例外訊息/stdout/通知，生產查詢/落盤路徑永不以顯示字串重解析（例外：舊手建 shim 在全部已驗證欄位未提供且顯示值 <50 字時才由顯示值推導，生產路徑不觸及該路徑；舊手建路徑的顯示參數若含以空白/tab/LF 切分的已知機密，不再刪空白重組遮蔽，屬既有 sanitize 取捨，生產路徑不傳原文、不依賴此）：支援 delta-seconds 與 HTTP-date（`parsedate` 解析較寬容，結果仍受夾限/預設約束），HTTP-date 保留絕對 `deadline` epoch。缺失、無效、負數或去除首尾空白後超過 256 字元的非數字標頭預設等待 300 秒。合法的零秒與過去日期不另加等待。冷卻以 `rate_limit_until` 和 `rate_limit_issued_at` 兩個 epoch 秒數寫入狀態檔，無須持鎖等待。舊版配對仍以 3600 秒為上限，伺服器要求更久時以 `rate_limit_extended` 標記延長的配對，最長支援 365 天。遇到 HTTP 401/403、無法取得冷卻起算時間或有效等待時間超過 365 天，會把停用原因寫入 `request_blocked`。後續每輪在查詢前以 exit 7 停止。先停掉所有排程與爬蟲，確認服務方允許且等待期已過，備份私有狀態檔後只移除該鍵，保留其他冷卻與去重資料。停用狀態若補寫一次後仍失敗，下輪可能再次查詢，請立即停機並修復寫入問題。開輪讀取狀態檔遇到權限或磁碟錯誤而無法驗證冷卻時也會停止查詢，與停用期間同樣回傳 exit 7 及 `rate_limit_cooldown`。鎖內重讀遇到 I/O 錯誤時保留原檔，首次執行缺檔可正常初始化。持有執行鎖期間若查詢後重讀失敗，通知仍依開輪快照判斷，請勿在線修改狀態檔，否則可能重複通知。

壁鐘回撥到冷卻起算時間之前時，CLI 以 exit 7 暫停。既有狀態檔無法讀取、格式損壞、鍵名重複、冷卻欄位互相矛盾，或舊版只有截止時間且剩餘超過一小時時，都會保留原檔並停止查詢。請停掉排程，核對系統時間、備份與服務端限制後再修復。狀態檔首次不存在時可正常初始化。

每日請求預算（#6／D3，`request_ledger.py`，常數 `DAILY_REQUEST_BUDGET=800`，`scraper.py` 鏡像同一常數）：自然日窗口以 `time.localtime` 的本地日期為準（不用 UTC；手動執行與排程子行程共用帳本時須在相同時區 `TZ` 下執行），每日上限 800 次實際嘗試，與既有單輪預檢（62／400 天、單輪 800 次、rc1）疊加而不取代——單輪次數本身超過 800 仍先以 rc1 拒絕。每一次實際查詢嘗試發出前，皆在帳本鎖內呼叫 `record_attempt(..., budget=DAILY_REQUEST_BUDGET)` 原子閘門記帳 +1（一般失敗與限流停止那次亦計入；僅 `query_one_resource` 實際呼叫點計數，通知等其他 HTTP 不計）：若開輪預檢至查詢之間發生跨午夜／時鐘變動或進入已滿之回撥日，鎖內發現 `used + 1 > budget` 會立即拋出 `BudgetExhausted` 且**不寫入、不計入該次嘗試**、潔淨停止後續查詢——尚未嘗試任何查詢（`attempted == 0`）直接 rc7 零查詢結束，已發部分查詢時則保留已取得便宜機票並照常通知、維持 `2/3/4 > 7 > 8` 優先序、在全掛／部分失敗告警與摘要中將 mid-round `daily_budget_exhausted` 與 `ledger_record_failed` 分開歸因，並輸出 `EZTRAVEL_STOP_REASON=daily_budget_exhausted`。開輪順序固定為：取鎖 5/6 > 日期驗證錯誤 1（含單輪預檢）> Retry-After 冷卻中 7（`EZTRAVEL_STOP_REASON=rate_limit_cooldown`）> 無可驗證歷史之時鐘回撥 7（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`）或帳本讀取 fail-closed 7（`EZTRAVEL_STOP_REASON=ledger_read_failed`）> 每日預算 7（`EZTRAVEL_STOP_REASON=daily_budget_exhausted`）；預檢以「今日已用 + 本輪計劃總次數（天數 × 資源數）> 800」整輪拒絕（exit 7、零額外查詢、零通知，`run_schedule.py` **僅對** `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 以 `INFO` 記錄，不發失敗通知亦不消耗告警冷卻）。帳本獨立持久化於與 `.scraper_state.json` 同目錄的 `.request_ledger.json`（schema `version` 維持 `1`，含 `version`/`date_local`/`used`/`updated_at` 與選填 `history` dict `{"YYYY-MM-DD": <int>}`——寫入時至多保留最近 7 個日期、讀取時至多容許 16 筆且驗證 `key < date_local` 與 `0..MAX_LEDGER_USED`；缺失 `history` 與舊版帳本完全相容，顯式 `null` 或不合法條目視同損壞；**僅 POSIX 保證 0600**、原生 Windows 權限由父目錄 ACL 決定；經 `state_util.state_lock` 鎖內累計 + 原子寫入），手動執行與排程子行程共用同一檔；跨日（即本地日期超過／大於 `date_local` 的帳本日期次日）將舊 `date_local`/`used` 推入 `history` 並自動重置新日歸 0；CLI 預算不足提示已明確指示手動重置須**先停止所有執行中的排程器與 scraper 實例**後刪除 `.request_ledger.json`（並**保留 `.lock`／`.run.lock` 鎖檔完整勿刪**；刪 `.scraper_state.json` 不影響帳本）。錯誤處理區分：缺檔（首次執行）視同 0 不警告；已確認損壞／未知 schema（JSON 損壞、欄位型別／範圍／`history` 不符、`used`＞1,000,000 寬鬆上限、以及 `_read_raw` 以 `O_NOFOLLOW`/`O_NONBLOCK` 搭配 `os.lstat` **確認檔案型別**後始自癒：symlink errno 僅於 `stat.S_ISLNK` 確認為符號連結時自癒、`ENXIO`/`EOPNOTSUPP` 僅於 `not S_ISREG and not S_ISDIR` 確認為 FIFO／socket／裝置等非一般非目錄檔時自癒，加上 fstat 驗得之非一般檔／＞64KiB 巨檔；寫入端採原子 replace 換名斷開 symlink 不動目標檔）視同當日 0 並警告至 stderr、下次記帳自癒覆寫（取捨：損壞期間已用次數遺失，換取不因單檔損壞永久停擺；此為本機禮貌性節流而非安全邊界）；**未確認檔案型別之 `OSError`／`os.lstat` 失敗與暫態／OS／權限／目錄／無效路徑錯誤**（`PermissionError`、`EIO`、`EMFILE`、`IsADirectoryError`，或空字串／含 NUL／指向目錄名或尾端分隔符等無效路徑）則絕不視同 0 亦不覆寫原帳本，讀取與記帳皆上拋並採 fail-closed（`ledger_read_failed`／`ledger_record_failed`、rc=7、零查詢或停止後續查詢）。本機時鐘回撥（`today < date_local`）分兩路處理：**可驗證回撥**（`today` 存在於 `history` 中）印警告至 stderr、以 `history[today]` 作為該日 effective used，且 `record_attempt` 僅更新 `history[today]` 並維持磁碟 `date_local`／`used` 單調不倒退（`history` 寫回後仍至多 7 筆）；**無可驗證用量的回撥**（`today` 不在 `history` 中，含無 `history` 舊帳本或已被淘汰之更早日期）印診斷警告並拋出 `UnverifiableClockRollbackError` **fail-closed 拒絕執行且不寫入帳本（不重發幽靈額度）**，`scraper.py` 輸出 `EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、觸發 `run_schedule.py` 失敗告警，須修正系統時鐘或停機刪除帳本（保留 `.lock`／`.run.lock`）後恢復。記帳寫入失敗採 fail-closed：不發出該次查詢並停輪（`EZTRAVEL_STOP_REASON=ledger_record_failed`，exit 7 語意，仍服從 2/3/4 > 7 > 8 優先序；尚未發出任何查詢時直接 rc7、不走全掛告警；已發部分查詢且後續觸發全掛或部分失敗告警時，告警內文附本地請求帳本寫入失敗之停止歸因，不外洩檔案路徑或例外細節），理由是帳本不可寫時 fail-open 續行可能無上限超額查詢；記帳僅本機同目錄寫入，flock 等待的極端情形由排程器子行程逾時兜底終止。`stderr` 的 `EZTRAVEL_STOP_REASON=<token>` 另有 `rate_limited_stop` 對應 401/403/429/503 限流停輪；`run_schedule.py` 僅對 `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不觸發失敗通知亦不消耗告警冷卻；其餘 5 個 token（`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`）及未帶／無效標記之 rc=7 仍觸發失敗通知。預檢不持鎖（TOCTOU 與平台鎖前提）：跨行程序列化記帳（不遺失更新）僅在具可靠互斥鎖之環境成立（Unix 具 `fcntl` 之 flock）；官方 `main`／`run_scraper` 路徑由 singleton 執行鎖緩解（同時僅一輪）。生產路徑 `scraper` 每次查詢前以 `record_attempt(..., budget=DAILY_REQUEST_BUDGET)` 在同一帳本鎖內原子閘門記帳（超限不寫入、不計次），因此在具 `fcntl` 且使用該閘門的路徑下同帳本同日本輪實際嘗試總量不會超過 budget；「K 行程合計接近 K×800 次」僅是各行程使用未傳 `budget` 的舊式呼叫、且各自通過未鎖預檢時的近似；停用 singleton 本身不會突破具 `fcntl` 時的閘門。無 `fcntl` 之平台（如原生 Windows）singleton 鎖與 `state_util.state_lock` **兩者皆退化為 no-op**（單一執行者前提；多行程並發時即使使用閘門也可能超過 budget，且 K×800 不是可靠上界；原子 replace 僅防半成品撕裂寫入 torn write，**無法防止**並發讀-改-寫的更新遺失 lost updates，亦無法保證準確計數）。同使用者其他行程或惡意 `config.py`（import 即執行頂層程式）可刪改帳本重置預算，本帳本非防惡意程式邊界。

## 🔧 設定檔說明（`config.py`）

`config.py` 已加入 `.gitignore`（未追蹤狀態下 `git add .` 預設不會納入；但 gitignore 不是強制防護，已追蹤或 `git add -f` 仍可提交，也不是 secret scanning 的保證）。`config.py.template` 是範本，內容可直接複製。

| 鍵 | 說明 | 格式 |
|---|---|---|
| `START_DATE` / `END_DATE` | 監控日期範圍 | `YYYY-MM-DD`；`END_DATE` 整體為過去會拒絕執行；`START_DATE` 過去則裁切至今天、不查詢過去日期；裁切後的查詢範圍上限 62 天（超過需設環境變數 `EZTRAVEL_ALLOW_LONG_RANGE=1`，且即使放行仍硬上限 400 天），總請求數（天數 × 資源數）另有 800 次單輪上限，超過拒絕執行（rc1）；跨輪累計的每日滾動預算另計 800 次／自然日（`time.localtime` 本地日期，超限整輪 rc7，見「每日請求預算」段） |
| `TARGET_PRICE` | 票價門檻（價格不高於（≤）門檻才通知；數值、純數字（含千分位）字串、僅接受開頭單一 ASCII NT$/NT/TWD/裸 $ 前綴標記者，或條目缺 currency/currencyCode 鍵、鍵值 None/正規化後為空（純空白或控制/格式字元），依暫定 TWD 假設以 NT$ 比價；價格字串（含全形/控制字元切斷形，NFKC 正規化後判定）含明確外幣標記（USD/US$/JPY/EUR/GBP/HKD/HK$/CNY/RMB/SGD/AUD/KRW 與 ¥€£￥₹₩₽ 等），或幣別欄位存在且非空、無法辨認為 TWD 同義形（TWD/NTD/NT$/NT/TWD$/NTD$ 含全形/空白/控制字元正規化變體；含未知代碼、數字碼、非字串值、裸 $ 值）者跳過不比價——裸 $ 字串接受、幣別欄位裸 $ 值跳過；僅檢查條目上精確鍵名 currency/currencyCode（其他鍵名變體與 routing 層幣別不檢查，屬殘餘風險）；幣別／含稅／艙等未經 API 證實，通知每批內含聲明、CLI 完成查詢迴圈後每輪印一次聲明，價格以訂票頁為準；同一來源若同時有可比較與無法比較價格，仍成功回傳最低可比較價，並以僅含筆數、不含原始 API 價格的警告標示解析失敗或非正數項目） | 數字，如 `4000`；`<=0` 或 bool 只警告，門檻幾乎永遠不會觸發 |
| `FROM_CITY` / `TO_CITY` | 起降城市 IATA 代碼 | 字串 trim 後須先為 ASCII，再轉大寫並符合 3–4 碼 ASCII 英文字母，如 `SPK`、`TYO`、`TPE`；缺欄位、`None`、空字串或純空白字串分別套用預設 `SPK` / `TPE`；其他明確值必須是字串 |
| `SCHEDULE_INTERVAL_MINUTES` | 排程間隔（分鐘，僅排程器使用） | 預設 `60`，實際下限 5（0 或負值等低於地板值夾限為 5 分鐘，僅 `EZTRAVEL_ALLOW_SHORT_INTERVAL=1` 時下限 1；非錯誤）；執行中修改後主迴圈每輪以快照偵測並即時重排（新間隔自重排時刻起算、不立即執行，快照失敗或間隔值非法維持原間隔）；**不建議低於 60**（ezTravel 會擋頻繁請求） |
| `LINE_CHANNEL_ACCESS_TOKEN` | LINE Messaging API 長效 Channel Access Token | `LINE Developers` 發行，約 170 碼；須與 `LINE_USER_ID` 同時設定才啟用；token 含空白/控制字元或非 ASCII 時，警告並略過 LINE 管道 |
| `LINE_USER_ID` | LINE User ID | 通常 `U` + 32 碼小寫 hex；`C`/`R` 開頭的群組/房間 ID 亦接受；格式不符只警告、仍嘗試送出 |
| `GMAIL_USER` / `GMAIL_PASSWORD` / `TO_EMAIL` | Gmail 寄件帳號 / App Password / 收件人 | 三者缺一即不啟用 Email；見 Email 設定 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Telegram bot（**選配**） | 留空即停用；兩者必須同時設定；token 須為 `數字:secret` 形狀（如 `123456789:AAxxxx...`），不符會警告並略過 |
| `RESOURCE_TYPES` | 訂票來源（進階） | 預設 `['Ct', 'EzTravel']`（直營+聯營都查才不會漏價）；白名單僅 `Ct`、`EzTravel`（精確字串），格式合法但白名單外項目 → exit 1 並印出不合法項目名稱、零查詢；空清單或過濾後無合法項目則退回預設（維持既有行為） |
| `REQUEST_DELAY_SECONDS` | API 請求間隔秒數（進階） | 預設 `0.7`，夾限 0.3–60（僅 `EZTRAVEL_ALLOW_SHORT_DELAY=1` 時下限 0）；非法值退回 `0.7` |

匯入 `scraper` 或 `run_schedule` 不會載入使用者設定、建立日誌或結束行程。`scraper.main()` 與 `run_scraper()` 在每輪開始時呼叫 `load_cli_settings()` 取得不可變的查詢設定快照。`run_schedule.main()` 則在啟動時呼叫 `initialize_cli()` 讀取設定並初始化日誌。

設定值 fallback（`scraper.py` 於載入設定時處理）：
- `RESOURCE_TYPES`：非清單/空清單、或元素非法（非字串、空白、非英文字母、重複）時，先過濾非法與重複元素；過濾後為空則退回預設 `['Ct', 'EzTravel']`。清洗後再驗白名單：僅允許 `Ct`、`EzTravel` 精確字串（strip 後比對），含任何格式合法但白名單外項目 → 設定錯誤 exit 1（印出不合法項目名稱本身），零查詢；空清單維持既有退回預設行為、不 exit。
- `REQUEST_DELAY_SECONDS`：非法/非有限值退回 `0.7`；低於下限夾至 `0.3`（含負值、`0`、`0.1`，除非環境變數 `EZTRAVEL_ALLOW_SHORT_DELAY=1` 精確值 `'1'` 時維持原下限 `0`，此時負值改為 `0`）；超過 `60` 夾限為 `60`。排程器逾時推導鏡像同一地板語意。
- `FROM_CITY` / `TO_CITY`：缺欄位、明確 `None`、空字串或純空白字串套用各自預設 `SPK` / `TPE`；其他明確值必須是字串，不會以 `str()` 轉型（例如 bool、數字、清單等非字串值為設定錯誤）。字串先 strip，確認修剪後內容為 ASCII 才轉大寫，並須符合 3–4 碼 ASCII 大寫英文字母城市碼；型別或格式錯誤均 exit 1 並拒絕執行、零查詢，錯誤訊息有界且不輸出非字串原值（比照 `RESOURCE_TYPES` 白名單的 fail-closed；不合法值會流入 Referer 標頭／訂票連結／通知航線，故不再 warn-continue）。
- `TARGET_PRICE`：`<=0` 或 bool 只警告（不改值、不退出），門檻幾乎永遠不會觸發；金額不高於（≤）門檻才會通知。票價在輸出與通知中以 `NT$` 呈現：價格為數值、純數字（含千分位）字串、僅含 ASCII NT$/NT/TWD/裸 $ 標記者，或條目缺少 currency/currencyCode 鍵、鍵值為 None/正規化後為空（純空白或控制/格式字元）者，依暫定 TWD 假設以 NT$ 比價。價格字串（含全形/控制字元切斷形，NFKC 正規化後判定）含明確外幣標記（USD/US$/JPY/EUR/GBP/HKD/HK$/CNY/RMB/SGD/AUD/KRW 與 ¥€£￥₹₩₽ 等）者，或幣別欄位存在且非空、無法辨認為 TWD 同義形（TWD/NTD/NT$/NT/TWD$/NTD$ 含全形/空白/控制字元正規化變體；含未知代碼、數字碼、非字串值、裸 $ 值）者，跳過不比價（裸 $：價格字串接受、幣別欄位值跳過，兩者不同）。目前僅檢查條目上精確鍵名 currency/currencyCode（其他鍵名變體與 routing 層幣別不檢查，屬殘餘風險）。CHF、CA$ 未列入 marker 清單：價格字串靠嚴格數字文法拒絕，幣別欄位則因非 TWD 同義形跳過。幣別／含稅／艙等未經 API 證實，通知每批內含聲明、CLI 完成查詢迴圈後每輪印一次聲明，價格以訂票頁為準。另：價格/幣別字串長度上限 128（超長價格回不可解析、超長幣別欄位跳過）；NT/TWD/$ 標記僅剔除字串開頭單一錨定前綴，標記插入數字中間、重複或後綴出現時由嚴格數字文法拒絕回不可解析，不再被拼接為另一金額。
- `SCHEDULE_INTERVAL_MINUTES`：僅 `run_schedule.py` 使用，實際下限為 5 分鐘（0 或負值等低於地板值夾限為 5 分鐘，非錯誤；除非環境變數 `EZTRAVEL_ALLOW_SHORT_INTERVAL=1` 精確值 `'1'`，此時下限為 1 分鐘）；啟動先讀一次作為初始值，執行中變更由主迴圈每輪快照檢查後，先以新間隔註冊新 job、成功後再取消舊 job（自重排時刻起算），快照失敗或間隔值非法維持目前有效間隔。

管道啟用語意：LINE 須同時設定 token 與 user ID；Gmail 須同時設定帳號、App Password 與收件人（三者）；Telegram 須同時設定 token 與 chat ID。佔位符判定為值先 `str()`＋strip 後比對開頭：`LINE_CHANNEL_ACCESS_TOKEN`／`LINE_USER_ID` 與 `TELEGRAM_BOT_TOKEN`／`TELEGRAM_CHAT_ID` 為 `YOUR_`；`GMAIL_USER`／`GMAIL_PASSWORD` 為 `YOUR_`，`TO_EMAIL` 收件地址為 `RECEIVER_`。LINE／Telegram 任一欄位仍保留 `YOUR_`、或 `GMAIL_USER`／`GMAIL_PASSWORD` 任一仍保留 `YOUR_`，即視為未設定而略過該管道；`TO_EMAIL` 例外採逐地址判定：清單中每個 `RECEIVER_` 地址逐一略過，僅當全部地址皆為佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）時才視為未設定而略過 Email，無任何可解析地址（如 `,`）則於發送時視為失敗（混合清單、全部佔位符等細節見「通知與告警路徑」）。

## 🔔 通知與告警路徑

| 路徑 | 觸發時機 | 使用管道 |
|---|---|---|
| 爬蟲內通知（`scraper.py`） | 便宜機票（價格不高於（≤）門檻）、「全部查詢失敗」警報與「部分查詢失敗持續」警報（連續部分失敗達 3 輪且冷卻到期） | 所有已設定的 LINE／Email／Telegram |
| 排程器程序失敗通知（`run_schedule.py`） | 子程序非零結束（rc=2 全掛告警已處理、rc=5 已在執行跳過、rc=7 且 `stderr` 含 `EZTRAVEL_STOP_REASON=daily_budget_exhausted` 或 `EZTRAVEL_STOP_REASON=partial_failure_alert_delivered` 除外）、逾時或系統錯誤 | 所有已設定的 LINE／Email／Telegram（共用 `notification_util.py`；Email 主旨為失敗通知專用） |

- **共用通知 adapter**：`notification_util.py` 是 LINE → Email → Telegram 的唯一發送實作，`scraper.send_notification_text_detailed`（回傳 `NotificationResult`，參數與 bool 版相同、印出行為與舊版逐字相同故呼叫端勿再重印 `result.messages`）為爬蟲路徑的單一實作入口，`scraper.send_notification_text` 僅委派它並回傳 `.any_sent`（相容 bool 包裝），`run_schedule.notify_failure` 則直接呼叫 adapter 並以結構化結果（`any_sent`／`config_unavailable`）決定冷卻；log 透過獨立 `event_sink` 記固定 adapter channel／outcome 事件，不記 `provider_error_types`，三者都經同一 adapter；排程器失敗通知亦含 Email，只設定 Email 的使用者同樣會收到。
- **回傳語意**：`NotificationResult` 的 `line`／`email`／`telegram` 各為 `sent`／`failed`／`disabled`，`any_sent` 由三者即時推導；`config_unavailable` 表示首查即無法取得設定；`stopped_early` 表示發送中途 config 失效或 send gate 阻擋而停止後續管道，此時剩餘管道維持 `disabled`（未嘗試，不是失敗）。config 於首查即不可用時 `config_unavailable` 為真、`stopped_early` 恆為 False（`send_notification` 直接返回，不進入任何管道）。`http_statuses` 另記錄管道實際收到的 HTTP 狀態碼（僅 LINE／Telegram 確實取得回應、且狀態碼通過 plain `int` 型別驗證時才有項目；非 plain int 直接判該管道失敗且不記錄，Email 永不記錄）。若 `scraper.send_notification_text_detailed` 無法取得有效 adapter 結果（adapter 拋例外或回傳無效值），回傳結果的 `adapter_error_type` 為經 `one_line` 攤平／有界的 Python 例外類別名（無效 adapter 回傳時亦可能為回傳值的任意型別名；未脫敏，應視為不可信）、`delivery_unknown=True`，代表無法確認是否送達；管道可維持 `disabled`，但此 metadata 可與真正未設定（`adapter_error_type=None`、`delivery_unknown=False`）區分，且兩欄都包含於 `to_dict()`。取得有效結果後若 stdout 訊息呈現失敗，仍回傳原結果，不改變其送達狀態。
- **權限與版本閘門（#19）**：權限／版本檢查住在 `cfg_provider` 內，adapter 首查與每管道前各重驗一次；`send_gate` 另在不可逆送出點前（HTTP POST、SMTP login／send）再驗一次。被阻擋的發送不寫入冷卻，除非先前已有管道送達（已送達管道不回滾；去重／冷卻僅在至少一個管道送達時寫入）。#19 閘門阻擋時（首查或發送中途）：只顯示準確的 `chmod`／版本阻斷警告，adapter 的兩句通用訊息（「通知設定無法使用…」「通知設定已失效…」）皆抑制（抑制以準確警告成功印出為前提；印出本身失敗時，通用訊息仍作後備顯示），避免誤導為設定檔損毀；真正的設定遺失／刪除／不可讀（未被權限閘門阻擋）仍照常顯示通用訊息。
- **長度上限（多層，非單一上限）**：adapter 套用各管道傳輸上限：LINE／Telegram 訊息本文超過 4500／4000 字時，先截斷本文至上限，再附加 `'\n…(訊息過長已截斷)'`（前置換行；後綴不計入上限；Email 無此傳輸上限）；排程器另在送出前套用 1500 字政策上限（失敗通知內文）；`scraper.py` 的便宜機票分批則以每批 <=20 筆且 <=3800 字為政策上限。三層獨立，實際訊息可能先被政策上限裁剪，再受管道傳輸上限約束。
- **TO_EMAIL 多收件人與實際信封**：支援逗號分隔地址與顯示名稱（如 `A <a@x>`），經 `email.utils.getaddresses` 解析，並依地址**精確比對**（大小寫變體視為不同地址）去重保序、保留首次顯示名稱；實際 SMTP 信封即此驗證、去重、過濾佔位符後的地址清單，明確以 `to_addrs` 傳入 `send_message`，不由原始 `To` 標頭推導，不會因原始標頭產生重複 RCPT 或把已過濾地址再送一次（`To` 標頭由同一批保留收件人重建）。`RECEIVER_` 佔位符採逐地址語意（先去重、再逐位過濾，見上方「設定檔說明」）：混合清單 → 只含數量（不含任何地址）的警告後略過佔位符、僅送往真實地址；全部地址皆佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）→ Email 視為未設定（`disabled`、不建立 SMTP）；無任何可解析地址（如 `,`）→ `failed`、不建立 SMTP。通常至少一位收件者被 SMTP 接受即視為 `sent`，但若拒收回報含非空鍵、卻與任何已解析收件人都對不上，即使 `refused_count` 為 0 也會保守視為 `failed`（不宣稱 sent）；部分拒收另發含數量的警告（不宣稱所有人都收到），全部拒收為 `failed`。注意尾端逗號（如 `a@b.com,`）在目前 Python 可能解析為零地址，會視為設定錯誤（固定訊息、Email 管道 `failed`、不建立 SMTP）。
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
- 送達語意：便宜機票去重與各路徑冷卻時間戳（錨點為送達後時間；送出期間時鐘回撥並於送達後穩定時，以回撥後送達時刻為錨），僅在**至少一個已設定管道送達成功**時才寫入狀態；系統不按管道分別追蹤——某管道永久失敗時，本次事件不會再單獨重試該管道，要等下一個新事件（新日期/更低價格，或冷卻期過後的新失敗事件）。
- 分批與去重鍵：便宜機票通知分批送出，除單筆航班本身即超限而整批視為未送達（不送出、不標記；計入 `undelivered_items`）外，每批 <=20 筆且實際組出訊息 <=3800 字，**只把已送達批次**寫入去重狀態（某批失敗不影響其他批標記，但任一批未送達即 exit 4，失敗批下次執行重發）；去重鍵為航線範圍的 `FROM->TO|YYYY-MM-DD`，改航線後舊鍵不抑制新航線，舊版無航線的日期鍵（legacy）保存時一律捨棄（之後可能重發一次，屬可接受的遷移成本）；保存合併時同鍵取兩側有效價格的 MIN 並 pruning 過期日期鍵。
- 同一來源同時回傳有效價格與異常航線結構、無法辨識的幣別、無法解析的價格或非正數時，保留有效價並標記當天部分失敗。僅排除明確的外幣報價、仍有有效可比較價格時，不因此累計故障。
- 若限流或帳本錯誤導致本輪提早停止，且爬蟲已送達部分失敗告警並寫入冷卻，排程器不再重發同一輪告警。若送達或寫入失敗，保留原停止原因供排程器處理。
- 涵蓋分類與部分失敗計數：每日依各資源結果分類——限流/帳本/預算停止且當日無價→未完成（含停止後未走訪的其餘日期；若該日已有真實查詢失敗仍計入健康 degraded 判準）、停止且有價：有真實查詢失敗→部分失敗，僅停止造成覆蓋不足且無真實查詢失敗→未完成（保留已取得票價，不推進健康 streak）、有失敗且有成功（有價或空回應）→部分失敗、全資源失敗→失敗、其餘→成功；摘要行在 stdout 呈現四類天數。狀態檔新欄位 `partial_failure_streak`（連續部分失敗輪數）與 `last_partial_failure_alert`（部分失敗告警冷卻時間戳，沿用全掛警報的 6 小時冷卻秒數、二欄獨立）：降級輪（有部分失敗日或失敗日，ok>0）遞增並落盤；`partial_failure_streak` 為全域計數、不分航線。達門檻 3 輪且冷卻到期時發告警（內容含涵蓋統計與連續輪數），送達→streak 歸 0 並寫冷卻時間戳、未送達→保留 streak 下輪重試；冷卻錨點為送達後時間，歸零與冷卻原子落盤（無法取得有效冷卻時間時遞增保留回 exit 8；成對 intent 無效、被判未來或 merge 取時失敗時整筆拒絕、下輪重試）；完全乾淨輪（部分失敗／失敗／未完成皆 0）→streak 歸 0；僅未完成（限流中斷且無部分失敗/失敗日）不計不歸零，由非 0 exit（通常 7，便宜票未送達時為 4）排程器通知，連續計數僅就合格輪連續；全掛輪與設定錯誤等早期返回輪不異動 streak；限流冷卻命中輪未查詢直接 rc7、不異動 streak；部分失敗告警本身不改 exit code；僅 streak 落盤失敗（遞增／保留／歸零（含告警送達後歸零與冷卻）寫入失敗）或告警時間取得例外，且本輪 exit 為 0 時回 exit 8。決策取樣亦驗有限正數，無效時走時間取得失敗路徑（全掛 rc3、部分失敗 rc8）；`run_scraper(start, end)` 回傳 `(found, exit_code)` 元組且自行取得執行鎖（經 `_run_scraper_core(..., lock_held=False)`；`main()` 已持鎖時傳 `lock_held=True` 避免重複取得），鎖占用回 `([], 5)`（支援 flock 的 Unix 環境；無 fcntl 時退化為無互斥，見平台說明）、鎖取得 OSError 回 `([], 6)`、日期/範圍驗證錯誤回 `([], 1)`，皆零查詢、不拋 `SystemExit` 且保留既有訊息，併發下 streak 安全由同一執行鎖保護（F8）。程式化呼叫應解包元組，勿再當清單直接使用。`found` 含已送達與未送達批次的便宜票，非空仍可回 4/7/8、空亦可回 0，不代表全部來源完整成功或通知已送達。主流程遞增／歸零走 absolute intent 鍵例外（合併時消費、intent 本身不落盤），與 plain 欄位 max 合併不同（plain 0 在 max 語意下無法重置）。新欄位合併時兩側取 max（型別無效視同不存在、streak 超過 1,000,000 視為損壞歸 0、未來時間戳視同無效，合併存檔時自癒）。
- 代理：`HTTPS_PROXY` 環境變數適用於 ezTravel／LINE／Telegram 的 HTTPS 請求；SMTP（Gmail）為直接連線，不經代理。

## 📱 LINE 設定（Messaging API）

> ⚠️ **LINE Notify 已於 2025-03-31 終止服務**。本工具自 V2 起使用 **LINE Messaging API**，不再依賴 Notify。

1. 到 [LINE Developers Console](https://developers.line.com/console/) 建立 Provider 與 **Messaging API channel**（建議先建 LINE 官方帳號）
2. 在 channel 的「Messaging API」頁籤發行 **Channel access token（長效）**
3. 用 LINE 掃 QR code **把 bot 加為好友**（沒加好友推播會失敗）
4. 取得你的 User ID：你的 User ID 在 channel 的「**Basic settings**」頁籤的「Your user ID」欄位（通常為 `U` + 32 碼小寫 hex，需綁定 Business ID；若未顯示，可改從 webhook 的 `events[].source.userId` 取得）。群組（`C` 開頭）/房間（`R` 開頭）ID 亦被接受；格式不符時 `notification_util.py` 只警告、仍會嘗試送出。
5. 在現有 `config.json` 加入下方同名字串欄位。僅沿用舊版 `config.py` 時使用以下 Python 語法。
   ```python
   LINE_CHANNEL_ACCESS_TOKEN = '你的長效 token'
   LINE_USER_ID = 'Uxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
   ```
   token 與 user ID 須同時設定（且都不是範本的 `YOUR_` 佔位符）才會啟用；未設定完整時 LINE 管道會自動略過（不影響其他管道）。

## 📧 Email 設定（Gmail）

1. Google 帳號開啟**兩步驟驗證**
2. 到 [Google 帳號 > 安全性 > 應用程式密碼](https://myaccount.google.com/apppasswords) 產生 **App Password**（16 碼，分 4 組顯示）
3. 在現有 `config.json` 加入下方同名字串欄位。僅沿用舊版 `config.py` 時使用以下 Python 語法。
   ```python
   GMAIL_USER = 'you@gmail.com'
   GMAIL_PASSWORD = 'xxxx xxxx xxxx xxxx'   # App Password，不是帳號密碼
   TO_EMAIL = 'receiver@example.com'
   ```
   `GMAIL_USER`、`GMAIL_PASSWORD`、`TO_EMAIL` 三者缺一即視為未設定；佔位符判定：`GMAIL_USER`／`GMAIL_PASSWORD` 任一仍為範本的 `YOUR_` 開頭，即視為未設定而略過 Email 管道；`TO_EMAIL` 的 `RECEIVER_` 佔位符逐地址略過——混合清單只警告數量並送往真實地址，僅當每個地址皆為佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）時才視為未設定，無任何可解析地址（如 `,`）則發送時為 `failed`。`TO_EMAIL` 支援多收件人（逗號分隔、可含顯示名稱；精確比對去重保序），實際信封與逐地址語意見「通知與告警路徑」。

## 🤖 Telegram 設定（選配）

### 1. 建立 bot
1. Telegram 搜尋 **@BotFather** → 開始對話 → 傳 `/newbot`
2. 輸入 bot 顯示名稱（可中文）與 username（必須全域唯一且以 `bot` 結尾）
3. BotFather 回覆的 token 就是 `TELEGRAM_BOT_TOKEN`（等同密碼，勿外洩）

### 2. 取得 chat_id（Python 流程，唯一權威路徑）

**私聊（最常用）**：先私聊你的 bot 並按 `/start`（bot 不能主動先發訊給你）。

本步驟使用單一 Python 流程：以 `getpass` 在同程序內互動輸入 token（不回顯、不進子程序 argv、不入 history），依序呼叫 `getWebhookInfo`（只印已設定／未設定，絕不印 webhook URL 原文）→ 已設定時僅在輸入 `yes` 後才 `deleteWebhook`（拒刪時回傳 2 且不呼叫 `getUpdates`，不再繼續查詢）→ `getUpdates`（只印去重後的 `chat.id` 清單，不印整包更新）→ 可選 `sendMessage`（輸入 `chat_id` 且再次輸入 `yes` 才送出測試訊息）。所有請求 `timeout=10`、不重試；成功只印 `chat.id`；失敗只印 status／error_code 與已脫敏 description（先剔控制字元再 replace 並截斷 200 字，`.replace(token, "***")`），網路例外只取 status_code 並印固定字串「網路或連線錯誤」，絕不印例外字串（常含 token URL）、不開 tracing、不印 traceback。token 空值不發請求回傳 2；無法不回顯讀取回傳 2、未發請求；拒刪 webhook 回傳 2 且不呼叫 `getUpdates`；Ctrl-C／EOF（含各確認處）取消回傳 130；API 失敗回傳 1；`getWebhookInfo` 回應非 dict 或 `url` 缺鍵／非字串、`deleteWebhook` 回應非 `True` 均回傳 1 且不繼續查詢；`chat_id` 格式錯誤回傳 2；`finally` 中清空解綁 token 僅為最佳努力，真正保證是短命行程結束後釋放。只提取 `message`／`channel_post`／`edited_message`／`my_chat_member` 的 `chat.id`，且只收 `int`。

執行方式（重要）：**不要**用 `python3 -` heredoc 直接執行下方程式，否則後續 `input()` 會讀到 EOF。請將程式存為暫存 `.py` 檔（內容不含 token），在真實終端機執行該檔，用畢刪除該暫存檔；Unix 可用 `cat > 暫存檔 <<'PY' ... PY` heredoc 把程式寫入暫存檔後再執行該檔（heredoc 只用於寫檔，不要直接餵給 `python3 -`）。

邊界註記：請在真實本機終端機（Terminal／WSL／VS Code 整合終端皆可）執行，不要在 IDE Debug 主控台／Jupyter／CI／stdin 重導環境執行；程式會自動停止於無法不回顯讀取的情況（出現 `GetPassWarning` 時以安全訊息中止、回傳 2、未發請求，不再僅仰賴使用者看到警告後 Ctrl-C），仍請改用真實終端機，不要輸入 token。Windows 原生 stdin 重導時 `getpass` 會 fallback 回顯，請以主控台執行暫存檔或優先 WSL。

<!-- telegram-flow:start -->
```python
import getpass
import sys
import warnings

import requests


class _ApiError(Exception):
    pass


def _call(token, method, payload=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        resp = requests.post(url, json=payload, timeout=10)
    except requests.RequestException as exc:
        status = None
        response = getattr(exc, "response", None)
        if response is not None:
            status = getattr(response, "status_code", None)
            if isinstance(status, bool) or not isinstance(status, int):
                status = None
        if status is not None:
            print(f"API 請求失敗（status={status}）：網路或連線錯誤")
        else:
            print("API 請求失敗：網路或連線錯誤")
        raise _ApiError("api request failed") from None
    try:
        data = resp.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    status_code = getattr(resp, "status_code", None)
    if status_code != 200 or not data.get("ok"):
        status = data.get("error_code", status_code)
        if isinstance(status, bool) or not isinstance(status, int):
            status = None
        desc = data.get("description", "") or ""
        if not isinstance(desc, str):
            desc = str(desc)
        desc = "".join(
            ch
            for ch in desc
            if ord(ch) >= 32
            and not (127 <= ord(ch) <= 159)
            and ord(ch) not in (0x2028, 0x2029)
        )
        desc = desc.replace(token, "***")[:200]
        if status is not None:
            print(f"API 請求失敗（status={status}）：{desc}")
        else:
            print(f"API 請求失敗：{desc}")
        raise _ApiError("api request failed") from None
    return data.get("result")


def main():
    token = ""
    try:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Telegram bot token: ").strip()
        except getpass.GetPassWarning:
            print(
                "無法在不回顯的情況下讀取 token，已中止且未發出請求。請改用真實終端機執行。",
                file=sys.stderr,
            )
            return 2
        if not token:
            print("token 為空，未發出請求")
            return 2
        try:
            webhook_info = _call(token, "getWebhookInfo", {})
            if type(webhook_info) is not dict or type(
                webhook_info.get("url")
            ) is not str:
                print("webhook：回應格式異常，已停止", file=sys.stderr)
                return 1
            webhook_url = webhook_info["url"]
            if webhook_url:
                print("webhook：已設定")
                answer = input(
                    "刪除 webhook 會中斷既有 webhook 整合；確認不需保留請輸入 yes，其他輸入中止："
                )
                if answer.strip() == "yes":
                    delete_result = _call(token, "deleteWebhook", {})
                    if delete_result is not True:
                        print(
                            "webhook：刪除未確認成功，已停止",
                            file=sys.stderr,
                        )
                        return 1
                    print("webhook：已刪除")
                else:
                    print(
                        "webhook：已略過刪除，未繼續查詢。webhook 啟用期間無法使用 getUpdates。如已知 chat_id 可自行填入目前使用的設定檔，否則確認不再需要 webhook 後重跑並輸入 yes。",
                        file=sys.stderr,
                    )
                    return 2
            else:
                print("webhook：未設定")
            updates = _call(token, "getUpdates", {})
            chat_ids = []
            seen = set()
            if isinstance(updates, list):
                for update in updates:
                    if not isinstance(update, dict):
                        continue
                    for key in (
                        "message",
                        "channel_post",
                        "edited_message",
                        "my_chat_member",
                    ):
                        payload = update.get(key)
                        if not isinstance(payload, dict):
                            continue
                        chat = payload.get("chat")
                        if not isinstance(chat, dict):
                            continue
                        chat_id = chat.get("id")
                        if isinstance(chat_id, bool) or not isinstance(chat_id, int):
                            continue
                        if chat_id not in seen:
                            seen.add(chat_id)
                            chat_ids.append(chat_id)
            print(
                "chat_id 清單："
                + (", ".join(str(c) for c in chat_ids) if chat_ids else "（無）")
            )
            chat_id_text = input("測試訊息用的 chat_id（直接 Enter 跳過）：").strip()
            if chat_id_text:
                digits = (
                    chat_id_text[1:] if chat_id_text.startswith("-") else chat_id_text
                )
                if not digits or any(c < "0" or c > "9" for c in digits):
                    print("chat_id 格式錯誤")
                    return 2
                try:
                    chat_id_value = int(chat_id_text)
                except ValueError:
                    print("chat_id 格式錯誤")
                    return 2
                confirm = input("輸入 yes 才送出測試訊息，其他輸入跳過：")
                if confirm.strip() == "yes":
                    _call(
                        token,
                        "sendMessage",
                        {"chat_id": chat_id_value, "text": "機票爬蟲測試訊息"},
                    )
                    print("測試訊息：已送達")
                else:
                    print("測試訊息：已略過")
        except _ApiError:
            return 1
        return 0
    except (EOFError, KeyboardInterrupt):
        print("已取消")
        return 130
    finally:
        token = ""  # 最佳努力清空；真正保證是短命行程結束釋放


if __name__ == "__main__":
    sys.exit(main())
```
<!-- telegram-flow:end -->

私聊 `chat.id` 為正整數（如 `123456789`）。

**群組／超級群組／頻道**：把 bot 加入群組後，群組內任一成員傳一則訊息，再執行同一 Python 流程查詢 `getUpdates`；普通群組 `chat.id` 為負整數（如 `-412345678`），**超級群組／頻道** 以 `-100` 開頭（如 `-1001234567890`）。

**webhook 啟用中（拒刪時）**：
- 拒刪時流程直接結束（rc=2）、不呼叫 `getUpdates`，也不以空回應判斷 `chat_id`。`getUpdates` 與 webhook 互斥，webhook 啟用期間無法使用 `getUpdates`。處理：刪除 webhook 後重跑、停用 webhook 後重跑，或已知 `chat_id` 時自行填入 `config.py`。

**getUpdates 空陣列（webhook 未設定或已刪除後）常見原因**：
- 未 `/start`：私聊尚未按 `/start`（bot 不能主動先發訊）。
- 群組 privacy mode：群組開啟 privacy mode 時，一般訊息預設不交付給 bot；傳 `/` 開頭命令可觸發交付，或由管理者關閉 privacy mode 後再試。
- 頻道貼文未必出現在 `getUpdates`：不要以此判斷 `chat_id`。

> ⚠️ `deleteWebhook` 警告：刪除可能中斷既有 webhook 整合，僅在確認不需保留時輸入 `yes`，建議專用 bot；本流程未帶 `drop_pending_updates`。

> ⚠️ token 等同密碼，禁止貼到 issue／chat；若疑似洩漏，應向 @BotFather `/revoke` 輪換。

### 3. 設定 Telegram 通知

使用 JSON 時，在原本的 `config.json` 物件內加入 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID` 兩個字串欄位。保留既有航線和日期，確認權限為 0600。若已存在 JSON，修改 Python 設定不會生效。

僅在沿用舊版 `config.py` 時，先執行 `chmod 600 config.py`，再使用以下語法。
```python
TELEGRAM_BOT_TOKEN = '8123456789:AAH...'
TELEGRAM_CHAT_ID = '123456789'
```
token 須符合 `數字:secret` 形狀（如 `123456789:AAxxxx...`），`chat_id` 依用途分：私聊為正整數、普通群組為負整數（如 `-123456789`）、超級群組／頻道為 `-100` 開頭；此「格式不符時警告並略過」僅適用於 token 格式；`chat_id` 的形狀只是說明，未在本機驗證，`chat_id` 格式錯誤會透過 Telegram API 的錯誤回應呈現。

測試訊息已可在步驟 2 同一 Python 流程末段可選送出，不需再以環境變數／curl 重測。

### 較不建議的替代選項：curl／無痕（非主路徑）

僅在無法使用上方 Python 流程時考慮，且不如主路徑安全。curl 段落（限 bash/zsh）：先以 `printf 'Telegram bot token: ' >&2; read -rs TELEGRAM_BOT_TOKEN; echo` 互動靜默輸入（不回顯、不入 history，勿用字面 `export TELEGRAM_BOT_TOKEN=<token字面>` 或 inline `VAR=... curl`），再以守衛展開後以 `curl -s "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN:?未設定或空值，請先互動輸入 token}/getUpdates"` 查詢（未設定或空值會直接報錯，不會打到 `bot/getUpdates`）；完成後 `unset TELEGRAM_BOT_TOKEN`。殘餘風險：curl 展開後的 argv 含完整 token URL，執行期間同機其他使用者可由 ps/proc 讀到，多用戶主機請留意。

瀏覽器無痕替代：以無痕／私密視窗開啟 `https://api.telegram.org/bot<TOKEN>/getUpdates`。**一般視窗禁止**在網址列輸入含 token 的 URL（會進入歷史／自動完成且可能同步）。無痕視窗一般不會在關閉所有無痕視窗後保留本機造訪紀錄（依各瀏覽器實作），但勿存書籤、勿下載，並留意允許私密模式的擴充套件、受管理的裝置與網路連線仍可見本次造訪；誤用一般視窗時應輪換 token（向 @BotFather `/revoke`），不要以為清歷史即可——刪 history 僅移除本機清單，不保證同步／備份副本消失。

### 疑難排解
| 症狀 | 原因 | 解法 |
|---|---|---|
| 401 Unauthorized | token 錯誤或已撤銷 | @BotFather `/revoke` 重發 |
| 400 chat not found | chat_id 錯誤；或私聊未先 `/start`；或 bot 不在群組 | 完成上面步驟 2 |
| 403 bot was blocked | 你封鎖了 bot | 私聊 bot 傳 `/start` |
| 429 Too Many Requests | 發送太頻繁 | **提高** `SCHEDULE_INTERVAL_MINUTES`（加大間隔）後稍後重試；Telegram sendMessage 另有每聊天室頻率上限，減少發送頻率即可 |
| 連線逾時 | 網路 / 需代理 | 檢查網路，或設 `HTTPS_PROXY`（適用於 ezTravel／LINE／Telegram 的 HTTPS 請求；SMTP 為直接連線） |

> 安全性：`TELEGRAM_BOT_TOKEN` 等同密碼，長期儲存於已 gitignore 的 `config.py`；查詢時可依步驟 2 暫時互動輸入、不落盤。洩漏立即向 @BotFather `/revoke`。

## 🧪 測試

加入 Compose 部署時，Linux 與 Python 3.12 的離線驗證涵蓋下方 CLI 套件及另外 115 項 V3 測試。前端以 Node 24.24.0 執行 11 項 Vitest 和 2 項 Chromium 桌機與手機流程。詳見[前後端驗證步驟](docs/web.md)。另以 `python3 scripts/smoke_compose.py` 驗證乾淨部署和重新建立容器後的資料保留。這些測試使用模擬資料，不代表真實網站或通知管道可用。

前置：先啟用 venv，runtime 與 dev 依賴皆以 hash lock 安裝（不要只裝浮動的 `requirements-dev.txt`）：

```bash
pip install --require-hashes -r requirements.lock.txt -r requirements-dev.lock.txt
# 或兩步分開安裝亦可（CI 即分開兩步）：
pip install --require-hashes -r requirements.lock.txt
pip install --require-hashes -r requirements-dev.lock.txt
```

`pip-audit` 不裝入上述主環境。CI 使用 Python 3.12 的同一個 audit job，分別以 `pip-audit --strict -r` 掃描 CLI 與 V3 執行期、開發、V3 測試及稽核工具共五份 lock；結果僅涵蓋該平台適用的 dependency markers。測試不需 `config.py`（`tests/conftest.py` 提供共用假 config）；`test_ignore_rules.py` 只需 PATH 中有 git executable（不需 git checkout／.git，tarball/解壓副本亦可：在系統臨時目錄建一次性 repo 驗證）。網路守門是 defense-in-depth 而非 sandbox：pytest session 期間，`tests/conftest.py` 於 import 時即安裝守門（涵蓋 collection／import 期），於 pytest session 主行程涵蓋 socket 連線（`connect`／`connect_ex`／`sendto`／`sendmsg`）與 DNS 解析（`getaddrinfo`／`gethostbyname`／`gethostbyname_ex`／`gethostbyaddr`／`getnameinfo`），阻斷非 loopback／非 AF_UNIX 的連線與非 loopback 的解析，loopback 與 AF_UNIX 放行（loopback 名稱僅精確白名單；`getaddrinfo`／`gethostbyname`(_ex) 委派後驗證回傳 IP 為 loopback，`gethostbyaddr`／`getnameinfo` 為輸入端檢查）；proxy 環境變數清除僅在 pytest session 內（大小寫不拘，session 結束還原）；經補載 conftest 的直接執行路徑同樣自 import 起清除至 process 結束（與守門範圍一致；無 sessionfinish 還原）。經補載 conftest 的直接執行（`python tests/test_*.py` 的 run_all 路徑），主行程自 import 起受守門至 process 結束（此路徑無 sessionfinish 還原）。不涵蓋：conftest import 之前的窗口、安裝前已保存的舊函式參照、`subprocess` 子行程、ctypes／原生呼叫：

```bash
python -m pytest tests              # 組合執行全部測試，共 2132 個（test_scraper 417 + test_request_ledger 111 + test_run_schedule 236 + test_state_util 52 + test_ignore_rules 7 + test_telegram_flow 6 + test_conftest_network_guard 18 + test_check_lock 57 + test_ci_compileall 4 + test_domain_models 254 + test_settings_loader 646 + test_notification_util 96 + test_sanitize_util 8 + test_price_rules 203 + test_cli_settings 14 + test_doc_test_counts 3）
python tests/test_state_util.py     # 狀態檔工具測試（52 個）
python tests/test_ignore_rules.py   # .gitignore 規則測試（7 個）
python tests/test_telegram_flow.py  # Telegram 查詢流程測試（6 個）
python tests/test_conftest_network_guard.py # 直接執行（該檔 __main__ 轉交 pytest；18 個）
python tests/test_doc_test_counts.py # 文件測試數守門 meta-test（3 個）
python -m pytest tests/test_check_lock.py   # 需以 pytest 執行（該檔無 __main__ 入口；57 個）
python tests/test_ci_compileall.py    # CI compileall 共用腳本測試（4 個）
python -m pytest tests/test_domain_models.py   # 需以 pytest 執行（254 個；V3 提醒使用的領域模型）
python -m pytest tests/test_cli_settings.py # JSON 與舊格式相容測試（14 個）
python -m pytest tests/test_settings_loader.py # 需以 pytest 執行（646 個；設定載入與舊任務遷移）
python -m pytest tests/test_price_rules.py   # 需以 pytest 執行（203 個；V3 價格規則引擎）
python tests/test_notification_util.py # 共用通知 adapter 測試（96 個）
python tests/test_sanitize_util.py    # 脫敏模組測試（8 個）
python tests/test_request_ledger.py   # 直接執行（該檔 __main__ 轉交 pytest；111 個）
```
## 📁 檔案結構

```
./
├── backend/              # API、佇列、Worker、離線日曆與維護命令
├── migrations/           # SQLite 結構遷移
├── frontend/             # 繁中 React 工作台與瀏覽器測試
├── deploy/               # HTTPS 代理與 systemd 範例
├── compose.yaml          # 本機服務與資料卷
├── docs/                 # 部署、API、遷移與操作說明
├── v3_tests/             # 單機監控服務離線測試
├── scraper.py            # 主爬蟲程式（查詢流程；通知經共用 notification_util）
├── run_schedule.py       # 排程器（RotatingFileHandler log、失敗通知）
├── notification_util.py  # 共用通知 adapter（LINE→Email→Telegram；scraper／排程器共用）
├── sanitize_util.py      # 唯一脫敏實作（scraper／排程器／notification_util 共用）
├── state_util.py         # 共用狀態檔工具（flock 鎖 + 原子寫入，scraper／排程器共用）
├── request_ledger.py     # 每日滾動請求預算帳本（自然日 800 次，.request_ledger.json；scraper 接線）
├── domain_models.py      # V3 提醒使用的領域模型
├── settings_loader.py    # 設定載入器與 AST 遷移工具
├── price_rules.py        # V3 提醒使用的純價格規則引擎
├── cli_policy.py         # 單航線查價與排程的共同設定規則
├── config.json.example   # 無通知憑證的單航線範例
├── config.py.template    # 設定範本（config.py 不入庫）
├── requirements.txt      # runtime 依賴套件（版本範圍）
├── requirements.lock.txt # runtime hash lock（uv universal 產生，CI 以此安裝；uv 0.13.5 產生，重產指令見下方「依賴 lock 重產」）
├── requirements-dev.txt  # 開發／CI 依賴（pytest／ruff 釘版）
├── requirements-dev.lock.txt # dev hash lock（uv universal 產生，CI 以此安裝；uv 0.13.5 產生，重產指令見下方「依賴 lock 重產」）
├── requirements-audit.txt # pip-audit 工具釘版（僅 audit 隔離環境）
├── requirements-audit.lock.txt # audit hash lock（uv universal 產生，僅隔離 venv 安裝；uv 0.13.5 產生，重產指令見下方「依賴 lock 重產」）
├── scripts/check_lock.py # lock 驗證器（安裝前 static 僅 roots/format/via；安裝後 full 模式：runtime 完整閉包以 test job 全矩陣（3.10–3.15）+ audit job（3.12，安裝 runtime 後、建立 audit venv 前以系統 python 執行）為準，dev/audit full 為安裝後檢查）
├── scripts/compile_all.sh # compileall 共用腳本（CI 與 tests/test_ci_compileall.py 共用同一出處；git ls-files -z 落暫存檔 + 引號陣列傳參，空白／換行／unicode／glob 檔名安全，空清單 fail-closed）
├── tests/conftest.py     # pytest 共用假 config（組合測試用，含網路守門與逐測快照）
├── tests/test_scraper.py # 主爬蟲單元測試（417 個）
├── tests/test_request_ledger.py # 每日請求預算帳本測試（111 個）
├── tests/test_run_schedule.py # 排程器單元測試（236 個）
├── tests/test_state_util.py # 狀態檔工具單元測試（52 個）
├── tests/test_ignore_rules.py # .gitignore 規則測試（7 個）
├── tests/test_telegram_flow.py # Telegram 查詢流程離線測試（6 個）
├── tests/test_conftest_network_guard.py # conftest 網路守門／fake_config 快照 meta-test（18 個）
├── tests/test_doc_test_counts.py # 文件測試數守門 meta-test（3 個）
├── tests/test_check_lock.py # check_lock.py 單元測試（57 個）
├── tests/test_ci_compileall.py # scripts/compile_all.sh 測試（空白檔名／路徑、非 git cwd、空清單守衛；4 個）
├── tests/test_domain_models.py # 階段一領域模型驗證矩陣（254 個）
├── tests/test_cli_settings.py # JSON 與舊格式相容測試（14 個）
├── tests/test_settings_loader.py # 階段一設定載入器測試（646 個）
├── tests/test_notification_util.py # 共用通知 adapter 單元測試（96 個）
├── tests/test_sanitize_util.py # 脫敏模組單元測試（8 個）
├── tests/test_price_rules.py # #3 階段一純規則引擎測試（203 個）
├── .github/workflows/ci.yml # CI（pytest + ruff + compileall + pip-audit）
├── .github/dependabot.yml # Dependabot（github-actions／pip 週期更新）
├── .gitignore            # 版控排除（config.py、credentials.py、__pycache__、log、state 檔）
├── SKILL.md              # AI skill 說明
├── LICENSE               # MIT
└── README.md             # 本文件
```

### 領域模型、設定載入器與價格規則

V3 已將領域模型和規則引擎接入提醒流程，管理命令透過載入器提取舊設定。單航線 CLI 使用 JSON 優先的設定流程，保留原有比價邏輯。各模組以標準函式庫實作，API 與儲存層使用的 Pydantic 契約見 [API 文件](docs/api.md)。

- `domain_models.py`：frozen dataclasses——`SearchCriteria`（航線城市碼、日期範圍、艙等／人數）、`Money`（最小單位整數金額，由主要單位 `Decimal` 依幣別指數表換算）、`PriceObservation`（航線／日期的價格觀察，`observed_at` 須為 aware datetime）、`RunResult`（執行狀態與四類天數計數，含一致性不變量）、`TaskConfig`（單一監控任務設定）。
- `settings_loader.py`：`load_settings(directory=None)` 優先序為同目錄 `config.json`（未知鍵／損壞 raise `SettingsError`、不回退），否則以 AST 字面量萃取 `config.py`（絕不 exec／import，非字面量指派的已知欄位列入 `Settings.skipped_fields`）；回傳欄位對照 `config.py.template` 全部 15 欄位的 `Settings` 快照，並以 `source`（`'json'`／`'py'`）標記來源。`convert_config_py_to_json` 可將 `config.py` 遷移為排序鍵、權限 0600 的 `config.json`（0600 僅 POSIX 保證；原生 Windows 權限由父目錄 ACL 決定，見下方權限說明），拒絕覆寫既有目標（`force=True` 除外）。⚠️ 注意：產生的 `config.json` 仍含有與 `config.py` 相同的機密欄位明文憑證（LINE／Gmail／Telegram token 等），雖已由 `.gitignore` 涵蓋且寫入權限 0600（POSIX；原生 Windows 不保證，見下方權限說明），仍絕不可提交／分享；若 `config.json` 損壞，`load_settings` 絕不回退至 `config.py`，須修復或移除該 JSON 才能復原。
  - **驗證**。JSON 使用 `Settings` 的嚴格型別與數值下限，舊版可接受的數字字串可能無法轉換。單航線 CLI 仍檢查日期、來源、城市和查詢量，排程器與查價程式共用來源及延遲計算。
  - **權限**。CLI 讀取 JSON 前會確認權限。轉換器在 POSIX 建立 0600 檔案，Windows 請使用 WSL 並確認實際檔案權限。
  - **遷移範圍不對稱（刻意）**：convert 只遷移已知欄位，未知 `config.py` 指派（含拼字錯誤的欄位名）會靜默捨棄，而 JSON 未知鍵會被拒絕——py 檔合法持有輔助變數，JSON 則無此需求。
  - **AST 殘餘（包括但不限於）**：掃描追蹤之外的間接形式以 AST 掃描仍無法完全偵測，包括未知／匯入函式引數、遞移 helper 呼叫（helper 內再呼叫他函式傳入參數）、helper 本體內別名（`y = x` 後改寫 `y`）、helper／lambda 參數預設值捕獲欄位（呼叫端未傳入參數時）、變數 tuple／dict 解包與 `for`／`with` 迭代、comprehension 來源、helper 內巢狀函式呼叫、星號目標清單元素存取（`_rest[0].append(...)`）、非字面量 `**` dict 解包身分、`getattr(FIELD, 'append')` 動態分派、經容器變數取得的函式呼叫；效能前沿：備援根增刪／屬性儲存與查閱交錯時，每次查閱須重算備援聯集（快取失效前沿），成本隨備援集大小成長。convert 前請人工檢視 `config.py`。
- `price_rules.py`（V3）：純函式價格規則引擎——`WatchRule`（per-task frozen 設定：目標價整數最小單位門檻、歷史新低的絕對／百分比最小跌幅、相對跌價門檻、`baseline_window_days`、`range_lowest`、`cooldown_seconds`、`rearm_pct`；至少啟用一條子規則，`target_price_minor=0` 為合法永不觸發邊界，bool 混入與浮點／非有限百分比拒絕）、`AlertEvent`（命中事件快照：航線 criteria 與出發日、現價／比較價 Money、跌幅、`reasons`、`cooldown_until`、`booking_hint` 由 `evaluate_*` 恆填 `None`，呼叫端可選補入且呈現時須明示未保證可下單）、`evaluate_rule`／`evaluate_rules`（多規則命中同一觀測合併為一事件：`rule_id` 僅記錄首個命中規則、`cooldown_until` 取最大冷卻、disabled 跳過、歷史以 `history_key(observation)` 分桶絕不混比，回傳 `(criteria, currency, source, semantics)` tuple，不含 `task_id`；V3 另依任務與航線隔離歷史）、`is_in_cooldown`／`should_rearm`（無狀態純判定，V3 由持久化歷史與事件重建判斷狀態；合併事件冷卻應以 UTC 瞬間直接比對 `event.cooldown_until`）。語意釘選：首筆觀測僅建基準（目標價除外不觸發）、歷史新低為同出發日嚴格新低且絕對與百分比門檻皆給時須同時滿足、相對跌價基準為近 N×24 小時內最後一筆同日有效價（非 median）、區間最低跨同 criteria 不同出發日且平手不觸發、零價歷史與零價現價不參與／不觸發、`observed_at`／冷卻／近 N×24 小時窗口皆以 UTC 瞬間比較，不受 DST 回撥／跳時影響；V3 由 `backend.alerts` 讀取資料庫，呼叫純函式並記錄事件。實際啟用的規則和通知選項見[提醒與重試](docs/alerts.md)。

### 依賴 lock 重產（uv 0.13.5）

V3 另有執行與測試鎖，請依檔頭命令在 Python 3.12 環境重產，並參閱[前端與服務測試](docs/web.md)。下列三份 CLI lock 的產生器版本為 `uv 0.13.5`。重產時須使用該版本，並依各 lock 檔頭實際記錄的指令逐份執行（切勿以單一指令套用到三份）：

```bash
# runtime lock（requirements.lock.txt 檔頭）
uv pip compile requirements.txt --generate-hashes --universal --python-version 3.10 --output-file requirements.lock.txt
# dev lock（requirements-dev.lock.txt 檔頭；以 runtime lock 為 constraint，須先重產 runtime lock）
uv pip compile requirements-dev.txt --constraint requirements.lock.txt --generate-hashes --universal --python-version 3.10 --output-file requirements-dev.lock.txt
# audit lock（requirements-audit.lock.txt 檔頭）
uv pip compile requirements-audit.txt --generate-hashes --universal --python-version 3.10 --output-file requirements-audit.lock.txt
```

dev lock 檔頭雖記有 `--constraint requirements.lock.txt`，但其根套件與 runtime 根套件實際不交疊（見 `requirements-dev.txt` 檔頭註解），故無交疊版本可供約束；三份 lock 的一致性由 CI 分別安裝並以 `scripts/check_lock.py` 分別驗證保證，不依賴該 constraint 參數。重產後請依 CI 流程跑 `check_lock.py` 三組檢查再提交。

## ⚠️ 安全注意事項

- **設定檔與憑證**：請將 `config.py` 保留在本機。若曾提交、分享或以過寬權限保存，請撤銷並重新簽發相關憑證，詳見 [安全說明](SECURITY.md)。
- **合法 fixture 被 `.gitignore` 攔截時**：先 `git check-ignore -v <path>` 查決定 pattern，合法檔案用 `git add -f <path>`（`git add -f` 僅限確認無秘密的合法 fixture）或在最末命中行（`git check-ignore -v` 顯示的 deciding pattern）之後加例外規則提交；已追蹤檔案不受 ignore 影響。pattern 大小寫敏感，檔名請用小寫（見 `.gitignore` 頂部警語）。
- **頻率禮儀**：預設每 60 分鐘執行一次。ezTravel 對頻繁請求會啟動風控（Incapsula）；不會自動重試，並會在全部失敗時發出「全部查詢失敗」警報（須至少一個相關管道已設定且可達），請改以人工方式確認價格。
- **日期範圍上限 62 天**：裁切後的查詢範圍超過 62 天會拒絕執行（對 ezTravel 負擔過大）；確定要放行請設 `EZTRAVEL_ALLOW_LONG_RANGE=1`，但即使放行仍硬上限 400 天；總請求數（天數 × 資源數）超過 800 次也會拒絕執行（單輪 rc1）。排程器逾時推導則用原始 config 日期、夾於 62／400 天計算（見下）。
- **每日滾動請求預算（#6／D3）**：跨輪累計的自然日（`time.localtime` 本地日期，手動與排程須同 `TZ`）實際嘗試上限 800 次（常數 `DAILY_REQUEST_BUDGET=800`）；開輪預檢「已用 + 計劃 > 800」整輪 rc7 拒絕、零查詢，且每次查詢前鎖內呼叫 `record_attempt(..., budget=DAILY_REQUEST_BUDGET)` 原子閘門記帳——若跨午夜／時鐘變動致 `used + 1 > 800`，`BudgetExhausted` 不寫入不計次並潔淨停輪（保留已取得便宜票、維持 `2/3/4 > 7 > 8` 優先序，mid-round 停止歸因與 `ledger_record_failed` 分開呈現）；順序為鎖 5/6 > 日期錯誤 rc1 > Retry-After 冷卻 rc7 > 帳本讀取／無歷史回撥 fail-closed rc7 > 預算 rc7；帳本 `.request_ledger.json`（與狀態檔同目錄、僅 POSIX 保證 0600，schema `version=1` 含選填 `history` 最近 7 日／讀取至多 16 筆且 `key < date_local`，缺欄位與舊版相容、顯式 `null`／非法值視同損壞）跨日自動重置，CLI 提示已明確指示手動重置須先停止所有執行中爬蟲／排程器實例後再刪檔（保留 `.lock`／`.run.lock` 勿刪）；僅經 `O_NOFOLLOW`/`O_NONBLOCK` + `os.lstat` 確認為 symlink（`S_ISLNK`）或非一般非目錄檔（`ENXIO`/`EOPNOTSUPP`）或 JSON／schema 損壞／＞64KiB 時視同當日 0 警告自癒，未確認 `OSError`／`lstat` 失敗／權限／I/O／目錄／無效路徑錯則 fail-closed rc7 且不動原帳本；時鐘回撥至 `history` 內日期沿用並僅更新 `history[today]`（`date_local`/`used` 單調不倒退），回撥至無可驗證歷史日期則拋 `UnverifiableClockRollbackError` fail-closed（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、不重發額度亦不動帳本，並觸發排程器失敗通知）；無 `fcntl` 平台下 singleton 與 `state_lock` 皆為 no-op；排程器僅對 `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不發失敗通知且不消耗告警冷卻（後者表示爬蟲端已送達部分失敗告警），其餘 5 個 `EZTRAVEL_STOP_REASON` token（`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`）與未帶／無效標記 rc=7 仍發失敗通知（詳見「每日請求預算」段）。
- **非官方端點隨時會變**：API 回 `head.code` 非零或無法解析時，可能是 API／參數／限流等錯誤——先檢查 `head.code`／`head.message`；若所有查詢都持續出現此錯誤，才可能代表回應格式已變更、本工具需要更新。
- **憑證不共用**：LINE token、Gmail App Password、Telegram token 長期儲存於你本機的 `config.py`（Telegram 查詢時可暫時互動輸入、不落盤，見步驟 2），不要貼到 issue / chat。
- **狀態檔重置**：幣別修正版升級若受舊版外幣誤判通知影響，優先採下方「幣別修正版升級備忘」的「停機 → 只刪單鍵」處置（維護寫入僅限停機下經 `state_util.update_state_strict` 嚴格入口，檢查不符即拒絕不寫入），不要以刪除整份狀態檔為唯一方案——刪整檔會讓去重全失而重發洗版，並重置 `last_failure_alert` 冷卻；與 #16/#17 合併後還連帶重置 `rate_limit_*` 配對與部分失敗連續計數／冷卻（`partial_failure_streak`／`last_partial_failure_alert`）。刪除 `.scraper_state.json` 會重置便宜機票去重、全掛警報冷卻與 Retry-After 冷卻與人工停用記號（不得藉此解除未到期的冷卻或繞過拒絕）；刪除 `.scheduler_state.json` 會重置排程器失敗通知冷卻；刪除 `.request_ledger.json` 會重置當日請求預算（須**先停止所有執行中的爬蟲／排程器實例**後再刪除，並保留旁邊的 `.lock`／`.run.lock` 鎖檔完整勿刪；亦可等跨日超過帳本日期次日自動重置；刪狀態檔不會重置請求預算帳本）。狀態檔旁的 `.lock`／`.run.lock` 是 flock 鎖檔，可留置不用刪；停用排程器時刪除無妨；執行中不要刪除 `.lock`／`.run.lock`（可能破壞 flock 互斥、重複執行）。
- **測試注入點**：`SCHEDULER_LOG_PATH`／`SCHEDULER_STATE_PATH` 可改寫排程器的 log／狀態檔位置（測試隔離用，對正式行為無影響）。
- **執行目錄權限**：script/state/log 目錄須為受信任的私有目錄（同使用者），路徑會跟隨 symlink（state 寫入本身經 mkstemp+replace 免疫）。在具 `O_NOFOLLOW` 之平台上，`.lock`（`state_lock`）與 `.run.lock`（`try_acquire_lock`）兩者之最終鎖檔元件皆不得為 symlink（預植 symlink 會以 ELOOP fail-closed，不跟隨至目標；無 `O_NOFOLLOW` 的平台無此保證）。既有以 symlink 配置鎖檔者，請先停止所有爬蟲／排程器執行後再調整鎖檔配置；執行中勿變更 `.lock`／`.run.lock`（仍須維持上方受信任私有目錄前提）。
- **排程逾時**：`run_schedule.py` 單次執行逾時依 config 日期範圍動態推導，公式為 `max(600, int(days × 有效資源數 × (60+有效延遲秒數)) + 300 + ceil(days/20) × per_batch_budget + per_batch_budget)`，其中 `per_batch_budget = (LINE 啟用 ? 20 : 0) + (Telegram 啟用 ? 20 : 0) + (Email 啟用 ? 120 : 0)`（LINE／Telegram 各 20 = 2×10s connect/read；Email 120 = 前 4 段 × 30s SMTP：connect/starttls/login/send），末項 `+ per_batch_budget` 為一次健康告警（部分失敗/落盤失敗等）預算（未啟用任何管道時為 0，不加無謂時間），啟用偵測由 `notification_util.channel_configured` 提供（`run_schedule.py` 直接呼叫；`scraper.py` 不直接呼叫，adapter 內以等價邏輯判斷）：欄位齊備且非對應佔位符（僅存在性＋佔位符，不做格式驗證）。`days` 用原始 config 日期計算並夾於 62 天（設 `EZTRAVEL_ALLOW_LONG_RANGE=1` 時夾於 400 天），有效延遲與有效資源數鏡像 `scraper.py` 的實際值（延遲夾限 0.3–60、非法退回 0.7，`EZTRAVEL_ALLOW_SHORT_DELAY=1` 時下限 0；資源數為過濾、去重後的數量）。白名單外格式合法項目仍計入逾時推導（保守高估）。預設值（延遲 0.7、2 種資源）下，無已啟用管道：31 天 = 4063s（≈ 68 分鐘）、62 天 = 7826s（≈ 130 分鐘，不變）；三管道全啟用：31 天 = int(3763) + 300 + 2×160 + 160 = 4543s。此公式為估算與強制終止上限，非 wall-clock 保證（requests timeouts 為 per-phase，通知字元上限可拆出更多批次）。Email 最壞情況至少是 5 段 × 30s（connect/starttls/login/send/quit；每段可含多次 socket 操作，故為下界）再加上每位收件者一次 RCPT 往返（各受 30s 上限）；120s 只涵蓋前 4 段、單一收件者，quit 與額外收件者僅能靠 300s base buffer 吸收（約 10 批以內），故是估算、不是保證。超時會強制終止並發失敗通知（LINE／Email／Telegram）。逾時於每次 job 執行前以 `get_config()` 快照重算並固定於該次執行（執行中變更不追溯；固定僅指逾時秒數，scraper 子行程每次啟動 plain import 讀取的其餘 config 與通知憑證仍以各自讀取時點為準，建議在兩次 job 之間改 config），快照失敗或推導 fallback（日期無法解析、屬性存取例外等）沿用上一次成功推導值（last-good，初值為啟動推導值；僅合法推導成功時更新 last-good，含合法算出 600，fallback 600 不污染 last-good）並警告。

### 幣別修正版升級備忘（舊版外幣誤判通知受影響時）

背景：舊版曾把外幣數值（例如 USD 100）當台幣通知，並經同鍵 MIN 合併把 `100` 持久化在 `.scraper_state.json` 的 `notified`；新版查到真 TWD 3,200 時，因 `3200 < 100` 為假而被抑制。此為條件式風險：需要舊版曾通知外幣數值，且僅數值型歷史寫入有此問題。

處置步驟（必須停機執行，且請在 repo 目錄下執行（範例以相對路徑 `.scraper_state.json` 指向狀態檔）；維護寫入只能透過 `state_util.update_state_strict` 嚴格入口，不得直接改寫 JSON 檔案內容，也不得改用 `save_state`——其聯集合併會把已刪鍵從現行狀態復活）：

- (a) 停止排程器與手動爬蟲，確認無執行中行程。執行中刪鍵可能被舊快照經 `save_state` 聯集合併復活（視寫入路徑而定）；且 `run_scraper()` 現已自行取 singleton 鎖（回 `(found, exit_code)`；占用回 `([], 5)`、OSError 回 `([], 6)`、日期錯誤回 `([], 1)` 而非拋 `SystemExit`），手動／程式化呼叫與另一執行並發時後者會零查詢直接回 busy 碼（支援 flock 的 Unix 環境；無 fcntl 時退化為無互斥，見平台說明）。不要刪 `.lock`／`.run.lock`（維持上方 flock 警告）。
- (b) 備份：不另用 shell 複製檔案；下方同一指令碼會先呼叫 `state_util.backup_state` 建立備份（同目錄以不覆寫既有備份的方式新建、出生權限即 0600；備份失敗時指令碼即中止，不會執行後續刪除）。後續刪除若被拒絕，備份仍會保留、原狀態檔不變；舊備份不會被自動清理，請自行保留或處理。

- (c) 停機狀態下執行下方單一指令碼刪鍵：請在 repo 目錄將區塊程式碼以 `python3 - <<'PY'`（heredoc 內容即區塊程式，`__name__` 為 `__main__`）執行。指令碼先備份、再經 `state_util.update_state_strict` 在鎖內嚴格讀取（根物件須為 JSON 物件，缺檔／壞 JSON 一律拒絕）並檢查 `notified` 型別與目標鍵存在性，任一不符即 `raise` 拒絕且不寫入；mutator 只移除 `notified` 內單一 `"FROM->TO|YYYY-MM-DD"` 鍵，其餘鍵原樣保留。範例鍵用 `SPK->TPE` 與一個未來日期，請改為實際受影響航線／日期——航線取 `config.py` 的 `FROM_CITY`／`TO_CITY`：

```python
import sys

import state_util

STATE = '.scraper_state.json'
KEY = 'SPK->TPE|2027-01-15'  # 改為實際鍵：FROM_CITY->TO_CITY|YYYY-MM-DD（航線取 config.py 的 FROM_CITY/TO_CITY）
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
    except (OSError, ValueError) as e:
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
- (d) 驗證並重啟：只有指令碼 exit 0 且印出「已實際刪除」（或「已實際清除」）訊息，才算修復成功。若指令碼被拒絕（印出「拒絕：…（狀態檔未寫入；備份已保留…）」且 exit 1），原狀態檔不變、備份已保留——不要宣稱已修復，也不要就此重啟批次，請依拒絕訊息與備份路徑判讀（例如核對目標鍵是否打錯、是否在 repo 目錄執行）後再行處置。成功後可做重啟前語法健全性檢查（僅證明 JSON 合法，不能證明修復成功）：

  ```bash
  python3 -m json.tool .scraper_state.json > /dev/null && echo OK
  ```

  該日期若有真便宜 TWD 會通知一次並重新落盤，其他去重／冷卻狀態不變。

若無法判斷受影響鍵，次選是將上方程式的 `MODE` 改為 `'clear-notified'` 後以同一區塊執行（同備份、同 `update_state_strict` 嚴格入口、同拒絕規格：`notified` 缺失／非物件或原已為空即拒絕、不寫入），只清空 `notified` 對照、保留其他所有鍵；代價是現行便宜票可能重發一次，仍優於刪整檔。

不做自動遷移的原因：舊值無幣別來源、無法區分毒化鍵與合法低價，全量清除等於強制重發，留待 #9 有 schema 證據時再議。

## 📝 Changelog

### [Unreleased] - 2026-12-16
- **通知結果詳細化與標頭加固（#10 前置切片）**：新增 `scraper.send_notification_text_detailed` 完整 `NotificationResult` API，bool 相容包裝回傳 `.any_sent`；Email own 欄位單次快照並由快照派生送出值，header 拒絕 C0/C1/DEL 控制字元；`FROM_CITY`／`TO_CITY` 型別或格式錯誤改為 exit 1、零查詢。
- **每日滾動請求預算（#6／D3）**：跨輪累計的自然日（`time.localtime` 本地日期，手動與排程須同 `TZ`）實際嘗試上限 800 次（常數 `DAILY_REQUEST_BUDGET=800`）；開輪預檢「已用 + 計劃 > 800」整輪 rc7 拒絕、零查詢，且每次查詢前鎖內呼叫 `record_attempt(..., budget=DAILY_REQUEST_BUDGET)` 原子閘門記帳——若跨午夜／時鐘變動致 `used + 1 > 800`，`BudgetExhausted` 不寫入不計次並潔淨停輪（保留已取得便宜票、維持 `2/3/4 > 7 > 8` 優先序，mid-round 停止歸因與 `ledger_record_failed` 分開呈現）；順序為鎖 5/6 > 日期錯誤 rc1 > Retry-After 冷卻 rc7 > 帳本讀取／無歷史回撥 fail-closed rc7 > 預算 rc7；帳本 `.request_ledger.json`（與狀態檔同目錄、僅 POSIX 保證 0600，schema `version=1` 含選填 `history` 最近 7 日／讀取至多 16 筆且 `key < date_local`，缺欄位與舊版相容、顯式 `null`／非法值視同損壞）跨日自動重置，CLI 提示已明確指示手動重置須先停止所有執行中爬蟲／排程器實例後再刪檔（保留 `.lock`／`.run.lock` 勿刪）；僅經 `O_NOFOLLOW`/`O_NONBLOCK` + `os.lstat` 確認為 symlink（`S_ISLNK`）或非一般非目錄檔（`ENXIO`/`EOPNOTSUPP`）或 JSON／schema 損壞／＞64KiB 時視同當日 0 警告自癒，未確認 `OSError`／`lstat` 失敗／權限／I/O／目錄／無效路徑錯則 fail-closed rc7 且不動原帳本；時鐘回撥至 `history` 內日期沿用並僅更新 `history[today]`（`date_local`/`used` 單調不倒退），回撥至無可驗證歷史日期則拋 `UnverifiableClockRollbackError` fail-closed（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、不重發額度亦不動帳本，並觸發排程器失敗通知）；無 `fcntl` 平台下 singleton 與 `state_lock` 皆為 no-op；排程器僅對 `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不發失敗通知且不消耗告警冷卻（後者表示爬蟲端已送達部分失敗告警），其餘 5 個 `EZTRAVEL_STOP_REASON` token（`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`）與未帶／無效標記 rc=7 仍發失敗通知（詳見「每日請求預算」段）。 測試共 2132 個（test_scraper 417 + test_request_ledger 111 + test_run_schedule 236 + test_state_util 52 + test_price_rules 203 等）。
- **#3 階段一純規則引擎（尚未接線）**：新增 `price_rules.py`——`WatchRule`／`AlertEvent` frozen dataclasses 與 `evaluate_rule`／`evaluate_rules`／`is_in_cooldown`／`should_rearm` 純函式，支援目標價、歷史新低（同出發日）、相對前次有效價（近 N 天最後有效價基準，非 median）、區間最低等多規則合併；`scraper.py` 主路徑不 import 本模組（現行 `TARGET_PRICE` 門檻與 `notified` 去重不變），歷史由 W7 資料層提供、警報狀態持久化留待後續。
- **程式化契約與執行鎖（破壞性變更）**：`run_scraper()` 改回 `(found, exit_code)` 元組（呼叫端須解包並依 code 分流，不再只回 found 清單），並經 `_run_scraper_core(..., lock_held=False)` 自行取得執行鎖（取鎖 5/6 優先於日期錯誤 1、1 優先於冷卻 7；日期/範圍驗證回 `([], 1)` 不再拋 `SystemExit`）；取鎖/釋鎖邏輯抽為共用 helper，釋放失敗僅印警告不遮蔽原例外或回傳值。並修復取鎖期間中斷時未移交 fd 清理、symlink 鎖檔防護、日期拒絕測試路徑隔離與部分失敗告警例外對齊等問題。
- **Python 3.15 CI 支援（Refs #11）**：CI test job 測試矩陣新增 Python 3.15（3.10–3.15），README／SKILL／`requirements-dev.txt` 的版本宣稱同步更新；`tests/test_price_rules.py` 兩處 50000 位尾隨零 Decimal 改以 tuple 建構，避免純 Python `_pydecimal` 的 3.15 建置觸發 4300 位數上限；產品邏輯與 lock 檔案不變。
- **通知結果詳細化與標頭加固（#10 前置切片）**：`scraper.send_notification_text_detailed` 回傳完整 `NotificationResult`（參數與印出行為同舊版，bool 版僅委派回 `.any_sent`，排程器原已直接使用 adapter 結構化結果、不變）；Email 憑證改以同一快照機制只快照 own 欄位一次並由快照派生全部用途（header 檢查同時看 unstripped 原值，plain 字串行為不變）；Email header 拒絕 CR/LF 以外的 C0/C1/DEL 控制字元（`[\x00-\x1f\x7f-\x9f]`）；`FROM_CITY`／`TO_CITY` 格式不符 3–4 碼大寫英文字母改為 exit 1 拒絕執行、零查詢（不再 warn-continue）。

### [V2.3] - 2026-12-16
- **通知架構**：抽出共用 `notification_util.py`（LINE → Email → Telegram 的唯一發送實作），`scraper.send_notification_text` 改為相容包裝（回傳 bool），`run_schedule.notify_failure` 改經同一 adapter；排程器失敗通知新增 Email 管道（不再只有 LINE／Telegram，Email 使用失敗通知專用主旨）。
- **權限與版本閘門（#19）**：權限／版本檢查移入 `cfg_provider`（首查與每管道前各重驗），並以 `send_gate` 在不可逆送出點前（HTTP POST、SMTP login／send）再驗一次；被阻擋的發送不寫入冷卻，除非先前已有管道送達；`stopped_early` 時剩餘管道維持 `disabled`（未嘗試，不是失敗）。#19 閘門於首查或中途阻擋時，只顯示準確的 `chmod`／版本警告，兩句通用設定失效訊息（「通知設定無法使用…」「通知設定已失效…」）皆抑制（以準確警告成功印出為前提，印出失敗時通用訊息仍作後備顯示）；真正的設定遺失／刪除／不可讀仍顯示通用訊息。
- **Email**：`TO_EMAIL` 支援逗號分隔多收件人與顯示名稱（`email.utils.getaddresses` 解析、依地址精確比對去重保序，大小寫變體視為不同地址、保留首次顯示名稱）；實際 SMTP 信封即驗證、去重、過濾佔位符後的地址清單，明確以 `to_addrs` 傳入 `send_message`，不由原始 `To` 標頭推導，故無重複 RCPT；`RECEIVER_` 佔位符逐地址略過：混合清單只警告數量（不含地址）並僅送真實地址，全部佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）→ `disabled`，無任何可解析地址（如 `,`）→ `failed`；通常至少一位被 SMTP 接受即視為送達，但拒收回報含非空鍵卻對不上任何收件人時保守視為失敗；部分拒收發警告、全部拒收為失敗；尾端逗號在目前 Python 可能解析為零地址而視為設定錯誤。SMTP 接受僅代表伺服器收下，不保證最終送達。
- **長度上限**：adapter 套用各管道傳輸上限（LINE 4500、Telegram 4000，超過截斷並加後綴），排程器另套 1500 字政策上限；與爬蟲的 3800 字分批為獨立層次。
- **脫敏**：維持 `sanitize_util.py` 為唯一實作，不另訂遮蔽規則。直接 adapter 的通知 HTTP 錯誤預設 status-only，只記錄管道、狀態碼與固定分類，不將回應內文寫入訊息／log、故不經脫敏器（Telegram HTTP 200 仍解析 JSON 判定 `ok`，該內文不落 log；見下「通知 HTTP 錯誤診斷」）；scraper wrapper 預設 `masked_body`（或 adapter 呼叫端明確選用 masked_body）時，`notification_util` 以送出當下憑證快照（`SECRET_KEYS`）＋最新 cfg 聯集，經 `sanitize_truncated` 單趟、最長優先脫敏。
- **通知 HTTP 錯誤診斷（status-only 預設）**：LINE／Telegram 通知 HTTP 錯誤只記錄管道、HTTP 狀態碼與固定分類訊息，不將回應內文寫入訊息／log；`NotificationResult.http_statuses` 僅記錄通過 plain `int` 驗證的實際狀態碼。排程器兩條路徑的通知 HTTP 錯誤訊息皆 status-only（`notify_failure` sink；子程序以 `EZTRAVEL_NOTIFY_HTTP_DETAIL=status` downgrade-only 強制降級通知訊息）；子程序其餘 stdout/stderr 行仍經 `sanitize_truncated` 已知憑證脫敏後寫入 `schedule_log.log`，未知伺服器衍生文字仍可能出現，不得宣稱整份 log 絕不含伺服器原文，手動 `masked_body` 摘要若導向持久／分享 log 亦同。scraper wrapper 依 `EZTRAVEL_NOTIFY_HTTP_DETAIL` 決定輸出：除精確設定 `status` 外皆以 `masked_body` 摘要印到 stdout（已知憑證遮蔽、未知伺服器原文仍可能出現）。
- **憑證快照隔離**：LINE／Telegram HTTP 管道憑證於發送前單次物化為 plain immutable `str` 快照（送出值即遮罩值，不保留原始物件）；本管道 own 欄位失敗 → 該管道失敗，無關 auxiliary 欄位失敗時快照中該欄位降級為 `''` 並繼續快照（live cfg 聯集仍會再讀該欄位；masked 遮罩仍適用快照＋最新 cfg 聯集），`KeyboardInterrupt`／`GeneratorExit` 照常傳播。
- **排程器 `notify_failure` 邊界**：detail 脫敏與冷卻檢查（`time.time()`／`load_alert_ts()`）皆在同一錯誤邊界內、發送之前執行；冷卻檢查失敗 fail-closed 中止本次發送（不送、不寫冷卻、只記固定通用錯誤事件、不記例外類別名），一般狀態檔損毀仍照常發送（`load_alert_ts` 對一般損毀內部回 `0.0`，視為冷卻到期；只有逸出其內部處理的失敗，如 `SystemExit`／敵意 patch，才觸發中止）；`KeyboardInterrupt`／`GeneratorExit` 照常向上傳播，不被邊界吞沒。
- **測試**：V2.3 時點共 2051 個（`test_scraper` 381、`test_request_ledger` 111、`test_run_schedule` 222、`test_state_util` 46、`test_ignore_rules` 5、`test_telegram_flow` 6、`test_conftest_network_guard` 18、`test_check_lock` 57、`test_ci_compileall` 4、`test_domain_models` 254、`test_settings_loader` 646、`test_notification_util` 90、`test_sanitize_util` 8、`test_price_rules` 203）。

### [V2.2] - 2026-12-15
- **測試**：組合 `python -m pytest tests` 修復可跑（共 162 個：`test_scraper` 112、`test_run_schedule` 43、`test_state_util` 7），單檔直接執行亦可；測試數自 V2.1 時點的 49 個成長至 162 個。（162 為 V2.2 時點數值，已由現行 2132 個取代，見上方「測試」。）- **脫敏加固**：`sanitize_util` 管線加固（含截斷邊界洩漏防護、URL 編碼變體與鍵值情境遮蔽）。
- **狀態檔**：scraper／排程器狀態寫入改走 `state_util` 的 flock 讀-合併-寫與原子寫入，避免舊快照互覆。- **查詢與通知**：API 查詢改為 fail-closed（回應結構/價格解析異常不誤判成功）；通知憑證/格式驗證（LINE、Telegram token 與 user ID 形狀、佔位符視為未設定）。
- **排程逾時與韌性**：單次逾時公式改為 `max(600, int(days × 有效資源數 × (30+有效延遲秒數)) + 300)`（`days` 夾於 62／400 天，與 400 天硬上限對齊；預設 31 天 2203s ≈ 37 分鐘、62 天 4106s ≈ 68 分鐘；此處 30s／2203／4106 數值已由現行 (60+delay) 公式取代，見上方排程器逾時說明）；排程器加固（singleton 鎖、啟動即執行、config 無法 import 時僅記 log 不發送失敗通知），只設定 Email 時排程器失敗通知不會送達（該路徑僅 LINE／Telegram；此點已由 V2.3 的共用 adapter 與排程器 Email 管道取代）。

### [V2.1] - 2026-11-17（複審修復）
- **正確性**：`REQUEST_DELAY` 僅最後一個 API 請求不延遲（修正最後一天兩次請求之間無間隔的缺陷）；`TO_EMAIL` 補占位符（`RECEIVER_` 前綴）／空值檢查（與其他管道一致）
- **可用性加固**：通知憑證 `str()` 轉型（未加引號的數字 chat_id 等設定值不再讓通知路徑崩潰）；`head.code` fail-closed（接受 `0`／`'0'`／`'0.0'`）；`TARGET_PRICE`／`REQUEST_DELAY` 拒絕 nan/inf；`FROM_CITY`／`TO_CITY`／`START_DATE`／`END_DATE` 設定值轉型防呆
- **送達閘**：便宜機票通知與「全部查詢失敗」告警改為僅在至少一個管道送達時才寫入去重／冷卻狀態，送不出去就下次執行重試（與排程器語意一致）；Telegram body 非 dict 不再拋 AttributeError；解析錯誤與排程器系統錯誤訊息截斷並轉單行（防 log 注入）
- **全掛偵測修補**：價格全部解析失敗（有航班資料但價格型別改變）改判查詢失敗，全掛時會觸發警報而非靜默回報成功
- **脫敏終端防護**：`sanitize()` 最終步統一剝離 C0/C1 與 U+2028/U+2029 控制字元（保留 `\n` 利於多行通知）；config 載入失敗不再輸出 traceback 原始碼行；state 檔預設 0600。
- **脫敏**：抽出唯一 `sanitize_util.py`（消除 scraper／排程器雙份實作的不一致風險）；config 無法 import 時退回**盡力而為**的樣式遮蔽（不保證涵蓋任意形狀，主要防線是 secrets.values 精確替換）；fail-safe 不變
- **依賴**：LINE 改走 raw HTTPS（`/v2/bot/message/push`），移除 `line-bot-sdk`（requirements 僅 `requests`、`schedule`）
- 舊版曾發生憑證誤提交事件，處理方式與遷移提醒見 [安全說明](SECURITY.md)。
- **測試**：11（基線）→ 49 個離線測試為 V2.1 時點的數值（當時；V2.2 時點 162 個，見 V2.2）（非字串憑證、送達閘、62 天上限、sanitize 單一來源與 fallback、惡意 head.message、價格非有限值、scheduler 冷卻／送達閘／逾時推導…）（49／162 均為各時點數值，已由現行 2132 個取代，見上方「測試」。）- **排程逾時**：單次執行逾時依 config 日期範圍動態推導（天數 × 來源數 ×（30s 請求 + 間隔）+ 300s 緩衝，下限 600s，並夾於 62 天推導值，除非 `EZTRAVEL_ALLOW_LONG_RANGE=1` 放行 400 天）；31 天逾時 2203s ≈ 37 分鐘（實際執行約 2–4 分鐘），62 天逾時 4106s ≈ 68 分鐘，不會被截斷（此處數值已同步為現行公式；V2.1 當時緩衝為 +120 秒，現行公式見 V2.2）（註：30 秒公式與 2203／4106 已被現行 60 秒公式取代，見上方「排程逾時」。）
### [V2] - 2026-11-17
- **API 適配**：適配 ezTravel `/apiv2/flight/list` 新版封包（`head{clientID, transactionID, userAgent, appid}` 信封 + `appid/clientid/transactionid` headers + `resourceType: Ct|EzTravel` 雙來源合併取價），舊 payload 會收到 `400405 請求參數無效`
- **不需 cookies**：API 不驗 cookies，移除舊的「F12 抓 credentials.py」流程（`credentials.py` 已完全棄用）
- **LINE 通知**：移除 LINE Notify（已終止），改用 LINE Messaging API（`/v2/bot/message/push`）
- **新增 Telegram 管道**（選配，`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`）
- **通知去重**：`.scraper_state.json` 記錄已通知價格，僅新日期/價格再跌才通知（排程器失敗通知冷卻分檔存於 `.scheduler_state.json`，重啟不重發）
- **全掛警報**：改判「所有來源 0 次成功」才觸發（單邊故障不再誤報）；部分來源失敗會印出警告
- **脫敏**：統一 `sanitize()` 遮蔽對外訊息機密（config token/密碼、`scheme://user:pass@` 代理憑證、Bearer／引號長 token 樣式），失敗通知與 log 一律脫敏；排程器 log 輪替後維持 0600
- **62 天上限**：日期範圍 >62 天改為硬性拒絕（需設 `EZTRAVEL_ALLOW_LONG_RANGE=1` 放行）；`START_DATE` 過去自動裁切至今天
- **修復**：SMTP 加 timeout 與 SSL context、價格型別安全解析、日期驗證、移除未使用的 `pandas`/`openpyxl` 死依賴、`requirements.txt` 補上 `schedule` 並加版本上下限（當時 `requests>=2.32.0`，其後已提高為 `requests>=2.33.0,<3`；現行 `schedule>=1.2.0,<2`）
- **測試**：新增 `tests/test_scraper.py` 離線單元測試（動態未來日期）
- **清理**：`config.py`、`credentials.py`、`__pycache__/` 移出版本追蹤；clientID/transactionID 改為每次執行隨機（每個日期重新產生）

### [V1] - 2026-04-06
- **SDK 升級**: 升級至 `linebot.v3.messaging`
- **架構優化**: 日期範圍移入 `config.py`
- **動態連結**: 支援不同起降機場的跳轉
- **即時回報**: 增加每日票價輸出

### [V0] - 初始版本
- 基本爬蟲邏輯實現
- 基礎通知整合

## 📄 授權
MIT License，詳見 [LICENSE](LICENSE)。


## 貢獻與版本沿革

本版沿用 Samson Chen 的 MIT 授權，保留原專案成果。感謝 samson1357924、samson910022 與歷來貢獻者。舊版開發紀錄中的議題及 PR 編號屬於原專案。請參閱 [貢獻指南](CONTRIBUTING.md)。
