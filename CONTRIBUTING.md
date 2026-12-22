# 貢獻指南

發現安全問題時，請先閱讀 [安全說明](SECURITY.md)，透過私密管道通報。一般問題請提供能用虛構設定重現的步驟。

## 本機檢查

以下為單航線 CLI 的驗證步驟，使用 Linux 或 WSL 與 Python 3.10–3.15，在 Git 工作目錄根目錄執行。測試使用假設定，不需建立 `config.py`、登入易遊網或發送通知。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock.txt -r requirements-dev.lock.txt
python scripts/check_lock.py
python scripts/check_lock.py --manifest requirements-dev.txt --lock requirements-dev.lock.txt
python -m pip check
ruff check .
bash scripts/compile_all.sh
python -m pytest tests -q
```

編譯腳本使用 Git 追蹤清單。新增 Python 檔案時，先將該檔加入索引再驗證。調整 CLI 測試數量時，請同步更新[測試及檔案結構](docs/development.md)、[變更紀錄](CHANGELOG.md)及 [SKILL.md](SKILL.md) 的現行統計。保留歷史版本的數字，並執行 `python -m pytest tests/test_doc_test_counts.py -q`。

## V3 與依賴更新

V3 使用 Linux，CI 分別以 Python 3.12、3.15 驗證，正式容器使用 3.15。請在這兩個版本各自的乾淨虛擬環境執行上方 CLI 檢查，再執行下列命令。離線容器發行測試使用 Bash、GNU tar、sha256sum 及 jq，不會推送映像。先將 Node.js 切換到 `frontend/.node-version` 指定的完整版本。

```bash
python scripts/check_versions.py --node
python -m pip install --require-hashes -r requirements-v3.lock.txt -r requirements-v3-test.lock.txt
python scripts/check_lock.py --manifest requirements-v3.txt --lock requirements-v3.lock.txt
python scripts/check_lock.py --manifest requirements-v3-test.txt --lock requirements-v3-test.lock.txt
python -m pip check
python -m pytest v3_tests -q
```

依[前端驗證步驟](docs/web.md)重新產生 OpenAPI 與 TypeScript 型別，執行前端測試、建置和瀏覽器流程。Docker 驗證見[部署指南](docs/deploy.md)。執行 `python scripts/check_versions.py` 可離線核對版本宣告，不需先安裝 Node.js。

依賴更新前先檢查既有 Dependabot PR。若已有相同升級，請沿用該 PR 或在整合 PR 中列出涵蓋的變更。依各 lock 檔頭的命令重產受影響的鎖檔，勿用 `--force` 或 `--legacy-peer-deps` 略過衝突。發行前請完成[發行核對與回滾紀錄](docs/release.md)。

CI 稽核使用 Python 3.12。請以此版本分別建立乾淨的執行環境與稽核工具環境，再連線查詢已知漏洞。

```bash
python3.12 -m venv .venv/audit-runtime
.venv/audit-runtime/bin/python scripts/check_lock.py --static
.venv/audit-runtime/bin/python scripts/check_lock.py --static --manifest requirements-audit.txt --lock requirements-audit.lock.txt
.venv/audit-runtime/bin/python -m pip install --require-hashes -r requirements.lock.txt
.venv/audit-runtime/bin/python scripts/check_lock.py
.venv/audit-runtime/bin/python -m pip check
python3.12 -m venv .venv/audit
.venv/audit/bin/python -m pip install --require-hashes -r requirements-audit.lock.txt
.venv/audit/bin/python scripts/check_lock.py --manifest requirements-audit.txt --lock requirements-audit.lock.txt
.venv/audit/bin/pip-audit --strict -r requirements.lock.txt -r requirements-v3.lock.txt
.venv/audit/bin/pip-audit --strict --require-hashes --disable-pip -r requirements-browser.lock.txt
.venv/audit/bin/pip-audit --strict -r requirements-dev.lock.txt -r requirements-v3-test.lock.txt
.venv/audit/bin/pip-audit --strict -r requirements-audit.lock.txt
```

## 送出變更

從最新 main 建立分支，將同一問題的修正、離線回歸測試與文件放在同一份 PR。用 `git diff --cached` 檢查即將提交的內容，排除設定檔、狀態檔、日誌與個人資料。CI 會在 PR 和合併至 main 後執行。
