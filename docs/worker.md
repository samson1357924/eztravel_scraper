# 單機 Worker 與管理命令

使用根目錄 README 的 V3 安裝指令，在同一台 Linux 主機以同一個服務帳號執行。先備份並完成 migration。資料目錄限 0700，檔案限本人讀寫。API、CLI 只提交任務，定時與手動工作都由同一個 Worker 執行。

```sh
python -m backend.cli --data-dir monitor-data init
mkdir -p -m 700 monitor-data/calendar
cat > monitor-data/task.json <<'JSON'
{"name":"關西春季","origin":"TPE","destination":"KIX","mode":"calendar","rolling_days":30,"history_low":true,"target_price_minor":500000}
JSON
python -m backend.cli --data-dir monitor-data add --json monitor-data/task.json
python -m backend.cli --data-dir monitor-data status
python -m backend.worker --data-dir monitor-data
```

空白目錄沒有票價。請先放入[獲准匯出的 JSON](calendar.md)，檔案觀測時間須在最近七天內。日曆不發 HTTP，缺資料也不展開逐日查詢。明細預設停用，啟用條件與 CLI 共用預算方式見[明細查詢](detail.md)。

以 `python -m backend.cli --data-dir monitor-data` 接以下子命令管理任務。

- `enqueue TASK_ID` 手動入隊，已有排隊或執行中的工作會沿用其 ID。停用排程仍可手動入隊。
- `cancel RUN_ID` 取消排隊或請求執行中的工作在下一個安全位置停止。
- `add --legacy config.py` 用 AST 讀取字面量，不執行設定檔。只映射城市、日期、來源、頻率及門檻，台幣元轉為分。請先確認沒有動態計算或執行期修改。任務間隔至少 60 分鐘。通知憑證須另設。

Worker 可加 `--once` 執行一次輪詢，最多處理一筆工作。常駐時每輪輪詢會合併錯過的排程。每次啟動持有本機檔鎖，前次未結束的 running 工作轉為 interrupted，保留已存觀測，不自動重跑。預設每份工作限時 300 秒，等待中的外部操作會先返回，停止訊號與取消在查詢邊界生效。

價格收集結束後，成功與部分成功的工作會在同一交易登記待判斷狀態，當機重啟後可接續判斷。外部服務已收到通知但本機尚未寫入時崩潰，仍可能重送。詳見[提醒與重試](alerts.md)。

通知設定存於私有的 `channels.json`，與 SQLite 備份分離。每個管道只回傳是否設定、是否啟用及測試狀態。測試請求只由 Worker 送出，間隔至少一分鐘，若程序在送出時中斷，須重新要求測試。執行失敗與設定錯誤會通知已啟用管道，任一成功後所有任務共用六小時冷卻。預算不足不觸發這類通知。
