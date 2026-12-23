# 單機監控的資料流

系統只需要一台 Linux 主機、一個本機資料目錄和一個執行排程的 Worker。瀏覽器關閉、Web 重啟或開啟多個分頁都不會啟動另一份排程。

```text
瀏覽器 ── 同源 HTTPS 或本機 HTTP ── FastAPI ── MonitorService ──┐
                                                                ├─ Store ── SQLite
本機管理命令 ── backend.cli ────────────────────────────────────┘             │
                                                                              │
授權匯出的 JSON ── OfflineCalendar ─────────┐                                 │
獲准的公開日曆 POST ─ LiveCalendarProvider ─┼─ Worker ── 價格觀測與提醒判斷 ──┘
獲准使用的明細來源 ── DetailProvider ───────┘  └── Channels ── 通知服務
```

## 程式邊界

- `backend.api` 處理 HTTP、授權與錯誤。輸入和輸出的欄位由 `contracts`、`dto` 定義。瀏覽器只保存目前工作階段所需的短期資訊，透過 [API](api.md) 輪詢執行紀錄與價格。後端不執行從瀏覽器上傳的設定。
- `backend.services` 擴充本機 CLI 與 Worker 使用的 Store，加入管理頁需要的查詢。Store 透過 SQLAlchemy 交易處理版本衝突、入隊、防重、認領與完成工作。[資料庫文件](store.md)說明金額、時間與資料保留方式。
- HTTP 路由依賴應用服務，不直接操作通知管道或儲存層；服務向下呼叫 Store、通知設定及歷史查詢。Worker 和本機管理命令共用 Store 的佇列操作，只有 Worker 執行外部查詢。任務規格在入隊時保存快照；執行結果與通知事件分別保存來源、價格及投遞狀態，欄位與狀態契約見 [API](api.md) 和[資料庫文件](store.md)。
- `backend.worker` 取得單機檔鎖，合併到期排程和手動工作。每次執行使用不可變的任務快照，編輯只影響後續工作。離線日曆只讀取[本機匯出檔](calendar.md)；明確選用 `live_calendar: true` 時透過 `scripts.live_calendar` 向公開日曆發出固定 POST，並經由 `CalendarGuard` 與 `DetailProvider` 共用鎖、額度、冷卻與停查邊界（含 `access_page`）。[明細](detail.md)與兩種日曆皆實作 `backend.providers.Provider.fetch`。明細將航線直接傳給共用的 `scraper.query_detail`，不讀取 CLI 設定。Worker 預設不啟用外部查價。
- `backend.alerts` 使用 `domain_models` 與 `price_rules` 比較相同口徑的觀測。事件保存觸發原因及基準，各管道分別記錄投遞結果。送達後若來不及落盤，重試可能重送。詳見[提醒與重試](alerts.md)。
- 根目錄的 `scraper.py` 和 `run_schedule.py` 保留單航線 CLI，優先採用[JSON 設定](cli-settings.md)。常駐部署使用 `backend.cli` 入隊。舊 CLI 若仍須使用，務必依[共用設定](detail.md)指定同一資料目錄、系統時區和執行帳號，避免各自計算用量。

## 從舊版轉移

1. 停止舊排程與查詢，限制備份的讀取權限。使用現行版本的乾淨 checkout。從舊 GUI 遷移時，請勿啟動或匯入歷史憑證模組。無須提供 Cookie、瀏覽器請求或第三方轉換結果。
2. 依[部署指引](deploy.md)初始化資料庫並設定新管理密碼，先保持 Worker 停止。透過[介面](web.md)建立任務，或依[管理命令](worker.md)使用 `add --legacy` 從可信的本機 Python 檔案提取字面量。請檢查實際日期、航線、來源和金額，動態運算的設定請手動重建。匯入任務預設啟用。
3. 依[資料維護文件](maintenance.md)選擇是否匯入能確認航線與來源的舊送達基線。使用同一帳本保留當日用量及拒絕狀態。另行設定已輪換的通知憑證。確認准許的資料來源後再啟動 Worker。
4. 檢查最近一次執行、下次排程與通知狀態。切換期間避免讓舊排程和新 Worker 重複監控同一航線。

## 維護者檢查

在 repo 根目錄執行 `python3 scripts/check_tracked_files.py`。此檢查只讀 Git 索引中的檔名，可找出已追蹤的常見設定、資料庫、舊憑證檔及 Python 編譯產物。它無法偵測其他檔案內的秘密或證明歷史憑證已撤銷。

擁有者應核對舊憑證、備份、封存 tag 和既有 checkout，確認涉及的服務已撤銷或輪換憑證，並限制舊副本存取。在 GitHub 功能及權限允許時，啟用 secret scanning、push protection，並設定主分支規則要求 CI 通過。請勿將原值、截圖或含密碼的報錯貼到 issue。

### 合併前核對 CI

從可信任的維護者 checkout 執行 `python3 scripts/check_pr_ci.py 123`，以實際 PR 編號取代 123。需安裝 gh 並有讀取 `github.com/samson1357924/eztravel_scraper` 的 PR 和 Actions 權限。PR 與發行驗證固定查詢此儲存庫，成功時列出該次執行的連結。指令只讀取狀態，不重跑 CI，也不合併。請勿在有憑證的環境執行外部 PR 提供的腳本。

檢查同一 PR、head 與 base 提交對應的最新 pull_request 工作流程，要求該次嘗試的工作皆成功，包括 `test (3.10)` 至 `test (3.15)` 六項、`audit`、`monitor` 與 `docker-smoke`。`monitor` 彙整 `monitor-tests (3.12)` 和 `monitor-tests (3.15)` 的結果，驗證腳本也分別核對這兩項工作。`docker-smoke` 彙整兩台原生主機的 `image-check (amd64)` 與 `image-check (arm64)`，兩項也都必須成功。若只重跑部分工作、清單不完整、分支已移動或無法確認 PR 關聯，指令會以非零結束。請先查明原因，避免不必要的 Actions 用量。舊分支可能尚未包含完整工作集合。

堆疊 PR 須先合併上游，再把下游基底改為 main。只改基底不保證觸發 CI，請把更新後的 main 合入下游分支，檢查差異並推送，確認新的 pull_request 執行關聯到目前的 head 和 base。若已包含該基底但缺少對應執行，可關閉並重開 PR 觸發新檢查。重跑舊工作不會更新其基底。若來自 fork 的執行缺少 PR 關聯，驗證器會拒絕通過。維護者須另外核對來源、整合提交的雙親及完整工作結果，無法驗明時暫緩合併。

有管理權限且方案支援時，請在主分支規則要求六項 `test`、`audit`、`monitor` 與 `docker-smoke` 共九項檢查、限制繞過並要求分支為最新。維護者仍須核對 workflow 變更、審查結果、草稿狀態與合併當下的版本。本機檢查無法阻止其他人直接推送或合併。
