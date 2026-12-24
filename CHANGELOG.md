# 版本沿革

[回首頁](README.md) · [發行指南](docs/release.md) · [貢獻指南](CONTRIBUTING.md)

## 📝 Changelog

### [Unreleased]

以下整理本儲存庫自 `v1.0.0` 以來的變更。升級前請先閱讀[升級與回滾指南](docs/upgrade-from-v1.md)。

#### 升級前必讀

- `GET /api/v1/health` 的 `daily_limit` 現在可為 `null`，`pause_reasons` 新增 `general_budget`。使用嚴格型別的客戶端請先驗證[兩種額度回應](docs/api.md#健康資訊客戶端升級)。

- **資料庫**從 `0005` 遷移至 `0009`。先停止排程、CLI、Web 和 Worker，備份整個私有資料目錄，在副本演練還原與升級。同步更新 Web 和 Worker，保留最新請求帳本和冷卻狀態。舊版未綁定收件設定的投遞不會自動補送，請核對[收件設定](docs/alerts.md#收件設定變更)。
- **自訂 API 客戶端**請先暫停用舊版編輯任務。寫回時漏送 `alert_ttl_minutes` 會把提醒有效期重設為 1440 分鐘。請核對 [OpenAPI](docs/openapi.json) 並完成[改名測試](docs/upgrade-from-v1.md#自訂-api-用戶端)。超過 JavaScript 安全整數範圍的票價改以十進位字串傳回，單位仍為新台幣百分之一元。損壞的事件或投遞紀錄可能有 `null` 欄位。出發日已全數過期的任務在沒有進行中或排隊工作的情況下，手動入隊會收到 HTTP 409。

#### 監控與提醒

- CLI 與 V3 可以分別啟用[排程時間隨機偏移與請求間隨機延遲](docs/worker.md#排程時間隨機偏移)。兩者預設關閉。每輪偏移以原訂時間為基準，重啟後可重抽。[CLI 設定說明](docs/cli-reference.md)涵蓋排程狀態檔及延遲上下限。（#145）

- [V3 即時票價提醒](docs/alerts.md#如何閱讀即時提醒)優先顯示航線、日期和票價。Telegram 加入粗體與訂購連結，LINE 使用 Flex 卡片，Email 同時提供 HTML 與純文字版本。
- 工作台可[匯入單程網址](docs/web.md)，預覽條件後建立任務。明細任務可[限定直飛](docs/detail.md#僅查直飛與航班資訊)，顯示最低價對應的可用航班資料及與歷史低點的價差。（PR #51、#52）
- 固定單日明細任務可在來源完整時通知[跨來源首價和歷史新低](docs/alerts.md#跨來源最低價)，也可設定一次性觀察期和去回程配對。Telegram 可傳送期末統計及每日摘要。停機備份時請保留 `reports.json`，SQLite 備份不包含此檔。（PR #52、#53）

- **查價與歷史**。明細任務跨輪接續未查完的日期和來源。離線日曆匯入可先預覽並檢查缺漏日期。日曆與歷史圖採用一致的比價條件，排程會略過已過期的任務，編輯時可預覽下次執行時間。（PR #16–#19）
- **通知**。Worker 在送出前重新核對時效。仍有效且收件設定相符的投遞耗盡重試後，可手動補送一次。個別損壞的投遞會被隔離，部分完成和失敗告警的冷卻檔分別驗證。系統時鐘恢復後會在下次輪詢重試提醒評估。（PR #15、#20、#25）
- **工作台**。新增 Worker 進度、通知積壓與全站查價額度，連續部分失敗告警預設關閉。登出時會處理失效的 CSRF 權杖。輪詢短暫失敗時保留編輯草稿，舊儲存請求完成後不會關閉新表單。（PR #21、#28、#38）
- **單航線 CLI**。查價前確認請求已記入帳本，排程器指定設定版本時仍有預設逾時。跨午夜送出前逐批排除已過期票價，並更嚴格核對查價與 Telegram 回應。（PR #26、#27、#39）

#### 維護與部署

- **資料維護**。可查詢容量、預覽清理範圍，並在驗證備份後清理符合條件的執行紀錄。排隊快照損壞時該輪標記為 `config_error`，Worker 可接續下一筆工作。（PR #22、#40）
- **建置與發行**。容器改用 Python 3.15，前端使用 Node.js 26 與 TypeScript 7，更新 SQLAlchemy 2.1 和相依鎖檔。CI 核對版本和提交。新增[手動容器流程](docs/release.md)，分別驗證 Linux amd64、arm64，產生 SBOM 並掃描映像，預設不推送。（PR #14、#23、#24、#41）
- **文件**。[首頁](README.md)保留入門步驟，進階 CLI、通知、維護及開發說明移至主題文件。（PR #42）

CLI 測試共 2223 個（test_scraper 426 + test_request_ledger 117 + test_run_schedule 241 + test_state_util 52 + test_price_rules 203 等）。

## 原專案開發紀錄（Changelog）

以下日期、版本與議題編號沿用原專案的開發紀錄，與本儲存庫的發行版本分開。實際操作請以[目前文件](README.md)為準。

### 2026-12-16
- **通知結果詳細化與標頭加固（#10 前置切片）**：新增 `scraper.send_notification_text_detailed` 完整 `NotificationResult` API，bool 相容包裝回傳 `.any_sent`；Email own 欄位單次快照並由快照派生送出值，header 拒絕 C0/C1/DEL 控制字元；`FROM_CITY`／`TO_CITY` 型別或格式錯誤改為 exit 1、零查詢。
- **每日滾動請求預算（#6／D3）**：跨輪累計的自然日（`time.localtime` 本地日期，手動與排程須同 `TZ`）實際嘗試上限 800 次（常數 `DAILY_REQUEST_BUDGET=800`）；開輪預檢「已用 + 計劃 > 800」整輪 rc7 拒絕、零查詢，且每次查詢前鎖內呼叫 `record_attempt(..., budget=DAILY_REQUEST_BUDGET)` 原子閘門記帳——若跨午夜／時鐘變動致 `used + 1 > 800`，`BudgetExhausted` 不寫入不計次並潔淨停輪（保留已取得便宜票、維持 `2/3/4 > 7 > 8` 優先序，mid-round 停止歸因與 `ledger_record_failed` 分開呈現）；順序為鎖 5/6 > 日期錯誤 rc1 > Retry-After 冷卻 rc7 > 帳本讀取／無歷史回撥 fail-closed rc7 > 預算 rc7；帳本 `.request_ledger.json`（與狀態檔同目錄、僅 POSIX 保證 0600，schema `version=1` 含選填 `history` 最近 7 日／讀取至多 16 筆且 `key < date_local`，缺欄位與舊版相容、顯式 `null`／非法值視同損壞）跨日自動重置。帳本缺檔時可初始化，既有帳本損壞、重複鍵、未知版本、超過 64 KiB、非一般檔案或讀取錯誤時保留原檔並停止查詢。時鐘回撥至 `history` 內日期沿用並僅更新 `history[today]`（`date_local`/`used` 單調不倒退），回撥至無可驗證歷史日期則拋 `UnverifiableClockRollbackError` fail-closed（`EZTRAVEL_STOP_REASON=clock_rollback_unverifiable`、不重發額度亦不動帳本，並觸發排程器失敗通知）；無 `fcntl` 平台下 singleton 與 `state_lock` 皆為 no-op；排程器僅對 `daily_budget_exhausted` 與 `partial_failure_alert_delivered` 記 `INFO`、不發失敗通知且不消耗告警冷卻（後者表示爬蟲端已送達部分失敗告警），其餘 5 個 `EZTRAVEL_STOP_REASON` token（`ledger_read_failed`、`ledger_record_failed`、`clock_rollback_unverifiable`、`rate_limit_cooldown`、`rate_limited_stop`）與未帶／無效標記 rc=7 仍發失敗通知（詳見「每日請求預算」段）。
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
- **測試**：組合 `python -m pytest tests` 修復可跑（共 162 個：`test_scraper` 112、`test_run_schedule` 43、`test_state_util` 7），單檔直接執行亦可；測試數自 V2.1 時點的 49 個成長至 162 個。（162 為 V2.2 時點數值，已由現行 2223 個取代，見[現行測試](docs/development.md#測試)。）- **脫敏加固**：`sanitize_util` 管線加固（含截斷邊界洩漏防護、URL 編碼變體與鍵值情境遮蔽）。
- **狀態檔**：scraper／排程器狀態寫入改走 `state_util` 的 flock 讀-合併-寫與原子寫入，避免舊快照互覆。- **查詢與通知**：API 查詢改為 fail-closed（回應結構/價格解析異常不誤判成功）；通知憑證/格式驗證（LINE、Telegram token 與 user ID 形狀、佔位符視為未設定）。
- **排程逾時與韌性**：單次逾時公式改為 `max(600, int(days × 有效資源數 × (30+有效延遲秒數)) + 300)`（`days` 夾於 62／400 天，與 400 天硬上限對齊；預設 31 天 2203s ≈ 37 分鐘、62 天 4106s ≈ 68 分鐘；此處 30s／2203／4106 數值已由現行 (60+delay) 公式取代，見[現行排程器逾時說明](docs/cli-maintenance.md)）；排程器加固（singleton 鎖、啟動即執行、config 無法 import 時僅記 log 不發送失敗通知），只設定 Email 時排程器失敗通知不會送達（該路徑僅 LINE／Telegram；此點已由 V2.3 的共用 adapter 與排程器 Email 管道取代）。

### [V2.1] - 2026-11-17（複審修復）
- **正確性**：`REQUEST_DELAY` 僅最後一個 API 請求不延遲（修正最後一天兩次請求之間無間隔的缺陷）；`TO_EMAIL` 補占位符（`RECEIVER_` 前綴）／空值檢查（與其他管道一致）
- **可用性加固**：通知憑證 `str()` 轉型（未加引號的數字 chat_id 等設定值不再讓通知路徑崩潰）；`head.code` fail-closed（接受 `0`／`'0'`／`'0.0'`）；`TARGET_PRICE`／`REQUEST_DELAY` 拒絕 nan/inf；`FROM_CITY`／`TO_CITY`／`START_DATE`／`END_DATE` 設定值轉型防呆
- **送達閘**：便宜機票通知與「全部查詢失敗」告警改為僅在至少一個管道送達時才寫入去重／冷卻狀態，送不出去就下次執行重試（與排程器語意一致）；Telegram body 非 dict 不再拋 AttributeError；解析錯誤與排程器系統錯誤訊息截斷並轉單行（防 log 注入）
- **全掛偵測修補**：價格全部解析失敗（有航班資料但價格型別改變）改判查詢失敗，全掛時會觸發警報而非靜默回報成功
- **脫敏終端防護**：`sanitize()` 最終步統一剝離 C0/C1 與 U+2028/U+2029 控制字元（保留 `\n` 利於多行通知）；config 載入失敗不再輸出 traceback 原始碼行；state 檔預設 0600。
- **脫敏**：抽出唯一 `sanitize_util.py`（消除 scraper／排程器雙份實作的不一致風險）；config 無法 import 時退回**盡力而為**的樣式遮蔽（不保證涵蓋任意形狀，主要防線是 secrets.values 精確替換）；fail-safe 不變
- **依賴**：LINE 改走 raw HTTPS（`/v2/bot/message/push`），移除 `line-bot-sdk`（requirements 僅 `requests`、`schedule`）
- 舊版曾發生憑證誤提交事件，處理方式與遷移提醒見 [安全說明](SECURITY.md)。
- **測試**：11（基線）→ 49 個離線測試為 V2.1 時點的數值（當時；V2.2 時點 162 個，見 V2.2）（非字串憑證、送達閘、62 天上限、sanitize 單一來源與 fallback、惡意 head.message、價格非有限值、scheduler 冷卻／送達閘／逾時推導…）（49／162 均為各時點數值，已由現行 2223 個取代，見[現行測試](docs/development.md#測試)。）- **排程逾時**：單次執行逾時依 config 日期範圍動態推導（天數 × 來源數 ×（30s 請求 + 間隔）+ 300s 緩衝，下限 600s，並夾於 62 天推導值，除非 `EZTRAVEL_ALLOW_LONG_RANGE=1` 放行 400 天）；31 天逾時 2203s ≈ 37 分鐘（實際執行約 2–4 分鐘），62 天逾時 4106s ≈ 68 分鐘，不會被截斷（此處數值已同步為現行公式；V2.1 當時緩衝為 +120 秒，現行公式見 V2.2）（註：30 秒公式與 2203／4106 已被現行 60 秒公式取代，見[現行排程器逾時說明](docs/cli-maintenance.md)。）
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
