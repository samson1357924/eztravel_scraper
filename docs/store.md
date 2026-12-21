# Monitor Store（目前範圍）

本文件描述目前 `backend/` 已實作的本機 SQLite repository。它提供任務與執行佇列、價格觀測、通知事件及日曆匯出查詢的資料層；[Worker](worker.md) 由獨立程序消費佇列。

## Schema 與資料語意

Alembic migrations 管理 schema；部署時明確執行 `backend.database.migrate(path)`，API/worker 啟動不會自動遷移。資料庫限定私有本機檔案，目錄權限需為 0700、檔案不得對群組或其他使用者開放；SQLite WAL 與 foreign keys 必須可用。各連線明訂 `synchronous=FULL`。初次建立請指定不存在的資料庫路徑。現有空檔、非應用資料庫或不支援的版本會被拒絕。`Database` 使用 NullPool，寫入以 `BEGIN IMMEDIATE` 短交易序列化。

| 表 | 用途 |
|---|---|
| `monitor_tasks` | 版本化的 `TaskSpec` JSON、排程時間、啟停與軟刪除。 |
| `runs` | 任務設定快照、觸發來源、狀態、時間、進度、請求數與錯誤碼；同一任務最多一筆 queued/running，整個 store 限單一 running run。 |
| `price_observations` | run/task、航線、來源、模式、出發日、觀測時間、結果狀態、完整/驗證旗標、幣別與價格。唯一鍵為 run、來源、出發日。 |
| `notification_events` / `deliveries` | 去重鍵唯一的事件，以及每事件每管道一筆投遞狀態、嘗試次數、下次重試時間及內部收件設定版本。 |
| `pending_evaluations` | 完成執行但尚未處理完價格規則的 run ID，Worker 重啟後接續處理。 |
| `worker_state` | 單一 worker heartbeat。 |
| `legacy_baselines` | 舊通知價格基線。只有經確認為單一來源的資料才用來抑制相同來源的目標價提醒。 |
| `detail_progress` | 明細任務各版本的輪替起始位置，在寫入明細觀測時同交易更新。 |

任務規格由 `TaskSpec` 驗證：detail 最長 62 日、calendar 最長 366 日；calendar 只接受 EzTravel。任務門檻和日曆匯出上限為 2,147,483,647 分，資料庫保留 SQLite 有號 64 位整數的容量，供明細與舊紀錄轉入。價格以正整數最小貨幣單位（通常分）保存；僅 `status='price'` 可有正價格，無票、失敗、未知等狀態價格必為 NULL，不能以 0 代表。幣別與來源需隨觀測解讀，日曆參考價和明細價屬不同模式。時間以含時區 ISO 字串保存，`utc()` 將其正規化為 UTC。

### 排程與固定日期到期

固定任務在任務時區的最後出發日全天仍有效。跨過當地午夜後，排程器不再建立輪次，歷史觀測、執行與通知紀錄仍保留。滾動任務會在每次入隊時重新計算日期。

| 操作 | 下次排程 `next_run_at` |
|---|---|
| 停用或出發日全部已過 | 清空。停機期間錯過的排程在 Worker 下次處理該排程時清空。 |
| 新增、重新啟用、修復損壞設定或將過期任務改回有效區間 | 若已啟用且仍有效，從儲存當下起可排程。 |
| 固定任務仍有效但已無下一輪，延長結束日、變更時區或改為滾動 | 若已啟用，從儲存當下起可排程。 |
| 其他已啟用任務修改週期 | 從儲存時刻起加上新間隔，增減皆同。間隔以 UTC 經過分鐘計算，跨日光節約時間也適用。 |
| 其他編輯 | 保留排程時間。只改名稱不會重啟已無下一輪的任務。 |

表格由上至下取第一個適用情形。任何下一輪時間若超過固定任務的最後出發日，都會清空。因此 `enabled=true` 且 `next_run_at=null` 可能是最後一天已無下一輪。只要出發日尚未全部過去，仍可手動執行。已過期時，API 和 CLI 拒絕新增手動執行，Store 回報 `Conflict`。

