# 航目 · 瀏覽器管理介面

使用 Linux 和 Python 3.12，先依 [README](../README.md) 安裝 V3 套件並完成資料庫遷移。下列命令從專案根目錄、已啟用的 Python 虛擬環境執行。資料目錄須位於本機磁碟，限服務帳號讀寫。請勿把私人檔案放在 `frontend/`。

`npm run typecheck` 與建置使用 TypeScript 7（套件別名 `typescript-compiler`）。ESLint 與 OpenAPI 型別產生工具仍需要 `typescript` 5.9，待兩者支援 7 版後即可移除別名並統一版本。

## 在本機啟動

1. 準備與 `frontend/.node-version` 一致的 Node.js 26 版本。建置完成後只需要 Python 和靜態檔案。
2. 首次使用時設定[管理密碼](auth.md)，之後啟動時可略過密碼設定。重設密碼會撤銷現有登入。
3. 啟動 [API](api.md)，從同一台電腦開啟 <http://127.0.0.1:8000>。

```sh
(cd frontend && npm ci && npm run build)
python -m backend.auth --data-dir monitor-data
python -m backend.api --data-dir monitor-data --dist frontend/dist
```

另開一個終端機，在同一個虛擬環境與專案根目錄啟動一個 [Worker](worker.md)。網站只讀取資料、修改設定和提交工作，關閉分頁不會停止排程。若只啟動網站，佇列會等待 Worker 處理。

```sh
python -m backend.worker --data-dir monitor-data
```

## 追蹤第一條航線

- 在「監控總覽」新增任務。新任務預設「日曆參考價」，請先用管理指令 [import-calendar](calendar.md) 匯入獲准的雙月資料，再設定對應航線與日期。排程不會自動下載或補查明細。明細模式預設無法對外查價，須先確認許可並依[請求預算](detail.md)設定。預估量只計本任務，實際額度由所有任務共用。
- 選「檢查日曆匯入狀態」按需掃描本機檔案。可查看各視窗的觀測時間、七天有效期限、有價或售罄天數，以及待匯入的日期。時間依瀏覽器時區顯示。上次成功讀取含部分成功，重讀舊檔不會延長期限。本機檢查不發出查價請求，取得原始資料的成本未知。匯入後請手動重新檢查。
- 選「立即執行」或等候排程。可在「執行紀錄」追蹤進度並要求取消。工作中的任務會在下一個安全時點停止。畫面定期查詢資料庫，執行中約每 3 秒、平時約每 15 秒更新。重載後由持久化紀錄恢復。
- 在日曆選日期或切換來源，查看同日的歷史票價與完整性。單位為新台幣，日曆匯出只供參考。開啟訂票頁才會離開本站。
- 在「通知設定」逐一填寫[通知管道](alerts.md)並測試。設定後只顯示遮罩，修改時須填完整資料。真實測試會由 Worker 對外傳送。
- 停用會停止後續排程，已排隊的工作請另行取消。刪除前須先結束工作。遠端使用前請閱讀[驗證與 HTTPS 部署邊界](auth.md)。

## 調整排程與出發日期

- 編輯時可預覽下次排程，時間以瀏覽器時區顯示。已啟用的任務變更間隔後，以伺服器儲存時刻加上新間隔計算。單純改名會保留原排程。新建、重新啟用或將已到期任務改回有效日期時，若排程已啟用即可入隊。實際時間以儲存後的監控總覽為準。
- 固定任務的最後出發日在任務時區內全天有效。下次排程若超過該日，總覽會顯示「無後續排程」，當天仍可手動執行。跨過午夜後顯示「出發日已過」，停止新增執行，仍可查看歷史。請編輯日期或改為滾動，再確認是否已啟用。
- 已排隊或執行中的工作沿用原設定。取消只中止該輪，停用只停止日後排程。到期、停用與刪除都不會撤回待送通知。詳見[排程與固定日期到期](store.md#排程與固定日期到期)。

## 解讀日曆與走勢

出發日期依任務時區判讀，觀測時間以瀏覽器時區顯示。日曆匯出超過七天、明細超過一次排程間隔就會標為過期。這是畫面的新鮮度提示，提醒另依[任務有效期](alerts.md)判斷。停用排程不會清除資料。即使系統停機，也要以原始觀測時間判斷，不能用缺漏紀錄的建立時間當作最新報價。

區間最低只比較尚未過出發日且新鮮、完整的來源。部分來源缺漏時請查看個別日期，售罄與缺漏都沒有金額。同一出發日的歷史最低可包含早期有效票價，無法保證現在還能訂到。

走勢預設只採用可比較的票價。可勾選顯示候選價，也可切換為選取當下往前 7、30 或 90 天的紀錄。資料表仍可查核未驗證、候選、已取消或中斷輪次的原始觀測與判定。分頁走勢只涵蓋當頁。全期走勢按來源顯示最近 120 個 UTC 月及更早一個合併時段的高低點，保留實際時間。完整規則見[歷史及比較資格](api.md#票價歷史及比較資格)。

## 開發與離線驗證

開發時可另外執行 `cd frontend && npm run dev`，使用 Vite 顯示的本機網址，透過同源代理連線到本機 8000 埠。請勿公開開發伺服器。介面採 React、Tailwind CSS、Radix Dialog、React Router 與 TanStack Query。歷史趨勢使用 SVG，明細另附表格。

```sh
python -m pip install --require-hashes -r requirements-dev.lock.txt -r requirements-v3-test.lock.txt
python -m pytest v3_tests -q
python -m scripts.export_openapi
cd frontend
npm ci
npm run schema
git diff --exit-code -- ../docs/openapi.json src/schema.d.ts
npm run lint
npm test
npm run build
npx playwright install --with-deps chromium --only-shell
npm run e2e
```

依賴和瀏覽器安裝需要下載。測試本身使用本機 8765 與 8766 埠、暫存 SQLite 及模擬票價和通知，請保留這兩個埠。API 變更時請同步提交 OpenAPI 與生成的型別。更新 Python 測試鎖時依 `requirements-v3-test.lock.txt` 檔頭指令產生，再以 `python scripts/check_lock.py --manifest requirements-v3-test.txt --lock requirements-v3-test.lock.txt` 在根目錄驗證。
