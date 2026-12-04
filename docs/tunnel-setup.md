# 對外 HTTPS 網址（tunnel）設定

這台 Mac 上有兩個服務需要讓外面連得到：

| 用途 | 本機位址 | 誰會連 | 建議網址 |
|---|---|---|---|
| LINE webhook（Hermes） | `http://127.0.0.1:8646` | LINE 的伺服器 | `https://line.你的網域` |
| 安全碼（CVV）輸入頁 | `http://127.0.0.1:8651` | 你手機上的瀏覽器 | `https://pay.你的網域` |

兩個服務都只監聽 127.0.0.1，不需要開路由器的 port，也不需要固定 IP。tunnel 程式會從 Mac 主動連出去，再把外面的請求轉進來。

建議兩個用途共用**同一個 tunnel**，只是用不同的子網域（或不同路徑）區分。

安全碼頁的網址會寫進 `config.json` 的 `cvv_origin`（例如 `https://pay.example.com`，不含路徑和結尾斜線）。安全碼頁會檢查請求的 Host，所以實際使用的網址必須和這個設定完全一致。

## 方案一：Cloudflare Tunnel（推薦）

需要一個交給 Cloudflare 管理 DNS 的網域。

1. 安裝：`brew install cloudflared`
2. 登入並建立 tunnel：
   ```sh
   cloudflared tunnel login
   cloudflared tunnel create home-mac
   ```
3. 建立 `~/.cloudflared/config.yml`：
   ```yaml
   tunnel: home-mac
   credentials-file: /Users/你的帳號/.cloudflared/<tunnel-id>.json
   ingress:
     - hostname: line.你的網域
       service: http://127.0.0.1:8646
     - hostname: pay.你的網域
       service: http://127.0.0.1:8651
     - service: http_status:404
   ```
4. 建立 DNS 記錄：
   ```sh
   cloudflared tunnel route dns home-mac line.你的網域
   cloudflared tunnel route dns home-mac pay.你的網域
   ```
5. 設成開機自動執行：`sudo cloudflared service install`，或用你習慣的 LaunchAgent。

也可以在 Cloudflare Zero Trust 網頁介面建立 tunnel，在 Public Hostnames 加上同樣的兩筆設定。

### ⚠️ 不要替安全碼網址開 Cloudflare Access

**不要**在 `pay.你的網域` 上設定 Cloudflare Access，也不要在 Public Hostname 勾選「Protect with Access」。

原因是 LINE 裡的連結會在 LINE 的內建瀏覽器打開。Access 的登入頁（Email 驗證碼、Google 登入等）在那裡常常無法完成，你會在 5 分鐘期限內卡在登入頁，付款就失敗了。

安全碼頁本身的保護方式如下：

- 每筆付款產生一次性的隨機連結（128 位元），**5 分鐘後失效**，送出一次後就不能再用。
- 頁面只接受 3 到 4 位數字，送出時會檢查 Origin，而且只有正在等待安全碼的交易才會接受。
- 光有安全碼無法付款：卡號在 Mac 本機的加密保管庫裡，而且你還要在銀行 App 核准。

LINE 的 webhook（`line.你的網域`）同樣不能開 Access，因為 LINE 的伺服器無法登入。它靠 LINE 的簽章驗證保護。

Cloudflare 的 WAF、Bot Fight Mode 等防護，也可能擋掉 LINE 的 webhook 請求。如果 LINE Console 的 Verify 失敗，請檢查 Cloudflare 的 Security Events。

## 方案二：ngrok

適合沒有自己網域的人。免費方案有一個固定網域（例如 `xxxx.ngrok-free.app`）。

**作者沒有實測 ngrok**，以下是設定方向，請以 ngrok 官方文件為準：

- **兩個網域（付費方案）**：在 `ngrok.yml` 開兩個 endpoint，分別轉 8646 與 8651。`cvv_origin` 填安全碼那個網域。
- **只有一個網域**：用 ngrok 的 Traffic Policy 依路徑分流：
  - `/line/` 開頭 → `127.0.0.1:8646`
  - `/live/cvv/` 開頭 → `127.0.0.1:8651`

  這時 `LINE_PUBLIC_URL` 與 `cvv_origin` 是同一個網域。
- 免費方案的網址在瀏覽器打開時，可能先出現 ngrok 的警告頁。請先用手機的 LINE 打開一次測試連結，確認能直接看到安全碼頁。

## 確認方式

```sh
# LINE webhook（Hermes 正在執行時）
curl -s https://line.你的網域/line/webhook/health

# 安全碼頁（安全碼服務正在執行時，應顯示「PaymentExecutor」頁）
curl -s https://pay.你的網域/ | head
```

設定好之後，執行 `python3 tools/setup.py --step cvv_service` 確認。
