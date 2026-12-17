# Monitor Store（目前範圍）

本文件描述目前 `backend/` 已實作的本機 SQLite repository。它提供任務與執行佇列、價格觀測、通知事件及日曆匯出查詢的資料層；[Worker](worker.md) 由獨立程序消費佇列。

## Schema 與資料語意

Alembic migrations 管理 schema；部署時明確執行 `backend.database.migrate(path)`，API/worker 啟動不會自動遷移。資料庫限定私有本機檔案，目錄權限需為 0700、檔案不得對群組或其他使用者開放；SQLite WAL 與 foreign keys 必須可用。`Database` 使用 NullPool，寫入以 `BEGIN IMMEDIATE` 短交易序列化。

| 表 | 用途 |
|---|---|
| `monitor_tasks` | 版本化的 `TaskSpec` JSON、排程時間、啟停與軟刪除。 |
| `runs` | 任務設定快照、觸發來源、狀態、時間、進度、請求數與錯誤碼；同一任務最多一筆 queued/running，整個 store 限單一 running run。 |
| `price_observations` | run/task、航線、來源、模式、出發日、觀測時間、結果狀態、完整/驗證旗標、幣別與價格。唯一鍵為 run、來源、出發日。 |
| `notification_events` / `deliveries` | 去重鍵唯一的事件，以及每事件每管道一筆投遞狀態、嘗試次數、下次重試時間及內部收件設定版本。 |
| `pending_evaluations` | 完成執行但尚未處理完價格規則的 run ID，Worker 重啟後接續處理。 |
| `worker_state` | 單一 worker heartbeat。 |
| `legacy_baselines` | 舊通知價格基線。只有經確認為單一來源的資料才用來抑制相同來源的目標價提醒。 |

任務規格由 `TaskSpec` 驗證：detail 最長 62 日、calendar 最長 366 日；calendar 只接受 EzTravel。價格以正整數最小貨幣單位（通常分）保存；僅 `status='price'` 可有正價格，無票、失敗、未知等狀態價格必為 NULL，不能以 0 代表。幣別與來源需隨觀測解讀，日曆參考價和明細價屬不同模式。時間以含時區 ISO 字串保存，`utc()` 將其正規化為 UTC。

### 執行與觀測的一致性

建立及更新任務時會再次驗證設定。排程器遇到損壞的舊設定時會暫停該任務，避免其他任務一起停擺。修正後請重新儲存並確認下次執行時間。

`succeeded` 和 `empty` 要求已保存的完整觀測涵蓋認領當下仍有效的每個日期及來源。前者至少一筆有價，後者全部售罄。若只取得部分可用資料，須以 `partial` 結束。執行中的候選價可以顯示，但歷史低價只採計已完成且未取消的成功或部分成功輪次中，觀測時間不晚於完成時間的完整正價。

## Repository 使用

以已遷移的 DB 路徑建立 `Store(path)`。所有傳入 `now` 的時間應為 timezone-aware `datetime`；呼叫端負責在完成後 `engine.dispose()`。

- 任務：`create_task(spec, now)`、`get_task(id)`、`list_tasks(limit=50, offset=0)`、`update_task(id, spec, version, now)`、`delete_task(id, version)`。更新/刪除需提供當前版本；刪除有作用中的 run 時會衝突。分頁限制 limit 1–500。
- 執行：`enqueue(id, now, trigger='manual')`（trigger 可為 manual/scheduled/cli）、`enqueue_due(now)`、`get_run(id)`、`list_runs(task_id=None, limit=50, offset=0)`。worker 端使用 `worker_lock(now)`、`claim(now)`、`progress(...)`、`finish(...)`、`cancel(...)` 及 `heartbeat(now)`；`health()` 回傳 heartbeat、queue depth、下次排程與最近成功/失敗時間。
- 觀測/通知：`record_price(...)`、`list_prices(...)`、`queue_event(...)`、`list_events(...)`、`list_deliveries(...)`、`record_delivery(...)`。只允許 succeeded 或 partial 結束的執行建立通知。觀測查詢只讀資料庫，不會觸發網路抓取。
- 維護：`backend.maintenance` 提供一致性 SQLite backup/restore、明確欄位映射的舊 JSON 基線匯入及觀測 retention CLI；restore 目的地須是新檔，切換前應停止使用者。

錯誤以 `Conflict` 表示版本過舊、狀態不允許或 worker 已執行；`NotFound` 表示資源不存在；輸入不合法會拋 `ValueError`。這些是 Python repository 介面，尚不是 HTTP 狀態碼或 Pydantic API 回應契約。

### 投遞一致性

`queue_event` 收到相同去重鍵時，會核對事件內容與管道集合。內容一致才回傳原事件，若意圖不同則回報 `Conflict`，不會默默丟棄新要求或重送原通知。已刪除任務不得再建立事件。重試必須指定含時區且晚於當下的時間。

## 邊界與後續

目前只有單機、本機檔案系統及單 worker 的設計；不可把 SQLite 放在一般網路共享檔案系統供多主機使用。Store 建立佇列並提供 claim/lock 原語，但不會自行執行 scraper、排程循環或通知外送，也不保證外部通知 exactly-once。Calendar 匯出快取是獨立檔案型查詢元件，不等同 `price_observations` 歷史。
