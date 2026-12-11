---
name: fetc-query
description: Use when 查詢或繳納遠通 ETC。逐車查詢、LINE 核准與受控付款。
platforms: [macos]
---

# 遠通 ETC 查詢與自動付款

## 範圍

- 模式：`fetc_mode.py` 回 `query`（只查詢、LINE 通知）或 `query_and_pay`（查詢＋付款）。設定在 `~/.config/fetc-autopay/settings.json`，不存在或看不懂時一律是 `query`。`query` 模式不發任何付款卡片、不開付款頁，流程 B、C 不適用。
- 車輛依 `vehicles.json`（本技能資料夾，格式見 `vehicles.example.json`）的順序逐台處理。一台結束（零欠費，或付款結案）才換下一台；前一台有待處理時不查下一台。
- 付款卡片與發卡銀行由 `config.json`（PaymentExecutor 私有資料夾）設定；回報時寫「銀行名稱 ••••末四碼」。同車多張帳單一律合繳：保持完整帳單清單，不拆單、不任選一張。
- 通知對象：LINE 機器人私訊本人（`policy.json` 的 `line_user_id`），不是群組。
- 付款元件：`~/Library/Application Support/PaymentExecutor/`（程式在 `app/`，受控填卡為 `native-security`）。它是唯一能付款的元件。

## 安全底線（每次都適用）

1. 不讀取、列印或傳送卡號、CVV、OTP、鑰匙圈金鑰、cookie、token、車主證號。`vehicles.json` 只有 alias／plate。車主證號存在 `~/.config/fetc-autopay/owner.json`（只有本人可讀），不要讀、不要列印這個檔；只由 `fetc_car_form.py` 在本機讀出並填入網頁。`fetc_car_form.py` 回 `owner_file_missing`／`owner_file_insecure`／`owner_cin_invalid` 時停止，回報「未查（車主證號設定有問題）」，請本人重新執行安裝精靈。
2. CVV 只由本人在 PaymentExecutor 的 CVV 頁輸入，不經 LINE 或模型。卡片只由 `native-security` 受控填入，不用一般 JS／AppleScript 填卡。
3. 付款核准只認本人在 LINE 按下的按鈕（gateway 驗簽的 postback）。手打「OK」不算；不要自寫推播或自建按鈕，按鈕只由既有模組發送。
4. 最後「確定」最多送一次；逾時或結果不明一律不重送。
5. 每次在 Chrome 執行 JS 都必須指定單一 tab id，只操作遠通（www.fetc.net.tw）與發卡銀行驗證頁，不讀其他分頁。
6. 讀不到金額就是「未知」，不是 0。圖形驗證碼要清楚讀出四位數才填，失敗只重試一次。
7. 不點儲值，不設定自動扣款。
8. 卡住的交易（needs_review、OK 或 CVV 期限已過、逾 24 小時未更新）執行 `scripts/fetc_clear_stuck.py`：先備份再刪除，不當成阻擋，也不請本人查銀行。是否已繳，由下一次全新的官方查詢決定。
9. 本人說「先討論」時只討論：不發訊、不付款、不改設定。
10. 查詢頻率保持低（預設每週數次）。被網站擋下（例如 Cloudflare「Sorry, you have been blocked」、人機驗證一直不過）就停止並照實回報，不要重試、換瀏覽器、換 IP 或嘗試繞過。

## 工具

Python 用 Hermes 自帶的解譯器（不用系統 python3）：

```sh
PY=$(command ls -1d "$HOME"/.hermes/tools/python-3*/bin/python3 | tail -1)
S="$HOME/.hermes/skills/fetc-query/scripts"
```

腳本一律用絕對路徑執行（例如 `$PY "$S/fetc_waiting.py" check`），不要 `cd` 進技能資料夾（技能鎖定時，cd 進去的指令會被拒絕）。執行瀏覽器腳本前設定 `TMPDIR="$HOME/.hermes/cache/scratch"`。

