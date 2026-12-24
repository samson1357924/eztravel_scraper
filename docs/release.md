# 發行與重建清單

每次發行都要能從標籤找回經過 CI 驗證的提交、建置輸入與回滾版本。以下以 Linux 單機 V3 映像為例。發行前先在可信任的維護者 checkout 核對 Git 遠端與驗證器指定的 `github.com/samson1357924/eztravel_scraper` 一致。不要將 gh 憑證交給外部 PR 的程式碼。

## 從 v1.0.0 發行下一版

- [ ] 核對[變更紀錄](../CHANGELOG.md)與[升級指南](upgrade-from-v1.md)。比較 v1.0.0 和候選提交的 [OpenAPI](openapi.json)，用舊客戶端驗證超出 JavaScript 安全整數的金額字串，以及損壞紀錄可能回傳的 `null`（例如事件 `payload` 和投遞 `channel`）。另測試排程變更時帶舊 `expected_next_run_at` 更新任務，確認回傳 HTTP 409 `schedule_conflict` 且設定未被覆寫。
- [ ] 用隔離環境中有效期為 30 分鐘的任務測試改名。分別記錄舊客戶端是否拒收 `alert_ttl_minutes`、忽略該欄位後以 PUT 寫回並重新讀取，確認仍為 30 分鐘，以及更新後的客戶端能否保留 30 分鐘。每次測試都從原設定開始，以重新讀取的結果為準。
- [ ] 依上述結果判斷是否破壞對外承諾的 API。若有不相容變更，應升級主版本或先提供相容介面。記錄版本決策及理由後再選標籤。
- [ ] 所有預定 PR 合併後，用下方驗證器核對最終 `main` 完整 SHA。發行紀錄必須附上該 SHA 的 push CI 連結、run ID、attempt 和全部 13 項結果。依升級指南在接近實際資料量的副本完成 0005 至 0018 遷移和備份還原演練，記錄新舊提交、資料筆數與建立索引所需的停機時間。回滾演練時，核對舊版可能送出的過期、誤寄或重複通知，保持 Worker 停止。若候選提交改變，重新驗收。
- [ ] 驗證舊任務仍可讀取，並用新客戶端改名，確認直飛、跨來源、觀察與配對設定不變。以離線替身驗證過期票價不會送出或計入合計。依[報表狀態復原演練](recovery.md#報表狀態復原演練)將資料庫與 `reports.json` 一起還原到隔離環境，v2 須一併核對鏡像、發布標記與保留的備份，確認已處理的報表不會重送，重試仍綁定原收件設定。
- [ ] 核對標籤後，依下方雙架構流程分別驗收 `linux/amd64` 與 `linux/arm64`。兩者均須通過原生建置、指定成品的 Compose smoke 和漏洞掃描，並各自留存 SBOM 與掃描報告。
- [ ] PR 檢查、本機測試與 `publish=false` 演練分開記錄。宣告映像已發布前，須核對正式發布那次 run 和 attempt 的兩份成品、GHCR 索引與各平台 digest，並以正式索引 digest 分別拉取兩個平台的映像。公開映像須在沒有登入憑證的乾淨環境驗證，私有映像則使用僅具必要讀取權限的帳號。缺少結果時保留待驗收狀態。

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

### 維護映像內的 OpenSSL

Python 建置與執行階段使用相同的 Trixie 多架構 digest。Dockerfile 固定 [OpenSSL 4.1.1](https://github.com/openssl/openssl/releases/tag/openssl-4.1.1) 與 [CPython 3.15.3](https://www.python.org/ftp/python/3.15.3/) 原始碼的 SHA256。因 OpenSSL 4 變更 ABI，建置時使用與基底直譯器完全相同版本的 CPython 原始碼重編 `_ssl`、`_hashlib`。更新 Debian 基底不會同步更新 `/opt/openssl`。

[OpenSSL 3.6 已於 2026-11-01 結束公開安全支援](https://mirror.openssl-library.org/post/2026-11-01-eol34-36/)，3.6.5 僅供歷史對照。[4.1 系列公開支援至 2027-11-23](https://openssl-library.org/policies/releasestrat/)。發行維護者須追蹤安全公告與支援期限，在到期前完成升級，不得發布已停止支援的自建版本。詳見[映像維護與安全更新](image-maintenance.md)。

升級 OpenSSL 或 Python 時同步更新 Dockerfile、[版本檢查](../scripts/check_versions.py)、測試與[離線核對說明](deploy.md#離線核對容器的-openssl)。在兩種原生架構重建並核對載入路徑、憑證驗證與信任根，再執行 Compose smoke 和掃描。

每個架構都要保留以下核對結果，並註明映像 digest。

- 用 `readelf -W -l -d --dyn-syms` 檢查最終映像中的 `libssl.so.4`、`libcrypto.so.4`、`_ssl` 和 `_hashlib`。核對 `GNU_RELRO`、`BIND_NOW`、`__stack_chk_fail`，並確認 `GNU_STACK` 不可執行。編譯旗標或工具鏈變更後需重驗。建置階段從 Trixie 套件庫安裝的工具未逐包鎖版，固定來源摘要不保證重建成品逐位元相同。
- 將 Python 實載的 OpenSSL 版本及路徑與 `sbom.cdx.json` 和掃描器辨識的元件比對。只有 Debian 套件紀錄或 `scan.json` 沒有報錯，都不足以證明自建函式庫已受檢。若缺少自建版本，另附版本、來源摘要及兩個共享函式庫的 SHA256，逐項比對[上游安全公告](https://openssl-library.org/news/secadv/)，記錄適用性與處置。確認自建版本的 `openssl-scan.json` 已產生並通過。

## 核對 main 與標籤

在專案根目錄設定 `sha` 為預定發行的 40 位小寫提交 SHA。須安裝已登入且有 Actions 讀取權限的 gh。尚未建立標籤時可單獨執行第一行。取得本機標籤後，設定 `tag` 為實際名稱（例如 `v3.0.0`），再執行第二行。

```sh
python -m scripts.check_release "${sha:?}"
python -m scripts.check_release "${sha:?}" --tag "${tag:?}"
```

腳本查詢這個 SHA 在 main 上最新一次 push 的 CI，並列出包含 run ID 與 attempt 的 GitHub 連結。該次嘗試的所有工作都要成功，包含以下 13 項。

- 六項 `test`、一項 `audit` 和`image-check (amd64)`、`image-check (arm64)` 及彙整結果的 `docker-smoke`。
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
    python scripts/image_policy.py --indexes
    python scripts/openssl_update.py verify
    sha256sum Dockerfile .dockerignore requirements*.lock.txt frontend/package-lock.json
    grep '^FROM ' Dockerfile
    docker version
    docker compose version
    image="eztravel-monitor:$sha"
    docker build --platform linux/amd64 --pull --no-cache -t "$image" .
    docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}} {{json .RepoDigests}}' "$image"
    python scripts/image_policy.py --arch amd64 --image "$image"
    MONITOR_IMAGE="$image" python3 scripts/smoke_compose.py --no-build
  )
  git worktree remove "$root/src"
  rmdir "$root"
)
```

若中途失敗，保留輸出與建置目錄供檢查。上述 [Compose smoke](deploy.md) 以 `--no-build` 驗證指定映像，省略時會另行建置。要驗收指定成品，請在隔離的部署環境將 `MONITOR_IMAGE` 指向該本機映像，依[還原演練](recovery.md)核對資料，不要對演練副本啟動 Worker。

建置使用相同來源、基礎映像、Python 雜湊鎖及 npm 鎖。建置工具、平台與時間戳記可能影響結果，無法保證逐位元組相同。記錄本機 image ID。若有發布至 registry，另存發布後的 manifest digest，純本機建置的 `RepoDigests` 可能為空。只列出實際驗證的平台，另註明是否完成 SBOM、容器掃描與其他架構的 smoke。

## 雙架構映像發行

[Container 工作流程](../.github/workflows/container.yml) 僅手動觸發。PR、推送 Git 標籤及建立 GitHub Release 都不會自動發布映像。此流程也不建立 Git 標籤或 GitHub Release。

1. 在原始儲存庫的 Actions 選擇 Container → Run workflow，分支選 `main`。輸入已推送且指向本次 main 提交的 `tag`，格式限 `vX.Y.Z` 或 `vX.Y.Z-rc.N`，各數字不得有多餘前導零。流程核對 checkout SHA、標籤指向和該提交完整的 main CI。若 main 已前進，請重新選定版本，勿移動已發布的標籤。
2. 先保留預設 `publish=false`。兩台原生 Linux runner 分別建置 amd64、arm64，核對平台並以同一份成品跑 Compose smoke。建置只要求 `contents: read`、`actions: read`。查看每個架構的 `reports-架構-attempt` 和保留三天的 `image-架構-attempt`。映像 tar 僅供測試，沒有 GHCR 發布摘要。
3. [掃描腳本](../scripts/scan_image.sh) 核對 Trivy 下載檔雜湊，從本機映像產生 CycloneDX 清單 `sbom.cdx.json` 和 `scan.json`。Trivy 與自建 OpenSSL 的公告檢查分別執行，任一失敗時仍保留已產生的報告。Trivy 發現已有修正的 HIGH 或 CRITICAL 漏洞時停止發布。這項檢查依賴當時可用的漏洞資料庫，未涵蓋尚無修正、較低嚴重度、機密或設定問題。掃描工具、資料庫下載或報告失敗也須排查，請勿略過。
4. 確認有權發布後才另開一次 `publish=true`，核對 main 和標籤仍符合。這次會重新建置、測試和掃描。發布工作僅使用同一 run、同一 attempt 的兩份成品，核對平台及來源與 revision 標籤。登入 GHCR 前，再次檢查兩個成品共同驗收的 OpenSSL 版本是否已到期、是否受最新上游公告影響，並重核 Git 標籤與 CI。無法核對公告或命中受影響版本時停止發布。重試時選 **Re-run all jobs**，不可只重跑失敗工作或發布工作。
5. 僅發布工作取得 `packages: write`，以該儲存庫的 `GITHUB_TOKEN` 登入 GHCR。先確認組織政策允許發布，既有套件已授權此儲存庫寫入。另確認套件可見性及實際讀取權，公開原始碼不代表映像可匿名下載。公開前先檢查索引、各架構和套件內容。

發布先推送各架構的 `run-執行編號-嘗試次數-架構` 標籤。流程依每次推送回傳的摘要取得 manifest，核對其內容摘要及映像設定摘要與測試成品相符後，再合併為版本索引，僅在 `sha-完整提交SHA` 不存在時建立該別名。流程不更新 `latest`，遇到既有版本或無法確認版本是否存在時停止。請限制其他寫入者，避免並行推送同名標籤。發布並非原子操作，失敗可能已留下單平台標籤、版本或別名。先核對遠端實況和日誌，勿直接覆寫、刪除或宣告成功。若版本已存在但不符預期，保留調查紀錄並另選新版本。

以工作摘要中的索引 digest 為準，設定 `index_digest` 為含 `sha256:` 前綴的完整值，`tag` 為發布版本。登入有讀取權的環境後比對版本標籤及索引，確認兩個平台與發行工作記錄相符。將索引及各平台 digest、run 連結、attempt、掃描和 SBOM 一併留存，再按[預建映像部署流程](deploy.md)驗證實際拉取。

```sh
set -eu
repo=ghcr.io/samson1357924/eztravel_scraper
manifest=$(mktemp)
docker buildx imagetools inspect "$repo:${tag:?}" --raw > "$manifest"
printf '%s  %s\n' "${index_digest#sha256:}" "$manifest" | sha256sum --check -
docker buildx imagetools inspect "$repo@${index_digest:?}"
rm "$manifest"
```

## 遷移與回滾

- 停止舊 CLI、Web 和 Worker，備份整個私有資料目錄及舊版映像。依[部署指引](deploy.md)隔離還原，記錄遷移前後版本、筆數、磁碟空間與耗時。先在副本驗證成功再遷移正式資料一次。
- [0008](../migrations/versions/0008_worker_activity.py) 在 `worker_state` 新增查價開關、活動與部分失敗警告門檻，並新增任務版本索引。同步重建 Web 與 Worker，核對 `/readyz`、新心跳與進度。部分失敗警告預設關閉。詳見[各版遷移說明](maintenance.md)。
- [0009](../migrations/versions/0009_flight_info.py) 新增航班資料。核對舊任務預設不限直飛，另建僅直飛的任務，確認快取和歷史不混用。回滾限制見[維護指南](maintenance.md#升級至-0009)。啟用報表後，請將 [`reports.json`](maintenance.md#telegram-報表紀錄) 納入停機備份。核對還原時間點、已送報表及收件設定後再啟動 Worker。
- [0010](../migrations/versions/0010_fare_offers.py) 保存單一來源前三筆不同方案。核對舊資料不回填、來源覆蓋及混合快取，降版前請閱讀[維護指南](maintenance.md#升級至-0010)。
- [0011](../migrations/versions/0011_detail_diagnostic.py) 保存逐來源查價診斷。以舊資料驗證讀取、備份還原及[降版保護](maintenance.md#升級至-0011)。
- [0012](../migrations/versions/0012_scoped_fares.py) 分開保存航程範圍。核對舊任務的查詢設定、各範圍低點、待送通知與[還原演練](maintenance.md#升級至-0012)。
- [0013](../migrations/versions/0013_enrichment.py) 更新補查資料格式，核對[降版保護](maintenance.md#升級至-0013)。
- [0014](../migrations/versions/0014_fare_catalog.py) 新增[票價目錄](maintenance.md#升級至-0014)。
- [0015](../migrations/versions/0015_catalog_policy.py) 新增[票價目錄保留與清理](maintenance.md#票價目錄保留與清理)。
- [0016](../migrations/versions/0016_stop_detail.py) 新增停查診斷，核對[舊紀錄與回滾限制](maintenance.md#升級至-0016)。
- [0017](../migrations/versions/0017_promotion_schedule.py) 新增促銷排程，核對[升級及回滾限制](maintenance.md#升級至-0017)。
- [0018](../migrations/versions/0018_initial_due.py) 保留未消耗的首輪時間，核對[降版限制](maintenance.md#升級至-0018)。
- 升級失敗時停機並保留錯誤紀錄。回到 0007 會失去新增欄位與索引。使用相符的舊映像和升級前完整備份還原，勿用舊程式直接讀取新版資料庫。保留最新請求帳本、停查及冷卻狀態。先核對待送事件與實際投遞，再啟動 Worker。停用查價仍可能送出通知。

## 發行紀錄範本

將本版變更、相容性影響及已知限制寫入更新日誌。依本次 main CI 日誌填寫下表，每個環境分列通過、失敗、跳過數及跳過原因，避免沿用舊版數字或將不同環境的重複測試加總。公開紀錄請移除憑證、收件資料與私人路徑。

| 欄位 | 本次結果 |
| --- | --- |
| 版本、日期、標籤、完整 SHA、前一版本、變更與 PR | 待填 |
| main CI 連結、run ID、attempt、13 項工作結果 | 待填 |
| CLI pytest 各 Python 版本、V3 pytest 各 Python 版本 | 待填 |
| 各 monitor 環境的 Vitest、Playwright 桌機與手機、OpenAPI 差異、lint、建置 | 待填 |
| 鎖檔檢查、pip 與 npm 稽核、Compose smoke | 待填 |
| 主機 OS、架構、Docker 與 Compose 版本、實際 Python 和 Node 版本 | 待填 |
| 基礎映像標籤與 digest、鎖檔雜湊、成品平台與 image ID、發布 digest | 待填 |
| API 相容性測試、版本決策與理由 | 待填 |
| Container 演練與正式發布各自的 run 連結、attempt、GHCR 索引 digest | 待填 |
| amd64 與 arm64 各自的 smoke、SBOM、掃描、平台 digest 與拉取結果 | 待填 |
| 資料庫版本、遷移與還原演練結果、回滾映像與注意事項 | 待填 |
