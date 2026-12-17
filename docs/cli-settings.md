# 單航線 CLI 設定與遷移

`scraper.py` 與 `run_schedule.py` 優先使用程式所在目錄的 `config.json`。這份檔案只供單航線 CLI 使用。多航線工作台使用 SQLite 任務和獨立的通知設定，請依[遷移指引](architecture.md)操作。

## 新安裝

在 Linux 或 WSL 的專案根目錄執行下列指令。範例不含憑證，建立後請先修改日期、航線和目標價。若已有舊設定，請直接閱讀下一節。

```sh
(umask 077 && set -C && cat config.json.example > config.json)
```

- 檔案必須由執行帳號擁有，權限限 0400 或 0600，且須為單一連結的一般檔案。請勿使用硬連結或符號連結。需要支援檔案擁有者與 `O_NOFOLLOW` 檢查的系統，原生 Windows 請改用 WSL。程式不接受含註解、重複鍵或未知鍵的 JSON。數值請使用 JSON 數字，日期請使用 `YYYY-MM-DD`。
- 兩種程式都使用同一套來源清單、延遲下限與上限。單航線 CLI 的 `TARGET_PRICE` 以新台幣元為單位。通知欄位名稱沿用 [config.py.template](../config.py.template)，以 JSON 字串填入，省略的管道預設不啟用。
- 正式查詢前須確認取得許可。範例日期留空，請先填入未來日期。若與 V3 同時使用，必須[共用請求預算](detail.md)。建議只保留一套排程。

## 從可信的 Python 設定轉移

先停止排程和查詢，備份舊設定並確認目錄權限。下列命令只解析字面量，不匯入、不執行舊檔，也不覆蓋既有 JSON。

```sh
python - <<'PY'
from settings_loader import convert_config_py_to_json
convert_config_py_to_json("config.py", "config.json")
PY
```

轉換只保留已知欄位，會捨棄不認得的名稱。動態指派或運算可能被拒絕，請人工重建並核對結果。請勿將設定檔、含有密碼的畫面或備份貼到聊天或 issue。兩種格式都以明文儲存通知憑證，已提交過的憑證須由擁有者撤銷和輪換。

## 來源選擇與更新

- 啟動時若找不到 JSON，仍可使用傳統 `config.py`，程式會發出遷移提醒。這條相容路徑會執行 Python，僅限完全可信的本機檔案。
- JSON 損壞、格式錯誤或權限不符時不會改讀 Python。已選定 JSON 的排程器會要求子行程使用相同格式。要禁止下次啟動時回退，可在服務環境設定 `EZTRAVEL_REQUIRE_JSON=1`。
- 建議在兩輪之間原子替換設定檔，維持 0600，確認通知狀態與排程間隔。變更檔案格式前請停止排程，切換後再啟動。舊排程器若偵測到新增 JSON，會停止工作以避免父子行程使用不同的設定或通知收件者，請確認設定後重新啟動。完成遷移後將舊設定移到受保護的備份位置。