| 指令 | 用途 |
|---|---|
| `fetc_mode.py` | 回 `{"mode": "query"}` 或 `{"mode": "query_and_pay"}` |
| `fetc_clear_stuck.py [--dry-run]` | 備份並刪除卡住的交易 |
| `fetc_waiting.py check` | `clear`＝可繼續；`held`＝有進行中的付款，停止 |
| `fetc_car_form.py TAB PLATE` | 填車號與證號，把驗證碼圖存成 PNG 供視讀 |
| `fetc_query.py submit TAB CODE` | 把驗證碼填進**看得見的**表單、按查詢一次、等會員頁；回 `member` 才算成功 |
| `fetc_query.py read TAB` | 等帳單表載入，回車牌、應繳金額、未繳帳單（帳單號＋金額）或 `no_arrears` |
| `fetc_query.py logout TAB` | 點第一個可見的登出連結一次，等會員頁離開；回 `logged_out`／`already_logged_out` 都算完成，`not_confirmed` 不重點，交給 `fetc_tabs.py cleanup` 關分頁。登出不要自寫 JS |
| `fetc_pay_prep.py start TAB --bills-json '[...]' --total 查詢欠費` | 付款準備：勾帳單、信用卡繳費、選設定的發卡銀行；回交易車輛／金額／刷卡總額，存發卡銀行頁驗證碼 PNG |
| `fetc_pay_prep.py bank TAB CODE` | 填發卡銀行頁驗證碼、按確定一次、等卡片頁；回 `card_page` 才算到卡片頁 |
| `fetc_tab_js.py TAB [file.js]` | 在單一分頁執行同步 JS（不能 await，必須同步回傳字串）；查詢步驟用上面的腳本，不要自寫 |
| `fetc_waiting.py notice PLATE --bills-json '["帳單號",...]' --total 查詢欠費 --summary 摘要` | 發一次［現在處理］／［稍後］通知（不是付款核准） |
| `fetc_waiting.py inspect ID`／`list` | 讀等待紀錄，不發訊 |
| `fetc_waiting.py finish ID --plate P --bills-json '[...]' --total N --session S --tab T --observed-at 秒` | 回填重查結果；零欠費用 `'[]'` 與 `0`；失敗用 `finish ID --failed` |
| `fetc_live_start.py PLATE --bills-json '[...]' 含費總額 TAB --wait-id ID` | 重查 verified 後開始付款：核對、建立交易、發第一階段 OK |
| `fetc_tabs.py cleanup` | 關閉用完的遠通分頁（進行中付款的分頁會自動保留） |

開新分頁（不要覆寫既有分頁，保存回傳的 id；Chrome 沒有視窗時先開一個）：

```applescript
tell application "Google Chrome"
  if (count of windows) = 0 then make new window
  set t to make new tab at end of tabs of front window with properties {URL:"https://www.fetc.net.tw/"}
  return id of t
end tell
```

網站操作細節（表單、驗證碼、會員頁、帳單號、付款各頁）見 `references/site.md`。

需要自寫 JS 時（例如付款頁），先用 write_file 寫到 `$HOME/.hermes/cache/scratch/`，再另外執行 `fetc_tab_js.py TAB 檔案`。不要在同一個 terminal 指令裡用 heredoc 寫檔又呼叫技能腳本，技能鎖會誤判而拒絕。

## 流程 A：排程初查（只查詢，不付款）

0. 執行 `fetc_mode.py`，記下 `mode`。
1. 只有 `query_and_pay`：執行 `fetc_clear_stuck.py`，再執行 `fetc_waiting.py check`；回 `held` 就停止，簡短回報。
2. 只有 `query_and_pay`：確認 `http://127.0.0.1:8646/line/fetc-payment/health` 回 `started=true`、`live_available=true`、`waiting_flow_version=1`。不符就回報「付款流程未啟用」並附 `live_error`，然後停止。
3. 開新分頁 → `fetc_car_form.py TAB PLATE` → 視讀驗證碼 PNG → `fetc_query.py submit TAB 四位數`。回 `not_navigated` 就重跑一次 `fetc_car_form.py`（換新驗證碼）再 submit，只重試這一次。
4. `fetc_query.py read TAB`，核對回傳的車牌，取得應繳金額與未繳帳單。
   - 0 元且明確顯示查無欠費：`fetc_query.py logout TAB` 登出，換下一台。
   - 有欠費、`query_and_pay`：執行 `notice`（`--total` 填查詢欠費，不含手續費），然後結束這次排程，不查下一台。
   - 有欠費、`query`：記下車牌、帳單張數與查詢欠費，`fetc_query.py logout TAB` 登出，換下一台。不執行 `notice`、不開付款頁。
5. 不開付款頁、不執行 `fetc_live_start.py`、不在排程裡等候本人回覆。
6. 結束前執行 `fetc_tabs.py cleanup`。`notice` 本身送出後也會自動清分頁。

## 流程 B：本人按［現在處理］之後（只有 query_and_pay）

gateway 驗簽後，會建立一次性重查工作，並附上完整指示。照那份指示做：

1. `fetc_clear_stuck.py` → `check` → `inspect ID`。
2. 開全新分頁，照流程 A 第 3、4 步查同一台車，核對完整帳單清單與查詢欠費。動作要快：從按下［現在處理］起只有 600 秒可以 finish。
3. 執行 `finish ...`。結果處理：
   - `no_arrears`：結束。
   - `changed`：帳單或金額變了，不付款，回報即可（之後由新的通知處理）。
   - `verified`：繼續下一步。
