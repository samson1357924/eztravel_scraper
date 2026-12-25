# 機票監控 API v1

管理介面和 API 共用同一來源。瀏覽器透過 REST 輪詢 SQLite 中的任務、執行進度與觀測結果。重新整理頁面或重新啟動 API 都不會啟動爬蟲。只有獨立的 [Worker](worker.md) 會執行排程、查價及送出通知。

## 本機啟動

先在 Linux 依 [README](../README.md) 安裝 V3 依賴。在專案根目錄使用相同的非 root 帳號執行下列命令。已有資料時，請先[備份](maintenance.md)。首次設定密碼後，日常啟動可直接執行最後一行。

```sh
(cd frontend && npm ci && npm run build)
python -m backend.cli --data-dir monitor-data init
python -m backend.auth --data-dir monitor-data
python -m backend.api --data-dir monitor-data --dist frontend/dist
```

開啟 [本機管理介面](http://127.0.0.1:8000)。在另一個終端機執行 `python -m backend.worker --data-dir monitor-data` 才會處理佇列。正式執行只需要前端建置產物，不需 Node.js。省略 `--dist` 可單獨啟動 API。靜態目錄只應放前端產物，必須與私有資料目錄分開。SPA 深層連結會載入首頁，未知的 `/api/` 路由會回傳 JSON 錯誤。

預設監聽 127.0.0.1，可用 `--port` 變更連接埠。遠端請使用 HTTPS 反向代理，指定 `--public-origin https://monitor.example.com`，保留原始 Host 與 Origin，並隔離後端埠。容器發布、密碼重設及工作階段限制見[管理員登入](auth.md)。

## 呼叫方式

管理路徑的共同前綴為 `/api/v1`。下表省略前綴。根路徑另有兩個無須登入的檢查。

- `GET /healthz` 確認 Web 程序能回應，回傳 `{"ok":true}`。
- `GET /readyz` 檢查監控資料庫的遷移版本、必要表格和欄位，以及登入資料庫與管理員設定。就緒時回傳 HTTP 200 與 `{"ok":true}`，檢查失敗時回傳 HTTP 503 與 `{"ok":false}`。公開回應不含故障細節。

就緒檢查為讀取檢查，不保證資料庫可寫或登入流程可用；必要檔案缺失時冷啟動可能直接失敗而無法回應。兩項檢查都不會查票或要求 Worker 在線。登入後可透過 `GET /api/v1/health` 查看 Worker 狀態。

1. 以同源 `POST /login` 傳送 `{"password":"…"}`。瀏覽器保留 HttpOnly Cookie，應用程式只在記憶體保存回應中的 `csrf`。
2. 後續同源要求一律攜帶 Cookie。重載頁面可透過 `GET /session` 取得目前的 `csrf`。除登入外，所有寫入操作都須帶 `X-CSRF-Token`。寫入時必須有符合來源的 Origin，瀏覽器會自動送出。
3. 有內容的請求使用 `Content-Type: application/json`，上限 65,536 位元組，須有已知長度，不接受分塊傳輸。登出使用 `POST /logout`。

網頁登出若因另一分頁更換工作階段而收到 403，會重新讀取目前工作階段並重試一次。若仍失敗，畫面會顯示登出未完成；請重試，不應假設伺服器工作階段已失效。

若另一分頁在登出請求送出後同時登入，瀏覽器仍會依回應到達順序套用 Cookie。若新分頁隨後顯示工作階段已失效，請重新登入。

例如在登入後的同源頁面，以下程式建立一個停用排程的日曆任務，然後讀取任務。此範例會寫入資料庫。

```js
const api = "/api/v1"
const session = await fetch(api + "/session")
if (!session.ok) throw new Error("請先登入")
const { csrf } = await session.json()
const result = await fetch(api + "/tasks", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
  body: JSON.stringify({
    name: "關西", origin: "TPE", destination: "KIX",
    mode: "calendar", rolling_days: 30, enabled: false
  })
})
if (!result.ok) throw new Error((await result.json()).error.message)
const task = await result.json()
const saved = await fetch(api + "/tasks/" + task.id)
```

## 資源

| 方法與路徑 | 用途 |
| --- | --- |
| GET /health | Worker 心跳、排隊數、下次排程、最近成功與失敗、每日用量與冷卻狀態。用量無法讀取時可能為 null，詳情見[明細查詢](detail.md)。 |
| GET /tasks、GET /tasks/{id} | 取得任務清單或指定任務，含設定 spec、版本 version 及下次執行時間。清單另有 latest_status，表示每個任務最近一次執行的狀態，尚未入隊為 null。 |
| GET /tasks/{id}/reliability | [查價可靠性](reliability.md)。依輪次入隊時間與設定快照統計明細來源。省略 `scope` 包含所有提醒範圍，指定 `all` 則只計選擇全部航程的輪次。同一任務可能包含不同航線，`version` 僅核對目前版本。`retry_recovery` 以有觀測紀錄的重試為分母，已送出但在寫入前中止的重試不計入，可能高估恢復率。 |
| POST /tasks | 直接送出 CreateTaskSpec。固定日期使用 start_date 和 end_date，滾動日期使用 rolling_days。明細最多 62 天，日曆最多 366 天。明細間隔為 5 至 525600 分鐘；日曆至少 60 分鐘，省略時為 60 分鐘。 |
| PUT /tasks/{id} | 以 `{"spec":{…},"version":1}` 取代完整設定。停用時將 spec.enabled 設為 false。已入隊的工作沿用原本的設定快照。 |
| DELETE /tasks/{id}?version=1 | 以目前版本刪除任務。若仍在排隊或執行，須先取消並等待結束。歷史紀錄仍會保留，排隊或重試中的通知仍可能送出。 |
| POST /tasks/{id}/runs | 手動入隊。若同一任務正在排隊或執行，回傳現有工作。停用排程也可手動入隊。若沒有既有工作且任務時區的最後出發日已過，回傳 409，請先修改日期。 |
| POST /tasks/{id}/notification-simulation | 以未儲存的 `spec` 和歷史區間模擬通知規則。僅本機讀取，不會建立正式工作或通知。 |
| GET /runs、GET /runs/{id} | 清單可帶 task_id。單筆含狀態、completed、planned、requests 及錯誤代碼。 |
| POST /runs/{id}/cancel | 取消排隊或要求執行中的工作在安全位置停止。請輪詢狀態確認結果。 |
| GET /tasks/{id}/calendar | 必填 start、end，含首尾最多 366 天。依目前航線、模式與來源列出各日最新觀測。low_minor 只採計可比較的完整觀測。 |
| GET /tasks/{id}/calendar-status | 僅限日曆任務。可帶 version。依任務時區略過已過出發日，檢查本機匯出檔與覆蓋率。不建立觀測、不查價。 |
| GET /tasks/{id}/prices | 依目前航線、模式與來源篩選後再分頁。指定已移除的來源會得到空陣列。可選出發日 start、end、source（Ct 或 EzTravel）及觀測時間下限 observed_since（含）。 |
| GET /tasks/{id}/price-trend | 必填 departure_date，選填 source 和 version。依來源回傳保留歷史中的月低點與高點，不分頁。 |
| GET /events | 依建立時間由新到舊列出提醒與各管道 deliveries。可帶 task_id。若儲存的通知內容或建立時間損壞，對應的 `payload` 或 `created_at` 回傳 `null`，仍保留該筆投遞摘要與分頁位置。投遞資料損壞時，`channel` 和 `updated_at` 可為 `null`，不提供補送。每筆投遞含 failure_reason 和 recovered_at，未發生時為 null。 |
| POST /deliveries/{id}/recover | 傳入 `{"confirm":true}` 將仍有效且收件設定未變的 exhausted 投遞排入一次補送。回傳 Delivery。重複操作或不符條件回傳 409，找不到投遞或任務已刪除回傳 404。 |
| GET /channels | 只提供管道名稱、是否已設定、是否啟用及測試狀態。 |
| PUT /channels/{channel} | `{"enabled":false}` 保留原有憑證。新增或更換憑證需附完整 values 物件。 |
| POST /channels/{channel}/test | 對已啟用的管道排入測試通知。成功僅代表已受理，請再讀取管道狀態。 |

管道 values 各欄均為字串。line 需要 LINE_CHANNEL_ACCESS_TOKEN、LINE_USER_ID，telegram 需要 TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID，email 需要 GMAIL_USER、GMAIL_PASSWORD、TO_EMAIL。請勿將憑證放入網址。

`mode=calendar` 可另傳嚴格布林值 `live_calendar=true`，明確選用即時查詢。舊任務或未指定時為本機匯入，回應省略 false。更新即時日曆時請保留該欄或明確改為 false（省略會回傳 409 `flight_filter_omitted`）。即時日曆不可查詢離線匯入狀態，該端點會回 422。來源固定為 EzTravel，資料仍屬未驗證日曆參考價。

即時日曆每個雙月視窗一筆固定 POST 請求（停用環境變數代理、不跟隨轉址、`Accept-Encoding: identity`、以 `decode_content=False` 進行有界串流讀取；嚴格驗證 `Transfer-Encoding`／`Content-Length` 互斥與唯一性、長度相符，以及 RFC 9112 分塊格式〔以 `read1` 緩衝讀取器逐次讀取並於前後檢查期限與取消，單塊及累計區塊大小上限 8,000,000 bytes，所有區塊大小行、區塊結尾 `\r\n`、零長度結束區塊、最多 100 行 trailer 與最終 `\r\n` 等控制中繼資料合計上限 65,536 bytes，拒收 chunk extension、變更框架的 trailer 與 `Retry-After` trailer，完成後關閉底層串流不重用連線〕；於分塊結束 `\r\n` 驗證後的 `http_resp.close()`、回應結束時的 `response.close()` 與 `request_prices()` 結束時對 `CalendarSession` 呼叫的 `session.close()`／`CalendarSession.__exit__()` 清理期間會透過 `_safe_close` 抑制 `Exception`〔不抑制 `BaseException`、讀取／框架／gzip／解析錯誤、期限、取消或停查持久化失敗〕，以免關閉失敗遮蔽 `StopQuery`、`access_page` 寫入與診斷或已驗證完成的單次 HTTP 200 回應；並透過 `urllib3.util.response.assert_header_parsing` 驗證底層 `response.raw._original_response` 與 `response.raw._fp`〔若為 `http.client.HTTPResponse`〕的 `msg` 標頭解析狀態〔要求 `isinstance(msg, http.client.HTTPMessage)`，並拒收 `msg.is_multipart()`、非空 `msg.get_payload()` 或 `msg.get_unixfrom() is not None`；讀取／檢查時的非預期例外皆 fail-closed〔缺省屬性視為不存在〕，`scripts/live_calendar.py` 本身不記錄原始標頭或解析錯誤文字；`CalendarSession.send()` 為單次使用並由 `request_prices()` 進入請求後結束〔含例外〕即關閉〔`capture()` 亦以 `with CalendarSession() as session:` 確保關閉〕，且僅在 `CalendarSession.send()` 執行期間對 `urllib3.connection` 掛載以執行緒為範圍、含引用計數的 logging 過濾器以遮蔽 `HeaderParsingError`／`TypeError`／`"Failed to parse headers"` 日誌紀錄〔不含原始 URL、標頭、token 或 traceback，該執行緒離開時停用遮蔽，引用計數歸零即自 logger 卸載〕；其他 logger〔如 `urllib3.connectionpool`、`http.client`、`requests`、自訂 adapter〕以及 `CalendarSession.send()` 以外的呼叫仍由部署環境控管〕，HTTP 200 若檢出標頭解析缺陷、未解析資料、非預期 MIME／`From ` 內容或非 `HTTPMessage` 會於讀取內容前 fail-closed 並保留 `detail_in_flight`，並於所有 HTTP 200 讀取內容前核對 `Trailer` 宣告〔核對 `response.headers` 與 `Mapping` 型別 `response.raw.headers`，拒收 `Content-Encoding`／`Transfer-Encoding`／`Content-Length`／`Retry-After` 及非確切 `str`、非 ASCII 或無效 RFC 9110 field-name 值，失敗保留 `detail_in_flight`〕；未辨識的 HTTP 200 HTML（`unexpected_html`）與無效／無法解析／矛盾的 HTTP 200 JSON（`response`）亦不解除 `detail_in_flight`〔`releasable=false`，待人工核對，不偽造 HTTP 403 或 `Retry-After`；`access_page` 專指已確認的 Incapsula 驗證頁〕；僅接受單一 `identity`〔或缺省／空值〕，並嚴格解碼單一成員 `gzip`／`x-gzip` 且驗證 CRC32／ISIZE，拒收其他／串接編碼或截斷尾碼；`response.raw.headers` 讀取錯誤或非確切 `str` 鍵在 chunked HTTP 200 讀取內容前即 fail-closed 並保留 `detail_in_flight`，非 chunked HTTP 200 則於讀取內容前略過〔有效 JSON 可照常處理，若為 `access_page` 則標記 `Retry-After` 為 `unreadable`〕；401／403／429／503 遇上述標頭解析缺陷、未解析資料、非預期 MIME／`From ` 內容、非 `HTTPMessage` 或 `raw.headers` 問題時皆會保留實際 HTTP 狀態與停止來源〔不讀取回應內容〕，並標記 `Retry-After` 為 `unreadable`／`clock_unavailable=True`〔不信任較短預設值或較早出現的單一 `Retry-After`〕〔`access_page` 在 chunked 與非 chunked 皆會因 `raw.headers` 重複 `Retry-After` 標記 `unreadable`；401／403／429／503 亦會對 `raw.headers` 重複 `Retry-After`、初始標頭錯誤／重複 `Retry-After` 及 `Trailer` 宣告 `Retry-After` 或異常／非確切 `str`／非 ASCII 值標記 `unreadable`／`clock_unavailable=True`，單一無效 `Retry-After` 值仍依既定規則解析〕），與明細共用鎖、額度、冷卻、`detail_in_flight` 與停查保護（含 `access_page`）。Worker 使用城市代碼、單程和 `direct_only` 指定的直飛條件，不指定機場，並拒絕回應中若夾帶與查詢條件矛盾的可選欄位；但因回應未必回傳所有條件欄位，仍維持 `verified=false`。回傳的新台幣整數金額轉成 `price_minor`（百分之一元）。有效視窗內沒有報價的日期記為 `blank`，不以本機匯入或明細補價。

查詢日曆匯入狀態時，請按需讀取，避免週期性輪詢。每個 API 程序同時只允許一次掃描。忙碌、掃描超過兩秒的合作式期限、資料夾無法安全讀取或有效匯出內容衝突時回傳 503。沒有資料夾視為尚未匯入。個別無法使用的檔案計入 `skipped_files`。

- `checked_at` 是本次檢查時間。`last_success_at` 是目前任務版本最近一次完整或部分取得有效結果的 Worker 結束時間，含售罄。重讀同一份匯出也能成功，請以 `windows` 的 `observed_at` 判斷各視窗資料時間。`valid_until` 為觀測後七天，超過即失效。時間戳皆為 UTC。
- `fresh_days` 計算有效的有價及售罄日，除以 `total_days` 即為覆蓋率。已全部過期的任務會回傳零天。`missing_dates` 列出仍需匯入的所有日期，含過期的 `stale_days`。
- `source` 為 EzTravel。本機讀取的 `http_requests` 為 0，取得原始匯出的 `source_requests` 未知，以 null 表示。

### 通知模擬

`POST /api/v1/tasks/{id}/notification-simulation` 需要登入、符合來源的 `Origin` 及 `X-CSRF-Token`。JSON body 必填 `version`、`spec`、`start`、`end`。`spec` 是完整的未儲存任務設定。`start` 與 `end` 為含時區的 ISO 8601 時間，區間採 `[start, end)`，必須大於零且不超過 366 天。`version` 必須符合目前任務版本，避免以舊設定模擬。

回應包含 `run_count`（重播輪次數）、`hit_count`（至少有一項提醒理由的結果數）、`truncated` 及 `rows`。每列以 `run_id` 和 `finished_at` 標識輪次，並可能含 `source`、`departure_date`、`price_minor`、`baseline_minor`、`comparison_minor`、`hits`、`reasons`、`suppressed`。`hits` 是符合的規則，`reasons` 是正式評估器產生的提醒理由。每日摘要理由可與同列即時提醒理由並存，即時提醒受抑制時仍可能因每日摘要而計入模擬命中。`suppressed` 說明未觸發或未納入的原因，例如缺價、資料不完整、逾期或未採集範圍。模擬命中按有提醒理由的結果列計數，實際投遞仍取決於管道與投遞時的檢查。金額以台幣分表示，超過 JavaScript 安全整數時以十進位字串傳回。有提醒事件時，`baseline_minor` 沿用事件基準。即時規則的比較值另見 `comparison_minor`，因此只命中摘要時仍可查看即時規則的門檻。

版本過期回 HTTP 409，任務不存在回 404，欄位或區間無效回 422。同一 API 程序已有模擬執行時回 503，錯誤碼為 `simulation_busy`。模擬從區間起點冷啟動，沒有可用的先前歷史基準。自動觀察期以此起點計算，明確設定的 `observe_until` 維持絕對時間。模擬使用虛擬通知管道，不受實際啟用的管道影響。它只使用本機歷史與隔離的暫存資料庫，不呼叫供應商或通知管道，也不寫入正式資料庫。最多重播 100 輪、採用 1,500 筆價格，最多回傳 500 列。容量或上限可能使 `truncated=true`。資料庫讀取量可高於採用或回傳列數，請勿將列數視為掃描成本或完整歷史的保證。

任務、執行、歷史觀測與事件清單回傳陣列，預設 `limit=50&offset=0`，limit 為 1 至 500。未指定的篩選條件請省略。日期使用 YYYY-MM-DD，時間戳使用 UTC，金額為新台幣的百分之一元。保留多範圍時，`scope_gap` 觀測代表有效清單中該範圍無可核對報價（`complete=false`）。該輪若只有這類缺口且其餘查詢完整，輪次也回傳 `scope_gap`。缺價不等於零元，[日曆](calendar.md)價格只供參考。

錯誤格式固定為 `{"error":{"code":"invalid_input","message":"請檢查欄位、格式及日期範圍。"}}`。401 請重新登入，403 請檢查來源與 CSRF，404 表示資源不存在，409 請重新讀取版本與執行狀態，422 請檢查輸入，429 表示登入嘗試過多、手動補查或航班展開佇列已滿或同一管道的測試通知仍在冷卻期（test_cooldown），兩次測試需間隔至少一分鐘，503 表示服務尚未就緒或日曆無法安全讀取（`calendar_unavailable`）。

## 票價歷史及比較資格

`prices` 依實際觀測時間由新到舊回傳原始紀錄（同時間戳依最新輪次優先，即 `runs.rowid DESC`）。`observed_since` 請使用含時區的時間戳，例如 `2028-01-01T00:00:00Z`。若使用正時差，請將加號編碼為 `%2B`。`run_status` 表示該筆所屬輪次的狀態。`complete` 保留原始完整性，即使輪次已取消也能查閱。

`offer_comparison_available=true` 表示此明細輪次的航線、所選航程範圍和來源相符，可以查詢同輪方案。舊紀錄可能沒有方案。日曆任務不提供此比較。

`comparison_eligible=true` 表示可用於歷史低價與提醒基準的完整票價。每一出發日、來源、航線、航程範圍、模式與幣別各自按輪次建立順序判定。成功、部分成功或航程缺價（`scope_gap`）輪次的完整票價及有效售罄紀錄會推進觀測時間，只有時間嚴格前進的票價可比較。重讀相同匯出仍可作為日曆當前資料，不會再次建立低點。進行中、已取消、中斷或觀測時間回退的紀錄均不能建立新基準。若所有來源都已處理，整輪沒有停查錯誤，但因通知範圍缺價而失敗，其他範圍的完整價格仍可建立各自的基準。先判斷資格，再套用觀測時間與分頁條件。資格不代表目前仍可購買或符合即時通知期限，請另查 `verified`、`observed_at` 及[提醒規則](alerts.md)。

`price-trend` 只回傳可比較的實際觀測，格式與排序同 `prices`。從最新可比較觀測所在的 UTC 月份往前共 120 個月，各月每來源保留最低與最高各一筆。更早的資料合併為一個時段。相同金額取最早觀測，最低與最高為同筆時只回傳一次。雙來源最多 484 筆（保留 `summary_offer` 摘要欄位，供與走勢圖並陳的歷史明細表使用，非走勢圖 SVG 本身使用），無資料的月份不補值。需要查核個別候選價或完整資料時，請使用 `prices` 分頁查閱。

回應中的票價及比較基準以分計。金額不超過 9007199254740991 時為 JSON 整數，超過時以十進位字串表示。JavaScript 用戶端應使用 `BigInt` 或保留原始字串，避免轉成浮點數造成精度損失。

## 契約與離線驗證

[OpenAPI JSON](openapi.json) 以本機模式產生，Cookie 名稱為 `eztravel_session`；HTTPS 部署使用 `__Host-eztravel_session`。規格列出欄位、列舉值及回應。變更後端契約後，在專案根目錄重新產生文件與 TypeScript 型別。測試需安裝 V3 測試依賴，使用臨時 SQLite 與虛構資料。

```sh
python -m scripts.export_openapi
(cd frontend && npm run schema && npm run typecheck)
python -m pytest v3_tests/test_api.py v3_tests/test_auth.py -q
```

PUT 更新時可附上預覽所用的 `expected_next_run_at`（含時區的時間或明確的 `null`）。伺服器在寫入交易內比對時間，排程已變更則回傳 HTTP 409 `schedule_conflict`，並保留原設定。請重新取得任務並確認預覽。省略欄位時只核對版本。無效的舊排程時間在清單與單筆讀取中顯示為 `null`。

### 自訂票價通知

`POST /tasks` 可傳入以下 JSON。此例建立停用排程的固定單日直飛任務，跨來源最低價創新低且至少便宜 100 元才通知。

```json
{
  "name": "直飛新低",
  "origin": "SPK",
  "destination": "TPE",
  "mode": "detail",
  "start_date": "2027-03-31",
  "end_date": "2027-03-31",
  "enabled": false,
  "sources": ["Ct", "EzTravel"],
  "direct_only": true,
  "best_fare": true,
  "history_low": true,
  "rules": {"low_drop_minor": 10000}
}
```

假設首次 Ct 報 6,500 元、EzTravel 報 6,600 元，首輪只建立 6,500 元基準。下一輪最低價 6,499 元只降 1 元，不提醒。再下一輪最低價 6,399 元剛好下降 100 元，符合通知條件。

`rules: {}` 即選用[自訂規則](alerts.md#自訂規則)。金額皆為台幣分，百分比用整數 1–100。任務頂層保留原有條件欄位，`rules` 另設定組合、基準、去重及其他門檻。不相容的設定回傳 HTTP 422。

建立時省略 `rules` 或傳 `null` 沿用原有規則。更新已採用自訂規則的任務時，須完整傳回 `rules`，省略時，若內容符合傳統規則會回傳 HTTP 409 `flight_filter_omitted`。若不符合傳統規則的欄位限制，請求會先在輸入驗證階段收到 HTTP 422。改回原有規則請明確傳入 `rules: null` 並滿足原有驗證。變更前、變更後或任一既有輪次快照有自訂規則時，`sources` 的成員變動也受下方歷史鎖限制。回應含 `custom_source_lock=true` 表示已存在自訂規則快照，即使切回舊規則也無法改變來源組合。只調整通知門檻不會回放舊票價。已入隊輪次和待送通知保留原有快照，投遞時仍核對現在的航程範圍與觀察期限制。

### 變更直飛與最低價提醒

以下為一般任務規則。已有[多範圍歷史](#明細航程範圍)者切換通知範圍時另檢查保留紀錄及待送狀態，待處理時回傳 `flight_filter_pending`。跨來源最低價仍受以下限制。

任務清單、單筆查詢及儲存結果的 `flight_filter_lock` 說明能否切換 `direct_only` 和 `best_fare`。這是唯讀欄位，請勿放進 `spec`。更新仍須提交完整設定、版本及適用的排程預覽時間。伺服器會在同一筆寫入交易重新檢查，即使版本相同，編輯期間也可能有工作入隊。

| 值 | 判定與處理 | 切換時的 HTTP 409 代碼 |
| --- | --- | --- |
| `null` | 兩項可分開或一起修改，仍須符合明細模式、固定單日及提醒規則等限制 | 省略已啟用的選項時為 `flight_filter_omitted` |
| `active` | 工作正在排隊或執行。結束後重新讀取任務 | `flight_filter_active` |
| `history` | 已有執行紀錄、票價、通知、匯入基準或進度。即使取消、失敗或清理過價格，也請複製為新任務 | `flight_filter_history` |
| `paired` | 此去程已被回程引用。先解除回程配對或複製為新任務 | `flight_filter_paired` |

建立任務或讀取舊設定時，省略的 `direct_only` 和 `best_fare` 預設為 `false`。更新未鎖定的任務時，若省略原本為 `true` 的選項，即使其餘設定通過格式驗證，伺服器仍會拒絕更新。要關閉選項，請明確傳入 `false`。

若未鎖定，可在同一次 `PUT` 關閉 `best_fare` 並修改航線、日期、來源或時區。Web 編輯器則需先儲存關閉設定，再編輯這些欄位。

複製時以原設定預填，重新確認配對及觀察期限，使用 `POST /tasks` 建立獨立任務並明確傳入 `enabled: false`。只要仍採跨來源最低價（`best_fare=true`），就不能直接變更航線、出發日、來源或時區。若去程遭刪除或配對失效，回程仍可用原設定僅將 `enabled` 從 `true` 改為 `false` 以停止排程。重新啟用前須改選相容的去程或將 `pair_with` 設為 `null`。詳見[票價觀察期與配對](alerts.md#票價觀察期)。

若排隊期間所有出發日都已過，Worker 會將該輪標記為 `cancelled` 並記錄 `run_window_expired`，不查價也不觸發故障通知。

手動入隊、日曆、日曆匯入狀態（`calendar-status`）及歷史票價查詢可帶入任務的 `version`。工作台會在設定變更後拒絕舊版本的操作（HTTP 409），請先重新取得任務資料。

每個 API 程序同時只執行一次資料庫就緒檢查。重疊的 `/readyz` 請求立即回傳 503，下一次探測會重新讀取狀態。請為反向代理設定探測頻率上限，並避免將多個探測器排在同一時間。僅確認程序存活請用 `/healthz`。

## 背景服務狀態與輪詢

登入後的 `GET /api/v1/health` 在同一筆 SQLite 讀取交易中彙整工作、任務和通知，結束交易後再讀共用帳本及停查檔。兩種資料可能相差一次寫入。讀取狀態不會查價、清除限制或觸發重試。

| 欄位 | 判讀方式 |
| --- | --- |
| `worker_status`、`activity` | 閒置為 idle，執行操作為 busy。未收到心跳、心跳在未來或距今已達 `heartbeat_timeout_seconds` 時為 offline。閒置上限 90 秒，忙碌上限 300 秒。 |
| `live_enabled`、`partial_warning_threshold` | Worker 最近回報的連線查價開關（明細與即時日曆）與連續部分失敗告警門檻。尚未回報或個別設定損壞時為 null。未知活動也回傳 null，使用閒置期限。離線時僅代表最後一次回報。0 表示關閉部分失敗告警。 |
| `running_id`、`running_completed`、`running_planned` | 資料庫中仍為 running 的工作與完成進度。中斷後可能要等到下次啟動才會清除。 |
| `pause_reasons` | ledger 表示帳本或設定無法驗證，budget 為總額度用盡，general_budget 表示僅剩通知補查保留額度，in_flight 為連線查價請求進行中或異常中斷，restriction 為停查，cooldown 為冷卻，state 為狀態或時鐘異常，live_disabled 為 Worker 未開啟連線查價。最後一項獨立於共用檔案的 `blocked`。 |
| `daily_demand` | 每個啟用、未過期且有自動排程的明細任務，以尚未過出發日的天數乘以每個出發日的請求上限及向上取整的每日輪數，再加上未來 24 小時內各促銷時段的額外需求。每個出發日的上限為來源數，僅每輪補查時另加 6。啟用逾時重試時，每輪總數再加 1。忽略快取、排程相位和停查，未計通知時補查、手動工作及其他 CLI。即時日曆另按每輪所需的雙月視窗估算，本機匯入計零。設定損壞時回傳 null。 |
| `daily_demand_at`、`task_daily_demand`、`demand_task_version` | 需求估算的伺服器時刻。用 `GET /api/v1/health?task_id=…` 可同時取得該任務在同一快照中的每日需求與版本。停用、過期、無排程及本機匯入任務計零。無法確認原需求或版本不符時，請勿自行扣除舊成本。 |
| `daily_base_demand`、`daily_retry_demand`、`daily_always_demand` | 基礎查價、逾時重試與每輪補查的每日上限估算，三者合計為 `daily_demand`。 |
| `daily_notify_demand`、`daily_manual_demand` | 若各輪每個出發日都需要通知或手動補查的額外需求上限，未計入一般估算。 |
| `general_limit`、`general_remaining` | 扣除保留筆數後的一般額度及剩餘可用量。 |
| `notification_remaining` | 符合通知資格的補查可使用所有剩餘量。減去 `general_remaining` 即為目前只供通知補查使用的筆數。 |
| `daily_remaining` | 共用上限減當日已用額度，最低為零，無法讀取時為 null。 |
| `latest_completed`、`latest_planned`、`latest_cache_hits_estimate` | 每個啟用且未過期任務目前版本最近一次結束工作的完成與計劃數加總。完成數包括已處理的錯誤。明細任務各取完成數減去含購票條件補查和逾時重試在內的總請求數，最低為零，估算淨節省請求數。欄位沿用舊名稱，無法據此得知實際快取命中次數。最近一輪計數損壞時，略過該輪的計數。 |
| `max_partial_streak` | 同一批任務中最長連續部分失敗次數，最多 100。預算或設定原因會中止連續計數。 |
| `queue_depth`、`pending_deliveries`、`pending_evaluations` | 等待執行、待送或待重試的管道筆數、待評估輪次。對應最早時間為 `oldest_queued_at`、`oldest_delivery_at`（事件建立時間）、`oldest_evaluation_at`（工作結束時間），以有效時間換算 UTC 後排序，沒有有效時間時為 null。若心跳時間損壞，會顯示離線並保留積壓筆數。 |

### 健康資訊客戶端升級

升級前，請用下列兩組 `GET /api/v1/health` 欄位片段測試客戶端。若解碼器要求完整物件，可將片段覆蓋到測試環境的完整回應，再重新解碼。請依[目前的 OpenAPI 契約](openapi.json)更新型別，允許新增欄位。

**帳本或設定無法驗證**時，舊版要求整數的 `daily_limit` 會拒絕 `null`。新版應顯示額度未知、停止查價，不可自行代入預設上限。

```json
{"daily_limit":null,"daily_used":null,"daily_remaining":null,"general_limit":null,"general_remaining":null,"notification_remaining":null,"daily_warning_percent":null,"reserve_percent":null,"blocked":true,"pause_reasons":["ledger"]}
```

**一般查價已用完可用額度**時，舊版列舉可能拒絕 `general_budget`。新版應顯示一般查價暫停，仍有 80 次可供符合資格的通知補查使用。其他停查原因仍可能禁止補查。

```json
{"daily_limit":800,"daily_used":720,"daily_remaining":80,"general_limit":720,"general_remaining":0,"notification_remaining":80,"daily_warning_percent":80,"reserve_percent":10,"blocked":true,"pause_reasons":["general_budget"]}
```

### 本機多分頁基準

在已安裝測試依賴的 Linux 環境執行 `python -m scripts.benchmark_health`。程式以暫存 SQLite 建立 100 個任務、36,500 筆已結束的合成工作。登入並暖機後，使用共用工作階段連續執行 40 次健康 API 請求。Python 3.15.2 實測如下。

| 同時請求數 | 中位延遲 | 第 95 百分位延遲 |
| --- | ---: | ---: |
| 1 | 39.6 ms | 46.5 ms |
| 4 | 118.4 ms | 159.3 ms |

結果包括驗證、SQLite 查詢和 API 序列化，不含網路、其他頁面查詢或 Worker 同時寫入的影響。四個分頁各每 15 秒輪詢一次，平均每秒約 0.27 次健康查詢。此樣本支持保留現有刷新間隔，實際負載仍取決於任務數、歷史量及磁碟速度。

## 歷史票價摘要

`GET /tasks/{id}/prices` 的 `summary_offer` 提供同一筆觀測、同一來源排名第一的方案。航段的 `departure_airport` 與 `arrival_airport` 才是實際機場。請勿用城市碼代替。僅在 `overseas=true` 時標示海外供應商。

是否可比較仍依 `comparison_eligible` 判斷。部分資料的方案只供查閱。舊紀錄缺少方案、查詢範圍不相容或無法驗證時，摘要為 null，不能借用同價方案的條件。查閱摘要不會發起查價或補查。

## 單輪明細方案

`offers` 回應的目錄資訊涵蓋該輪同一出發日的所有來源，不受歷史分頁、日期範圍或來源篩選影響。`catalog_available` 表示有來源保存可瀏覽的清單，`catalog_summary_only` 表示有來源只有摘要，兩者可同時為真。`catalog_cached` 表示是否有來源命中快取，沒有已知命中但證據不足時為 `null`。`catalog_current_version` 比對查價輪次與目前任務版本。只有能確認未命中快取且版本相符時才可進一步判斷展開資格。

登入後以 `GET /api/v1/tasks/{id}/offers?run_id=…&departure_date=2030-03-31&version=1` 讀取[同日最低三筆](detail.md#同日最低三筆方案)。請沿用票價列的任務、執行 ID 和出發日。建議帶目前任務的 `version` 避免切換任務或編輯時錯配資料。此查詢只讀取本機資料庫。

`sources` 為該輪選取的來源，`covered_sources` 只列出解析完整、有可用方案或明確售罄，且在該輪結束時仍有效的來源。依該輪快照，觀測到結束的時間差須小於 `alert_ttl_minutes`，結束當地日期不得晚於出發日。解析不完整或已過期的來源不列入 `offers`。日後查閱時不重新計算時效。

`received_sources` 列出有回應證據的來源，包含航程缺價和部分驗證失敗的回應。逾時、網路與 HTTP 錯誤不列入。可查 `source_status` 核對各來源的比較資格。

| 狀態 | 意義 |
| --- | --- |
| `complete` | 該來源符合完整比較條件 |
| `incomplete` | 有回應，但未通過完整性、時效或其他比較檢查 |
| `scope_gap` | 該範圍缺價 |
| `no_details` | 有價格，未保存方案明細 |
| `unavailable` | 未取得有效回應 |
| `unknown` | 缺乏判斷依據 |

`candidates` 另列直飛專查或多範圍模式下不完整來源的候選報價，每來源最多三筆。必須能從同輪、同日、同範圍的紀錄重新核對航程和票價，並符合輪次結束時的時效要求。這些方案只供查閱，不參與 `offers` 排名，亦不能用來補足 `covered_sources`。不完整的舊資料若只保存摘要，無法還原候選方案。

`complete=false` 時，只能將傳回的報價作為局部資訊。空陣列也可能是舊資料缺乏明細。每筆方案附上來源和原始觀測時間，`price_minor`、`change_fee_minor` 是新台幣百分之一元，超出 JavaScript 安全整數的值以十進位字串提供。缺少的票規欄位表示未知。

明細任務使用 `enrichment` 選擇[購票條件補查](detail.md#購票條件補查)，可選 `never`、`notify`、`always` 或 `manual`。新建明細任務省略此欄與 `enrich_conditions` 時預設 `notify`。舊快照缺少策略時沿用布林值，true 為每輪，false 或缺欄為不補查。更新請明確指定策略，僅省略欄位不會關閉原設定。舊開關為 true 時不可同時指定非 always 策略。日曆只允許不補查。`planned` 與 `completed` 按日期和來源計算，`requests` 含重試及補查，結算後仍可能增加。

明細任務可用 `telegram_offer_count` 設定 Telegram 通知附加的同輪方案數，接受嚴格整數 1–10，預設 3。建立任務時省略採用預設值，編輯時省略保留原值。每輪使用入隊時的 `TaskSpec` 快照。此欄只影響 Telegram 比較內容，不增加事件或查價，也不影響其他通知管道，`calendar` 任務會忽略此欄。若可驗證方案少於要求數量，只顯示實際可用方案。要求超過前三筆時，須啟用 `EZTRAVEL_FARE_CATALOG=1` 並具備完整、無歧義且未截斷的本機方案目錄才能核對排名。舊目錄若缺少可核對的原始排名證明，或上述條件未滿足，最多只列出原摘要的前三筆。訊息過長時按完整方案截斷並提示至 WebUI 查看全部。

明細任務的 `notify_baggage` 預設為 false。更新時省略會保留原值。設為 true 時，`never` 只對符合投遞條件的方案查行李，每輪每個出發日最多 3 次，計入 `daily_notify_demand`。`notify` 和 `always` 沿用退改補查的結果。日曆或 `manual` 與 true 不相容，切換前請明確傳入 false，否則回應 422。

`GET /tasks/{id}/enrichment` 讀取手動工作或回傳 null。`POST` 需登入和 CSRF，限目前版本的手動模式與完整、仍有效的所選範圍。兩者均需查詢參數 `version`、`run_id` 和 `departure_date`。重複提交同版本、同輪、同日且仍保留的工作會回傳原工作，即使票價已過期也不重新補查。狀態依序為 queued、running，結束時為 complete、partial、unavailable 或 failed。請求數未知時為 null。版本衝突或不具資格回傳 409。佇列已滿回傳 429 和 `enrichment_queue_full`，請稍候再試。佇列無法使用回傳 503。

`condition_status` 區分已配對、僅部分資料、未提供、略過、無法配對、失敗及衝突。缺值表示未補查或舊資料未知。`baggage_evidence` 標示明細、標籤、衝突或未提供。`penalties_status` 另記退改明細的取得狀況。

`offers[]` 的 `baggage` 依航段和旅客列出託運、手提、個人物品及共用重量上限（`combined_kg`）。`refund_tag`、`change_tag` 和 `penalties[].fee` 為顯示文字，保留原幣別和「起」或「/人」等單位。`penalties` 區分退票、改票和服務費，另列適用時段、旅客與限制。比較的 `complete` 僅代表票價涵蓋情形，無法保證票規齊全。

明細任務可傳入 `retry_timeouts: true` 開啟[逾時重試](detail.md#明細逾時重試)。省略時關閉，日曆任務不支援。同一輪最多增加一筆請求，`completed` 只計最終觀測。

### 明細查詢診斷

Worker 在清單與補查的 401、403 拒絕事件、即時日曆的 HTTP 401、403（停查寫入成功時）、即時日曆的 HTTP 200 存取驗證頁（`access_page`），以及本機保護擋下 `http_401`、`http_403` 或 `access_page` 標記時，各寫一次 `access_denied`，以 `origin` 區分實際回應和本機保護。`access_page` 在 `origin="response"` 時記錄 `http_status=200` 與 `source="EzTravel"`（不偽造 HTTP 403 或 `Retry-After`），在 `origin="local_guard"` 時 `http_status` 與 `source` 皆為 `null`。補查僅在可唯一確認來源時才記錄來源；雙來源或無法確認時不記錄。基礎比較完成後的補查停止保留原始結果，請按執行 ID 查 `conditions_stopped`（自動）或 `supplement_stopped`（手動或通知）。補查日誌中的請求數只包含該次延後補查的請求。

執行紀錄沿用 `error=rate_limited`。可用 `stop_detail` 區分拒絕存取（`http_401`、`http_403`、`access_page`）、限制回應（`http_429`、`http_503`）、冷卻（`cooldown`）、前次請求未確認結束（`detail_in_flight`）及其他停查保護（`blocked`）。401、403 與 `access_page` 會持續停查，即使冷卻已過，且一併封鎖明細與即時日曆（本機匯入的日曆任務不受影響）。`stop_origin` 的 `response` 代表收到限制回應，`local_guard` 代表本機攔截，未記錄時保持空值。請勿依整輪請求數推斷發生位置。本機攔截可能發生在其他請求之後。`blocked` 包含無法驗證的請求間隔時間與時鐘回撥。僅在清單、可唯一確認來源的補查或即時日曆收到限制回應時記錄當時查詢的 `stop_source`（即時日曆固定為 `EzTravel`），不代表該來源決定拒絕。雙來源、無法確認與本機攔截不記錄。舊輪次缺少診斷時，三欄皆為空。若發生位置不明，不顯示來源。一般 429、503 冷卻期滿後可再查詢。若本機保護仍標示這些 HTTP 代碼，代表持續停查，須核對共用狀態及服務方要求。`blocked_http_status` 僅供診斷（`access_page` 為 `200`），不能用於授權解除。若明細清單或補查的 401、403，或即時日曆的 `access_page` 停查寫入失敗（或期間已被其他停查取代），仍會保留權威停查狀態或 `detail_in_flight`，以 `provider` 錯誤結束（已完成基礎比較的補查則保留原結果），並於 `access_denied` 事件記錄 `persistence_failed=true`。若是即時日曆的 HTTP 401、403 停查寫入失敗或已被取代，同樣會保留權威停查狀態或 `detail_in_flight`，並以 `error="provider"` 結束，不會輸出 `access_denied` 事件。

`prices`、`price-trend` 和 `calendar` 的觀測可附帶 `diagnostic`。請依 `run_id`、`departure_date` 和 `source` 對應各筆結果。舊資料或未提供診斷時為 `null`。不要從輪次總秒數推定某來源逾時。

| 欄位 | 意義 |
| --- | --- |
| `reason` | `connect_timeout` 連線逾時、`read_timeout` 讀取逾時、`network_error` 其他網路錯誤、`http_error` HTTP 錯誤、`invalid_response` 回應內容解碼、格式或驗證失敗、`unknown` 未知。請一併檢查觀測的狀態與完整性。 |
| `parse_issue` | `invalid_response` 的解析階段，可為 `json`、`body`、`head`、`code`、`data` 或 `routings`。只記錄固定分類，不保留回應原文。 |
| `http_status` | 僅在取得 HTTP 回應狀態時提供。即使為 200，資料也可能未通過驗證。 |
| `coverage` | 多範圍清單的驗證統計，分為 `all`、`direct`、`connecting`。舊資料、專查或未取得可解析清單時可能省略，缺少統計代表未知。 |
| `duration_ms` | 原始清單請求以單調時鐘量測的毫秒數。 |
| `retry_count` | 原查詢的重試次數，最多 1 次。若有重試，原因、HTTP 狀態及耗時描述最後一次清單請求。舊資料可能缺少此欄位。 |
| `cached` | 為真表示使用快取。觀測時間、狀態與耗時屬於原始查詢，本輪未因此發出 HTTP 請求。 |
| `cache_expires_at` | 依本次讀取任務計算的快取到期時間，其他航程範圍的獨立查詢另計。明確連線或讀取逾時的失敗結果為原始觀測時間加 60 秒。符合可恢復條件的首次不完整結果為 2 分鐘。若同鍵的先前短期快取仍在原始觀測後 15 分鐘內，再次不完整時為 15 分鐘。完整票價、售罄及已驗證的 `scope_gap` 由讀取任務依自己的間隔判斷，超過 15 分鐘時固定採 15 分鐘；排程結果以產生該結果的排程建立時間計算，即使由手動執行讀取也一樣，5 至 15 分鐘間隔的結果可延至回應完成後 60 秒，最晚在原始觀測後 15 分鐘到期。手動產生的結果以觀測時間計算。其他結果為 15 分鐘。中途逾時不重置不完整結果的退避期限。到期後仍受全域冷卻、停查、額度與排程限制。 |

`coverage` 的每個範圍以 `routes`、`offers` 記錄取前三筆之前檢查的航程數和方案數，含未通過驗證的項目。`affected_routes`、`affected_offers` 分別計算其中有問題的航程與方案。例如同一航程有兩筆幣別異常，會計入一個受影響航程、兩筆受影響方案。無法分類的航程會計入三個範圍，不可把三組數字相加。分頁或截斷時，未收到的項目數未知。

`issues` 依固定代碼記錄問題次數。某航程未通過分類時只列首個原因，原因計數不能當成受影響方案總數。

| 代碼 | 判讀 |
| --- | --- |
| `endpoint`、`city_airport` | 起訖端點不符，或城市與機場對應無法驗證 |
| `airport_change`、`time`、`segments` | 跨機場換乘、日期時間異常、航段證據不足或矛盾 |
| `price`、`currency` | 缺少價格或價格無效、幣別未通過驗證。能確定航程類型時只影響[對應範圍](detail.md#同時保留轉機票價) |
| `truncated` | 分頁或清單不完整，所有範圍均受影響 |
| `empty`、`scope_gap` | 清單為空、該範圍沒有報價。缺價不能推定售罄 |

三個範圍共用一次清單查詢。各範圍依自己的完整性顯示驗證結果，HTTP 狀態、耗時、快取和重試仍描述原始請求。請勿將同輪額外保存的範圍當成額外請求。

只有能判定階段的逾時才標示為 `connect_timeout` 或 `read_timeout`。無法判定階段的逾時歸為 `unknown`。`invalid_response` 也涵蓋服務回傳非零代碼、因幣別排除所有票價或無法驗證直飛條件。若部分幣別不明，仍保留可解析的候選票價，並將受影響的範圍標記為不完整。這些情形都不能單憑分類斷定上游格式已變更。

已收到非 2xx 狀態時，明細監控不讀取回應內容，也不跟隨轉址。401、403、429、503 仍優先停查。整輪因期限耗盡或限流提前停止時，未取得觀測的來源可能沒有資料列。請查閱執行紀錄的 `error`。這些欄位只描述明細清單查詢，不包含購票條件補查或通知。

## 明細航程範圍

`retain_connecting` 預設關閉。開啟後每個日期及來源改用不限直飛清單，同輪分別計算全部、直飛、轉機的候選。`direct_only=true` 選直飛提醒，`connecting_only=true` 選轉機提醒，兩者均為 false 選全部。兩者不能同時為 true。轉機提醒要求保留轉機紀錄，日曆模式不接受 `retain_connecting` 和 `connecting_only`，但可用 `direct_only` 選取相符的離線或即時日曆。`best_fare` 只控制是否跨來源比較，既有鎖定仍生效。

- `GET /tasks/{id}/fare-scopes?version=…` 取得目前提醒範圍、是否有保留紀錄、是否有待評估或待送通知（`pending` 包含到期未完成的結束報表，後者另以 `report_pending` 標示），以及各範圍最早觀測時間、觀測數、完整數和可比較有價筆數。按目前航線及來源彙整，以 `start_date` 和 `end_date` 回傳統計的出發日期區間（含首尾）。固定日期只計指定區間，滾動日期從任務時區的今日起計指定天數。`retained_history` 仍可包含已移出滾動區間的紀錄，以保留切換權限。觀測數與完整數可重複計入快取。可比較有價筆數沿用歷史頁的判定，同一範圍、出發日及來源的觀測時間必須晚於先前所有有效觀測。請勿把觀測筆數視為請求數。某範圍有可比資料也不代表每一天、每個來源都有基準。
- `calendar`、`prices`、`price-trend` 和 `offers` 可帶 `scope=all`、`scope=direct` 或 `scope=connecting`，省略時依目前任務。讀取不改變通知。前三筆限同輪同日與指定範圍。未採集或完整性不足的資料無法推算售罄。
- 更新仍使用 `PUT /tasks/{id}` 的完整設定及版本。關閉選項須明確傳入 false。已有紀錄時，僅可在有對應保留歷史的任務切換範圍，切換時保留多範圍採集，不同時變更搜尋條件。關閉額外保存時維持現有全部或直飛範圍。排隊、執行、待評估、待送、重試或配對不相容時會阻擋切換。舊任務沿用複製流程。

### 請求額度設定

`GET /api/v1/budget` 讀取版本、每日總額度（1 至 100,000）、警告百分比（1 至 100）和通知補查保留百分比（0 至 99）。四個欄位均須為整數，寫入需要登入與 CSRF 驗證。`PUT /api/v1/budget` 需帶目前 `version` 和三個設定值，成功後版本加一。版本過期回傳 409 `budget_conflict`。設定檔無法驗證或寫入結果不明時回傳 503 `budget_unavailable`。寫入失敗可能發生在替換檔案之前或之後，請重新讀取設定及用量，勿假定查價已停止或新設定已生效。健康資訊會同時顯示總額度、一般查價可用量、通知補查可用量、警告門檻和保留比例。

## 票價目錄

登入後以 `GET /api/v1/tasks/{id}/fare-catalog` 查詢已保存目錄，必填 `run_id` 與 `departure_date`；可帶任務 `version`、`scope`、`source`、`kind`、`limit`（1–100，預設 50）及 `offset`。結果按價格、來源及序號排序；序號從零開始，於標準排序與去重後產生，並非供應商順序。`kind` 可為 `direct`、`connecting`、`stopover` 或 `unknown`。`sources` 不受篩選條件影響，`total` 則是篩選後的筆數；完整也僅指供應商實際回傳清單的涵蓋。此唯讀分頁不執行比較或補查。目錄是否完整須參考覆蓋與截斷資訊，舊紀錄可能只有摘要。啟用方式和限制見[票價目錄](detail.md#選用票價目錄)。

`scope` 依同輪方案的規則核對航程範圍。查詢保留多範圍的目錄時，`direct` 或 `connecting` 只回傳相符的航程，`total` 為篩選後筆數，來源的 `offer_count` 和原始序號仍以整份目錄為準。翻頁時須保持範圍不變。

每個請求在獨立的讀取交易內取得一致資料。`offset=0` 可省略 `snapshot`；若提供 `snapshot`（包含 `offset=0`），伺服器會驗證其一致性。任何 `offset > 0` 都必須傳入 `offset=0` 回傳的 `snapshot`，缺少時回傳 409 `catalog_snapshot_changed`。翻頁時保持相同的任務、輪次、日期與篩選條件，僅調整 `offset` 或 `limit`。無論因何原因收到 409 `catalog_snapshot_changed`（包含清理、內容替換、狀態或完整性變更、參與來源 `observed_at` 變更或缺少 `snapshot`），都必須捨棄舊頁並從 `offset=0` 重新查詢。有指定 `source` 篩選時，其他未參與來源的 `sources` 中繼資料仍可能在兩頁間更新而不觸發 409。

`missing` 表示沒有可供查閱的觀測，例如輪次未完成或出發日不在查詢範圍內。篩選任務沒有使用的來源也可能得到空頁。請核對 `sources`，勿將空頁當成售罄。`summary_only` 表示只有摘要，`pruned` 表示已清理明細，`truncated` 表示目錄被截斷。若有無法確認航程分類的報價，來源會標示為 `partial` 或 `truncated`。時間比較依 UTC 時刻判斷，來源與報價的 `observed_at` 統一以 UTC 回傳。

篩選與分頁前會核對各來源的報價筆數、來源、價格、航程分類及去重後的排序。完成輪次或相關觀測的時間若無法解析或缺少時區、索引與已保存的內容不符，或任一頁的報價驗證失敗，API 回傳 503 `catalog_unavailable`，不以空清單代替。時間有效但晚於該輪結束的觀測則排除在結果之外。`offers[]` 的金額欄位採 `MoneyMinor`（`price_minor` 為 `integer | string`，`change_fee_minor` 為可省略或 `null` 的 `integer | string | null`），超過 JavaScript 安全整數（9007199254740991）時以十進位字串回傳。

## 票價目錄留存 API

`GET /api/v1/catalog-retention` 回傳政策及容量（邏輯計數與政策在同一交易讀取，檔案大小與可用空間另行量測）；`PUT /api/v1/catalog-retention` 接受 `version`（1–9007199254740990）與 `days`（1–3650，`null` 停用），版本不符回傳 409 `retention_conflict`，若 `days` 與目前設定相同則直接回傳原政策且不增加 `version`。`POST /api/v1/catalog-retention/preview` 回傳截止時間、`eligible_catalogs`、`not_eligible_catalogs` 與單批 token；未符合數是未清理總數減符合數，亦包含未到期、空清單、政策停用及無效／未選取等情況，不僅是受保護工作。`POST /api/v1/catalog-retention/prune` 須提交預覽的 `version`、`cutoff`、`batch_token` 和 `confirm: true`。衝突時重新預覽。遇到暫時鎖定時回傳 503 `catalog_retention_busy`，本批清理可能已部分完成，待鎖定解除後核對已清理的目錄、重新讀取政策並預覽。遇到 503 `catalog_retention_storage` 時請暫停操作，檢查磁碟與權限，並核對先前已提交的清單。若遇到資料損壞、無法解碼或無歸屬紀錄，preview 與 prune 皆回傳 503 `catalog_retention_blocked`（僅含安全代碼與可選觀測 ID，不含原始內容），請勿重試並檢查資料庫完整性與已驗證備份。截止時間不存在、格式與預覽不符或晚於政策允許的時間，皆回傳 422。請重新預覽，勿自行推算截止時間。清理不會自動執行，資格與備份程序見[維護說明](maintenance.md#票價目錄保留與清理)。

歷史價格的 `catalog_status` 為 `available`、`pruned` 或 `summary_only`，分別表示可查目錄、明細已清理或只有摘要。無法對應目錄狀態時為 `null`。

## 共用停查管理

管理員透過 `GET /api/v1/stop` 讀取 `kind`（`clear`、`cooldown`、`blocked`、`in_flight` 或 `unknown`）、可用的 `reason`、`source`、`issued`、`until`、伺服器時間 `now`、版本 `revision` 和最近操作 `actions`。不回傳備份內容或原始狀態檔。

`POST /api/v1/stop/release` 需要管理員登入、同源 CSRF 驗證、剛讀取的 `revision` 和布林值 `permission_confirmed: true`。僅支援已完成等待且可驗證的 HTTP 401、HTTP 403 或 `access_page`（即時日曆 HTTP 200 存取驗證頁，不偽造 HTTP 403）。Worker 可保持運作，解除後到期排程可能立即執行。操作紀錄、查價輪次與狀態鎖共用三秒等待期限，磁碟 I/O 可能耗時更久。鎖仍忙碌時回傳 409 `stop_busy`；版本已變或未符合條件也回傳 409。頁面只對明確的 `stop_busy` 自動重試，使用相同版本，總計最多三次請求。其他衝突、逾時或 503 儲存錯誤不自動重送，請重新讀取狀態與操作紀錄。詳見[人工恢復流程](detail.md#停查管理與人工恢復)。

`wait_verified` 表示等待證據與本次事件相符。`wait_source` 為 `provider` 表示已解析服務方指定的期限，`local` 表示確認未提供 Retry-After，採本機預設 300 秒。證據不足時回傳空值。`history_available=false` 表示操作紀錄無法驗證，此時保留目前狀態的唯讀顯示。只有 `releasable=true` 才提供解除入口，送出後仍須通過伺服器鎖內檢查。舊版無事件證據的限制不可線上解除。

## 按航班展開報價

`POST /tasks/{id}/fare-expansion` 需登入與 CSRF。從目前任務版本的 `fare-catalog` 取出所選範圍候選，傳入該筆的來源和來源內序號。序號從 0 起算，不能用畫面排序位置代替。以下為合成請求。

```json
{
  "version": 1,
  "run_id": "0123456789abcdef0123456789abcdef",
  "departure_date": "2027-03-31",
  "source": "Ct",
  "ordinal": 3,
  "page": 0
}
```

`GET` 同一路徑，以相同六欄作查詢參數，只讀取工作或回傳 null。重複提交相同參數會沿用尚在佇列的工作；若工作已結束且未被撤銷，即使任務版本更新、目錄清理或配對期限已過，`GET` 仍可讀回該筆結果（`POST` 亦直接回傳不可重試的已結束工作；排隊中、執行中或可重試的未認領逾時工作仍會先透過 `lookup_offer` 重新核對目錄與版本），但任務不存在仍回傳 404。若排隊中的工作從未被認領且在未發出任何請求下逾時（`status="unavailable"`、`requests=0`、`claimed=false`），在 15 分鐘配對期限內且通過完整資格檢查時，可再次 `POST` 重新排隊。新增 `page > 0` 時須先完成 `page - 1`（`complete` 或 `partial` 且 `result.has_more=true`），否則回傳 409。每頁三筆，依 `result.has_more` 決定是否讓使用者要求下一頁。首次每航程最多 1 次 prices，每頁最多 3 次 penalties，另計一般額度。`requests` 為本工作實際請求數，無法確認時為 null。狀態從 queued、running 到 complete、partial、unavailable 或 failed。`result.candidates[].offer` 與 `result.quotes[].offer` 的金額採 `MoneyMinor`（`price_minor` 為 `integer | string`，`change_fee_minor` 為可省略或 `null` 的 `integer | string | null`），與方案比較一致，超過 JavaScript 安全整數（9007199254740991）時以十進位字串回傳。請一併檢查 result 和每筆條件。

- `result.candidates` 保留清單報價。verified 表示同輪核對成功，missing 表示未返回，changed 表示價格或關聯變更，ambiguous 表示無法唯一核對，unavailable 表示無法取得。
- `result.quotes` 為當頁展開報價。new 表示展開新增，unknown_source 表示來源不明。只有 verified 能對照原方案，只有 verified 和來源明確的 new 才可能另查退改。未取得詳細規定時仍可保留已知欄位。
- 409 表示版本、補查政策、資料完整性或時效不符，429 表示佇列已滿，503 表示無法安全存取。Worker 重啟或配對逾期可能回傳 unavailable。不要以其他輪次或相同價格替代。

### 提醒有效期

API 或 CLI 新建任務時，省略 `alert_ttl_minutes` 會使用 60 分鐘。已儲存的任務缺少此欄位時沿用 1440 分鐘（24 小時）。PUT 省略此欄位會保留原值，明確指定的值及複製任務的值也會保留。已入隊輪次使用原有快照。有效期從觀測時間計算，快取不會延長期限。到期或任務時區已過出發日時不再傳送。查價間隔和通知冷卻時間各自獨立。詳見[提醒時效規則](alerts.md#時效與人工補送)。

離線日曆可在觀測後七天內重用，票價提醒仍受任務有效期限制。例如 10:00 觀測、10:15 匯入的日曆，使用預設 60 分鐘時，11:00 查價仍可顯示票價，但已不能傳送票價提醒。請在有效期內完成查價與投遞。

## 促銷時段預覽

促銷排程需要資料庫版本 0017 以上。未升級時，建立、更新或排入含促銷設定的任務會被拒絕，API 回傳 HTTP 503 `promotion_migration_required`。請先完成[升級與備份驗證](maintenance.md#升級至-0017)。

任務回應的 `initial_due_at` 表示尚未消耗的首輪原訂時間，改名時保留，執行或停用後清除。判斷首輪請比對此欄與 `next_run_at`，不能依賴最後編輯時間。

自訂排程偏移或請求延遲需要資料庫 0018 以上。舊版資料庫仍可使用預設值，建立、修改或入列含非預設值的任務會回傳 HTTP 503 `jitter_migration_required`。即使開關關閉，自訂上下限仍須先完成[升級](maintenance.md#升級至-0018)。

任務的 `schedule_jitter_enabled` 與 `request_jitter_enabled` 分別控制排程偏移與請求延遲，預設都關閉。PUT 或帶有 `task_id` 和 `version` 的促銷預覽會保留省略的偏移設定。例如原本的 `request_delay_min_seconds` 和 `request_delay_max_seconds` 為 5、10，只傳下限 6 後範圍是 6～10 秒。合併後下限大於上限會回傳 HTTP 422，即使關閉延遲也一樣。要重設請明確傳入兩端的預設值 1 和 1.5。

任務的 `promotion` 可設定 `start_at`、`end_at`、IANA `timezone` 與 `interval_minutes`。起點包含在時段內，終點不包含。時間須含 UTC 偏移，系統以 UTC 判斷，時區用於顯示。夏令時間切換時請確認偏移及實際時間。PUT 省略 `promotion` 會保留原設定，明確傳入 `null` 則清除。

`POST /api/v1/promotion-preview` 需要登入、CSRF 標頭與 JSON，請求包含完整 `spec`，編輯既有任務時可附上 `task_id` 和 `version`。回應包含狀態、預覽時間、時段、下次執行時間、正常及有效間隔、每日及一般剩餘額度、增加需求與重疊數。狀態包括 `none`、`manual`、`disabled`、`expired`、`scheduled`、`active`、`ended` 和 `outside`。版本衝突回傳 409，資料驗證失敗回傳 422，其他錯誤碼見 OpenAPI。

增加需求是從同步起點比較剩餘時段最多 24 小時內的估計，使用起點時的出發日數。它不是上限，短時段即使估計為零仍可能提前一次查價。多個促銷時段重疊可能增加共用額度壓力。

`today_demand`、`today_manual_demand` 和 `today_notify_demand` 分別估算從現在到帳本主機當地午夜的自動查價、手動補查及通知補查。估算包含草稿及其他任務，編輯時以草稿替換原設定。前兩項與一般剩餘額度比較，三項合計與共享剩餘額度比較。只有今天有連線查價（明細或即時日曆）加速時，`budget_applicable` 才為真。重疊數只計入另有排程且實際加速的連線查價（明細或即時日曆）任務。若其他任務超過 1000 個或設定無法判讀，總需求及重疊數為 `null`。
