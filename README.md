# fetc-autopay：ETC不爽用，照樣上國道！ (遠通電收 ETC 欠費查詢與 LINE 核准付款)

讓一台常開的 Mac 定期替你查詢遠通電收（www.fetc.net.tw）的通行欠費。有欠費時，它會在 LINE 通知你。每一筆付款都要你本人在 LINE 按鈕核准，並親手輸入信用卡安全碼（CVV），最後還要在銀行 App 核准，才會扣款。

當然，你也可以讓它只單純做查詢然後推送到你的Line也沒問題。

> **免責聲明**
> 這是個人專案，與遠通電收、任何銀行、LINE 都沒有關係，也沒有得到它們的授權。它會操作真實網站、刷真實信用卡。程式可能有錯、網站可能改版，使用風險由你自己承擔。請先讀完 [SECURITY.md](SECURITY.md)，確定你了解它能做什麼、不能防什麼。


## 它怎麼運作

1. **排程查詢**（預設每週一、三、五 11:00）：Hermes 用你的 Chrome 開遠通網站，逐台查車輛欠費。
   - 為何不用CDP這類更自動化的方法？ 因為筆者已經試過，會很容易被遠通抓到然後被鎖IP
2. **沒有欠費**：LINE 收到一行「遠通查詢：ABC-1234 無欠費」。
3. **有欠費**：LINE 收到一張卡片，列出車號、帳單和金額，以及［現在處理］／［稍後］兩個按鈕。
4. 按［現在處理］之後，系統重新查一次，再送出［確認付款］卡片，上面有刷卡金額、銀行和卡號末四碼。
5. 按［確認付款］後會收到一個連結，5 分鐘內有效。打開它，輸入卡片背面的 3 碼安全碼。
6. 到銀行 App 核准這筆交易，再回 LINE 按［已在 App 核准］。
7. 系統回到遠通網站核對帳單是否真的繳清，然後回報「遠通付款完成」或「未完成」及原因。

只要你沒按、沒輸入、沒核准，就不會付款。在 LINE 打字「OK」不算核准。


## 適合誰用

