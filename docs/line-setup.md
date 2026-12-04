# LINE 設定

這套系統用一個 LINE 官方帳號（Messaging API）通知你，並接收你按下的付款按鈕。這份文件給你本人看，也可以整份交給你的 AI，請它照著做。

完成後你會有：

- `~/.hermes/.env` 裡的 `LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_ALLOWED_USERS`、`LINE_PUBLIC_URL`
- 一個對外 HTTPS 網址，它的 `/line/webhook` 轉到這台 Mac 的 Hermes（預設 `127.0.0.1:8646`）
- 傳訊息給機器人，Hermes 會回覆

## 1. 建立 Messaging API channel

1. 用你的 LINE 帳號登入 [LINE Developers Console](https://developers.line.biz/console/)。
2. 建立一個 Provider（名字隨意，例如「我家」）。
3. 在 Provider 底下建立 **Messaging API** channel。新版流程會要你先到 LINE Official Account Manager 建立官方帳號，再回來啟用 Messaging API，照畫面做即可。
4. 記下兩個值，**不要貼到聊天室、截圖或 commit 進 git**：
   - **Basic settings → Channel secret**
   - **Messaging API → Channel access token (long-lived)**：按 Issue 產生
5. 用手機掃 Messaging API 頁上的 QR code，把機器人加為好友。

## 2. 設定 LINE 官方帳號的回應方式

在 LINE Official Account Manager 的「回應設定」：

- **Webhook：開啟**
- **自動回應訊息：關閉**，否則你每傳一則訊息都會先收到 LINE 的制式回覆
- **加入好友的歡迎訊息**：隨意

## 3. 寫入 Hermes 設定

最簡單的方式是執行 Hermes 自己的設定精靈：

```sh
hermes setup line
```

或直接編輯 `~/.hermes/.env`（權限應為 600）：

```sh
LINE_CHANNEL_ACCESS_TOKEN=...
LINE_CHANNEL_SECRET=...
LINE_PUBLIC_URL=https://line.你的網域
LINE_ALLOWED_USERS=U0123456789abcdef0123456789abcdef
LINE_SLOW_RESPONSE_THRESHOLD=0
```

- `LINE_ALLOWED_USERS`：只允許你自己。值是你的 LINE **user ID**（U 開頭、共 33 碼），不是你的 LINE ID。取得方式：
  - 你是這個 channel 的建立者時，Basic settings 頁最下方的 **Your user ID** 就是。
  - 或先暫時不設，傳一則訊息給機器人，再從 `~/.hermes/logs/gateway.log` 找到來源 user ID，設定後重啟。
- `LINE_SLOW_RESPONSE_THRESHOLD=0`：關掉「Still thinking／Get answer」卡片，原因見 [README](../README.md#建議設定關掉-line-的still-thinking卡片)。

## 4. 對外網址與 Webhook URL

LINE 的伺服器要能連到你的 Mac。請先照 [tunnel-setup.md](tunnel-setup.md) 建好 tunnel，讓 `https://line.你的網域` 轉到 `http://127.0.0.1:8646`。

接著回到 LINE Developers Console → Messaging API：

1. **Webhook URL** 填 `https://line.你的網域/line/webhook`
2. 按 **Verify**，應該顯示 Success。如果失敗，請確認 Hermes gateway 正在執行，且 tunnel 已連上。
3. 打開 **Use webhook**。

## 5. 重啟並測試

```sh
hermes gateway restart
```

用手機傳「你好」給機器人，應該會收到 Hermes 的回覆。收到之後，再執行一次 `python3 tools/setup.py`。

## 訊息額度

LINE 官方帳號的免費方案，每月可以發送的**推播（push）訊息**數量有限，例如台灣的輕用量方案是 200 則。回覆你剛傳的訊息（reply）不計入額度。這套系統每次查詢通常只發 1 則；有欠費要付款時，大約 4 到 6 則。

如果關掉了 Still thinking 卡片，回覆超過約 1 分鐘的訊息也會改用推播，同樣會計入額度。

## 安全提醒

- Channel secret 和 access token 等於這個機器人的鑰匙。外洩的話，請到 Console 重新產生（reissue），並更新 `.env`。
- 付款按鈕只接受 `policy.json` 裡 `line_user_id` 那個人按的，而且 Hermes 會先驗證 LINE 的簽章。即使別人把機器人加為好友，也無法核准付款。不過 `LINE_ALLOWED_USERS` 仍然要設定，才能避免陌生人和你的 AI 對話。
