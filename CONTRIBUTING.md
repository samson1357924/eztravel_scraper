# 貢獻指南

發現安全問題時，請先閱讀 [安全說明](SECURITY.md)，透過私密管道通報。一般問題請提供能用虛構設定重現的步驟。

## 本機檢查

在 Linux 或 WSL 的 Git 工作目錄根目錄使用 Python 3.10–3.15。測試使用假設定，不需建立 `config.py`、登入易遊網或發送通知。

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

編譯腳本使用 Git 追蹤清單。新增 Python 檔案時，先將該檔加入索引再驗證。調整測試數量時，請一起更新 README.md 和 SKILL.md 的現行統計。

## 送出變更

從最新 main 建立分支，將同一問題的修正、離線回歸測試與文件放在同一份 PR。用 `git diff --cached` 檢查即將提交的內容，排除設定檔、狀態檔、日誌與個人資料。CI 會在 PR 和合併至 main 後執行。
