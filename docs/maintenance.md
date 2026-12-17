# 資料庫維護與安全遷移

使用本機檔案系統及受限權限的資料目錄。備份以 SQLite online backup API 讀取一致快照，包含已提交的 WAL；請勿只複製運作中的主資料庫檔案。`backend.maintenance.backup_database(source, destination)` 建立新備份，不覆寫既有檔案；`restore_database(backup, destination)` 還原到新路徑。切換資料庫前先停止 API 與 worker、關閉所有連線，保留原資料及 WAL，驗證還原結果後再切換。定期演練還原並保護備份。

舊版遷移前確認 fresh clone 不含真憑證或 pyc，檢查舊備份與分支，確認歷史憑證已撤銷或輪換；不要公開憑證。可用時啟用 secret scanning 與 push protection。舊 GUI 不適合作為遠端管理介面。舊通知狀態僅代表送達基線，不是完整價格歷史；航線無法確認時不得匯入。

以 Python 3.12 安裝 V3 依賴後執行下列命令（目的目錄須為使用者私有 0700，目的檔須不存在）：

```sh
python -m backend.maintenance migrate /private/data/monitor.sqlite
python -m backend.maintenance backup /private/data/monitor.sqlite /private/data/backup.sqlite
python -m backend.maintenance restore /private/data/backup.sqlite /private/data/restored.sqlite
python -m backend.maintenance import-legacy /private/data/monitor.sqlite /private/data/state.json --task-id TASK_ID --origin TPE --destination NRT --source Ct
python -m backend.maintenance retain /private/data/monitor.sqlite --before 2026-01-01T00:00:00+00:00
```

匯入前備份並確認任務、來源和航線，來源需明確指定；檔案中任何航線不符合即整批拒絕。舊價格以元換算為 TWD 分，同一基線重複匯入保留較低價格。清理保留各比較維度的最低及最新有效觀測、最近七天觀測和執行中的觀測；執行紀錄、通知事件、投遞及舊基線不刪除。此操作會刪除其他舊價格歷史，請先備份。
