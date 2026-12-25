# 日曆參考價

## 本機匯入（預設）

此模組只讀取使用者提供、獲准匯出的資料，不連線網站，由 Worker 讀取私有資料目錄下的 calendar 子目錄。資料格式是本專案的離線交換格式，並非供應商 API 契約；真實視窗、票價含稅、幣別與票種仍須在取得許可後驗證。不得放入憑證或敏感資料。

日曆任務的排程間隔下限為 60 分鐘，預設也是 60 分鐘。日曆匯入是離線讀取本機檔案，和舊版 CLI 匯入設定不同；匯入日曆不會建立明細查價任務，也不會在缺資料時補查。

只有在確認整份匯出已套用直飛條件時，才可在 `criteria` 加入 `"direct_only": true`。這是匯出者的聲明，系統無法從每日金額判定航段。未提供此欄位或填入 `false` 時視為不限直飛。兩種範圍分開讀取，不互相補價。直飛檔名在副檔名前加上 `-direct`。舊版不支援新欄位及直飛日曆任務，請先更新所有讀取端。[部署與回退](deploy.md)時須核對備份相容性。

以 `OfflineCalendar(private_dir, max_age)` 指定私人資料目錄與有效期限；`import_file("export.json")` 只接受該目錄下的 JSON 檔名，不接受路徑或符號連結。格式範例：

```json
{"criteria":{"origin":"TPE","destination":"NRT","journey":"oneway","cabin":"Any","adults":1,"source":"EzTravel"},"first_month":"2024-12-01","observed_at":"2025-01-01T00:00:00Z","currency":"TWD","verified":false,"days":[{"date":"2024-12-31","status":"price","price_minor":120000},{"date":"2025-01-01","status":"sold_out"}]}
```

金額為新台幣百分之一元正整數；只有 `price` 可有金額。其他輸入狀態為 `sold_out`、`blank`、`not_loaded`、`error`。未提供的日期回傳 `missing`，過期資料回傳 `stale`，都沒有金額。觀測時間必須含時區，不接受未來資料作為有效快取。輸出標記 `calendar_reference`，不代表明細票價或全站最低價；不執行明細查詢或自動 fallback。

`plan(start, end)` 從起始月份安排最少且互不重疊的雙月視窗，包含跨年和閏日；`query(criteria, start, end, now)` 依完整搜尋條件重用已匯入的有效視窗並裁切日期。視窗覆蓋與狀態由匯出資料決定。缺漏不推定為售罄。匯入過程的頁面導覽、HTTP 請求和明細查詢次數均為零。

## 用管理 CLI 預覽及匯入