編輯或停用不會取消已排隊或執行中的工作。排程遇到作用中的工作會合併該輪，保留原快照並依目前設定計算下次排程。手動執行也會沿用作用中的工作，指定其他版本則回報衝突。若排隊期間日期全部過去，原工作認領後以 `config_error` 結束一次，不發出查價請求。取消只作用於該筆工作，後續排程仍依任務設定執行。刪除前需先取消或完成作用中的工作。停用、到期與刪除都不會撤回已經排入的通知，詳見[時效與人工補送](alerts.md#時效與人工補送)。

### 執行與觀測的一致性

建立及更新任務時會再次驗證設定。排程器遇到損壞的舊設定時會暫停該任務，避免其他任務一起停擺。清單會略過無法解析的設定、快照與建立時間，原始資料留在庫中。排隊快照損壞時，認領階段會將該輪標為 `config_error`。若任務本身的設定損壞，請先停止服務並備份，在還原副本用唯讀查詢 `SELECT id, version FROM monitor_tasks WHERE deleted = 0` 核對日誌指出的任務和版本。使用完整的新設定和該版本呼叫 `update_task` 即可替換損壞的設定，請重新核對下次執行時間。歷史執行快照不隨此操作改寫。

`succeeded` 和 `empty` 要求已保存的完整觀測涵蓋認領當下仍有效的每個日期及來源。前者至少一筆有價，後者全部售罄。多範圍查詢若有航程缺價且其餘查詢完整，記為 `scope_gap`，不更新最近成功或失敗時間，不累計連續部分失敗。若因錯誤只取得部分可用資料，須以 `partial` 結束。執行中的候選價可以顯示，但歷史低價只採計已完成且未取消的成功、部分成功或航程缺價輪次中，觀測時間不晚於完成時間的完整正價。若結算時發現觀測時間晚於完成時間，該輪會轉為 `failed`，異常觀測標記為不完整。離線匯出可早於執行開始，時效由日曆提供者檢查。

`backend.history.calendar_rows(db, task_id, start, end)` 依目前任務的航線、模式和來源讀取最多 366 天的最新結果。若新一輪漏查某日，原有的舊價在日曆會改顯示為 `missing`，原始觀測仍保留在歷史查詢中。從未觀測的日期不產生資料列。取消、中斷或仍在執行的候選價格在日曆標示 `complete=false`，不能納入區間最低價。歷史低價和提醒基準依執行順序採計嚴格遞增的觀測時間，回退或重複的時間不會改寫低點。

## Repository 使用

以已遷移的 DB 路徑建立 `Store(path)`。所有傳入 `now` 的時間應為 timezone-aware `datetime`；呼叫端負責在完成後 `engine.dispose()`。

- 任務：`create_task(spec, now)`、`get_task(id)`、`list_tasks(limit=50, offset=0)`、`update_task(id, spec, version, now)`、`delete_task(id, version)`。更新/刪除需提供當前版本；刪除有作用中的 run 時會衝突。分頁限制 limit 1–500。
- 執行：`enqueue(id, now, trigger='manual')`（trigger 可為 manual/scheduled/cli）、`enqueue_due(now)`、`get_run(id)`、`list_runs(task_id=None, limit=50, offset=0)`。worker 端使用 `worker_lock(now)`、`claim(now)`、`progress(...)`、`finish(...)`、`cancel(...)` 及 `heartbeat(now)`；`health()` 回傳 heartbeat、queue depth、下次排程與最近成功/失敗時間。
- 觀測/通知：`record_price(...)`、`list_prices(...)`、`queue_event(...)`、`list_events(...)`、`list_deliveries(...)`、`record_delivery(...)`。只有 succeeded、partial 或有完整有效報價的 scope_gap 輪次可建立票價通知。觀測查詢只讀資料庫，不會觸發網路抓取。
- 維護：`backend.maintenance` 提供一致性 SQLite backup/restore、明確欄位映射的舊 JSON 基線匯入及觀測 retention CLI；restore 目的地須是新檔，切換前應停止使用者。

錯誤以 `Conflict` 表示版本過舊、狀態不允許或 worker 已執行；`NotFound` 表示資源不存在；輸入不合法會拋 `ValueError`。這些是 Python repository 介面，尚不是 HTTP 狀態碼或 Pydantic API 回應契約。

### 投遞一致性

`queue_event` 收到相同去重鍵時，會核對事件內容與管道集合。內容一致才回傳原事件，若意圖不同則回報 `Conflict`，不會默默丟棄新要求或重送原通知。提醒規則在符合重新觸發條件時才增加 `generation`。同一代相同意圖即使先前投遞已全部失敗，重播仍只回傳原事件。停用任務會停止排程，手動執行仍可建立事件。已刪除任務不得再建立事件。停用或刪除任務不撤回已排入的投遞，若要停止傳送請停用對應管道。重試必須指定含時區且晚於當下的時間。

## 邊界與後續

目前只有單機、本機檔案系統及單 worker 的設計；不可把 SQLite 放在一般網路共享檔案系統供多主機使用。Store 建立佇列並提供 claim/lock 原語，但不會自行執行 scraper、排程循環或通知外送，也不保證外部通知 exactly-once。Calendar 匯出快取是獨立檔案型查詢元件，不等同 `price_observations` 歷史。
