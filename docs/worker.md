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

- `enqueue TASK_ID` 手動入隊，已有排隊或執行中的工作會沿用其 ID。停用排程仍可手動入隊。固定日期已全部過期時只能沿用既有工作，請先編輯日期再新增工作。
- `cancel RUN_ID` 取消排隊或請求執行中的工作在下一個安全位置停止。
- `add --legacy config.py` 用 AST 讀取字面量，不執行設定檔。只映射城市、日期、來源、頻率及門檻，台幣元轉為分。請先確認沒有動態計算或執行期修改。任務間隔至少 60 分鐘。通知憑證須另設。

## 預覽舊版任務

先在受保護的終端預覽，不會開啟資料庫、查價或傳送通知。預覽會列出航線、出發日及規則，請勿公開。請特別核對來源、門檻與是否允許首次通知。

```sh
python -m backend.cli --data-dir monitor-data add --legacy /private/config.py --dry-run --no-notify-first
```

- `spec` 是即將提交的設定。舊版日期會轉為固定日期，不會每日向後滾動。預設使用 Asia/Taipei，`expired=true` 表示出發日已全部過去。請先修改日期，若要滾動區間可另建 JSON 任務。
- 舊版按同日最低價判斷門檻，V3 分開評估每一個出發日與來源，可能收到多則通知。省略選項或使用 `--no-notify-first` 時，第一筆有效票價只建立基準。若希望第一筆不高於門檻就能提醒，請改用 `--notify-first` 重新預覽。沒有設定門檻時，兩種選項都只記錄價格。提醒仍受時效、去重及管道設定限制。
- 先停止重複的舊排程。確認資料未變後，保留所選通知旗標並移除 `--dry-run` 才會建立任務。每次提交都重新讀檔並新增一筆任務，預設啟用排程。明細查價須先取得許可並在 Worker 設定 `EZTRAVEL_ALLOW_LIVE=1`。
- 只接受 `add --legacy` 搭配上述選項。使用 `add --json` 時請直接指定 `notify_first`。舊版通知憑證與歷史基準不隨任務轉入。若要沿用已送達紀錄，請在啟動 Worker 前核對[單一來源限制與匯入方式](maintenance.md#匯入舊版通知基線)。

## 查看通知與測試投遞

CLI 與 WebUI 使用同一份[提醒規則](alerts.md)、事件和通知設定。請先透過 WebUI 設定管道，勿將憑證放在命令列。

- `channels` 只列出管道名稱、是否已設定、是否啟用與最近測試狀態。
- `events` 列出事件和各管道的投遞結果。可加 `--task-id TASK_ID` 篩選任務，以 `--limit 50 --offset 0` 分頁，每頁可取 1 至 500 筆。查詢不會發送通知。
- `test-channel email` 要求 Worker 向已啟用的管道**發送實際測試通知**。可將 `email` 換成 `line` 或 `telegram`。命令成功表示已排入，請稍後以 `channels` 查看結果。即使明細查價停用，Worker 仍會處理通知。

在 Compose 環境可用 `docker compose exec -T worker python -m backend.cli --data-dir /data channels` 查看管道。

## 執行與復原

Worker 可加 `--once` 執行一次輪詢，最多處理一筆工作。常駐時每輪輪詢會合併錯過的排程。每次啟動持有本機檔鎖，前次未結束的 running 工作轉為 interrupted，保留已存觀測，不自動重跑。預設每份工作限時 300 秒，明細任務會[跨輪保存查詢位置](detail.md#長區間的查詢順序)，等待中的外部操作會先返回，停止訊號與取消在查詢邊界生效。

價格收集結束後，成功與部分成功的工作會在同一交易登記待判斷狀態，當機重啟後可接續判斷。外部服務已收到通知但本機尚未寫入時崩潰，仍可能重送。詳見[提醒與重試](alerts.md)。

通知設定存於私有的 `channels.json`，與 SQLite 備份分離。每個管道只回傳是否設定、是否啟用及測試狀態。測試請求只由 Worker 送出，間隔至少一分鐘，若程序在送出時中斷，須重新要求測試。執行失敗與設定錯誤會通知已啟用管道，發送前先記錄所有任務共用的六小時冷卻。若所有管道都回報失敗，會改為等候五分鐘。更新失敗時再寫一次，仍失敗時保守沿用原有冷卻。若無法預先寫入冷卻狀態，該次不發出操作告警。預算不足不觸發這類通知。

若通知設定暫時無法讀取，已完成的查價工作會保留待評估紀錄，恢復後依同一任務的完成順序繼續處理，避免新一輪價格搶先消耗舊提醒。若個別啟用管道的欄位受損但仍有有效版本，只延後該管道的投遞。無法確認版本或啟用意圖時先保留待評估紀錄。明確停用的管道不會阻擋評估。票價提醒入隊後會綁定[當時的收件設定](alerts.md)。

每輪依各任務待評估的先後順序輪流取出最多 20 筆。若系統時鐘回撥到工作完成時間之前，Worker 會記錄 `evaluation_deferred` 與 `clock`，暫緩該任務的評估，繼續處理其他任務。當系統時間回到該輪完成時間或之後，下一輪輪詢就可重新評估，仍會依原始觀測時間檢查票價有效期限；例如票價在 10:00:00 取得、有效 60 秒，10:00:58 完成後時鐘回撥，若到 10:01:03 才恢復，票價已過期，不會延長有效期。

資料衝突或格式錯誤會記錄 `evaluation_deferred` 與 `data`，該任務暫停評估五分鐘，其他任務繼續。排查時請依 `run_id` 核對執行紀錄、設定版本與已建立的通知。先停機備份，再由可信備份還原受損資料。重啟後會重試保留的評估。

## Worker 日誌

常駐服務和 `--once` 會將 JSON 事件逐行寫到標準錯誤。啟動、正常停止與異常退出分別記為 `worker_started`、`worker_stopped` 與 `worker_failed`。沒有工作的輪詢不會逐次記錄。

`run_started` 與 `run_finished` 可用 `run_id` 對照，結束時另列執行狀態、錯誤代碼、完成筆數及請求次數。`deliveries` 統計本批票價提醒的成功、待重試及失敗數。這些事件不記錄任務名稱、收件者、憑證、通知內容或供應商回應。要查看單筆投遞，請用 `events`。

## 心跳與連續部分完成

資料庫 0008 起，Worker 在心跳中記錄啟動時讀到的明細查價開關、部分完成告警門檻和目前操作。修改環境變數後請重啟 Worker。閒置心跳有效 90 秒。收集、評估、測試通知、發送操作告警及投遞期間，允許單次作業最多 300 秒沒有新心跳。時間超過上限、來自未來或沒有回報時視為離線。容器還會排除早於本次啟動的心跳。停止後最後一次狀態可能留到有效期結束。請搭配執行紀錄的完成筆數判斷是否持續推進。

部分完成告警預設關閉（`EZTRAVEL_PARTIAL_WARNING_THRESHOLD=0`）。若設為 1 至 100 的整數，已啟用且未到期的任務在同一版本連續部分完成達到門檻時，才會發出低頻操作告警。無效設定會停止啟動。依輪次建立順序計算，預算或設定造成的部分完成會中斷累計，排隊中與執行中的工作不列入。完成後才判斷，不為此重查票價或補跑。

各任務共用 `.worker-partial-alert.json`，與失敗告警的 `.worker-alert.json` 分開。部分完成告警沿用六小時冷卻及全管道失敗後五分鐘的規則。沒有可用管道就略過，待後續輪次再次符合條件時才嘗試。請將兩份冷卻檔與通知設定一起私下保管，重啟時保留。若其中一份冷卻檔不是一般檔案、超過 4 KiB 或 JSON 無法驗證（含重複鍵），Worker 會略過該類告警，另一類告警仍可正常發送；日誌會記錄 `warning_state_invalid` 與固定類別 `partial` 或 `failure`，同類最多每五分鐘一次，修復後再發生會重新記錄。
