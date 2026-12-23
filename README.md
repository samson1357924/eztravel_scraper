# 易遊網機票監控 eztravel_scraper

追蹤指定日期範圍的單程機票價格，透過 LINE、Telegram 或 Email 接收提醒。可在終端機查詢單一航線，也可自架網站管理多條航線、查閱票價日曆和歷史紀錄。

**這是非官方工具。** 本專案與易遊網、LINE、Telegram 和 Google 無關。票價隨時會變動，請以下單頁面為準。

| 想做什麼 | 從哪裡開始 | 環境 |
| --- | --- | --- |
| 查一條航線，當最低可比較票價不高於目標價時收到提醒 | [單航線 CLI](#單航線-cli) | Linux 或 WSL，Python 3.10–3.15 |
| 用電腦或手機管理多條航線、查看歷史低價和設定提醒 | [自架監控服務](docs/deploy.md) | 單台 Linux 主機，Docker Compose 或 systemd |
| 從舊版桌面程式或 Python 設定轉移 | [GUI 遷移](MIGRATION.md) · [設定轉換](docs/cli-settings.md) | 先停止舊排程並備份資料 |

## 查價前先確認

- **尚未取得存取許可時**，可以離線檢查 CLI 設定，或使用 V3 匯入獲准取得的[日曆資料](docs/calendar.md)。不需要提供易遊網帳號、Cookie 或瀏覽器憑證。
- **線上查價**使用非公開、未文件化的 `/apiv2/flight/list` 端點（選用的即時日曆另使用 `/www/api/flightLowPrice`），可能違反服務條款，亦可能變更或封鎖。請先確認許可並降低頻率。遇到拒絕、限流、存取驗證頁或停查標記時，停止查詢，保留帳本與冷卻狀態。
- **只保留一套排程**最容易管理。若 CLI 與 V3 必須並行，所有程序須使用相同系統時區、請求帳本及鎖檔，詳見[共用請求上限](docs/detail.md)。
- **保護憑證**。設定檔含明文密碼或權杖，請勿提交、貼到 Issue 或分享螢幕截圖。Telegram Bot Token 請依[通知指南](docs/cli-notifications.md)用 `getpass` 輸入，勿貼到網址列或命令列。若疑似外洩，請立即撤銷並重新簽發。

## 單航線 CLI

### 建立設定並離線檢查

在支援 POSIX 權限的私人目錄解壓原始碼，從專案根目錄執行。已有設定時，請先閱讀[設定與遷移指南](docs/cli-settings.md)，略過建立範例檔案的最後一行。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock.txt
(test -f config.json.example && umask 077 && set -C && cat config.json.example > config.json)
```

建立失敗時請確認是否留下不完整的新檔，核對後再清理並重試。

編輯 `config.json`，保留檔案權限 `0600`。[範例](config.json.example) 設定台北飛大阪，目標價為新台幣 4,500 元，日期刻意留空。

| 欄位 | 初次設定 |
| --- | --- |
| `FROM_CITY`、`TO_CITY` | 確認出發與目的城市，例如 `TPE`、`KIX` |
| `START_DATE`、`END_DATE` | 先填同一個未來日期，格式為 `YYYY-MM-DD` |
| `TARGET_PRICE` | 填入正數，單位為新台幣元 |
| 通知管道 | 依[通知設定](docs/cli-notifications.md)填入需要的管道與收件人 |

使用 JSON 設定時，執行以下命令檢查 JSON 與權限。僅有舊版 `config.py` 時，此命令無法檢查舊設定，請依[遷移指南](docs/cli-settings.md)轉換並檢查 JSON，或繼續使用可信的舊設定。這一步不查價、不發通知，也無法驗證真實收件人。

```sh
python -m scripts.check_cli_config
```

### 取得許可後執行

下列命令會對外查詢，也可能發出通知。先執行一次，核對航線、日期、收件人與查詢結果。

```sh
python scraper.py
```

需要定期查價時，先確認沒有其他排程。JSON 範例的 `SCHEDULE_INTERVAL_MINUTES` 為 1440 分鐘。排程啟動時立即查詢一次，之後才依間隔執行。按 Ctrl+C 停止。

```sh
python run_schedule.py
```

詳見 [CLI 參考與結束碼](docs/cli-reference.md)、[通知設定與排錯](docs/cli-notifications.md)及[狀態檔維護](docs/cli-maintenance.md)。

## 自架監控服務（V3，選用）

建議從 [Docker Compose 部署指南](docs/deploy.md)開始。先設定管理密碼，再啟動 Web 和一個 Worker。預設只開放本機，使用 SQLite 與本機磁碟，請勿將資料庫放在 NFS 或多台主機共享的目錄。

1. 先用管理 CLI 的 `import-calendar` 預覽並確認匯入[獲准匯出的雙月資料](docs/calendar.md)，再到[瀏覽器工作台](docs/web.md)建立對應的日曆任務。空資料庫不會自動取得票價。
2. 透過[工作台或管理命令](docs/worker.md)將任務排入佇列。查看執行紀錄、資料涵蓋範圍與歷史低價。缺漏和查詢失敗不代表票價為零。
3. 在工作台另行設定[通知管道與提醒規則](docs/alerts.md)。V3 不沿用 CLI 的通知憑證。`test-channel` 會排入實際投遞，關閉線上查價仍可能發送通知。

### 本機 Python 安裝

V3 在 Linux 上驗證 Python 3.12 與 3.15，正式容器使用 3.15。下例使用獨立的 Python 3.12 環境，**只適用首次建立空資料庫**。已有資料時，請先閱讀下方升級說明。

```sh
python3.12 -m venv .venv-v3
. .venv-v3/bin/activate
python -m pip install --require-hashes -r requirements.lock.txt -r requirements-v3.lock.txt
python -m backend.maintenance migrate monitor-data/monitor.sqlite3
```

依[前端建置指南](docs/web.md)安裝指定版本的 Node.js 26 並建置介面，再設定[登入與權限](docs/auth.md)，啟動 [API](docs/api.md) 與 [Worker](docs/worker.md)。

## 升級與回滾

使用 v1.0.0 請先閱讀[升級指南](docs/upgrade-from-v1.md)，核對資料庫 0005 至 0017 的遷移、通知與 API 相容性。使用 Telegram 報表時，請一併備份[報表紀錄](docs/maintenance.md#telegram-報表紀錄) `reports.json`。

**先停機，再備份。** 停止排程器、CLI、Web 和 Worker，備份私有資料目錄、設定、狀態及當日請求帳本。升級 V3 前先在副本[演練還原](docs/recovery.md)和[資料庫遷移](docs/maintenance.md)，同步更新 Web 與 Worker。請核對[收件設定變更](docs/alerts.md#收件設定變更)，舊版未綁定的排隊通知不會補送。

舊版可能忽略 HTTP 401、`request_blocked` 或超過一小時的冷卻。停查標記仍在、冷卻未滿或狀態無法確認時，禁止降版查詢。回滾須保留最新帳本與限制，確認許可和狀態相容後才能恢復。不可刪檔重置額度。

## 更多文件

| 主題 | 指南 |
| --- | --- |
| 服務設計 | [架構與遷移](docs/architecture.md) · [任務與資料儲存](docs/store.md) · [效能基準](docs/maintenance-benchmark.md) |
| 開發與測試 | [測試及檔案結構](docs/development.md) · [貢獻指南](CONTRIBUTING.md) · [安全通報](SECURITY.md) |
| 版本 | [變更紀錄](CHANGELOG.md) · [發行與重建](docs/release.md) |

## 授權與致謝

本專案沿用 Samson Chen 的 [MIT 授權](LICENSE)。感謝 samson1357924、samson910022 與歷來貢獻者。舊版開發紀錄中的議題及 PR 編號屬於原專案。
