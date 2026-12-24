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

SQLite 備份不含 Telegram 報表狀態。停機後另存 v1 的 `reports.json`，或 v2 的 `reports.json`、`reports.current.json` 與遷移標記 `reports.json.migrated`（若已存在）。連同同次資料庫備份、收件設定版本、時間、檔案雜湊及最近投遞紀錄加密保存，在資料目錄外保留可核對的版本紀錄。

1. 在隔離的新 0700 目錄放入已核實的最新狀態副本，使用服務帳號及 0600 權限。v2 必須同版且逐位元組一致。v1 不得附帶鏡像；若還原的是已遷移過的 v2 備份，也要一併還原 `reports.json.migrated`。以下示範 v2，v1 省略鏡像與標記。

```bash
cmp /private/drill/reports.json /private/drill/reports.current.json
python -m backend.maintenance compact-reports /private/drill --dry-run
```

2. 核對 `before.version`、雜湊、[保留計數](maintenance.md#離線壓縮報表紀錄)、待重試及未送出的收件版本。確認備份後沒有新預約、投遞或重試更新。雙檔與遷移標記／備份殘留同時回退成同一組舊快照時，程式無法辨別；舊版 `reports.json.migrated` 只表示曾完成 v2 遷移，含 digest 的新版 marker 可協助偵測與目前內容不符的回退，但仍不取代外部版本紀錄。預覽成功也不能證明是最新狀態。若 dry-run 回報 `repair_marker=true`（標記缺失 **或** 舊版無 digest 標記），即使 `changed=false` 也不可重啟：先停機，用外部紀錄確認這組主檔/mirror 是最新投遞證據，再執行離線 `compact-reports --apply` 只補寫 digest 標記，然後重新預覽直到 `changed=false, repair_marker=false` 才可重啟。若主檔、鏡像與標記／備份殘留的組合互相矛盾（例如只剩 v1 主檔但遷移標記仍在、只剩 v1 主檔但 `reports.json.bak.*` 遷移證據仍在，或 marker digest 與雙檔不符），或 `reports.json` 含非整數 JSON 數字（包含 `1.0`），程式會停止發送與離線維護並保留證據。不要刪除遷移證據或偽造投遞證據讓服務繼續；先用外部版本紀錄確認最新狀態，再在新目錄重建經核實的完整 v2 三件組，或確認無後續投遞後還原無鏡像/無標記/無 bak 殘留的 v1 備份。非整數數字需依[離線壓縮報表紀錄](maintenance.md#離線壓縮報表紀錄)的檢查/修正程序在隔離副本處理。無法用外部紀錄確認時維持停機。
3. 若維護中斷或 `fsync` 失敗，先保全原目錄、暫存、備份及錯誤紀錄。雙檔分別發布，缺一份 v2、內容不符、v1 旁有鏡像，或遷移證據顯示已降版時會拒絕讀取。即使內容一致，仍須排除儲存故障並確認資料已持久化。不要直接拿其中一檔覆蓋另一檔，也不要刪檔讓服務從空白開始。
4. 若能證明從維護前至今沒有其他寫入或發送，可在新目錄以已驗證的 `reports.json.bak.<隨機識別碼>` 副本還原成 `reports.json`。若備份原為 v2，從同一份已核實的完整內容另複製一份為 `reports.current.json`，並保留同次備份的 `reports.json.migrated`；若該 v2 備份缺少標記，或標記仍是舊版無 digest 格式，先確認這組主檔/mirror 是最新投遞證據，再在停機且已核實後執行 `--apply`。若預覽為 `changed=false, repair_marker=true`，此步只補寫 digest 標記，不重寫主檔/mirror；若同時 `changed=true`，會走完整備份＋原子發布流程（主檔/mirror 一併更新，marker 也會被修正）。重做上述檢查，確認正式還原後的檔案與驗證副本一致，且預覽為 `changed=false, repair_marker=false` 後才用相容版本啟動。已有後續投遞時須找回包含最新證據的快照。
5. 舊映像可能不認得 v2 區間、鏡像、遷移標記或 `unsent`。沒有自動降版程序。只有經核實仍為最新且相容的升級前備份才能配合回滾，勿手改版本或只還原主檔。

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
