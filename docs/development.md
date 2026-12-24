# 開發環境與專案結構

[回首頁](../README.md) · [貢獻指南](../CONTRIBUTING.md) · [前端開發](web.md) · [發行指南](release.md) · [更新紀錄](../CHANGELOG.md)

## 自架監控服務（V3）

請先依[本機 Python 安裝](../README.md#本機-python-安裝)建立 V3 的獨立開發環境。

[任務、佇列與觀測資料](store.md)按來源保存所有有效觀測，包括高於門檻的票價。資料庫中的 TWD 金額為新台幣百分之一元整數。查詢日曆會依任務目前航線和來源分開列出最近一次查詢狀態及完整資料的歷史低價。失敗與缺漏不填零，也不以舊價格冒充現價。[日曆模式](calendar.md)預設讀取本機雙月資料。啟用即時查詢時，Worker 透過公開日曆的 `flightLowPrice` 請求取得參考價，無須安裝瀏覽器。

開發環境另安裝 `python -m pip install --require-hashes -r requirements-dev.lock.txt -r requirements-v3-test.lock.txt`，以 `python -m pytest v3_tests -q` 驗證 V3。本機預設 `python -m pytest` 保留 CLI 測試集，CI 會分別執行兩組。重新產生 V3 依賴鎖的命令位於 `requirements-v3.lock.txt` 開頭，更新後須在乾淨環境以 `python scripts/check_lock.py --manifest requirements-v3.txt --lock requirements-v3.lock.txt` 驗證。

## 測試

V3 另用 `python -m pytest v3_tests -q` 執行離線測試。前端建置、Vitest 和 Chromium 桌機與手機流程使用 [`frontend/.node-version`](../frontend/.node-version) 指定的 Node.js 26。詳見[前後端驗證步驟](web.md)。每次發行請依[發行指南](release.md)記錄該提交的通過、失敗與跳過數量。另以 `python3 scripts/smoke_compose.py` 驗證乾淨部署和重新建立容器後的資料保留。這些測試使用模擬資料，不代表真實網站或通知管道可用。

前置：先啟用 venv，runtime 與 dev 依賴皆以 hash lock 安裝（不要只裝浮動的 `requirements-dev.txt`）：

```bash
pip install --require-hashes -r requirements.lock.txt -r requirements-dev.lock.txt
# 或兩步分開安裝亦可（CI 即分開兩步）：
pip install --require-hashes -r requirements.lock.txt
pip install --require-hashes -r requirements-dev.lock.txt
```

`pip-audit` 不裝入上述主環境。CI 使用 Python 3.12 的同一個 audit job，分別以 `pip-audit --strict -r` 掃描 CLI 與 V3 執行期、開發、V3 測試及稽核工具共五份 lock；結果僅涵蓋該平台適用的 dependency markers。測試不需 `config.py`（`tests/conftest.py` 提供共用假 config）；`test_ignore_rules.py` 只需 PATH 中有 git executable（不需 git checkout／.git，tarball/解壓副本亦可：在系統臨時目錄建一次性 repo 驗證）。網路守門是 defense-in-depth 而非 sandbox：pytest session 期間，`tests/conftest.py` 於 import 時即安裝守門（涵蓋 collection／import 期），於 pytest session 主行程涵蓋 socket 連線（`connect`／`connect_ex`／`sendto`／`sendmsg`）與 DNS 解析（`getaddrinfo`／`gethostbyname`／`gethostbyname_ex`／`gethostbyaddr`／`getnameinfo`），阻斷非 loopback／非 AF_UNIX 的連線與非 loopback 的解析，loopback 與 AF_UNIX 放行（loopback 名稱僅精確白名單；`getaddrinfo`／`gethostbyname`(_ex) 委派後驗證回傳 IP 為 loopback，`gethostbyaddr`／`getnameinfo` 為輸入端檢查）；proxy 環境變數清除僅在 pytest session 內（大小寫不拘，session 結束還原）；經補載 conftest 的直接執行路徑同樣自 import 起清除至 process 結束（與守門範圍一致；無 sessionfinish 還原）。經補載 conftest 的直接執行（`python tests/test_*.py` 的 run_all 路徑），主行程自 import 起受守門至 process 結束（此路徑無 sessionfinish 還原）。不涵蓋：conftest import 之前的窗口、安裝前已保存的舊函式參照、`subprocess` 子行程、ctypes／原生呼叫：

```bash
python -m pytest tests              # 組合執行全部測試，共 2223 個（test_scraper 426 + test_request_ledger 117 + test_budget_policy 11 + test_run_schedule 241 + test_state_util 52 + test_ignore_rules 7 + test_telegram_flow 6 + test_conftest_network_guard 18 + test_check_lock 57 + test_ci_compileall 4 + test_domain_models 254 + test_settings_loader 655 + test_notification_util 96 + test_sanitize_util 8 + test_price_rules 203 + test_cli_settings 30 + test_doc_test_counts 3 + test_timing_policy 11 + test_jitter_integration 24）
python tests/test_state_util.py     # 狀態檔工具測試（52 個）
python tests/test_ignore_rules.py   # .gitignore 規則測試（7 個）
python tests/test_telegram_flow.py  # Telegram 查詢流程測試（6 個）
python tests/test_conftest_network_guard.py # 直接執行（該檔 __main__ 轉交 pytest；18 個）
python tests/test_doc_test_counts.py # 文件測試數守門 meta-test（3 個）
python -m pytest tests/test_check_lock.py   # 需以 pytest 執行（該檔無 __main__ 入口；57 個）
python tests/test_ci_compileall.py    # CI compileall 共用腳本測試（4 個）
python -m pytest tests/test_domain_models.py   # 需以 pytest 執行（254 個；V3 提醒使用的領域模型）
python -m pytest tests/test_cli_settings.py # JSON 與舊格式相容測試（30 個）
python -m pytest tests/test_timing_policy.py # 排程窗口與請求延遲策略（11 個）
python -m pytest tests/test_jitter_integration.py # CLI 排程偏移整合（24 個）
python -m pytest tests/test_settings_loader.py # 需以 pytest 執行（655 個；設定載入與舊任務遷移）
python -m pytest tests/test_price_rules.py   # 需以 pytest 執行（203 個；V3 價格規則引擎）
python tests/test_notification_util.py # 共用通知 adapter 測試（96 個）
python tests/test_sanitize_util.py    # 脫敏模組測試（8 個）
python tests/test_request_ledger.py   # 直接執行（該檔 __main__ 轉交 pytest；117 個）
python -m pytest tests/test_budget_policy.py # 共用請求額度與通知保留設定（11 個）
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
├── request_ledger.py     # 每日滾動請求預算帳本（預設每日 800 次，一般上限 720 次，.request_ledger.json；scraper 接線）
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
├── tests/test_scraper.py # 主爬蟲單元測試（426 個）
├── tests/test_request_ledger.py # 每日請求預算帳本測試（117 個）
├── tests/test_budget_policy.py # 共用請求額度與通知保留設定測試（11 個）
├── tests/test_run_schedule.py # 排程器單元測試（241 個）
├── tests/test_state_util.py # 狀態檔工具單元測試（52 個）
├── tests/test_ignore_rules.py # .gitignore 規則測試（7 個）
├── tests/test_telegram_flow.py # Telegram 查詢流程離線測試（6 個）
├── tests/test_conftest_network_guard.py # conftest 網路守門／fake_config 快照 meta-test（18 個）
├── tests/test_doc_test_counts.py # 文件測試數守門 meta-test（3 個）
├── tests/test_check_lock.py # check_lock.py 單元測試（57 個）
├── tests/test_ci_compileall.py # scripts/compile_all.sh 測試（空白檔名／路徑、非 git cwd、空清單守衛；4 個）
├── tests/test_domain_models.py # 階段一領域模型驗證矩陣（254 個）
├── tests/test_cli_settings.py # JSON 與舊格式相容測試（30 個）
├── tests/test_jitter_integration.py # CLI 排程偏移整合（24 個）
├── tests/test_timing_policy.py # 排程窗口與請求延遲策略（11 個）
├── tests/test_settings_loader.py # 階段一設定載入器測試（655 個）
├── tests/test_notification_util.py # 共用通知 adapter 單元測試（96 個）
├── tests/test_sanitize_util.py # 脫敏模組單元測試（8 個）
├── tests/test_price_rules.py # #3 階段一純規則引擎測試（203 個）
├── .github/workflows/ci.yml # CI（pytest + ruff + compileall + pip-audit）
├── .github/dependabot.yml # Dependabot（github-actions／pip 週期更新）
├── .gitignore            # 版控排除（config.py、credentials.py、__pycache__、log、state 檔）
├── SKILL.md              # AI skill 說明
├── LICENSE               # MIT
├── CHANGELOG.md          # 版本沿革
└── README.md             # 專案首頁
```

### 領域模型、設定載入器與價格規則

V3 已將領域模型和規則引擎接入提醒流程，管理命令透過載入器提取舊設定。單航線 CLI 使用 JSON 優先的設定流程，保留原有比價邏輯。各模組以標準函式庫實作，API 與儲存層使用的 Pydantic 契約見 [API 文件](api.md)。

- `domain_models.py`：frozen dataclasses——`SearchCriteria`（航線城市碼、日期範圍、艙等／人數）、`Money`（最小單位整數金額，由主要單位 `Decimal` 依幣別指數表換算）、`PriceObservation`（航線／日期的價格觀察，`observed_at` 須為 aware datetime）、`RunResult`（執行狀態與四類天數計數，含一致性不變量）、`TaskConfig`（單一監控任務設定）。
- `settings_loader.py`：`load_settings(directory=None)` 優先序為同目錄 `config.json`（未知鍵／損壞 raise `SettingsError`、不回退），否則以 AST 字面量萃取 `config.py`（絕不 exec／import，非字面量指派的已知欄位列入 `Settings.skipped_fields`）；回傳欄位對照 `config.py.template` 全部 15 欄位的 `Settings` 快照，並以 `source`（`'json'`／`'py'`）標記來源。`convert_config_py_to_json` 可將 `config.py` 遷移為排序鍵、權限 0600 的 `config.json`（0600 僅 POSIX 保證；原生 Windows 權限由父目錄 ACL 決定，見下方權限說明），拒絕覆寫既有目標（`force=True` 除外）。⚠️ 注意：產生的 `config.json` 仍含有與 `config.py` 相同的機密欄位明文憑證（LINE／Gmail／Telegram token 等），雖已由 `.gitignore` 涵蓋且寫入權限 0600（POSIX；原生 Windows 不保證，見下方權限說明），仍絕不可提交／分享；若 `config.json` 損壞，`load_settings` 絕不回退至 `config.py`，須修復或移除該 JSON 才能復原。
  - **驗證**。JSON 使用 `Settings` 的嚴格型別與數值下限，舊版可接受的數字字串可能無法轉換。單航線 CLI 仍檢查日期、來源、城市和查詢量，排程器與查價程式共用來源及延遲計算。
  - **權限**。CLI 讀取 JSON 前會確認權限。轉換器在 POSIX 建立 0600 檔案，Windows 請使用 WSL 並確認實際檔案權限。
  - **遷移範圍不對稱（刻意）**：convert 只遷移已知欄位，未知 `config.py` 指派（含拼字錯誤的欄位名）會靜默捨棄，而 JSON 未知鍵會被拒絕——py 檔合法持有輔助變數，JSON 則無此需求。
  - **AST 殘餘（包括但不限於）**：掃描追蹤之外的間接形式以 AST 掃描仍無法完全偵測，包括未知／匯入函式引數、遞移 helper 呼叫（helper 內再呼叫他函式傳入參數）、helper 本體內別名（`y = x` 後改寫 `y`）、helper／lambda 參數預設值捕獲欄位（呼叫端未傳入參數時）、變數 tuple／dict 解包與 `for`／`with` 迭代、comprehension 來源、helper 內巢狀函式呼叫、星號目標清單元素存取（`_rest[0].append(...)`）、非字面量 `**` dict 解包身分、`getattr(FIELD, 'append')` 動態分派、經容器變數取得的函式呼叫；效能前沿：備援根增刪／屬性儲存與查閱交錯時，每次查閱須重算備援聯集（快取失效前沿），成本隨備援集大小成長。convert 前請人工檢視 `config.py`。
- `price_rules.py`（V3）：純函式價格規則引擎——`WatchRule`（per-task frozen 設定：目標價整數最小單位門檻、歷史新低的絕對／百分比最小跌幅、相對跌價門檻、`baseline_window_days`、`range_lowest`、`cooldown_seconds`、`rearm_pct`；至少啟用一條子規則，`target_price_minor=0` 為合法永不觸發邊界，bool 混入與浮點／非有限百分比拒絕）、`AlertEvent`（命中事件快照：航線 criteria 與出發日、現價／比較價 Money、跌幅、`reasons`、`cooldown_until`、`booking_hint` 由 `evaluate_*` 恆填 `None`，呼叫端可選補入且呈現時須明示未保證可下單）、`evaluate_rule`／`evaluate_rules`（多規則命中同一觀測合併為一事件：`rule_id` 僅記錄首個命中規則、`cooldown_until` 取最大冷卻、disabled 跳過、歷史以 `history_key(observation)` 分桶絕不混比，回傳 `(criteria, currency, source, semantics)` tuple，不含 `task_id`；V3 另依任務與航線隔離歷史）、`is_in_cooldown`／`should_rearm`（無狀態純判定，V3 由持久化歷史與事件重建判斷狀態；合併事件冷卻應以 UTC 瞬間直接比對 `event.cooldown_until`）。語意釘選：首筆觀測僅建基準（目標價除外不觸發）、歷史新低為同出發日嚴格新低且絕對與百分比門檻皆給時須同時滿足、相對跌價基準為近 N×24 小時內最後一筆同日有效價（非 median）、區間最低跨同 criteria 不同出發日且平手不觸發、零價歷史與零價現價不參與／不觸發、`observed_at`／冷卻／近 N×24 小時窗口皆以 UTC 瞬間比較，不受 DST 回撥／跳時影響；V3 由 `backend.alerts` 讀取資料庫，呼叫純函式並記錄事件。實際啟用的規則和通知選項見[提醒與重試](alerts.md)。

### 依賴 lock 重產（uv 0.13.5）

V3 另有執行與測試鎖，請依檔頭命令在 Python 3.12 環境重產，並參閱[前端與服務測試](web.md)。下列三份 CLI lock 的產生器版本為 `uv 0.13.5`。重產時須使用該版本，並依各 lock 檔頭實際記錄的指令逐份執行（切勿以單一指令套用到三份）：

```bash
# runtime lock（requirements.lock.txt 檔頭）
uv pip compile requirements.txt --generate-hashes --universal --python-version 3.10 --output-file requirements.lock.txt
# dev lock（requirements-dev.lock.txt 檔頭；以 runtime lock 為 constraint，須先重產 runtime lock）
uv pip compile requirements-dev.txt --constraint requirements.lock.txt --generate-hashes --universal --python-version 3.10 --output-file requirements-dev.lock.txt
# audit lock（requirements-audit.lock.txt 檔頭）
uv pip compile requirements-audit.txt --generate-hashes --universal --python-version 3.10 --output-file requirements-audit.lock.txt
```

dev lock 檔頭雖記有 `--constraint requirements.lock.txt`，但其根套件與 runtime 根套件實際不交疊（見 `requirements-dev.txt` 檔頭註解），故無交疊版本可供約束；三份 lock 的一致性由 CI 分別安裝並以 `scripts/check_lock.py` 分別驗證保證，不依賴該 constraint 參數。重產後請依 CI 流程跑 `check_lock.py` 三組檢查再提交。

## 每日真實航班查詢

Daily flight probe 預設不查價。只有上游 main 且儲存庫變數 `DAILY_FLIGHT_ENABLED=true` 才允許台北時間每日 09:17 的排程與手動執行。其他分支、fork 或未啟用時手動觸發會明確失敗，不查價也不建立 Issue。每輪從 TYO、OSA、SEL、HKG、BKK、SIN、SGN、LAX、LON、SYD 抽一個目的地和 Ct 或 EzTravel 一個來源，查詢台北出發、45 天後的單程，最多一次 POST，不重試。

### 啟用條件與停查

先確認服務方允許自動查詢及限制的適用範圍。CI 有獨立狀態，不會讀取或更新部署環境的帳本。如果任何帳戶或全域限制可能跨環境生效，應保持關閉，直到確認可獨立執行。不要為了驗證設定直接重跑真實查詢。

1. 由維護者準備專用的私有 GitHub 儲存庫，在 main 的根目錄建立 `probe.json`，初始內容為 `{"status":"ready"}`。僅允許受信任的管理員及探測工作寫入。將 `owner/repo` 設為本專案 Actions 變數 `PROBE_STATE_REPO`。
2. 使用只授權該私有庫、只有 Contents 讀寫和必要中繼資料讀取權限的細粒度權杖，在本專案建立 [Actions Environment](https://docs.github.com/en/actions/concepts/workflows-and-actions/deployment-environments) `daily-flight-state`，只允許受保護的 main 分支，禁止標籤與其他分支，將權杖存為該環境專屬的 secret `PROBE_STATE_TOKEN`，不要在儲存庫或組織層級設定同名權杖。工作使用 `deployment: false`，不建立部署紀錄，請勿使用不相容的自訂部署保護規則。不要授權寫入此公開專案。確認設定、存取許可及沒有待處理限制後，才由維護者啟用上述開關。
3. 每次執行（含重跑）先讀取狀態並以檔案 SHA 條件寫入唯一的 `in_flight` 預約。檔案缺失、格式錯誤、寫入失敗、版本衝突或上輪未確認結束時，禁止新請求。401、403、不可驗證或過長的限制須人工處理。有效 429、503 等待時間至少 300 秒，跨日仍有效。若請求可能已送出但沒有可驗證的最終 HTTP 狀態，保留 `in_flight`，後續執行不會再次查價。預約或結果寫入中斷時也不自動重設。
4. 401、403 若有可驗證的時間，私有檔會保留狀態碼、起訖時間與期限來源（`parsed` 為服務方指定，`absent` 為未提供時的本機預設），不保存原始標頭或回應。到期仍禁止自動恢復。缺少證據或期限遭截短時，不得推算解禁時間。人工復原時先停用開關，確認所有工作已結束，核對私有庫版本紀錄、服務方許可和完整等待期限。無法核對就保持停查。只有確認可以恢復後才將狀態改回初始值。關閉公開 Issue 不會解除停查。

### 回報與離線測試

查詢在送出前及串流分段讀取時檢查 60 秒期限。連線和讀取分別計時，進行中的讀取可能在期限後才返回，整個查詢步驟另設 3 分鐘逾時。送出前期限耗盡會回報 `timeout`，不發送請求。正常空結果不告警。部分解析異常仍會失敗，例如 OSA 回應可能含未核對的 UKB 航程。安裝失敗、工作逾時或取消且沒有診斷時，報告工作使用 `workflow-error`。手動取消也可能回報；若整個 workflow 被強制取消、報告工作本身無法啟動或 GitHub API 無法使用，不能保證建立 Issue，請核對 Actions 紀錄。

報告工作只讀程式碼並寫入 Issues。每種錯誤以最早未鎖定且開啟的同類 Actions 機器人 Issue 追蹤，依執行 ID 與查詢工作的嘗試次數避免重複留言，僅重跑報告時不重複紀錄。合併舊 Issue 前先雙向連結，部分失敗可重跑報告工作補齊。請勿公開原始回應、票價或權杖。離線驗證使用 `python -m pytest v3_tests/test_daily_flight*.py -q`。
