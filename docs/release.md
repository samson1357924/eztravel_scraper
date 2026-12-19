# 發行與重建清單

每次發行都要能從標籤找回經過 CI 驗證的提交、建置輸入與回滾版本。以下以 Linux 單機 V3 映像為例。發行前先在可信任的維護者 checkout 核對 Git 遠端與驗證器指定的 `github.com/samson1357924/eztravel_scraper` 一致。不要將 gh 憑證交給外部 PR 的程式碼。

## 版本與依賴

| 範圍 | 驗證環境 |
| --- | --- |
| 單次與排程 CLI | Python 3.10 至 3.15，CI 逐版執行 `tests` |
| V3 API、Worker 和管理 CLI | Linux CPython 3.12 和 3.15，兩者都執行 `v3_tests`。手動部署範例用 3.12，正式容器用 3.15 |
| V3 前端建置 | Node.js 26，CI 和 Docker 使用 [同一個修補版](../frontend/.node-version)。正式執行映像只帶建置完成的前端 |

1. 先查現有 Dependabot PR 及已合併的升級。沿用現有提案，遇到相依衝突就協調更新或延後，避免另開相同升級。
2. 同步核對 [Dockerfile](../Dockerfile) 的基礎映像標籤及 digest、[CI 矩陣](../.github/workflows/ci.yml)、Python 版本、Node 版本檔、`engines`、`@types/node` 和鎖檔。前端保留 TypeScript 5 供 OpenAPI 等工具使用，透過 `typescript-compiler` 別名使用 TypeScript 7 做型別檢查。使用 `npm ci`，不要用 `--force` 或 `--legacy-peer-deps` 略過衝突。
3. Python 依賴變更時依各 lock 檔頭指令重產。依 CI 分別執行 `scripts/check_lock.py` 的安裝前靜態檢查、`pip install --require-hashes`、安裝後完整檢查與 `pip check`。稽核工具另用隔離環境。更新支援版本時一併調整 `scripts/check_versions.py`、必要工作清單、測試與文件。
4. 依[合併前檢查](architecture.md)確認 PR 的 head 與 base。合併後另外驗證 main 上的實際提交。

## 核對 main 與標籤

在專案根目錄設定 `sha` 為預定發行的 40 位小寫提交 SHA。須安裝已登入且有 Actions 讀取權限的 gh。尚未建立標籤時可單獨執行第一行。取得本機標籤後，設定 `tag` 為實際名稱（例如 `v3.0.0`），再執行第二行。

```sh
python -m scripts.check_release "${sha:?}"
python -m scripts.check_release "${sha:?}" --tag "${tag:?}"
```

腳本查詢這個 SHA 在 main 上最新一次 push 的 CI，並列出包含 run ID 與 attempt 的 GitHub 連結。該次嘗試的所有工作都要成功，包含以下 11 項。

- 六項 `test`、一項 `audit` 和一項 `docker-smoke`。
- `monitor-tests (3.12)`、`monitor-tests (3.15)` 以及彙整結果的 `monitor`。

清單不完整、只重跑部分工作或檢查期間 run 有變，請先查明原因。若需重跑，請核對完整的新 attempt。腳本允許選擇較早的 main 提交。`--tag` 會核對本機輕量或附註標籤指向的提交，不檢查簽章或遠端標籤，也不會建立或推送標籤。發行前後另行核對遠端標籤，附註標籤須比對解開後的提交。若同名標籤已指向別處，停止發行，保留原標籤。

## 從已驗證的標籤重建

在同一個 shell 保留上述變數，使用與目標相符的原生 Linux 建置主機和本機 Docker。下例選用 linux/amd64。驗證標籤後直接用該 SHA 建立獨立 worktree，以免建置時標籤移動。建置會下載基礎映像和鎖定的套件。請使用空閒的本機映像名稱，另存上一版映像以便回滾。

```sh
(
  set -eu
  python -m scripts.check_release "${sha:?}" --tag "${tag:?}"
  root=$(mktemp -d)
  printf '建置目錄 %s\n' "$root"
  git worktree add --detach "$root/src" "$sha"
  (
    cd "$root/src"
    test "$(git rev-parse HEAD)" = "$sha"
    test -z "$(git status --porcelain --ignored)"
    python scripts/check_versions.py
    sha256sum Dockerfile .dockerignore requirements*.lock.txt frontend/package-lock.json
    grep '^FROM ' Dockerfile
    docker version
    docker compose version
    image="eztravel-monitor:$sha"
    docker build --platform linux/amd64 --pull --no-cache -t "$image" .
    docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}} {{json .RepoDigests}}' "$image"
    docker run --rm --network none "$image" python --version
  )
  git worktree remove "$root/src"
  rmdir "$root"
)
```

若中途失敗，保留輸出與建置目錄供檢查。使用 [Compose smoke](deploy.md) 在同一提交另行驗證容器流程。該腳本自行建置映像。要驗收指定成品，請在隔離的部署環境將 `MONITOR_IMAGE` 指向該本機映像，依[還原演練](recovery.md)核對資料，不要對演練副本啟動 Worker。

建置使用相同來源、基礎映像、Python 雜湊鎖及 npm 鎖。建置工具、平台與時間戳記可能影響結果，無法保證逐位元組相同。記錄本機 image ID。若有發布至 registry，另存發布後的 manifest digest，純本機建置的 `RepoDigests` 可能為空。只列出實際驗證的平台，另註明是否完成 SBOM、容器掃描與其他架構的 smoke。

## 遷移與回滾

- 停止舊 CLI、Web 和 Worker，備份整個私有資料目錄及舊版映像。依[部署指引](deploy.md)隔離還原，記錄遷移前後版本、筆數、磁碟空間與耗時。先在副本驗證成功再遷移正式資料一次。
- [0008](../migrations/versions/0008_worker_activity.py) 在 `worker_state` 新增查價開關、活動與部分失敗警告門檻，並新增任務版本索引。同步重建 Web 與 Worker，核對 `/readyz`、新心跳與進度。部分失敗警告預設關閉。詳見[各版遷移說明](maintenance.md)。
- 升級失敗時停機並保留錯誤紀錄。回到 0007 會失去新增欄位與索引。使用相符的舊映像和升級前完整備份還原，勿用舊程式直接讀取新版資料庫。保留最新請求帳本、停查及冷卻狀態。先核對待送事件與實際投遞，再啟動 Worker。停用查價仍可能送出通知。

## 發行紀錄範本

將本版變更、相容性影響及已知限制寫入更新日誌。依本次 main CI 日誌填寫下表，每個環境分列通過、失敗、跳過數及跳過原因，避免沿用舊版數字或將不同環境的重複測試加總。公開紀錄請移除憑證、收件資料與私人路徑。

| 欄位 | 本次結果 |
| --- | --- |
| 版本、日期、標籤、完整 SHA、前一版本、變更與 PR | 待填 |
| main CI 連結、run ID、attempt、11 項工作結果 | 待填 |
| CLI pytest 各 Python 版本、V3 pytest 各 Python 版本 | 待填 |
| 各 monitor 環境的 Vitest、Playwright 桌機與手機、OpenAPI 差異、lint、建置 | 待填 |
| 鎖檔檢查、pip 與 npm 稽核、Compose smoke | 待填 |
| 主機 OS、架構、Docker 與 Compose 版本、實際 Python 和 Node 版本 | 待填 |
| 基礎映像標籤與 digest、鎖檔雜湊、成品平台與 image ID、發布 digest | 待填 |
| 資料庫版本、遷移與還原演練結果、回滾映像與注意事項 | 待填 |
