# 遠通網站操作細節

這裡記的是實際觀察過的頁面結構，每次操作時仍要重新確認。網址從頭到尾都是 `https://www.fetc.net.tw/Member`（可能帶 query string），**不能用網址判斷現在在哪一步**，要看頁面上可見的步驟標題和內容。

## Chrome／AppleScript 眉角

- Chrome 的 AppleScript `execute javascript` 跑在隔離環境：頁面的 `$`、`grecaptcha`、`recaptchaLoginSubmit` 都看不到（不是頁面壞掉）。DOM 可以正常讀寫；對站方按鈕呼叫 `element.click()`，站方會自己處理 reCAPTCHA 並送出。
- JS 必須同步回傳字串，因為 AppleScript 不會 await。長 JS 用 `fetc_tab_js.py`（內部以 base64 傳遞，避免中文編碼問題）。base64 不是加密，不可用來包裝秘密。
- 在 Python 裡組 AppleScript 時，`&` 不能折到下一個字串片段，否則會出現語法錯誤。
- 找不到 tab 時，先確認 Chrome 是不是同一個實例，不要猜舊 id，也不要反覆新開瀏覽器。
- JS 逾時，先檢查是不是有 alert 擋住。人機驗證頁不算查詢成功，需要本人處理就暫停。

## 首頁查詢

- **一律用 `fetc_query.py submit`／`read`**。首頁有一份 ID 完全相同的隱藏表單，`document.querySelector('#carLogin_validateCode')` 會抓到隱藏的那個，驗證碼填錯地方，查詢就停在首頁不跳轉（實際發生過）。
- 可見的車號表單曾為 `form#sForm3`，欄位有 `carLogin_cln`（車號）、`carLogin_cin`（證號）、`carLogin_validateCode`。頁面上還有 ID 重複的隱藏表單，要用「可見」來定位。
- 驗證碼圖是 `img.vcodeImage`（來源 `/Common/Vcode/<timestamp>`）。`fetc_car_form.py` 會把它存成 PNG；讀不清楚就裁切放大重讀，不要猜。
- 查詢按鈕可能不在表單裡：從 `document.querySelectorAll('a[onclick]')` 找可見、而且 handler 是 `recaptchaLoginSubmit('sForm3', 'car_login')` 的那一個，只點一次。
- 送出後的跳轉是非同步的，暫時還停在首頁不代表失敗。有上限地輪詢等會員頁出現，不要重按。

## 會員頁

- 頁首有車牌和應繳通行費。「欠費未繳」頁籤列出通行日期、里程、費用、狀態，或顯示「查無近期通行欠費」。
- 穩定的帳單號取自帳單列的 `data-billnumber`，金額對照 `data-fee` 和可見的儲存格。`input[name=billNumberchk].value` 可能只是 `on`，`data-txbatchid` 也不是帳單號，兩者都不能拿來用。
- 「欠費已繳紀錄」頁籤列出繳費日期、金額、帳單號、方式。切換頁籤時表格會重建，要重新定位 DOM。
- 「餘額紀錄：一年內無使用紀錄」和「近 12 個月錯失優惠」都不是欠費資訊。
- 登出連結是 `/Index/Logout`，頁面上有兩個，點第一個可見的（已由 `fetc_query.py logout TAB` 處理）。

## 付款各頁（流程 B 第 4 步，與受控填卡）

1. **勾選帳單**：全選是 `input#owe_select_all_a`，各列是 `input[name=billNumberchk]`。只在還沒勾的時候點，點完另外讀回 checked。核對「選取金額」和按鈕上的「繳費管道(N)」筆數。
2. **繳費方式**：「信用卡繳費」是 `a#_creditcard`。它的 innerText 是空的，文字在父容器裡。
3. **發卡銀行＋驗證碼頁**（`form#rechargeform`）：銀行選單是 `select#creditCardBankdroplist`，選項文字與代碼由 `config.json` 的 `bank.option_pattern`／`bank.code` 決定（台新是 `812`），每次都要重讀選項。驗證碼欄位是 `input#validateCode`，圖的來源和首頁一樣。按確定前先讀「交易車輛／交易金額／刷卡總額」。按鈕是 `a#submitbtn`。
4. **卡片頁**：卡號四格 `tempcardNo`、`expireMonth`／`expireYear`、CVV 欄 `#checkCode`。**這一頁只由 native-security 填寫**，agent 停在這裡，不讀也不填。
5. **交易確認頁**（`form#confirmform`）：可見欄位有交易車輛、交易日期、卡號遮罩（例如 `4111-11**-****-1234`，含破折號；末四碼要等於設定的卡片）、交易金額、刷卡總額。隱藏欄位 `billNumber[i].billNo`、`validDate` 都不是交易編號。
6. **最後確定之後**，同一分頁會轉到發卡銀行的 3-D Secure 驗證頁（`config.json` 的 `bank.issuer_origin`；台新是 NCCC 的 `webauthen.nccc.com.tw`）。這頁顯示商店、金額、末四碼、交易時間，要先選 App 推播驗證（符合 `bank.push_method_pattern` 的選項，台新是「Richart Life APP 推播驗證」）再按確定（只是觸發推播）。本人在 App 核准後，再按「驗證完成」（只按一次），就會回到遠通的「交易結果」頁。
7. **交易結果頁**：顯示交易成功、車牌、遮罩、日期、金額，**沒有交易序號或授權碼**。之後要回會員頁，核對未繳清單和已繳紀錄。

App 沒收到推播時，請本人到發卡銀行 App 的交易驗證通知查看（台新 Richart Life：「全功能 > 信用卡 > 交易驗證通知」）。
