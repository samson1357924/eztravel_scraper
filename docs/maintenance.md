# 資料庫維護與安全遷移

API、Worker 和本機管理命令都使用資料目錄下的 `monitor.sqlite3`。下列範例以 `/private/data` 作為資料目錄。請先確認實際部署路徑，避免誤建空白資料庫。

使用本機檔案系統及受限權限的資料目錄。備份以 SQLite online backup API 讀取一致快照，包含已提交的 WAL。請勿只複製運作中的主資料庫檔案。`backend.maintenance.backup_database(source, destination)` 建立新備份，不覆寫既有檔案；`restore_database(backup, destination)` 還原到新路徑。切換資料庫前先停止 API 與 worker、關閉所有連線，保留原資料及 WAL，驗證還原結果後再切換。定期演練還原並保護備份。

備份與還原會先在目的目錄建立私有暫存副本，檢查完整性及外鍵，並在記憶體執行對應版本的遷移，逐項比對必要的建表和索引 SQL。允許額外的獨立資料表，但拒絕應用資料表上的額外索引、任何觸發器或檢視表。手動重建的等價結構若 SQL 文字不同，也可能被拒絕。結構檢查無法證明每筆資料都符合業務規則，還原後仍須核對任務、執行及通知紀錄。通過後才以硬連結發布，請使用支援硬連結的本機檔案系統。既有目標及其 SQLite 附屬檔案都不會覆寫。若被強制中止，可能留下私有的 `.backup-*` 暫存目錄，請勿將其中的檔案當成完成的備份。還原舊版本後，請先在還原副本上執行 `migrate` 並核對資料，再切換服務。

備份只含監控資料庫。登入、通知憑證、匯出日曆、請求額度和停查狀態須依[部署指引](deploy.md)分別處理。

舊版遷移前確認 fresh clone 不含真憑證或 pyc，檢查舊備份與分支，確認歷史憑證已撤銷或輪換；不要公開憑證。可用時啟用 secret scanning 與 push protection。舊 GUI 不適合作為遠端管理介面。舊通知狀態僅代表送達基線，不是完整價格歷史；航線無法確認時不得匯入。

首次建立空資料庫時，以 Python 3.12 安裝 V3 依賴，再執行下列命令。

```sh
python -m backend.maintenance migrate /private/data/monitor.sqlite3
```

升級既有資料庫前，先停止 API 和 Worker，保存舊版映像與資料，再建立升級前備份並演練還原（目的目錄須為私有 0700，目的檔須不存在）。

```sh
python -m backend.maintenance backup /private/data/monitor.sqlite3 /private/data/backup.sqlite
python -m backend.maintenance restore /private/data/backup.sqlite /private/data/restored.sqlite
python -m backend.maintenance migrate /private/data/restored.sqlite
```

核對還原副本及資料後，才對原資料庫執行 migrate。若顯示備份已發布但目錄持久性未確認，目標檔案可能已存在。請核對並演練還原後，另選新路徑重新備份。

## 匯入舊版通知基線

舊版 `notified` 只保存航線、日期和已通知價格，多來源時記錄的是合併最低價。僅憑這個檔案無法判斷哪個來源提供該價格。**如果曾經混用來源或缺乏紀錄，請略過匯入**，讓新任務各自建立基準。

先備份。只有在可從歷史設定與執行紀錄確認整份資料一直由單一來源產生時，才可明確加上 `--confirm-single-source`。例如整份檔案都來自 Ct 時可執行以下命令。

```sh
python -m backend.maintenance import-legacy /private/data/monitor.sqlite3 /private/data/state.json --task-id TASK_ID --origin TPE --destination NRT --source Ct --confirm-single-source
```

匯入檔上限為 8,000,000 位元組，`notified` 最多 10,000 筆。任務必須符合航線和來源，匯入檔中任何航線不符合即整批拒絕。價格以台幣元換算為分。先前版本匯入的基線在升級後視為尚未確認，不會抑制提醒。已確認的資料會取代未確認的舊值，此後同一基線重複匯入保留較低價格。

## 歷史清理

清理會保留各序列的最後結果、有效低價、最近有效價、提醒後的回升高點及維持觀測順序所需的資料。最近七天的資料會保留。任務有排隊中、執行中或仍待評估通知的工作時，該任務所有歷史觀測都暫停清理。執行紀錄、通知事件、投遞及舊基線不刪除。此操作會刪除其他舊價格歷史，請先備份。

完成備份並核對保留日期後，才執行清理。例如要清理 2026 年以前且不屬於上述保護範圍的資料，可執行下列命令。

```sh
python -m backend.maintenance retain /private/data/monitor.sqlite3 --before 2026-01-01T00:00:00+00:00
```

## 升級至 0004

本版會將未經單一來源確認的舊基線標為未確認，並把舊版缺少下次投遞時間的 `retry` 紀錄標為 `failed`。由於這些紀錄無法證明是否已送達，升級時不會自行補送。請在通知紀錄中核對結果。

降版無法復原 0004 將 `retry` 轉為 `failed` 的資料。需要原狀時使用升級前備份和舊版映像還原。

## 升級至 0005

新增每筆投遞的收件設定版本。先核對排隊中的通知，參閱[收件設定變更](alerts.md)。既有未綁定版本的投遞到期後會記為失敗，避免誤寄。

若有 `pending` 或 `retry` 投遞，0005 會拒絕降版，以免舊 Worker 忽略收件版本。先停止新增任務，待投遞處理完並核對結果後再停機降版。若需回復原狀，使用升級前的備份與舊映像，啟動前核對當時的收件設定和待送紀錄。

## 升級至 0006

先停 Web 與 Worker，備份並驗證還原，再執行遷移及同步升級。投遞新增失敗原因和補送時間。舊任務與快照缺少有效期時採 24 小時，舊失敗紀錄不可補送。詳見[時效與人工補送](alerts.md#時效與人工補送)。

若有待送、重試或曾申請補送的投遞，遷移會拒絕降版。舊程式也無法讀取已寫入 `alert_ttl_minutes` 的 JSON。回滾請使用升級前備份與對應映像，保留最新請求帳本和停查狀態。先離線核對升級後的異動、收件設定及可能已送達的通知，再決定是否啟動舊 Worker。

## 升級至 0007

先停 Web 與 Worker，備份並驗證還原，再執行遷移及同步升級。本版新增 `detail_progress` 資料表，記錄明細任務各版本的輪替起始位置，使長區間在預設時間上限內跨輪接續覆蓋所有出發日。

降回 `0006` 會移除 `detail_progress` 並遺失目前的輪替位置，既有任務、執行紀錄與價格觀測仍保留，回退後請搭配舊版程式從起點重新輪替或使用升級前備份還原。