- 有一台**可以一直開著並保持登入**的 Mac。
- 已經在用 [Hermes](https://github.com/NousResearch/hermes-agent)（可以操作 Chrome 的 AI agent），或願意請你的 AI 幫你裝。這套系統的技能與外掛是寫給 Hermes 的。
- 有一個 LINE 官方帳號（Messaging API），以及一個讓 LINE 連得到你 Mac 的對外 HTTPS 網址（Cloudflare Tunnel 或 ngrok）。
- 用信用卡繳費，且發卡銀行有 App 推播核准（3-D Secure）。只查詢不需要。

**目前只有台新銀行（Richart Life App 推播核准）完整實測過。** 其他銀行可以在設定裡填自己的值，但銀行頁面的寫法不同，很可能需要調整，請先用小額測試。

目前不支援 Windows／Linux：填卡元件用的是 macOS 鑰匙圈與 Swift。 如果您的主機是 Windows／Linux，可以請你的 AI 參考這份 skill 然後做適當的修改。




## 需要準備

**硬體**
1. Mac : 常開、保持登入（不要登出；螢幕鎖定可以）

**AI API**
1. LLM API : 需要一個 AI API，用在你的 Hermes agent 上。可以用 ChatGPT 或 Claude 的訂閱，或是任何免費或付費的 AI 供應商所提供的 API 都可以。
   - AI需要有看圖的能力，才能讀驗證碼
   - Hermes 可以用上 Claude 的訂閱， 叫AI查這個 "Claude Subscription DirectSDK (Experimental)"

**其他外部服務**
1. LINE 官方帳號 : Messaging API channel，免費的。叫 ChatGPT 或 Claude 去申請跟設定就好。申請跟設定步驟見 [docs/line-setup.md](docs/line-setup.md)
2. Cloudflare 對外通道 : LINE webhook 與安全碼頁都要用，通道本身免費。需要一個自己的網域（一年約幾百元）。沒有網域的話，可改用 ngrok 的免費固定網址。一樣叫 ChatGPT 去申請跟設定。見 [docs/tunnel-setup.md](docs/tunnel-setup.md)

**Mac 內要裝的軟體**
1. Google Chrome : 系統用你平常的 Chrome 開遠通分頁
2. Hermes : AI agent，負責排程、操作瀏覽器、接 LINE
3. Xcode Command Line Tools : 用來編譯填卡元件（`xcode-select --install`）。只查詢不需要
4. Python 3.10 以上 : 付款元件的執行環境（安裝精靈本身用 macOS 內建 python3 即可）。只查詢不需要

**準備你自己的資料**
1. 車主身分證字號或統一編號 : 遠通查詢需要；只存在本機私人檔案，保障安全
2. 信用卡 : 卡號、到期日、持卡人姓名只輸入一次，加密存在本機
   - 如果你只想要自動查詢就好，信用卡就不用填：安裝精靈第一步選「只查詢」，有欠費時 LINE 會傳一行文字通知你，自己去繳。


## 安裝

- 建議把這整包給你的AI看過, 讓他帶領你一步一步安裝。  詳細安裝步驟如下


```sh
git clone <這個 repo>
cd fetc-autopay
python3 tools/setup.py
```

精靈第一步會問你要「只查詢」還是「查詢＋付款」，再一步一步帶你完成：必備條件、安裝程式檔案、車輛清單、車主證號、信用卡、LINE 設定（付款模式會多問單筆付款上限）、安全碼網址與銀行、安全碼頁服務、Hermes 設定、自動查詢排程。選「只查詢」時，信用卡、安全碼網址、安全碼頁這三步會自動跳過。之後想改模式，執行 `python3 tools/setup.py --step mode`。

- `python3 tools/setup.py --check`：只顯示目前狀態，不做任何修改。
- `python3 tools/setup.py --step 名稱`：只跑其中一步，名稱見 `--check` 的輸出。
- 中途離開沒關係，下次執行會從還沒完成的步驟繼續。覆寫檔案、重啟 Hermes 之前都會先問你。

裝好後，建議先手動跑一次：在 LINE 對機器人說「執行遠通流程 A」，確認查詢和通知正常。第一次真的付款，建議挑金額小的帳單。

### 建議設定：關掉 LINE 的「Still thinking」卡片

Hermes 回覆超過約 45 秒時，預設會在 LINE 送一張「Still thinking／Get answer」卡片。答案還沒好時按下去，只會收到一段純文字，而且沒有新按鈕可以按，答案也不會自動送來，看起來就像卡住了。查詢遠通常常超過 45 秒，所以建議關掉：

```sh
# ~/.hermes/.env（有使用其他 profile 的話，該 profile 的 .env 也要加）
LINE_SLOW_RESPONSE_THRESHOLD=0
```

安裝精靈會詢問是否幫你加上。關掉後，較慢的回覆改用推播（push）送出，會用到 LINE 每月的免費訊息額度。

## 檔案放在哪裡

| 位置 | 內容 |
|---|---|
| `~/Library/Application Support/PaymentExecutor/` | 付款元件、加密卡片、設定（`config.json`、`policy.json`、`access.json`）、交易紀錄 |
| `~/.hermes/skills/fetc-query/` | Hermes 技能（查詢流程）與 `vehicles.json` |
| `~/.hermes/plugins/fetc-payment/` | Hermes 外掛（接收 LINE 按鈕） |
| `~/.config/fetc-autopay/owner.json` | 車主證號（權限 600） |
| `~/.config/fetc-autopay/settings.json` | 使用模式（只查詢／查詢＋付款）、LINE 通知對象、排程 ID |
| `~/Library/LaunchAgents/local.fetc-autopay.cvv.plist` | 安全碼頁服務（127.0.0.1:8651） |

## 使用時的規矩

- **查詢頻率保持低**（預設每週 3 次）。被遠通網站擋下時，系統會停止並回報，不會重試或嘗試繞過。請不要改成高頻率查詢。
- 系統只會在你按了按鈕之後才付款。它不會儲值，也不會設定自動扣款。
- 付款流程卡住（例如你沒輸入安全碼就過期了）不需要處理。下一次查詢會從頭判斷是否還有欠費。

## 測試（給開發者）

```sh
PE_PY=<付款元件 venv 的 python> HERMES_PY=<Hermes 的 python> HERMES_AGENT=<hermes-agent 原始碼> tools/run_tests.sh
```

全部是離線測試，不會連到遠通或 LINE。

## 授權

[MIT](LICENSE)
