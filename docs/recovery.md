# 離線備份與還原演練

在本機 Linux 與已安裝 V3 依賴的環境執行。資料庫與報表狀態須分別備份。若使用 Compose，先閱讀[隔離還原步驟](deploy.md)，以停用網路的 migrate 容器代替正式服務。

## 先確認環境

1. 記錄目前部署的 Git SHA、映像識別碼與資料庫版本。停止排程、CLI、Web 及 Worker，確認所有寫入者已離線。保留原資料目錄及其 SQLite WAL 和附屬檔案。不要用單獨複製主檔的方式備份。
2. 確認備份目的地由執行者擁有，權限為 0700，使用支援硬連結的本機磁碟。用 `df -h` 與 `df -i` 檢查容量和 inode。至少為以下三份副本、WAL 和遷移暫存留出空間。若容量不足，另選磁碟，保留最後一份可還原備份。
3. 另行加密保護登入資料、通知設定與標記、告警冷卻檔、日曆匯出、快取、`.request_ledger.json`、`.request_ledger.json.policy.json` 及 `.scraper_state.json`。還原演練不要放入憑證，也不要啟動 Web 或 Worker。只關閉明細查價仍可能送出通知。

## 建立可檢查的副本

以下命令在專案根目錄執行，請先核對 `source_db` 與 `archive`。使用新的私有目錄，所有步驟成功後保留演練結果。

```bash
(
  set -eu
  umask 077
  source_db=/private/data/monitor.sqlite3
  archive=/private/backups
  test -s "$source_db"
  trial=$(mktemp -d "$archive/drill.XXXXXXXX")
  printf '演練目錄 %s\n' "$trial"
  python -m backend.maintenance backup "$source_db" "$trial/before.sqlite"
  python -m backend.maintenance restore "$trial/before.sqlite" "$trial/monitor.sqlite3"
  python -m backend.maintenance migrate "$trial/monitor.sqlite3"
  python -m backend.maintenance backup "$trial/monitor.sqlite3" "$trial/after.sqlite"
  python - "$trial" <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

from backend.database import Database

root = Path(sys.argv[1])
if not Database(root / "monitor.sqlite3").schema_ready():
    raise SystemExit("遷移後版本不符")
for name in ("before.sqlite", "after.sqlite"):
    with closing(sqlite3.connect((root / name).as_uri() + "?mode=ro", uri=True)) as db:
        print(name, db.execute("SELECT version_num FROM alembic_version").fetchone()[0])
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("monitor_tasks", "runs", "price_observations", "notification_events",
                      "deliveries", "pending_evaluations", "legacy_baselines"):
            if table in tables:
                print(table, db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        if "deliveries" in tables:
            print(db.execute("SELECT status, count(*) FROM deliveries GROUP BY status").fetchall())
PY
)
```

備份成功表示完整性、外鍵及已知版本的資料表與索引檢查通過。核對兩份報表與[各版遷移說明](maintenance.md)，確認資料筆數與投遞狀態的變動均有解釋。抽查仍待評估的工作、歷史低點與已投遞事件。若需要查閱詳細資料，將輸出保留在私有環境。確認無誤後才對正式資料執行遷移。

## 報表狀態復原演練

SQLite 備份不含 Telegram 報表狀態。停止排程、Web、Worker、CLI 和所有發送程序，另存最新的 `reports.json`。v2 要同時保存鏡像 `reports.current.json` 和發布標記 `reports.json.migrated`，並保全所有備份、暫存及錯誤紀錄。連同同次資料庫備份、收件設定版本、時間、檔案雜湊及最近投遞紀錄加密保存，在資料目錄外保留可核對的版本紀錄。

1. 先核對原目錄內的全部證據。v1 旁不得有鏡像、發布標記或報表備份。v2 主檔與鏡像須逐位元組一致，標記的摘要須符合內容，已有序號的標記必須晚於所有備份序號。若三檔一起回退且沒有留下可辨識的較新備份，程式無法辨識。舊式無序號備份也無法判斷先後。**必須另以外部紀錄確認這是最新狀態，備份後沒有預約、投遞或重試更新。** 無法確認時維持停機。
2. 在隔離的新 0700 目錄放入經核實的狀態副本，使用服務帳號及 0600 權限。以下示範 v2。v1 只放主檔，省略 `cmp`。

```bash
cmp /private/drill/reports.json /private/drill/reports.current.json
python -m backend.maintenance compact-reports /private/drill --dry-run
```