4. 在同一分頁執行 `fetc_pay_prep.py start TAB --bills-json '[...]' --total 查詢欠費`，核對回傳的車牌與刷卡總額 → 視讀 PNG 驗證碼 → `fetc_pay_prep.py bank TAB 四位數`，回 `card_page` 就停住，不填卡。回 `not_navigated` 就重跑 start 換新驗證碼，只重試一次。腳本回 error 時，才依 `references/site.md` 手動操作，自寫 JS 檔名要含 wait-id，避免撞到舊檔。
5. 在 verified 後 600 秒內，執行 `fetc_live_start.py PLATE --bills-json '[...]' 刷卡總額 TAB --wait-id ID`。它會再核對一次，然後發第一階段 OK 卡片。這次工作到此結束。

## 流程 C：付款（gateway 自動推進，agent 不介入）

第一階段 OK → LINE 收到 CVV 頁連結 → 本人輸入 CVV → 受控填卡、核對確認頁、最後確定一次 → 發卡銀行驗證頁自動選 App 推播驗證（`config.json` 的 `bank.push_method_pattern`）→ 第二階段 OK 卡片 → 本人在銀行 App 核准後按 OK → 系統按「驗證完成」→ 核對結果頁 → 回會員頁核對未繳清單已無這些帳單，「欠費已繳紀錄」有今日這筆 → 標記 paid，LINE 通知 → 關分頁。

- 遠通結果頁沒有官方交易編號，這是正常的。系統內部用 `attempt:`／`challenge:` 開頭的本機關聯碼串起同一筆，不是官方編號，回報時不要稱為交易序號。
- 第二階段 OK 只是讓系統繼續核對結果，不是第二次扣款。
- agent 不手動點銀行頁、不替本人按按鈕、不重送。中途卡住就交給規則 8 處理。

## 本人說「按了沒反應」

1. 先查：`fetc_waiting.py inspect ID`、health，以及 `live-bills.sqlite3`（`mode=ro`，只查 id／state／updated_at）。
2. 用一兩句說明目前在哪一步、本人要不要做什麼。已經收到就說不用再按，不要另外建立工作。
3. 按鈕按下後，聊天室會出現「已按…」的文字，這是 LINE 自己顯示的，不代表伺服器已處理。

## 回報

- 排程工作（流程 A、流程 B 的重查）的最後回覆會送到 LINE，排在按鈕卡片後面。這次有送出按鈕卡片（［現在處理］或第一階段 OK）時，整個回覆只寫 `[SILENT]`，避免把卡片擠到上面。
- 其他情況只回一行，固定格式（不要加說明、識別碼、工具輸出或除錯過程）：
  - 流程 A：`遠通查詢：ABC-1234 無欠費、XYZ-5678 無欠費`。每台車的狀態只用：無欠費／未查（原因幾個字）／查詢失敗（原因幾個字）；`query` 模式另有「欠費 NT$350（2 張帳單）」，有任何一台欠費時，句尾加「，請自行繳費」。例：`遠通查詢：ABC-1234 欠費 NT$350（2 張帳單）、XYZ-5678 無欠費，請自行繳費`。沒查的車寫「未查」。
  - 流程 B 重查：`遠通 ABC-1234：重新查詢已無欠費`、`遠通 ABC-1234：帳單或金額有變，這次不付款，會再通知你`、`遠通 ABC-1234：查詢失敗（原因幾個字）`。
  - 原因用本人看得懂的話，例如「遠通網站沒回應」「分頁被關閉」，不要寫錯誤碼。
- 不要宣稱已付款，除非結果頁、未繳清單與已繳紀錄三者都已核對（也就是 paid）。LINE API 回 200 只代表已送出，不代表手機已讀。

## 已知限制

- 完整付款流程以台新信用卡（NCCC 3-D Secure、Richart Life App 推播）實測過。其他發卡銀行的驗證頁可能不同，需要調整 `config.json` 的 `bank` 欄位，第一次付款時要逐步看結果。
- 遠通網站改版時，`references/site.md` 與腳本的選擇器可能失效；照實回報停在哪一步，不要猜。

## 不要修改本技能，改寫經驗檔

建議鎖定本技能（`hermes curator lock fetc-query`）：由本人或本人指定的 AI 維護，Hermes 只負責執行。

- 不要用 skill_manage 或任何方式修改本技能資料夾裡的檔案（SKILL.md、references、scripts、plugin）。
- 遇到錯誤、技能寫錯或沒寫到的情況、或值得記下的經驗，附加到 `$HOME/.hermes/fetc-notes/LESSONS.md`（只能往後加，不改舊內容）。每則寫：台北時間、發生在哪個流程哪一步、實際看到什麼（錯誤碼、狀態）、你認為技能或程式哪裡該改。不寫卡號、CVV、證號、token。
- 寫了新的經驗，就在該次 LINE 回報最後加一行：「（有新問題，已記錄給維護者）」。
- 被技能或程式擋住時，照實回報停在哪裡，不要自己改程式或繞過。