請先在掃描目錄以外準備一份近期獲准匯出的 UTF-8 JSON。上方歷史範例只示範格式，匯入時請保留真實的觀測時間。Linux 本機可執行下列指令。Docker 使用者請參閱[容器內匯入](deploy.md#匯入日曆與查價限制)。

```sh
python -m backend.cli --data-dir /private/data import-calendar < /private/window.json
# 核對預覽，貼上 digest 值並按 Enter
read -r digest
python -m backend.cli --data-dir /private/data import-calendar --confirm "$digest" < /private/window.json
```

第一行只預覽，不建立檔案。請核對航線與條件、起始月份、`verified`、觀測及到期時間、視窗天數和各狀態筆數。預覽的 `counts` 只統計這份輸入檔本身，未列出的狀態視為零筆；若存在其他起始月份的重疊視窗，請在匯入後再核對日曆實際覆蓋率。缺日會照原樣匯入，替換時不會從舊檔補值。預覽含私人行程資訊，請避免公開。取得原始資料的成本為未知，離線匯入本身只使用本機檔案。

日曆檔案能使用七天，但新任務的[票價通知時效](web.md#設定自訂提醒)預設為 60 分鐘，從觀測時間起算。匯入或重新讀取不會延長時效。請在期限內執行任務，否則即使仍能顯示票價，也不會因該筆觀測發出提醒。

- `create` 會在 `calendar/` 建立按航線與起始月份命名的檔案。`replace` 將原子替換同名檔案，`previous_observed_at` 是舊檔的觀測時間。`unchanged` 代表內容相同，不重寫檔案也不會重新同步目錄。僅在確認階段成功時才回傳 `committed=true`。Worker 會在下一次正常查詢時使用新資料，不立即排程或連線。
- 確認碼涵蓋資料目錄身分、輸入位元組與相同條件和起始月份的所有現有版本。若資料變更，請重新預覽。同一視窗有較新的觀測或時間相同但內容矛盾時拒絕匯入。超過七天、來自未來或大於 2,000,000 位元組的輸入也會被拒絕。其他起始月份的重疊資料仍依 Worker 選用規則處理。
- 資料目錄與日曆目錄須為同一檔案系統內的私人目錄，請使用實際路徑。匯入器檢查所有 `.json`，遇到無效格式、符號連結或多重硬連結即停止。現有目標須由目前使用者私有，且視窗與檔名相符。請先將異常檔案移到受保護的備份位置再重試。
- 同一資料目錄的管理 CLI 匯入會互斥。請避免同時手動修改日曆目錄。發布前的錯誤不會替換舊檔。若出現 `PublishedDurabilityUnknown`，新檔已發布，但無法確認目錄已持久保存。以同一份匯出重新預覽時會回傳 `action="unchanged"`（`unchanged` 不會重新同步目錄），因此請在儲存層直接確認資料與目錄的持久性並檢查儲存設備，再決定後續處理。

## 重疊任務與檔案更新

同一個常駐 Worker 依檔名排序，跨任務快取前 128 個匯出檔的解析結果。其餘檔案仍逐一讀取與驗證，不會擠掉前面的快取。每個任務仍會列舉 `calendar/` 下的 JSON，檢查私有目錄及開啟的檔案，依裝置、inode、大小與奈秒級修改及狀態變更時間辨識檔案。快取命中時省去重讀內容和解析。Worker 重新啟動後會重新載入。掃描時暫時保留前一輪最多 128 份解析結果，同時建立本輪最多 128 份的新快取，避免新增排序較前的檔案時逐一淘汰仍會用到的資料。掃描中斷則捨棄新快取。

每輪都會依當前檔案清單建立可查詢的視窗。移除匯出檔後，下一輪不會再使用該檔的舊價格。更新時請在同一檔案系統寫好暫存檔，再原子替換目標 JSON。暫存檔名請勿以 `.json` 結尾。請使用支援細粒度時間戳的本機檔案系統。快取依檔案屬性辨識，原地改寫若大小和時間戳都沒改變，可能讀到舊的解析結果。掃描期間整個目錄沒有鎖定。列舉後才移除或改為符號連結的檔案可能被略過，若已開啟舊檔則該輪仍可能讀到舊內容。請待更新結束後再執行一輪核對。Worker 遇到無法讀取、格式錯誤或觀測時間在未來的檔案，會略過該檔並以 `calendar_exports_skipped` 記錄數量。只要有涵蓋本任務的有效視窗，其他航線的壞檔就不會中止本輪。若有錯誤且沒有符合的視窗，則本輪失敗，不沿用舊價。目錄權限不符時，請先修正權限再執行。

每次掃描上限為 4,096 個目錄項目，含非 JSON 檔案。超過時會停止本輪，請將已不用的匯出移到其他受保護的目錄。

快取不會延長有效期限。Worker 以匯出時的 `observed_at` 判斷是否逾七天。未來時間會使匯入失敗，即使命中快取也一樣。

私人資料目錄必須由目前使用者擁有，且群組及其他使用者沒有任何權限（例如 `chmod 700`）；匯入檔須為不超過 2 MB 的一般檔案。日期採 `YYYY-MM-DD`，`verified` 必須為 JSON 布林值。

每次規劃或查詢最多 366 天。起始月份必須能推算完整雙月視窗的結束邊界，因此不接受西元 9999 年 11 月或 12 月起始的視窗。Worker 掃描時，依搜尋條件與起始月份分組。每組按日期排序後比較最新觀測時間的匯出內容。只有本輪實際選用且未過期的視窗互相矛盾時，本輪才會因衝突失敗且不寫入價格。已過期的衝突視窗仍回傳 `stale`，若有更新的重疊視窗則以新資料為準。較舊版本之間的衝突不影響結果，檔名排序也不影響判定。單獨呼叫 `import_file` 時，若新檔與目前保留的同一視窗觀測時間相同但內容不同，匯入器會立即拒絕該檔。

同一搜尋條件的視窗重疊且觀測時間相同時，查詢優先採用起始月份較晚的視窗，因此結果不受匯入順序影響。同一起始月份若先匯入較新的觀測，再匯入較舊觀測，快取仍保留較新的資料。

## 核對一輪的涵蓋率與成本

Worker 在完成掃描後離開日曆處理流程時會輸出一筆 `calendar_import`。用 `run_id` 對照工作紀錄。匯出檔必須是 UTF-8 JSON，物件內的鍵不能重複。`observed_at` 請使用含時區的完整 ISO 日期時間，例如 `2028-01-01T10:00:00+08:00`。

| 欄位 | 如何解讀 |
|---|---|
| `files_read`、`cache_hits` | 實際嘗試讀取內容的檔案數與重用解析結果的檔案數。其他航線或無效檔案也可能占用讀取成本。 |
| `windows_used` | 實際提供本輪日期資料的不同有效視窗數。 |
| `days_requested`、`priced_days`、`sold_out_days` | 裁切後的要求天數、有價天數與明確售罄天數。價格涵蓋率為有價天數除以要求天數。若中途取消或逾時，計數只反映已讀取的日期，請先核對完成狀態。 |
| `page_navigations`、`http_requests`、`detail_queries` | 離線匯入的頁面導覽、底層 HTTP 請求、明細查詢各為 0。這些欄位不含製作匯出檔的成本或通知投遞。 |

例如 2028 年 1 月和 2 月共 60 天。若同一份雙月匯出有 58 天價格、1 天售罄、1 天缺漏，價格涵蓋率為 58/60。即使允許明細查詢，缺漏日也維持缺漏。要對照明細時，另建只涵蓋已獲准日期和來源的明細任務，兩種模式分開保存。

## 真實資料驗證紀錄

單一畫面無法代表所有航線的視窗、定價方式或自動存取許可。取得服務方對資料來源、擷取方式、頻率和用途的許可後，才可依許可範圍做低頻觀測。遇拒絕或限流時停止。只在受保護的本機紀錄下列資訊，不提交原始頁面、請求標頭、瀏覽器記錄檔或憑證。

1. 記錄允許的方式和範圍、觀測時間與時區、航線、單程、艙等、人數及來源。任一條件不符時，不套用本格式的預設值。
2. 記錄第一個和最後一個實際可見日期、各狀態天數和翻頁後的重疊。分別記錄導覽次數、底層請求數及明細查詢數。無法觀察的項目填「未知」。
3. 核對幣別、金額單位、稅費、票種、行李、價格適用人數和更新時間。僅在另有明細查詢許可時抽查同條件同日樣本，分開記錄兩個價格、觀測時間與差異。
4. 只有確認符合本格式時才匯入。未確認的定價語意維持 `verified=false`。欄位由匯出者聲明，匯入器無法替服務方背書。無法確認幣別或金額單位時勿填入價格。

## 手動轉錄畫面

已確認為 TWD、每位成人、單程、艙等不限、1 位成人且符合任務條件時，可在 `days` 中使用 `{"date":"2028-01-01","display_twd":"3,426"}`。整份匯出必須標記 `verified=false`。這個格式只接受畫面上的金額文字，不可在同一列混用 `price_minor` 或 `status`。

- `"3,426"` 與 `"3426"` 轉成 342600 個百分之一元。保留日曆參考價語意，明細起價可能不同。
- 空字串代表看得到日期但沒有報價，記為 `blank`。未轉錄的日期則是 `missing`。
- `"查價"` 或 `"1.3萬"` 記為 `not_loaded`，表示尚無精確金額，不參與低價判斷。請勿自行補零、四捨五入或當成售罄。
- 請以日期欄位的位置核對節日取代日號的格子。請確認直飛篩選已實際套用到日曆價格，再標示 `direct_only=true`。若僅能確認明細搜尋條件或頁面另有限制，請勿匯入。

## 匯入前核對涵蓋範圍

在已安裝 V3 依賴的專案根目錄執行 `python -m scripts.check_calendar < /私有目錄/window.json`。先在 Worker 掃描目錄以外核對。工具從標準輸入讀取單份匯出，僅顯示兩個月的天數、各狀態筆數及缺日數，不列出航線、金額或原始內容，也不寫入監控資料庫。含歷史資料的檔案也可以核對，能解析不代表仍在有效期限內。

`price` 是精確顯示金額的天數，不能據此判定含稅或保證可購買。`source_requests` 一律為 null，因為匯出內容無法證明取得資料時的底層請求數。請另外記錄獲准觀測的實際數字。離線檢查本身不產生網站導覽、HTTP 或明細查詢。

## 即時查詢易遊網

在新增或編輯任務時，選「日曆參考價」及「即時查詢易遊網」，再指定航線、日期與是否僅限直飛。既有任務維持本機匯入，必須明確改選才會上網。手動執行不必啟用排程。排程和促銷間隔至少 60 分鐘。在相同任務、航線、來源及航程範圍內切換日曆資料來源會沿用歷史基準。需要完全分開時請複製任務。

僅在獲准存取的環境設定 `EZTRAVEL_ALLOW_LIVE=1`。Worker 每個雙月視窗向易遊網公開日曆的 `flightLowPrice` 發出一筆固定 POST（停用環境變數代理、不跟隨轉址、送出 `Accept-Encoding: identity`），與明細查價共用鎖、額度、冷卻、`detail_in_flight` 與停查保護。例如 3 月整月只需一筆請求，執行進度仍按 31 個出發日計算。若結束月超過台北當月往後第 13 個月，Worker 會在查詢前以設定錯誤停止，整輪不耗用請求額度。實際可查日期仍由易遊網決定。

在帳本記帳與本地進度寫入完成後、送出網路請求前，`CalendarGuard.reserve`（適用於 Worker 與 `scripts.live_calendar` CLI）會再次核對取消旗標、checkpoint、連線查價開關、剩餘時間（Worker 在進入查價程序前設定本輪 `deadline`，並由 `checkpoint()` 強制；`CalendarGuard.__init__` 本身不設定期限，除非外部指定）與共用停查狀態。若在送出前確定中止，保留已記帳的請求次數，並僅在 `state_lock` 下確認標記仍為 `detail_in_flight` 後移除，避免覆蓋其他已寫入的停查限制或遮蔽原始錯誤。

收到 HTTP 200 後，以 `decode_content=False` 逐段讀取原始回應串流（urllib3 `read1`，每次讀取後即核對 120 秒期限與取消旗標；標頭階段與單次阻塞 socket 讀取僅能合作式檢查）。傳輸框架採嚴格驗證：拒收同時出現 `Transfer-Encoding` 與 `Content-Length`、重複標頭、非單一 `chunked` 或串接的 `Transfer-Encoding`，以及格式錯誤、超過 8,000,000 bytes 或與實際位元組數不符的 `Content-Length`。另會透過 `urllib3.util.response.assert_header_parsing` 驗證底層 `response.raw._original_response` 與 `response.raw._fp`（若為 `http.client.HTTPResponse`）的 `msg` 標頭解析狀態，要求 `isinstance(msg, http.client.HTTPMessage)`，並拒收 `msg.is_multipart()`、非空 `msg.get_payload()` 或 `msg.get_unixfrom() is not None`，且讀取／檢查時的非預期例外皆 fail-closed（缺省屬性視為不存在）（`scripts/live_calendar.py` 本身不記錄原始標頭或解析錯誤文字；`CalendarSession.send()` 為單次使用（`request_prices()` 進入請求後結束（含例外）即關閉 `CalendarSession`，`capture()` 亦以 `with CalendarSession() as session:` 確保關閉），並僅在 `CalendarSession.send()` 執行期間對 `urllib3.connection` 掛載以執行緒為範圍、含引用計數的 logging 過濾器，將 `HeaderParsingError`、`TypeError` 或包含 `"Failed to parse headers"` 的日誌紀錄遮蔽為 `"Failed to parse headers (redacted)"`（不含原始 URL、標頭、token 或 traceback，該執行緒離開時停用遮蔽，引用計數歸零即自 logger 卸載）；其他 logger（如 `urllib3.connectionpool`、`http.client`、`requests`、自訂 adapter）以及 `CalendarSession.send()` 以外的呼叫仍須由部署環境自行控管）：HTTP 200 若含標頭解析缺陷、未解析標頭資料、非預期 MIME／`From ` 內容或非 `HTTPMessage`，會在讀取內容前直接拋出 `CaptureError` 並保留 `detail_in_flight`。對於所有 HTTP 200 回應，在讀取內容前皆會驗證 `response.headers` 與 `Mapping` 型別 `response.raw.headers` 中的 `Trailer` 宣告：若宣告 `Content-Encoding`／`Transfer-Encoding`／`Content-Length`／`Retry-After`，或值為非確切 `str`、含非 ASCII 字元或不符合 RFC 9110 field-name 語法，皆直接拋出 `CaptureError`（保留 `detail_in_flight`）。此外，若 `Transfer-Encoding: chunked`，`response.raw.headers` 讀取／疊代失敗或含非確切 `str` 鍵也會於讀取前 fail-closed 並保留 `detail_in_flight`；非 chunked 的 HTTP 200 則於讀取前略過讀取／疊代失敗或含非確切 `str` 鍵的 `response.raw.headers`（有效 JSON 可照常處理，但若為存取驗證頁，後續會由 `_headers_for_guard` 將 `Retry-After` 標記為 `unreadable`）。標示 `Transfer-Encoding: chunked` 時，直接於 `http.client.HTTPResponse.fp` 以 `read1` 緩衝讀取器（僅在缺少 `read1` 時退回 `read`；不使用會反覆 `recv` 直到 `\n` 的 `readline`）驗證 RFC 9112 分塊格式，並做對稱串流檢查（要求 `raw.chunked` 與 `http_resp.chunked` 皆為 `True`、`http_resp.chunk_left` 與 `http_resp.length` 皆為 `None`、`http_resp.fp` 存在且未關閉、`http_resp.closed` 為 `False`，且非 `chunked` 路徑亦拒收任一方為 `chunked=True`）：僅接受 1 至 16 位十六進位區塊大小（拒收 chunk extension；單塊及累計區塊大小上限 8,000,000 bytes，於區塊標頭立即拒絕超限）、精確的 `\r\n` 區塊結尾、零長度結束區塊、有界 trailer（最多 100 行；所有區塊大小行、區塊結尾 `\r\n`、零長度結束區塊、trailer 行與最終 `\r\n` 等分塊控制中繼資料合計上限 65,536 bytes）、符合 RFC 9110 語法的 trailer（禁止 `\r`／`\n`／`\x00`／無效控制字元及 `Content-Encoding`／`Transfer-Encoding`／`Content-Length`／`Retry-After` trailer）與最終 `\r\n` 空行，並於每次讀取前後核對 120 秒期限與取消旗標。分塊回應完成後會保留 `response._content_consumed = False` 並關閉底層 `raw` 串流，避免將緩衝區殘留位元組的 keep-alive 連線放回連線池。在分塊結束 `\r\n` 驗證完成後的 `http_resp.close()`、回應結束時的 `response.close()`（於 `check()`／`validate()` 前執行，驗證前即會抑制其清理 `Exception`）與 `request_prices()` 結束時對 `CalendarSession` 呼叫的 `session.close()`／`CalendarSession.__exit__()` 清理期間，會透過 `_safe_close` 抑制清理例外 `Exception`（絕不抑制 `BaseException`、讀取錯誤、框架／gzip／標頭解析錯誤、期限、取消或持久化停查寫入失敗），避免 socket／連線關閉失敗遮蔽 `StopQuery`（`401`／`403`／`429`／`503` 或 `access_page`）、遺失 `access_page` 持久化／`Retry-After`／`stage="access_page"` 診斷，或在單次工作階段上捨棄已驗證完成的 HTTP 200 回應。若回應標示 `Content-Encoding`，僅接受單一 `identity`（或缺省／空值，上限 8,000,000 bytes），以及單一 `gzip`／`x-gzip`：後者以嚴格單一成員 RFC 1952 gzip 增量解碼，原始與解壓後大小各自上限 8,000,000 bytes，須確認完整 `eof`、CRC32／ISIZE 尾碼且無多餘位元組；其他編碼、串接編碼、格式錯誤或重複標頭皆直接 fail-closed。完成底層串流關閉呼叫（清理例外 `Exception` 由 `_safe_close` 抑制）並通過回應驗證（傳入 `validate` 時須驗證成功且再次核對期限與取消旗標；直接呼叫 `request_prices()` 未傳入 `validate` 時亦會拒收開頭為 `<` 的 HTML），才解除 `detail_in_flight`（若已辨識為 HTTP 200 存取驗證頁，仍優先寫入 `access_page` 停查）；若串流中斷、分塊格式或 trailer 異常、解碼或尾碼不完整、超限、送出後取消、收到非 Incapsula HTML（`unexpected_html`，符合 `_HTML_START`：可選 UTF-8 BOM 與前導空白後接 `<`）或無法確認的 HTTP 200 回應內容（`response`），則保留 `detail_in_flight`（`releasable=false`，封鎖後續自動查詢待人工核對）與請求計數，不偽造 HTTP 403 或 `Retry-After`。非 200 回應不會跟隨轉址或讀取回應內容：201／204／206 會清除 `detail_in_flight` 並拋出 `CaptureError`（離開 `with CalendarGuard` 前保護層仍可使用）；`300–599`（含 304 與轉址；超出 `[200, 600)` 的無效狀態碼會保留 `detail_in_flight`）會交由保護層清除 `detail_in_flight` 並以 `StopQuery` 中止該次工作階段。401、403、429、503 若遭遇初始標頭讀取失敗或非確切 `str` 鍵（由 `_snapshot_headers` 攔截）、初始標頭重複 `Retry-After`（由 `_normalize_headers` 攔截），或 `_headers_for_guard` 檢出底層 `http.client.HTTPResponse.msg` 標頭解析缺陷、未解析資料、非預期 MIME／`From ` 內容或非 `HTTPMessage`，或核對初始標頭 `Trailer` 宣告／底層 `response.raw.headers`（若為 `Mapping`，如 `HTTPHeaderDict`）時遭遇讀取／疊代失敗、非確切 `str` 鍵、重複 `Retry-After` 項目（避免經 `CaseInsensitiveDict` 合併後遮蔽）或 `Trailer` 宣告 `Retry-After`（含非確切 `str`、非 ASCII 或格式異常值），都會保留實際 HTTP 狀態與停止來源（不讀取回應內容），不信任較短預設值或較早出現的單一 `Retry-After`，並由保護層將 `Retry-After` 標記為 `unreadable`（`clock_unavailable=True`，fail-closed）且寫入共用停查保護；而單一無效 `Retry-After` 字串則依既定規則解析（`evidence="invalid"`；空字串、無法解析字串或負非零 delta 套用本機預設 300 秒冷卻，但 `-0`、前導 `+` delta、含額外換行或可被 `parsedate_to_datetime` 解析的非正規 HTTP-date 仍依解析結果計算或夾限；時鐘不可用時則轉為 `unreadable`／`clock_unavailable=True`，且 401／403 與存取驗證頁仍會寫入須人工解除的停查標記）。HTTP 200 存取驗證頁亦會由 `_headers_for_guard` 核對 `response.raw.headers`：重複 `Retry-After` 一律標記為 `unreadable`，且僅限非 chunked 時對 `response.raw.headers` 讀取／疊代失敗或非確切 `str` 鍵標記為 `unreadable`（標頭解析缺陷、未解析資料、非預期 MIME／`From ` 內容或非 `HTTPMessage`、`Trailer` 違規與 chunked 的 `response.raw.headers` 錯誤已於讀取內容前 fail-closed 並保留 `detail_in_flight`）。

以單程和城市代碼查詢，出發與抵達機場欄位留空。日曆以每位成人的參考價呈現。勾選「僅限直飛」會送出 `direct=true`，未勾選則送出 `direct=false`，包含直飛與轉機。城市可能涵蓋多個機場，日曆沒有逐段航班或購票條件，也無法證明每天都同時比較 Ct 和 EzTravel。訂購前請核對實際航班和價格。

即時任務只採用本輪回應，不讀取或覆蓋本機匯入檔，也不補查明細。Worker 會核對回應的起訖城市，從當次回應取出所需的兩個月份，並檢查回應若夾帶 `direct`、`directOnly`、`isDirect`、`isDirectFlight`、`nonstop`、`stopCount`、幣別、旅客數、機場或回程日期等欄位時是否與查詢條件矛盾（含單日列內部的直飛與轉機欄位衝突）；任一矛盾會使整份視窗失效。由於並非所有回應都會回傳這些條件欄位，結果仍標示 `verified=false` 為未驗證參考價，無法單憑回應證明供應商實際套用了全部條件。若視窗的第一個月完全沒有有效價格，就停止查詢並保留共用的 `detail_in_flight` 保護（`releasable=false`，不自動重試），待人工核對，而非僅結束目前視窗。網站畫面即使顯示「萬」，只要日曆回傳完整的新台幣整數金額，Worker 就會依該金額記錄參考價。例如回傳 11234 元會存為 1123400 分。請勿從畫面簡寫推算價格。有效視窗中未回傳報價的日期記為 `blank`，無法據此判定售罄。即使所有日期都已處理，整輪仍可能只取得部分票價。

## 單次命令

在專案 V3 Python 環境或 Docker 映像內執行 `scripts.live_calendar`。使用與 Worker 相同的私有資料目錄和帳號，以共用鎖、額度及停查狀態。請勿改用其他目錄避開限制。

```bash
EZTRAVEL_ALLOW_LIVE=1 python -m scripts.live_calendar \
  --data-dir "$DATA_DIR" --origin SPK --destination TPE --direct-only --month 2027-03
```

這會發出一筆真實的日曆請求，取出指定月份和次月的資料。省略 `--month` 時以台北當月為起始月。預設只輸出 JSON，含每日狀態和新台幣分，不寫入日曆檔。若要將這次結果提供給本機匯入任務，請在執行前加上 `--publish`。工具會以同一份資料預覽、核對摘要並匯入相同航線與範圍的雙月檔案。再次執行命令會重新查詢。匯入不觸發任務，既有排程仍可能依通知條件發送提醒。

資料標示為未驗證。若無法確認回應，請保留既有資料，勿自動重試。遇 401、403、429、503 或傳輸結果不明時請先檢查停查狀態。即使未匯入，請求額度與保護紀錄仍會保留。

若 Worker 記錄 `calendar_capture_failed`，可依 `stage` 判斷失敗位置。收到 HTTP 200 仍可能是存取驗證頁（`access_page`）、其他 HTML（`unexpected_html`）或無法確認的日曆資料（`response`）。這些情形不會寫入該視窗的票價，且日誌不記錄供應商 HTML、Cookie 或識別碼；標準錯誤輸出寫入失敗也不會遮蔽停查錯誤。其中 `access_page` 專指已確認的 Incapsula 驗證頁；`unexpected_html` 與 `response` 不會呼叫完成解除程序，會保留 `detail_in_flight`（`releasable=false`，封鎖後續自動查詢待人工核對），也不會偽造 HTTP 403 或 `Retry-After`。

辨識到 HTTP 200 存取驗證頁（`access_page`）時，Worker 與單次命令會在完整讀完串流後寫入共用的持久化 `.scraper_state.json` 停查狀態（`request_blocked="access_page"`、`blocked_http_status=200`、`detail_stop.reason="access_page"`、`detail_stop.source="EzTravel"`），並在 `StopQuery`／`runs`／`access_denied` 診斷欄位標示 `origin="response"`（`runs` 為 `stop_origin="response"`），**不會偽造 HTTP 403 或 `Retry-After`**。等待期限依可驗證的 `Retry-After` 計算，確認未提供時採本機預設 300 秒。此停查會一併封鎖後續的明細與即時日曆任務（本機匯入不受影響），必須等待期限屆滿並確認服務方允許存取後，由管理員於停查管理頁或 `POST /api/v1/stop/release` 備份並人工解除。Worker 可保持運作；解除前若有查價輪次進行中，解除請求會等待輪次結束，最多三秒，仍忙碌時回報 `stop_busy`。解除後到期排程可能立即查價。若停查狀態寫入失敗，或期間已被其他停查限制取代，系統會保留較具權威性的狀態（`detail_in_flight` 或新的停查標記），該輪改以 `provider` 結束；只有 Worker 會輸出 `access_denied` 事件（`scripts.live_calendar` CLI 不輸出此事件），於此情形記錄 `persistence_failed=true`、`stop_detail="access_page"`、`origin="response"`、`source="EzTravel"` 與 `http_status=200`。

註：先前的本機 Worker 實站測試曾收到 HTTP 200 存取驗證頁而未取得票價；已立即停止實站重試，也未繞過驗證。離線測試與合成回應不代表實站 Worker 查價成功。
