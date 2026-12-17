# Web 管理員登入

每個資料目錄只有一位管理員，沒有預設密碼。首次啟動 Web 前，請用執行 Web 的 Unix 帳號設定密碼，並依[資料庫文件](store.md)完成任務資料庫遷移。未設定密碼或無法讀取登入資料時，Web 會拒絕啟動。

## 建立或重設密碼

```sh
DATA="$HOME/.local/share/eztravel"
python -m backend.auth --data-dir "$DATA"
```

在終端機輸入兩次新密碼，畫面不會顯示輸入。請使用密碼管理器產生專用密碼，長度為 12 至 256 個字元，不可全為空白。忘記密碼時重跑同一命令即可。每次成功設定都會撤銷所有工作階段並清除失敗紀錄，無須重啟 Web。

自動化可從受保護的檔案或管線傳入單行 UTF-8 密碼。以下以秘密管理工具提供的唯讀檔案為例。輸入結束後程式才會設定密碼，無第二次確認。

```sh
python -m backend.auth --data-dir "$DATA" --password-stdin < /run/secrets/monitor_password
```

Docker 範例假設已建置本機映像 `monitor:local`，Web 使用相同的主機目錄與 UID。請以非 root 帳號執行，將映像名稱和秘密檔案路徑換成實際值。

```sh
mkdir -p -m 700 "$DATA"
docker run --rm -i --network none --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$DATA,dst=/data" --entrypoint python \
  monitor:local -m backend.auth --data-dir /data --password-stdin \
  < /run/secrets/monitor_password
```

使用 `-i` 傳入標準輸入，勿加 `-t`。請勿把密碼寫在命令列、環境變數、映像、建置參數或 CI 日誌中。初始化命令僅在建立或重設密碼時執行，每次部署重跑會讓全部使用者登出。

## 監聽範圍

- 本機預設使用 `http://127.0.0.1:8000`。請固定使用同一個網址。瀏覽器 Cookie 會跨連接埠共用，請勿在同一主機名稱下執行不可信的服務。
- 容器如需接受主機轉送，可在 Web 容器內加上 `--host 0.0.0.0 --container-loopback`。只發布 `127.0.0.1:8000:8000`，使用隔離的容器網路，勿使用主機網路。程式無法檢查 Docker 的發布設定。此模式接受本機 Host，內部仍是明文 HTTP，其他能連線的程序也能自行指定 Host。
- 遠端使用時，設定 `--public-origin https://monitor.example.com`，以實際 HTTPS 來源取代範例，非預設埠須一併指定。反向代理應終止 TLS、限制允許的網域、保留外部 Host 與瀏覽器的 Origin，並禁止外部直接連線至後端。程式不採信轉送標頭。此選項不會自行啟用 TLS，也不能與 `--container-loopback` 合用。建議限制在私人網路，代理端另設流量限制，停用敏感標頭及請求內容記錄。

## 工作階段及故障排查

登入資料獨立存放在本機 `web-auth.sqlite3`，目錄使用 0700，檔案使用 0600，兩者均須由服務帳號擁有。資料庫保存加鹽的 scrypt 密碼雜湊、工作階段摘要、來源、到期時間與失敗時間。同一主機的 Web 程序共用此檔案，重啟仍保留登入與失敗紀錄。持有目錄寫入權限者能重設密碼，請限制掛載與備份存取。還原舊檔可能恢復舊密碼與尚未到期的工作階段，應在重新開放前重設密碼。

`POST /api/v1/login` 要求同源 JSON。登入後 Cookie 設有 HttpOnly、SameSite=Strict，公開 HTTPS 模式另加 Secure 與 `__Host-` 前綴。工作階段自登入起 12 小時到期。登入回應或 `GET /api/v1/session` 提供 CSRF 權杖，前端應只保留在記憶體。登入後變更資料及登出都須帶同源 Origin 和 `X-CSRF-Token`。登出只撤銷目前工作階段。

- **401** 表示密碼錯誤或工作階段無效，請重新登入。
- **403** 請確認網址、代理轉送的 Host 及 Origin，重新載入頁面以取得目前權杖。
- **429** 表示全站最近五分鐘內已有五次失敗，請等最早一次失敗超過五分鐘再試。成功登入會清除失敗紀錄。此限制也可能讓其他來源暫時阻斷管理員登入。
- **503** 若為登入資料存取錯誤，請確認服務帳號、目錄、檔案權限及磁碟狀態。
