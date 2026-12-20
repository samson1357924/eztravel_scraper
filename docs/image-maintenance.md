# 映像維護與安全更新

發行維護者負責接收 Actions 失敗通知、追蹤 [OpenSSL 公告](https://openssl-library.org/news/secadv/) 和 [Debian 安全追蹤](https://security-tracker.debian.org/tracker/source-package/openssl)，並確認自動化每天有執行。訂閱 GitHub Actions 通知及儲存庫議題。排程停用或未啟動也要查，不能只等失敗通知。

## 基底映像

[Dependabot](../.github/dependabot.yml) 每週檢查根目錄 Dockerfile。例行更新保留標籤並固定多架構索引的 SHA256。用 `docker buildx imagetools inspect <標籤>` 核對索引與兩個平台。Python 建置及執行階段要一起改。Python、Node 或 Debian 版本變更另開 PR，核對鎖檔、[版本契約](../scripts/check_versions.py)、CPython 原始碼與擴充模組 ABI。即使只換摘要，標籤也可能帶入新版 Python，須重新核對。所有更新均需人工審查，不自動合併或發布。

### Docker 同標籤摘要更新演練

2026-12-21 核對 [Docker 排程 50449130259](https://github.com/samson1357924/eztravel_scraper/actions/runs/50449130259) 已成功。[#1](https://github.com/samson1357924/eztravel_scraper/pull/1) 與 [#3](https://github.com/samson1357924/eztravel_scraper/pull/3) 都改過標籤，尚未找到同標籤換摘要的既有 PR。

使用 Ruby 4.0.9，以 [bb488fb 的 Dockerfile](https://github.com/samson1357924/eztravel_scraper/blob/bb488fba9b1d61698521e5705201bc9b2cef5813/Dockerfile) 副本離線執行固定版 Dependabot Core 的[更新判斷](https://github.com/dependabot/dependabot-core/blob/f34ccb45913947c899d7bc478b9359c60b2955d8/docker/lib/dependabot/docker/update_checker.rb#L198-L285)、[摘要解析與平台比較](https://github.com/dependabot/dependabot-core/blob/f34ccb45913947c899d7bc478b9359c60b2955d8/docker/lib/dependabot/docker/update_checker.rb#L1143-L1221)及[替換方法](https://github.com/dependabot/dependabot-core/blob/f34ccb45913947c899d7bc478b9359c60b2955d8/docker/lib/dependabot/shared/shared_file_updater.rb#L83-L138)。模擬已解析的版本標籤、registry 回應與實驗開關，固定標籤且無冷卻期。只改 ARM64 子摘要，候選索引分別用 64 個 1、64 個 2 代替。關閉 digest-only 抑制時，兩者的 `version_can_update?` 均為真，替換後僅 `node:26.15.0-bookworm-slim` 的一列和 `python:3.15-slim-trixie` 的兩列摘要變更，標籤與其餘內容不變。若所有平台均未改變，或啟用 [docker_digest_only_update_suppression](https://github.com/dependabot/dependabot-core/blob/f34ccb45913947c899d7bc478b9359c60b2955d8/docker/spec/dependabot/docker/update_checker_spec.rb#L4032-L4153)，兩者均判定不用更新。

這是方法級受控演練，沒有向 registry 推送測試映像或建立遠端 PR，也無法確認託管服務的實驗開關。若摘要落後，先核對實際平台是否變動，再查 Dependabot 的 Docker 更新紀錄、冷卻、忽略設定與未結 PR。必要時以人工草稿 PR 同步替換相同標籤的所有 FROM 摘要，核對雙架構並跑完 CI。

## 自建 OpenSSL

Debian 套件由發行版維護，須核對所用發行版、套件修訂號、回補與[維護期限](https://www.debian.org/releases/)。Python 的 `_ssl`、`_hashlib` 則透過 RPATH 載入 `/opt/openssl/lib` 的自建程式庫。保留系統程式庫及預設信任根。更新基底無法修補這份副本。

[維護工作流程](../.github/workflows/image-maintenance.yml) 每天 03:17 UTC 從 main 檢查官方公告、期限與同系列修補版。只選正式版。以 [OpenSSL 公開金鑰](https://openssl-library.org/source/) 的固定主金鑰指紋核對封存檔簽章、SHA256 與已簽署的 VERSION.dat。下載、金鑰、版本、格式或簽章有異常時停止相應作業。金鑰輪替需獨立核實官方指紋並審查程式與測試，禁止略過驗證。

自動開草稿 PR 前，儲存庫管理員可為單一儲存庫設定到期可輪替的 `OPENSSL_UPDATE_TOKEN`，只授予 Contents 與 Pull requests 讀寫。2026-12-21 查核時，儲存庫未開放預設權杖建立 PR。若選擇使用預設權杖，先核對 [Actions 權限](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-github-actions/managing-github-actions-settings-for-a-repository) 與 [CI 觸發限制](https://docs.github.com/en/actions/concepts/security/github_token)，人工核准待執行的檢查並確認結果。勿將權杖貼進日誌或提交。查詢正式版清單時只將內建權杖附在 GitHub API 的原始請求，不轉送至下載站。草稿提案步驟才讀取 `OPENSSL_UPDATE_TOKEN`。

### 草稿與分支復原

- 新版本的補丁 `openssl.patch` 保留 14 天。排程只建立新分支。已有同名 PR 時，核對來源儲存庫、分支、目標 main 與實際 head SHA，確認版本、摘要及文件的變更仍在，允許其他行的人工修改。若少了補丁，保留分支並告警。新草稿會註明已核對的提交 SHA，建立後再讀取實際 head。兩者不符時保留草稿與分支，停止作業並告警，請人工核對變更。
- 若推送成功但開單失敗，從最新 main 手動啟動一次 Image maintenance。即使 main 新增無關提交，只要模擬合併的結果與重新產生的補丁完全一致，仍能補開草稿。若檢查期間 main 變動，請重新啟動。不要重跑舊提交。
- 遇到權限不足、分支分歧或合併衝突時，下載產物，在最新 main 的乾淨新分支執行下方步驟。逐項比對版本、摘要與文件。核實差異後人工開草稿 PR，勿強推覆蓋原分支。
- 有多個修補版草稿時，先驗收最新版，核對並保留其他人工修改後關閉舊草稿。CI 對 `codex/openssl-*` PR 比較本次測試的 base 版本，拒絕降版。main 更新後，合併前仍須同步分支並重新驗證。人工回退另開獨立分支。

在獨立工作目錄以 Python 3.12、GnuPG 及 Docker Buildx 執行下列檢查。`apply` 會改動四個檔案，請先確認工作目錄乾淨。

```sh
python3 scripts/openssl_update.py verify
python3 scripts/openssl_update.py check
python3 scripts/openssl_update.py apply
git diff -- Dockerfile scripts/check_versions.py docs/deploy.md docs/release.md
python3 scripts/check_versions.py
python3 scripts/image_policy.py --upstream --indexes
python3 -m pytest -q v3_tests/test_openssl_update.py v3_tests/test_image_policy.py
```

2026-12-21 實測 4.1.1 官方檔案通過 SHA256 與簽章驗證。離線測試以合成的下一修補版模擬更新四個檔案、執行版本檢查，並驗證雜湊及簽章錯誤會中止。未對外建立演練 PR。

## 支援期限與事故處理

[支援表](../scripts/image_policy.py) 於 2026-12-21 核對。[3.6 系列](https://mirror.openssl-library.org/post/2026-11-01-eol34-36/) 於 2026-11-01 終止公開支援，3.6.5 僅留歷史測試。[4.1 系列](https://openssl-library.org/policies/releasestrat/) 截止日為 2027-11-23。以 UTC 日期判定，截止日當天起阻擋建置與發版，未知系列也阻擋。剩餘 90 日內維護檢查告警，發行維護者接手遷移議題，目標提前 30 日完成。跨系列另開 PR，核對官方連結、最後查核日與截止日，更新支援表、更新器、公告解析、ABI 與邊界測試。政策頁格式或日期異動先人工核實，修正後重跑排程，確認新系列與雙架構通過才關閉追蹤。

建議維護時限從通報起算。一天內分級，重大或已遭利用的漏洞立即暫停發布，24 小時內緩解，有修補版後 48 小時內驗收。高風險七日內處理，其餘 30 日內處理。無修補版時記錄風險、隔離措施、負責人與下次複查時間。

排程失敗先查最近成功時間、上游回應、權杖權限與分支差異。工作流程會建立一張議題指派給儲存庫擁有者，後續更新同一張未結議題的檢查結果和連結。新增失敗、取消或受影響的 CVE 時會再留言。連續相同狀態不重複留言，恢復後復發會重新通知。人工紀錄請另留評論，以免改到自動維護的狀態。整次工作流程遭取消或告警作業無法啟動時，仍可能沒有通知。當日從上游 main 手動啟動，仍失敗則依前述步驟人工核對。

## 驗收與回退

PR 與發版由兩台原生 Linux runner 分別核對 amd64 和 arm64。對同一份成品驗證 Python、實載 OpenSSL 和離線 Compose smoke，涵蓋受信任憑證、未受信任憑證與主機名錯誤。CI 不查票或寄送通知。發版另保留 Trivy 報告與補入自建版本、來源 SHA256 的 CycloneDX 清單。[官方受影響範圍](https://openssl-library.org/news/vulnerabilities-4.1/) 另存於 `openssl-scan.json`。公告無法解析或命中受影響版本均中止。比對僅涵蓋上游已公開的版本範圍。

回退時用獨立 PR 還原上次通過的整組摘要及版本契約，重新核對支援期限、公告及雙架構。已部署環境依[復原指南](recovery.md)選擇仍受支援且安全的已驗證成品。若舊版也受影響，保持停發並向前修補。需要實站驗收時，須另外取得授權，使用隔離環境、共用額度及停查保護，關閉通知，分架構記錄未命中快取的成功率與逾時。
