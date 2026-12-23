# 單機部署

此部署使用一台 Linux 主機、本機檔案系統及單一 worker。Web 與 worker 共用私有資料目錄；不要將 SQLite 放在跨主機共享的網路檔案系統。Web 提供同源介面與 API，worker 不發布連接埠。無預設管理員密碼。資料庫、登入資料及通知設定均屬敏感資料。

CLI 與 Worker 的資料目錄路徑不可含 `..`。請選用支援目錄 `fsync` 的 POSIX 檔案系統，否則無法確認帳本與冷卻狀態已持久保存，查價會停止。

## Docker Compose

映像使用 Node.js 26 建置前端，執行環境為 Python 3.15。建置時完成依賴檢查後即移除 pip。更新依賴請更換整個映像。需要 Docker Compose v2（支援 `--wait`）與 Docker Engine 28.0.0 以上版本；舊版可能讓同一網段主機存取發布到 loopback 的連接埠。在專案根目錄執行：

```sh
# 切回本機建置時也要移除部署環境檔中的 MONITOR_IMAGE，避免下次重啟用回舊映像。
export MONITOR_IMAGE=
docker compose config --images  # 確認使用本機的 <專案名稱>-monitor:local
docker compose build web
# 從受保護的單行 UTF-8 秘密檔輸入；只在首次設定或重設時執行
docker compose run --rm --no-deps -T web python -m backend.auth --data-dir /data --password-stdin < /run/secrets/monitor_password
docker compose up -d --wait
```

Compose 的一次性 `migrate` 服務完成後才會啟動 web 與 worker；不要同時從其他程序執行 migration。資料位於本機 named volume，容器以 UID/GID 10001 執行。預設只在 `127.0.0.1:${MONITOR_PORT:-8000}` 發布 Web，開啟 `http://127.0.0.1:8000`；變更 `MONITOR_PORT` 時網址也要改。不要把主機連接埠改成對外監聽。日常重啟不要再次設定密碼，因為這會撤銷所有登入工作階段。

用 `docker compose ps` 查看服務健康狀態。Compose 以 `/readyz` 確認 Web 可讀取監控及登入資料庫，另以心跳檢查 Worker。若 `curl -f http://127.0.0.1:8000/healthz` 成功但 `/readyz` 回傳 503，請先核對遷移版本、管理員初始化與檔案權限。此檢查只驗證讀取與 schema，不能保證寫入可用；冷啟動缺少必要檔案時程序可能直接退出，無法回傳 503。登入後可查看 Worker 心跳、佇列及最近結果。

以 `docker compose logs --tail=100 web worker` 查看日誌。每個容器使用 Docker local 日誌驅動，單檔 10 MB，最多保留 3 份。重建容器後生效。日誌可能含操作資訊，請限制存取。以 `docker stats --no-stream` 檢查各容器的 CPU、記憶體及磁碟 I/O，另以 `docker system df -v` 檢查映像及資料卷的空間用量。詳見 [Worker 與通知](worker.md)和[登入及權限](auth.md)。離線 Compose 驗證可執行 `python3 scripts/smoke_compose.py`，需要 Docker 和 Compose v2。

### 離線核對容器的 OpenSSL

將 `image` 設為本機已建置或下載的映像名稱或 digest 參照。以下命令不掛載資料卷、不查價，也不發送通知。

```sh
docker run --rm --pull=never --network none --read-only "${image:?}" python -c '
import _hashlib, ctypes.util
def libraries():
    return sorted(p for p in ctypes.util.dllist() if "/libssl.so" in p or "/libcrypto.so" in p)
print("_hashlib", libraries())
import ssl
print(ssl.OPENSSL_VERSION, libraries())
'
```

第一行應僅列出 `/opt/openssl/lib/libcrypto.so.4`。第二行應顯示 OpenSSL 4.1.1，並在原清單中新增 `/opt/openssl/lib/libssl.so.4`。請以 Python 實際載入的函式庫為準，系統的 `openssl version` 可能不同。若不符，請暫停升級並核對映像摘要。已部署時依下方回滾流程還原至仍受支援的相容映像，避免掛載宿主機函式庫或關閉憑證驗證。

