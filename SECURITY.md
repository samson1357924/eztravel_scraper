# 安全通報與憑證保護

若發現通知憑證外洩、設定檔可被竄改，或錯誤訊息包含個資，請先私下通報。請勿在公開 Issue、PR、討論串或附件中描述漏洞細節。

## 如何私下通報

1. 在本專案的 GitHub 頁面開啟 **Security and quality → Advisories → Report a vulnerability**。
2. 若看不到按鈕，請用空白 Issue 詢問「能否啟用 GitHub 私密漏洞通報，或提供私下聯絡管道？」只提出這個問題，等維護者提供管道後再傳送細節。
3. 在私密報告中列出受影響的版本或提交、作業系統、Python 版本、可能影響與最小重現步驟。請用虛構資料和離線測試重現，無須提供可用憑證。

維護者須在公開倉庫的 **Settings → Advanced Security** 啟用 **Private vulnerability reporting**。加入本文件不會自動啟用功能。詳見 GitHub 的[通報說明](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)與[啟用方式](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)。

## 分享前先去識別化

- 請從 `config.py.template` 建立最小範例。不要上傳 `config.py`、環境變數清單、完整日誌、狀態檔或請求帳本。
- 只摘錄必要的錯誤行。把 LINE、Telegram 權杖、Gmail 應用程式密碼、Cookie、授權標頭、代理伺服器帳密與網址查詢參數完整替換成 `[已移除]`。
- 以虛構值替換收件地址、使用者與聊天室 ID、家目錄、航線和日期。送出前也請檢查標題、截圖、附件名稱和提交紀錄。

## 憑證曾經曝光時

先停用受影響的通知管道，到服務提供者撤銷或更換憑證，再更新本機與排程環境。刪除訊息、檔案或 Git 歷史無法讓舊憑證失效。

舊倉庫曾將含憑證的 `config.py` 納入版控。依舊版維護紀錄，專案擁有者已確認重新核發當時的 LINE Channel Access Token，並撤銷當時的 Gmail 應用程式密碼。若你曾沿用舊版設定，請自行確認所用憑證已更換，避免從舊備份還原這些值。
