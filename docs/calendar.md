# 離線雙月日曆

此模組只讀取使用者提供、獲准匯出的資料，不連線網站，由 Worker 讀取私有資料目錄下的 calendar 子目錄。資料格式是本專案的離線交換格式，並非供應商 API 契約；真實視窗、票價含稅、幣別與票種仍須在取得許可後驗證。不得放入憑證或敏感資料。

以 `OfflineCalendar(private_dir, max_age)` 指定私人資料目錄與有效期限；`import_file("export.json")` 只接受該目錄下的 JSON 檔名，不接受路徑或符號連結。格式範例：

```json
{"criteria":{"origin":"TPE","destination":"NRT","journey":"oneway","cabin":"Any","adults":1,"source":"EzTravel"},"first_month":"2024-12-01","observed_at":"2025-01-01T00:00:00Z","currency":"TWD","verified":false,"days":[{"date":"2024-12-31","status":"price","price_minor":120000},{"date":"2025-01-01","status":"sold_out"}]}
```

金額為新台幣百分之一元正整數；只有 `price` 可有金額。其他輸入狀態為 `sold_out`、`blank`、`not_loaded`、`error`。未提供的日期回傳 `missing`，過期資料回傳 `stale`，都沒有金額。觀測時間必須含時區，不接受未來資料作為有效快取。輸出標記 `calendar_reference`，不代表明細票價或全站最低價；不執行明細查詢或自動 fallback。

`plan(start, end)` 從起始月份安排最少且互不重疊的雙月視窗，包含跨年和閏日；`query(criteria, start, end, now)` 依完整搜尋條件重用已匯入的有效視窗並裁切日期。每次匯入是本地檔案讀取，沒有頁面導覽或網路請求。視窗覆蓋與狀態皆由匯出資料決定；缺漏不推定為售罄。快取只存在於 provider 實例生命週期內。

私人資料目錄必須由目前使用者擁有，且群組及其他使用者沒有任何權限（例如 `chmod 700`）；匯入檔須為不超過 2 MB 的一般檔案。日期採 `YYYY-MM-DD`，`verified` 必須為 JSON 布林值。