[#68](https://github.com/samson1357924/eztravel_scraper/issues/68) 的 AMD64、ARM64 對照中，Bookworm 與原版 Trixie 各有 6 次讀取逾時。Trixie 搭配 OpenSSL 4.1.1 在兩個架構各查詢 4 次，均取得非快取的有效票價。這批樣本來自加入堆疊保護與立即綁定旗標前的建置，無法判定上游逾時機制或保證長期可用。

### 改用預建映像

僅適用於已有 [GHCR 發行紀錄](release.md) 的版本。請取得相同 Git 提交的 Compose 檔與腳本，保留原 Compose 專案名稱和資料卷。此路徑取代上方自行建置流程，勿執行 `docker compose build`。若套件為私有，請先用有套件讀取權的帳號登入 `docker login ghcr.io`，以提示輸入具 `read:packages` 的存取權杖，不要把權杖寫入專案或歷史紀錄。

從可信任的發行紀錄取得**多架構索引**摘要，將 `index_digest` 設為含 `sha256:` 前綴的完整值。Compose 設定 `pull_policy: never`，須明確下載。Docker 會依主機選用 Linux amd64 或 arm64。先在專案根目錄執行下列檢查，核對平台及映像 revision 和 Git 提交。任一步失敗請停止。

```sh
set -eu
new_image="ghcr.io/samson1357924/eztravel_scraper@${index_digest:?}"
docker pull "$new_image"
docker image inspect --format '{{.Os}}/{{.Architecture}}' "$new_image"
test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$new_image")" = "$(git rev-parse HEAD)"
MONITOR_IMAGE="$new_image" python3 scripts/smoke_compose.py --no-build
```

在相同 shell 繼續。下方密碼命令只用於首次部署。升級既有環境時請跳過密碼命令，保留原本的 `MONITOR_IMAGE`，先完成下方[隔離還原演練](#在全新-volume-演練還原)，用舊映像停機備份，用新映像在隔離副本驗證遷移。確認正式資料卷、版本和通知設定後才執行啟動命令。

```sh
# 首次部署限定
MONITOR_IMAGE="$new_image" docker compose run --rm --no-deps -T web python -m backend.auth --data-dir /data --password-stdin < /run/secrets/monitor_password
# 首次部署或完成升級演練後
export MONITOR_IMAGE="${new_image:?}"
docker compose up -d --no-build --wait
docker compose ps
```

在後續維護、重啟及還原時也要保留同一個 `MONITOR_IMAGE` 設定，可存放在受保護的部署環境檔。回滾前停止服務並保留失敗現場，按[復原手冊](recovery.md)還原相容的升級前資料庫，保留最新帳本及停查限制，並依[報表狀態復原演練](recovery.md#報表狀態復原演練)確認最新報表紀錄與舊映像相容。無法確認時保持 Worker 停機，勿執行下方整組啟動命令。切回舊版 Compose 檔與原專案名稱，重新指定先前的索引摘要並下載舊映像，或取用先前保存的本機映像。核對資料與待送通知後再執行 `docker compose up -d --no-build --wait`。切勿刪除正式資料卷。

### 匯入日曆與查價限制

Worker 預設不進行外部查價。若先前曾使用舊版 CLI，請先停止舊排程並閱讀[共用帳本與鎖](detail.md)。Compose 的帳本日期預設以容器系統時區 UTC 計算，任務的出發日期另依任務時區決定。切換前必須確認舊 CLI 與容器使用相同系統時區；否則舊帳本無法保證當日額度連續，請保持停查，直到能安全確認額度。建議直接使用容器內的 `backend.cli` 管理佇列。不要在主機上用另一份帳本平行查價。

先在主機私人目錄準備[獲准匯出的雙月 JSON](calendar.md)。使用沒有網路的 migrate 容器預覽航線、月份、時效與替換動作，核對後輸入預覽的 `digest` 再提交。兩次須使用同一份資料。

```sh
docker compose run --rm --no-deps -T migrate python -m backend.cli --data-dir /data import-calendar < /private/calendar/export.json
read -r digest
docker compose run --rm --no-deps -T migrate python -m backend.cli --data-dir /data import-calendar --confirm "$digest" < /private/calendar/export.json
```

若預覽後匯出檔或目標資料有變，請重新預覽。舊版手動放入的 JSON 仍會參與視窗選擇，請避免保留互相矛盾的版本。匯入本身不會觸發查價。Worker 下次執行任務時才會記錄觀測，缺漏日期不會自動轉查明細。

連線查價（明細與即時日曆）必須事先確認存取許可、帳本和冷卻狀態，才可設定 `EZTRAVEL_ALLOW_LIVE=1` 並重新建立 Worker。這個開關只影響查價，已啟用的通知仍可對外傳送。

## 私人遠端存取

優先使用私人 VPN，僅允許可信客戶端連線。若用 HTTPS，將 [Caddyfile](../deploy/Caddyfile) 的網域換成自己的網域，設定 DNS、憑證與防火牆，限制代理入口僅供可信網路使用；Caddy 需能連到主機的 loopback 埠。不要在代理上記錄敏感標頭或請求內容；設定入口流量限制。反向代理須保留 Host 與 Origin，目前介面採用同源 REST 輪詢。後端不信任轉送標頭。

以 Caddy 預設 HTTPS 埠和本機 8000 為例，在專案根目錄設定實際來源並使用覆寫檔：

```sh
export MONITOR_ORIGIN=https://monitor.example.com
docker compose -f compose.yaml -f deploy/compose.https.yaml up -d --wait
```

非預設 HTTPS 埠須包含在來源中。Caddy 的上游埠須與 `MONITOR_PORT` 一致，並確保後端無法從外部直接存取。之後所有 Compose 操作請使用相同的 `-f` 參數與來源設定。HTTPS 模式不可使用 `--container-loopback`；Cookie、來源驗證與限制詳見 [auth](auth.md)。此範例不是公開網際網路的存取控制，TLS 不取代 VPN 或防火牆。

## 備份、還原與升級

建立新版映像前，請先依[發行與重建清單](release.md)核對標籤、main CI 與建置輸入，記錄可回滾的映像及資料庫版本。

升級前停止 web 和 worker，備份整個資料目錄至受保護的主機外位置，包含 `monitor.sqlite3`、登入資料、日曆匯出與設定；通知設定 `channels.json` 含秘密，應另外加密並限制存取。停止所有使用者後備份可避免 SQLite WAL 與其他檔案不一致。也可用 `python -m backend.maintenance backup SOURCE DESTINATION` 建立一致的 SQLite 備份；此命令不包含其他檔案。備份前記錄映像版本與 schema 版本，並定期在隔離環境驗證還原。

**回退前請核對即時日曆與直飛日曆任務。** 不支援即時日曆的舊版無法驗證任何設定 `live_calendar: true` 的任務與歷史執行快照（不論 `direct_only` 為 `true` 或 `false`，停用排程仍會保留該欄位與快照）。不支援直飛日曆的舊版也無法驗證同時設定 `mode=calendar` 和 `direct_only=true` 的任務，並會略過帶有新欄位的匯出檔。請在隔離環境用目標舊映像核對備份中的任務、歷史執行快照及資料庫版本。若不相容，保留現況並還原啟用 `live_calendar` 或建立直飛日曆任務前的相容備份，或維持新版。不要手動修改歷史快照，不要把直飛資料改標為不限，也不要直接用舊映像開啟已升級的資料庫。

**請保留最新的請求限制。** 不論還原或回退，先停止所有相關程序，包括舊 CLI。另存目前的 `.request_ledger.json`、`.scraper_state.json` 與相關鎖檔。請核對備份之後的請求紀錄，避免以舊快照覆蓋新用量、停查、冷卻、`access_page` 或 `detail_in_flight` 標記。確認限制完整保留且回退版本能正確遵守所有現有停查和冷卻標記後才能恢復外部查價。還原驗收時也要停用通知並停止 Worker，因為停用查價不會停用通知。無法確認時請保持 `EZTRAVEL_ALLOW_LIVE=0`、停止舊 CLI，並依[未完成請求的復原流程](detail.md)處理。舊快照中的待送通知也可能重送，請在啟動 Worker 前核對管道與待送事件。

**報表狀態不可隨資料庫直接回退。** 停機後另存最新的 `reports.json`，v2 須同時保存 `reports.current.json` 與 `reports.json.migrated`，保全所有備份。v2 發送前須有包含序號與摘要的標記，缺失或舊式標記須先停機核實後離線修復。依[報表狀態復原演練](recovery.md#報表狀態復原演練)核對外部版本及投遞紀錄。雙檔與發布標記一起回退且未留下較新的編號備份時仍可能完全一致，舊映像也可能無法辨識 v2、遷移標記或 `unsent`。無法證明報表狀態最新且與目標映像相容時，保持 Worker 停機。

還原時停止 web、worker 及任何其他資料庫使用者，先保存目前資料，再將相容版本的完整備份還原到私有本機 volume，確保目錄 0700、檔案僅擁有者可讀寫，容器 UID/GID 為 10001。SQLite 的 `restore SOURCE DESTINATION` 要求目的地為新檔；切換前不要留下舊資料庫的 WAL/SHM 檔。還原登入資料可能恢復舊密碼及工作階段，重新開放前依上方命令重設密碼。確認 migration 成功、健康狀態和任務資料後再開放存取。

升級時先停機備份並保留舊版映像，再建置新版，執行一次 migration 並啟動。失敗時保留日誌。回退時停止服務，搭配舊版映像還原相容的升級前資料庫，依上節核對最新請求限制與報表狀態後才可啟動 Worker。不要直接對新版資料庫啟動舊版。勿使用 `docker compose down -v`，除非確定要刪除資料 volume。

## systemd 非容器部署

以下範例假設專案置於 `/opt/eztravel`，建立專用非 root `eztravel` 帳號及 0700 的 `/var/lib/eztravel`，由該帳號擁有。以 Python 3.12 建立 `/opt/eztravel/.venv` 並在專案根目錄啟用該虛擬環境，執行 `python -m pip install --require-hashes -r requirements.lock.txt -r requirements-v3.lock.txt`，並在建置環境的 `frontend/` 下以 Node 26 執行 `npm ci` 和 `npm run build`，將 `frontend/dist` 放到該路徑。依本機環境調整 [systemd 範例](../deploy/systemd/)，再複製到 `/etc/systemd/system/` 並執行 `systemctl daemon-reload`。

先用服務帳號執行 `python -m backend.auth --data-dir /var/lib/eztravel` 設定密碼。啟用 `eztravel-web.service` 和 `eztravel-worker.service`；兩者依賴同一個 oneshot migration 服務。升級時先停止兩個服務，備份後停止 `eztravel-migrate.service`，再啟動服務以重新執行 migration。維持單一 worker。以 `systemctl status`、`journalctl -u eztravel-web -u eztravel-worker` 及 [API 存活與就緒檢查](api.md)檢查服務；遠端使用 HTTPS 時需修改 Web 的啟動參數為實際 `--public-origin`，由本機代理轉送並限制入口。

### 在全新 volume 演練還原

下方指令會在容器內的 `/tmp` 暫存快照。預設上限為 64 MiB，還需保留工作空間。若資料庫接近上限，請先調整演練環境的 tmpfs 容量並確認記憶體充足。若備份指令失敗，請勿使用留下的檔案。

以下在原專案根目錄執行。先停止原專案的 Web、Worker、舊 CLI 及所有會使用該資料庫的程序。請使用預設 Compose 設定和已建置的本機映像，確認沒有另設共用或外部 volume。此演練只驗證監控資料庫，其他狀態仍須依前節另行備份。備份含有私人資料，請在受保護的目錄執行。

確認原專案的 Compose 仍指向正式環境的舊映像（含原本的 `MONITOR_IMAGE` 設定），且本機標籤尚未被新建置覆蓋。以下從原設定讀取 `old_image`。升級時，`new_image` 必須已設為上方驗證過的新映像或另一個已建置的本機標籤。只演練同版本還原時，先執行 `unset new_image`，下方會使用原映像。

```sh
set -eu
umask 077
old_image="$(docker compose config --format json | python3 -c 'import sys,json; print(json.load(sys.stdin)["services"]["migrate"]["image"])')"
new_image=${new_image:-$old_image}
docker image inspect "$old_image" "$new_image" --format '{{.Id}}'
MONITOR_IMAGE="$old_image" docker compose stop web worker
backup_dir=$(mktemp -d)
MONITOR_IMAGE="$old_image" docker compose run --rm --no-deps -T migrate sh -ec '
  mkdir -m 700 /tmp/private
  python -m backend.maintenance backup /data/monitor.sqlite3 /tmp/private/snapshot.sqlite >&2
  cat /tmp/private/snapshot.sqlite
' > "$backup_dir/snapshot.sqlite"
test -s "$backup_dir/snapshot.sqlite"
trial="restore-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
printf '演練專案 %s，備份 %s\n' "$trial" "$backup_dir"
MONITOR_IMAGE="$new_image" docker compose -p "$trial" run --rm --no-deps -T migrate sh -ec '
  cat > /tmp/snapshot.sqlite
  python -m backend.maintenance restore /tmp/snapshot.sqlite /data/monitor.sqlite3
  python -m backend.cli --data-dir /data init
  python -m backend.cli --data-dir /data status
' < "$backup_dir/snapshot.sqlite"
```

演練僅使用沒有網路的 migrate 服務，不啟動 Worker。保留演練的 volume 和備份供核對。先確認版本、任務、待送紀錄、真實收件者與最新帳本，切勿直接對演練專案執行 `up`。只想驗證原本 Web 時，可在完成 migration 並重設密碼後執行 `docker compose up -d --no-deps web`。

Worker 的健康檢查要求本次容器啟動後有新心跳。閒置時距今須少於 90 秒，收集、評估、測試通知、警告與投遞期間則須少於 300 秒。若狀態持續忙碌，請核對最近進度、SMTP、磁碟延遲及待送數。停止寬限為 5 分鐘，超時強制結束仍可能造成已送達通知重送。備份前確認容器實際已停止。

升級至資料庫 0008 後請重新建立 Worker。連續部分失敗警告預設關閉（0）。若要啟用，請將 `EZTRAVEL_PARTIAL_WARNING_THRESHOLD` 設為 1 至 100 的整數並重新建立 Worker。例如設為 3 時，同一任務版本連續 3 次部分失敗就會透過已設定管道發出低頻警告。此設定不影響票價通知或共用查價上限。詳見[背景工作](worker.md)。

本機 smoke 只接受 Unix socket 和 Docker Engine 28 以上，請先確認 socket 沒有轉送到外部主機，並使用本機預設 builder。腳本建立隨機專案和全新 volume，結束時刪除測試資源。建置時可能需要下載映像和套件。執行時只讀取合成日曆，停用外部查價，也不設定通知。

腳本讓 Docker 在 `127.0.0.1` 動態分配兩個埠，用相同 Host 與 Origin 分別請求兩個 Web 實例，模擬同源路由。測試會透過 API 建立排程，再停止全部 Web 實例，透過 CLI 新增另一個排程。兩個任務都應由同一個 Worker 各完成一次。接著腳本重啟 Web、離線備份並在私有暫存目錄還原和執行 migration，在無網路的還原副本檢查容量和清理預覽，核對資料列數不變。最後重建所有服務，核對工作階段、任務與兩筆執行紀錄。日常部署仍預設使用單一 Web 和固定埠，直接指定 `--scale web=2` 會造成埠衝突。
