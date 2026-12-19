# 單航線 CLI 通知設定

[回首頁](../README.md) · [單航線 CLI](cli-reference.md) · [安全與維護](cli-maintenance.md) · [V3 提醒](alerts.md)

憑證請妥善保管，勿提交 `config.json`、`config.py` 或將 token 貼到公開討論區；若懷疑外洩，立即撤銷並重新簽發。詳見 [SECURITY.md](../SECURITY.md) 與 [MIGRATION.md](../MIGRATION.md)。

- **勿在一般視窗網址列輸入 Telegram bot token**：查詢用 token 請依步驟 2 的 Python 流程，在程序內以 `getpass` 互動輸入（不回顯、不進子程序 argv、不入 history）；curl／無痕僅為較不建議的替代選項（curl 仍有 ps argv 殘餘，同機其他使用者執行期間可由 ps/proc 讀到完整 token URL，多用戶主機請留意），一般視窗禁止輸入含 token 的 URL。token 等同密碼，禁止貼到 issue／chat；疑似洩漏應向 @BotFather `/revoke` 輪換。

## 📱 LINE 設定（Messaging API）

> ⚠️ **LINE Notify 已於 2025-03-31 終止服務**。本工具自 V2 起使用 **LINE Messaging API**，不再依賴 Notify。

