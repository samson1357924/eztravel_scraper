# 從 GUI 遷移至 CLI

本指南適用於原 eztravel_scraper-gui 使用者。CLI 可監控單程航線、依價格門檻透過 LINE、Email 或 Telegram 通知並排程；目前沒有 GUI、倒數、圖形化停止與設定畫面，也不提供 GUI 的 Excel 全量票價及前 N 名記錄。原有活頁簿與公式請自行保留。若這些功能不可或缺，請先評估替代方案。

GUI 的 main 和其他分支功能可能不同；請確認手上版本。CLI 使用非公開 API，可能變更或遭封鎖，價格以下單頁為準。詳見 [README](README.md)。

## 遷移步驟

1. 停止 GUI 的自動監控與其他同航線排程，避免同時重複查詢。備份原設定、狀態、Excel 及公式；這些檔案可能包含憑證或個人資料，請存放在只有自己可讀的地方，不要提交或分享。
2. 在 Linux 或 WSL 的受信任私有目錄依 [README 的快速開始](README.md) 安裝，依[設定遷移指南](docs/cli-settings.md)以 0600 權限建立 `config.json`，手動填入所需欄位。原生 Windows 的權限檢查會阻斷通知，建議 Linux 或 WSL 且使用支援 POSIX 權限的檔案系統。
3. 對照舊設定，手動設定 `FROM_CITY`、`TO_CITY`、`START_DATE`、`END_DATE`、`TARGET_PRICE`、`SCHEDULE_INTERVAL_MINUTES`。確認日期仍有效；範本日期留空，請以 YYYY-MM-DD 填入未來日期。按需要填入 LINE、Gmail 和 Telegram 欄位。CLI 依憑證欄位判定管道是否啟用；舊 GUI 的啟用開關不應直接視為等效設定。不要填入不希望啟用管道的憑證。
4. GUI 的 `EXCEL_ENABLE`、`EXCEL_FILENAME`、`EXCEL_TOP_N` 沒有 CLI 對應功能；保留原 Excel 備份。不要將瀏覽器 cookies、headers、cURL 或 GUI 憑證轉換結果複製到 CLI。憑證疑似外洩時向相應服務撤銷並重新產生。
5. 先依 README 執行一次小日期範圍查詢，確認輸出、結束碼及所需管道能送達，再啟動排程。無符合門檻票價不保證會收到票價通知；請依 README 檢查管道。使用低頻率，避免重複執行。

CLI 去重狀態使用航線與日期組合，舊狀態格式未必相容，遷移後可能再次通知；不要直接覆蓋新狀態檔。狀態及請求帳本含冷卻和使用量，刪除可能重置保護，先參閱 README 的狀態檔說明並停止所有執行中的實例。若舊版曾將外幣當台幣通知，參閱 README 的幣別修正版升級備忘。

單航線 CLI 優先讀取 `config.json`。多航線工作台採用獨立任務與通知設定，請參考[架構與遷移](docs/architecture.md)。設定檔含明文憑證，切勿貼到 issue、聊天或版本庫；若可能已外洩，應撤銷並輪換。
