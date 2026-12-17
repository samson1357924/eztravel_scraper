# 離線雙月日曆

此模組只讀取使用者提供、獲准匯出的資料，不連線網站，由 Worker 讀取私有資料目錄下的 calendar 子目錄。資料格式是本專案的離線交換格式，並非供應商 API 契約；真實視窗、票價含稅、幣別與票種仍須在取得許可後驗證。不得放入憑證或敏感資料。

以 `OfflineCalendar(private_dir, max_age)` 指定私人資料目錄與有效期限；`import_file("export.json")` 只接受該目錄下的 JSON 檔名，不接受路徑或符號連結。格式範例：

```json
{"criteria":{"origin":"TPE","destination":"NRT","journey":"oneway","cabin":"Any","adults":1,"source":"EzTravel"},"first_month":"2024-12-01","observed_at":"2025-01-01T00:00:00Z","currency":"TWD","verified":false,"days":[{"date":"2024-12-31","status":"price","price_minor":120000},{"date":"2025-01-01","status":"sold_out"}]}
```

金額為新台幣百分之一元正整數；只有 `price` 可有金額。其他輸入狀態為 `sold_out`、`blank`、`not_loaded`、`error`。未提供的日期回傳 `missing`，過期資料回傳 `stale`，都沒有金額。觀測時間必須含時區，不接受未來資料作為有效快取。輸出標記 `calendar_reference`，不代表明細票價或全站最低價；不執行明細查詢或自動 fallback。

`plan(start, end)` 從起始月份安排最少且互不重疊的雙月視窗，包含跨年和閏日；`query(criteria, start, end, now)` 依完整搜尋條件重用已匯入的有效視窗並裁切日期。視窗覆蓋與狀態由匯出資料決定。缺漏不推定為售罄。匯入過程的頁面導覽、HTTP 請求和明細查詢次數均為零。

## 重疊任務與檔案更新

同一個常駐 Worker 依檔名排序，跨任務快取前 128 個匯出檔的解析結果。其餘檔案仍逐一讀取與驗證，不會擠掉前面的快取。每個任務仍會列舉 `calendar/` 下的 JSON，檢查私有目錄及開啟的檔案，依裝置、inode、大小與奈秒級修改及狀態變更時間辨識檔案。快取命中時省去重讀內容和解析。Worker 重新啟動後會重新載入。

每輪都會依當前檔案清單建立可查詢的視窗。移除匯出檔後，下一輪不會再使用該檔的舊價格。更新時請在同一檔案系統寫好暫存檔，再原子替換目標 JSON。暫存檔名請勿以 `.json` 結尾。目錄中任何無效的匯出檔都可能使當輪失敗，請先檢查格式再放入。

快取不會延長有效期限。Worker 以匯出時的 `observed_at` 判斷是否逾七天。未來時間會使匯入失敗，即使命中快取也一樣。

私人資料目錄必須由目前使用者擁有，且群組及其他使用者沒有任何權限（例如 `chmod 700`）；匯入檔須為不超過 2 MB 的一般檔案。日期採 `YYYY-MM-DD`，`verified` 必須為 JSON 布林值。