1. 到 [LINE Developers Console](https://developers.line.com/console/) 建立 Provider 與 **Messaging API channel**（建議先建 LINE 官方帳號）
2. 在 channel 的「Messaging API」頁籤發行 **Channel access token（長效）**
3. 用 LINE 掃 QR code **把 bot 加為好友**（沒加好友推播會失敗）
4. 取得你的 User ID：你的 User ID 在 channel 的「**Basic settings**」頁籤的「Your user ID」欄位（通常為 `U` + 32 碼小寫 hex，需綁定 Business ID；若未顯示，可改從 webhook 的 `events[].source.userId` 取得）。群組（`C` 開頭）/房間（`R` 開頭）ID 亦被接受；格式不符時 `notification_util.py` 只警告、仍會嘗試送出。
5. 在現有 `config.json` 加入下方同名字串欄位。僅沿用舊版 `config.py` 時使用以下 Python 語法。
   ```python
   LINE_CHANNEL_ACCESS_TOKEN = '你的長效 token'
   LINE_USER_ID = 'Uxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
   ```
   token 與 user ID 須同時設定（且都不是範本的 `YOUR_` 佔位符）才會啟用；未設定完整時 LINE 管道會自動略過（不影響其他管道）。

## 📧 Email 設定（Gmail）

1. Google 帳號開啟**兩步驟驗證**
2. 到 [Google 帳號 > 安全性 > 應用程式密碼](https://myaccount.google.com/apppasswords) 產生 **App Password**（16 碼，分 4 組顯示）
3. 在現有 `config.json` 加入下方同名字串欄位。僅沿用舊版 `config.py` 時使用以下 Python 語法。
   ```python
   GMAIL_USER = 'you@gmail.com'
   GMAIL_PASSWORD = 'xxxx xxxx xxxx xxxx'   # App Password，不是帳號密碼
   TO_EMAIL = 'receiver@example.com'
   ```
   `GMAIL_USER`、`GMAIL_PASSWORD`、`TO_EMAIL` 三者缺一即視為未設定；佔位符判定：`GMAIL_USER`／`GMAIL_PASSWORD` 任一仍為範本的 `YOUR_` 開頭，即視為未設定而略過 Email 管道；`TO_EMAIL` 的 `RECEIVER_` 佔位符逐地址略過——混合清單只警告數量並送往真實地址，僅當每個地址皆為佔位符（含舊單一 `RECEIVER_EMAIL@gmail.com`）時才視為未設定，無任何可解析地址（如 `,`）則發送時為 `failed`。`TO_EMAIL` 支援多收件人（逗號分隔、可含顯示名稱；精確比對去重保序），實際信封與逐地址語意見「通知與告警路徑」。

## 🤖 Telegram 設定（選配）

### 1. 建立 bot
1. Telegram 搜尋 **@BotFather** → 開始對話 → 傳 `/newbot`
2. 輸入 bot 顯示名稱（可中文）與 username（必須全域唯一且以 `bot` 結尾）
3. BotFather 回覆的 token 就是 `TELEGRAM_BOT_TOKEN`（等同密碼，勿外洩）

### 2. 取得 chat_id（Python 流程，唯一權威路徑）

**私聊（最常用）**：先私聊你的 bot 並按 `/start`（bot 不能主動先發訊給你）。

本步驟使用單一 Python 流程：以 `getpass` 在同程序內互動輸入 token（不回顯、不進子程序 argv、不入 history），依序呼叫 `getWebhookInfo`（只印已設定／未設定，絕不印 webhook URL 原文）→ 已設定時僅在輸入 `yes` 後才 `deleteWebhook`（拒刪時回傳 2 且不呼叫 `getUpdates`，不再繼續查詢）→ `getUpdates`（只印去重後的 `chat.id` 清單，不印整包更新）→ 可選 `sendMessage`（輸入 `chat_id` 且再次輸入 `yes` 才送出測試訊息）。所有請求 `timeout=10`、不重試；成功只印 `chat.id`；失敗只印 status／error_code 與已脫敏 description（先剔控制字元再 replace 並截斷 200 字，`.replace(token, "***")`），網路例外只取 status_code 並印固定字串「網路或連線錯誤」，絕不印例外字串（常含 token URL）、不開 tracing、不印 traceback。token 空值不發請求回傳 2；無法不回顯讀取回傳 2、未發請求；拒刪 webhook 回傳 2 且不呼叫 `getUpdates`；Ctrl-C／EOF（含各確認處）取消回傳 130；API 失敗回傳 1；`getWebhookInfo` 回應非 dict 或 `url` 缺鍵／非字串、`deleteWebhook` 回應非 `True` 均回傳 1 且不繼續查詢；`chat_id` 格式錯誤回傳 2；`finally` 中清空解綁 token 僅為最佳努力，真正保證是短命行程結束後釋放。只提取 `message`／`channel_post`／`edited_message`／`my_chat_member` 的 `chat.id`，且只收 `int`。

執行方式（重要）：**不要**用 `python3 -` heredoc 直接執行下方程式，否則後續 `input()` 會讀到 EOF。請將程式存為暫存 `.py` 檔（內容不含 token），在真實終端機執行該檔，用畢刪除該暫存檔；Unix 可用 `cat > 暫存檔 <<'PY' ... PY` heredoc 把程式寫入暫存檔後再執行該檔（heredoc 只用於寫檔，不要直接餵給 `python3 -`）。

邊界註記：請在真實本機終端機（Terminal／WSL／VS Code 整合終端皆可）執行，不要在 IDE Debug 主控台／Jupyter／CI／stdin 重導環境執行；程式會自動停止於無法不回顯讀取的情況（出現 `GetPassWarning` 時以安全訊息中止、回傳 2、未發請求，不再僅仰賴使用者看到警告後 Ctrl-C），仍請改用真實終端機，不要輸入 token。Windows 原生 stdin 重導時 `getpass` 會 fallback 回顯，請以主控台執行暫存檔或優先 WSL。

<!-- telegram-flow:start -->
```python
import getpass
import sys
import warnings

import requests


class _ApiError(Exception):
    pass


def _call(token, method, payload=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        resp = requests.post(url, json=payload, timeout=10)
    except requests.RequestException as exc:
        status = None
        response = getattr(exc, "response", None)
        if response is not None:
            status = getattr(response, "status_code", None)
            if isinstance(status, bool) or not isinstance(status, int):
                status = None
        if status is not None:
            print(f"API 請求失敗（status={status}）：網路或連線錯誤")
        else:
            print("API 請求失敗：網路或連線錯誤")
        raise _ApiError("api request failed") from None
    try:
        data = resp.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    status_code = getattr(resp, "status_code", None)
    if status_code != 200 or not data.get("ok"):
        status = data.get("error_code", status_code)
        if isinstance(status, bool) or not isinstance(status, int):
            status = None
        desc = data.get("description", "") or ""
        if not isinstance(desc, str):
            desc = str(desc)
        desc = "".join(
            ch
            for ch in desc
            if ord(ch) >= 32
            and not (127 <= ord(ch) <= 159)
            and ord(ch) not in (0x2028, 0x2029)
        )
        desc = desc.replace(token, "***")[:200]
        if status is not None:
            print(f"API 請求失敗（status={status}）：{desc}")
        else:
            print(f"API 請求失敗：{desc}")
        raise _ApiError("api request failed") from None
    return data.get("result")


def main():
    token = ""
    try:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Telegram bot token: ").strip()
        except getpass.GetPassWarning:
            print(
                "無法在不回顯的情況下讀取 token，已中止且未發出請求。請改用真實終端機執行。",
                file=sys.stderr,
            )
            return 2
        if not token:
            print("token 為空，未發出請求")
            return 2
        try:
            webhook_info = _call(token, "getWebhookInfo", {})
            if type(webhook_info) is not dict or type(
                webhook_info.get("url")
            ) is not str:
                print("webhook：回應格式異常，已停止", file=sys.stderr)
                return 1
            webhook_url = webhook_info["url"]
            if webhook_url:
                print("webhook：已設定")
                answer = input(
                    "刪除 webhook 會中斷既有 webhook 整合；確認不需保留請輸入 yes，其他輸入中止："
                )
                if answer.strip() == "yes":
                    delete_result = _call(token, "deleteWebhook", {})
                    if delete_result is not True:
                        print(
                            "webhook：刪除未確認成功，已停止",
                            file=sys.stderr,
                        )
                        return 1
                    print("webhook：已刪除")
                else:
                    print(
                        "webhook：已略過刪除，未繼續查詢。webhook 啟用期間無法使用 getUpdates。如已知 chat_id 可自行填入目前使用的設定檔，否則確認不再需要 webhook 後重跑並輸入 yes。",
                        file=sys.stderr,
                    )
                    return 2
            else:
                print("webhook：未設定")
            updates = _call(token, "getUpdates", {})
            chat_ids = []
            seen = set()
            if isinstance(updates, list):
                for update in updates:
                    if not isinstance(update, dict):
                        continue
                    for key in (
                        "message",
                        "channel_post",
                        "edited_message",
                        "my_chat_member",
                    ):
                        payload = update.get(key)
                        if not isinstance(payload, dict):
                            continue
                        chat = payload.get("chat")
                        if not isinstance(chat, dict):
                            continue
                        chat_id = chat.get("id")
                        if isinstance(chat_id, bool) or not isinstance(chat_id, int):
                            continue
                        if chat_id not in seen:
                            seen.add(chat_id)
                            chat_ids.append(chat_id)
            print(
                "chat_id 清單："
                + (", ".join(str(c) for c in chat_ids) if chat_ids else "（無）")
            )
            chat_id_text = input("測試訊息用的 chat_id（直接 Enter 跳過）：").strip()
            if chat_id_text:
                digits = (
                    chat_id_text[1:] if chat_id_text.startswith("-") else chat_id_text
                )
                if not digits or any(c < "0" or c > "9" for c in digits):
                    print("chat_id 格式錯誤")
                    return 2
                try:
                    chat_id_value = int(chat_id_text)
                except ValueError:
                    print("chat_id 格式錯誤")
                    return 2
                confirm = input("輸入 yes 才送出測試訊息，其他輸入跳過：")
                if confirm.strip() == "yes":
                    _call(
                        token,
                        "sendMessage",
                        {"chat_id": chat_id_value, "text": "機票爬蟲測試訊息"},
                    )
                    print("測試訊息：已送達")
                else:
                    print("測試訊息：已略過")
        except _ApiError:
            return 1
        return 0
    except (EOFError, KeyboardInterrupt):
        print("已取消")
        return 130
    finally:
        token = ""  # 最佳努力清空；真正保證是短命行程結束釋放


if __name__ == "__main__":
    sys.exit(main())
```
<!-- telegram-flow:end -->

私聊 `chat.id` 為正整數（如 `123456789`）。

**群組／超級群組／頻道**：把 bot 加入群組後，群組內任一成員傳一則訊息，再執行同一 Python 流程查詢 `getUpdates`；普通群組 `chat.id` 為負整數（如 `-412345678`），**超級群組／頻道** 以 `-100` 開頭（如 `-1001234567890`）。

**webhook 啟用中（拒刪時）**：
- 拒刪時流程直接結束（rc=2）、不呼叫 `getUpdates`，也不以空回應判斷 `chat_id`。`getUpdates` 與 webhook 互斥，webhook 啟用期間無法使用 `getUpdates`。處理：刪除 webhook 後重跑、停用 webhook 後重跑，或已知 `chat_id` 時自行填入 `config.py`。

**getUpdates 空陣列（webhook 未設定或已刪除後）常見原因**：
- 未 `/start`：私聊尚未按 `/start`（bot 不能主動先發訊）。
- 群組 privacy mode：群組開啟 privacy mode 時，一般訊息預設不交付給 bot；傳 `/` 開頭命令可觸發交付，或由管理者關閉 privacy mode 後再試。
- 頻道貼文未必出現在 `getUpdates`：不要以此判斷 `chat_id`。

> ⚠️ `deleteWebhook` 警告：刪除可能中斷既有 webhook 整合，僅在確認不需保留時輸入 `yes`，建議專用 bot；本流程未帶 `drop_pending_updates`。

> ⚠️ token 等同密碼，禁止貼到 issue／chat；若疑似洩漏，應向 @BotFather `/revoke` 輪換。

### 3. 設定 Telegram 通知

使用 JSON 時，在原本的 `config.json` 物件內加入 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID` 兩個字串欄位。保留既有航線和日期，確認權限為 0600。若已存在 JSON，修改 Python 設定不會生效。

僅在沿用舊版 `config.py` 時，先執行 `chmod 600 config.py`，再使用以下語法。
```python
TELEGRAM_BOT_TOKEN = '8123456789:AAH...'
TELEGRAM_CHAT_ID = '123456789'
```
token 須符合 `數字:secret` 形狀（如 `123456789:AAxxxx...`），`chat_id` 依用途分：私聊為正整數、普通群組為負整數（如 `-123456789`）、超級群組／頻道為 `-100` 開頭；此「格式不符時警告並略過」僅適用於 token 格式；`chat_id` 的形狀只是說明，未在本機驗證，`chat_id` 格式錯誤會透過 Telegram API 的錯誤回應呈現。

測試訊息已可在步驟 2 同一 Python 流程末段可選送出，不需再以環境變數／curl 重測。

### 較不建議的替代選項：curl／無痕（非主路徑）

僅在無法使用上方 Python 流程時考慮，且不如主路徑安全。curl 段落（限 bash/zsh）：先以 `printf 'Telegram bot token: ' >&2; read -rs TELEGRAM_BOT_TOKEN; echo` 互動靜默輸入（不回顯、不入 history，勿用字面 `export TELEGRAM_BOT_TOKEN=<token字面>` 或 inline `VAR=... curl`），再以守衛展開後以 `curl -s "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN:?未設定或空值，請先互動輸入 token}/getUpdates"` 查詢（未設定或空值會直接報錯，不會打到 `bot/getUpdates`）；完成後 `unset TELEGRAM_BOT_TOKEN`。殘餘風險：curl 展開後的 argv 含完整 token URL，執行期間同機其他使用者可由 ps/proc 讀到，多用戶主機請留意。

瀏覽器無痕替代：以無痕／私密視窗開啟 `https://api.telegram.org/bot<TOKEN>/getUpdates`。**一般視窗禁止**在網址列輸入含 token 的 URL（會進入歷史／自動完成且可能同步）。無痕視窗一般不會在關閉所有無痕視窗後保留本機造訪紀錄（依各瀏覽器實作），但勿存書籤、勿下載，並留意允許私密模式的擴充套件、受管理的裝置與網路連線仍可見本次造訪；誤用一般視窗時應輪換 token（向 @BotFather `/revoke`），不要以為清歷史即可——刪 history 僅移除本機清單，不保證同步／備份副本消失。

### 疑難排解
| 症狀 | 原因 | 解法 |
|---|---|---|
| 401 Unauthorized | token 錯誤或已撤銷 | @BotFather `/revoke` 重發 |
| 400 chat not found | chat_id 錯誤；或私聊未先 `/start`；或 bot 不在群組 | 完成上面步驟 2 |
| 403 bot was blocked | 你封鎖了 bot | 私聊 bot 傳 `/start` |
| 429 Too Many Requests | 發送太頻繁 | **提高** `SCHEDULE_INTERVAL_MINUTES`（加大間隔）後稍後重試；Telegram sendMessage 另有每聊天室頻率上限，減少發送頻率即可 |
| 連線逾時 | 網路 / 需代理 | 檢查網路，或設 `HTTPS_PROXY`（適用於 ezTravel／LINE／Telegram 的 HTTPS 請求；SMTP 為直接連線） |

> 安全性：`TELEGRAM_BOT_TOKEN` 等同密碼，長期儲存於本機的 `config.json` 或舊版 `config.py`，兩者皆已列入 `.gitignore`；查詢時可依步驟 2 暫時互動輸入、不落盤。洩漏立即向 @BotFather `/revoke`。

便宜票通知在每批送出前依本地日期重新過濾已過期的出發日，不將過期票價寫入去重狀態。同一批的各通知管道共用產生好的文字，若跨午夜，該批後續管道不會再次篩選。

直接 adapter 的通知 HTTP 錯誤預設 status-only，不記錄伺服器回應內文。