3. 核對 `before.version`、`before.generation`、雜湊、[保留計數](maintenance.md#離線壓縮報表紀錄)、待重試及未送出的收件版本。若 v2 標記缺失，或舊標記只有版本或尚未編號的有效摘要，會顯示 `repair_marker=true`。此時不可重啟。先按步驟 1 核實原目錄與外部紀錄，另存完整副本，再於停機時執行 `python -m backend.maintenance compact-reports /private/drill --apply`。

   - `changed=false`、`repair_marker=true` 時只寫入序號 1 的標記，不重寫雙檔，也不另建備份。
   - `changed=true` 時，無論 `repair_marker` 的值，都會備份主檔與既有標記、壓縮，再依序發布鏡像、標記及主檔。首次升級 v1 也走這個流程。
   - 重做預覽，確認 `changed=false`、`repair_marker=false`。核對正式還原的檔案與驗證副本一致，且映像支援同一版本的區間、標記及 `unsent`，才可恢復發送。

4. 若維護中斷、`fsync` 失敗、檔案不符或殘留備份序號與目前發布相同或更新，保持停機並保全原目錄。排除儲存故障並確認資料已持久化。不要拿其中一檔覆蓋另一檔，或刪除、改名、偽造任何證據以通過檢查。非整數 JSON 數字（含 `1.0`）依[離線壓縮報表紀錄](maintenance.md#離線壓縮報表紀錄)處理。
5. 若能證明從維護前至今沒有其他寫入或發送，可在新目錄將已驗證的 `reports.json.bak.<序號>.<隨機碼>` 副本還原為 `reports.json`。v2 從同一份內容另複製獨立檔案為 `reports.current.json`，將同次 `reports.json.migrated.bak.<序號>.<隨機碼>` 還原為 `reports.json.migrated`。若中斷發生在主檔備份完成之後、標記備份建立之前，同次標記備份可能不存在。保全原目錄的主檔、鏡像、現存標記和全部備份；先用外部紀錄及標記摘要核實現存標記確實與備份主檔屬於最新的同一狀態，才能將該標記的副本放入隔離目錄。不能確認時維持停機。若原本沒有標記，須有外部紀錄證實。回到步驟 1，依預覽結果決定是否需要完整壓縮或只補標記。已有後續投遞時須找回包含最新證據的快照。沒有自動降版程序，僅可搭配已核實仍為最新狀態且相容的升級前備份回滾。

## 故障處置

- 持續鎖競爭等原因導致約 5 秒未推進，或剩餘頁數增加超過 3 次時，備份或還原會中止。每 256 頁檢查進度，單次磁碟操作與整份驗證仍可能超過 5 秒。請核對寫入者、磁碟延遲及權限後，選用新路徑重試。
- 磁碟已滿、完整性不符或遷移失敗時，保持正式服務停止。保留錯誤紀錄與原檔，用新的空白目錄重新從升級前備份還原。若出現 `BackupPublishedDurabilityUnknown`，目標已發布但無法確認斷電後仍存在，須另做備份並驗證。
- 回滾時選用與升級前備份相符的映像。保留最新帳本、額度設定、停查及冷卻狀態，不能用舊備份重置請求額度。SQLite 備份不含帳本或額度設定。停機後將兩個檔案一起備份、還原，確認設定版本、剩餘量和主機時區。遺漏其中一檔，或設定檔搭配未標記的舊帳本時，會停止查價。請勿手動補上標記。標記無法辨認來自不同備份的已標記帳本和設定檔，仍須核對兩檔來自同一次備份及最新用量。若兩檔都遺失，程式無法區分新環境與資料遺失，請先核對備份與最近用量再啟動。舊版無法執行保留額度時請勿啟用查價。若資料庫時間點落後於實際投遞，先核對收件端與待送事件，避免重送。無法確認時維持 Worker 停止。

執行 `python -m pytest v3_tests/test_recovery_drills.py v3_tests/test_backup_integrity.py -q` 可在暫存目錄重演互斥鎖、同步時空間不足、升級提交前失敗、舊版還原與再次升級，不會填滿實際磁碟或送出通知。

## 首次儲存額度中斷

首次設定時，程式先在帳本寫入 `policy_required=true`，再發布第一份設定。若中途停電或磁碟寫入失敗，帳本已有標記而設定檔不存在，重新啟動仍會停止查價，額度 API 會回傳 503。**這與既有設定檔遺失在磁碟上的狀態相同。** 只有在能獨立確認從未成功發布設定時，才可使用下列程序。

1. 停止 Web、Worker、CLI 及排程，保留最新資料目錄的完整備份。確認磁碟、權限與檔案鎖正常。核對主機時區、帳本日期、已用量及歷史，不要移除標記或還原舊用量。
2. 對照變更紀錄、備份與操作人員紀錄，確認這是第一次儲存中斷，重新核對供應商授權和原先核准的三個設定值。若曾經設定過，請還原核對過的最新設定檔及其版本。無法確認時維持停機。
3. 在專案根目錄使用服務帳號及相同 Python 環境執行以下指令。將資料目錄替換為實際絕對路徑，依提示輸入已核准的整數。工具持有帳本鎖，只在有效帳本已有標記且設定檔不存在時建立版本 1，不改寫帳本。

```bash
python -c '
from pathlib import Path
import sys
import request_ledger as r
path = Path(sys.argv[1]) / r.LEDGER_FILENAME
r.repair_first_policy_offline(
    path, daily_limit=int(input("每日總額度 ")),
    warning_percent=int(input("警告百分比 ")),
    reserve_percent=int(input("通知保留百分比 ")),
    confirmed_first_write=input("確認首次儲存中斷，輸入 YES ") == "YES",
)
print(r.read_budget_snapshot(path))
' /absolute/path/to/data
```

4. 比對輸出的今日用量及設定與核准紀錄，並將帳本與停機時的備份逐位元組比對。若指令報錯，先檢查設定是否已發布，勿刪除或覆寫現有檔案。核對無誤後才重啟，檢查健康報表的剩餘量及停查原因。
