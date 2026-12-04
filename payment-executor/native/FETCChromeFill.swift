import Foundation
import SQLite3

// Controlled card fill for the user's general Chrome tab.
//
// Design constraints:
//   * The PAN never leaves this process: it is read from the vault here and
//     written straight into the page. It is never printed, never logged and
//     never passed to the model.
//   * A fill is only allowed while the executor has an authorized live
//     transaction in state 'starting' for the same bill_ref / plate / amount,
//     and only once (card_form_claims).
//   * The tab is identified by origin + path + the site's own visible binding
//     (交易車輛 / 刷卡總額 / bill id) before anything is written.
//
// Modes (JSON on stdin):
//   inspect : read-only. Reports the card form's own bill / plate / total so
//             the caller can stage the executor's live bill from site data.
//   fill    : one-shot claim + write the card (+ optional submit).

private let chromeFillLimit = 65536

struct ChromeFillRequest: Decodable {
    let mode: String
    let payment_id: String?
    let bill: String?
    let bill_refs: [String]?
    let plate: String?
    let total: Int?
    let cvv: String?
    let bank: String?
    let tab_id: String
    let submit: Bool?
}

func canonicalChromeBills(_ refs: [String]) throws -> [String] {
    guard !refs.isEmpty, refs.count <= 100, Set(refs).count == refs.count,
          refs.allSatisfy({$0.range(of:#"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"#,options:.regularExpression) != nil && !$0.hasPrefix("manual-simulation.")}) else {
        throw Failure.unauthorizedInput
    }
    return refs.sorted()
}

func chromeRequestBills(_ request: ChromeFillRequest) throws -> [String] {
    guard (request.bill == nil) != (request.bill_refs == nil) else {throw Failure.unauthorizedInput}
    return try canonicalChromeBills(request.bill_refs ?? [request.bill!])
}

func chromeFillMain() throws {
    let raw = FileHandle.standardInput.readDataToEndOfFile()
    guard raw.count <= chromeFillLimit else { throw Failure.unavailable }
    let request = try JSONDecoder().decode(ChromeFillRequest.self, from: raw)
    guard request.tab_id.range(of: #"^[0-9]{1,20}$"#, options: .regularExpression) != nil,
          request.mode == "inspect" || request.mode == "fill" else {
        throw Failure.unauthorizedInput
    }
    if request.mode == "inspect" {
        let observed = try chromeScript(tabID: request.tab_id,
                                        javascript: chromeVerifyJS(bill: "", plate: "", total: 0, bank: ""))
        guard observed.contains("\"ok\":true") else { throw Failure.unauthorizedInput }
        print(observed)
        return
    }
    let directory = try runtimeDirectory()
    let pin = try loadSiteCardPin(directory: directory)
    let bills = try chromeRequestBills(request)
    guard let paymentID = request.payment_id, let plate = request.plate,
          let total = request.total, let cvv = request.cvv else { throw Failure.unauthorizedInput }
    guard paymentID.range(of: #"^[0-9a-f-]{36}$"#, options: .regularExpression) != nil,
          request.bank == pin.bankCode,
          plate.range(of: #"^[A-Z0-9]{2,4}-[A-Z0-9]{2,4}$"#, options: .regularExpression) != nil,
          total > 0, total <= 1_000_000,
          cvv.range(of: #"^[0-9]{3,4}$"#, options: .regularExpression) != nil else {
        throw Failure.unauthorizedInput
    }
    let policyURL = directory.appendingPathComponent("policy.json")
    var info = stat()
    guard lstat(policyURL.path, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
          info.st_mode & 0o077 == 0, info.st_uid == getuid(), info.st_size <= 65536 else {
        throw Failure.unsafeDirectory
    }
    struct Limits: Decodable { let require_cvv: Bool; let fetc_live_limit_twd: Int }
    let limits = try JSONDecoder().decode(Limits.self, from: Data(contentsOf: policyURL))
    guard limits.require_cvv, total <= limits.fetc_live_limit_twd else {
        throw Failure.unauthorizedInput
    }
    // 1. Read-only identity check of the exact tab before touching anything.
    let verified = try chromeScript(tabID: request.tab_id,
                                    javascript: chromeVerifyJS(bills: bills, plate: plate, total: total,
                                                              bank: request.bank ?? ""))
    guard verified.contains("\"ok\":true") else { throw Failure.unauthorizedInput }
    // Exact full membership is claimed BEFORE vault access/decryption.
    let deadline = try claimChromeFill(directory: directory, paymentID: paymentID,
                                       bills: bills, plate: plate, total: total)
    guard Int64(Date().timeIntervalSince1970 * 1000) < deadline else { throw Failure.unauthorizedInput }
    // 2. Card comes from the vault inside this process only.
    let vaultData = try readVaultFile(directory.appendingPathComponent("card.aesgcm"))
    let vault = try CardVault.read(vaultData)
    guard vault.summary.card_id.uuidString == pin.cardID,
          vault.summary.bank == pin.vaultBank, vault.summary.last4 == pin.last4 else {
        throw Failure.unauthorizedInput
    }
    let card = try verifyCardVault(vault, key: vaultKey(create: false))
    let parts = card.expiry.split(separator: "/")
    guard card.pan.count == 16, parts.count == 2 else { throw Failure.unauthorizedInput }
    guard Int64(Date().timeIntervalSince1970 * 1000) < deadline else { throw Failure.unauthorizedInput }
    // 4. Write the card into the page (and submit only when asked).
    let filled = try chromeScript(tabID: request.tab_id,
                                  javascript: chromeWriteJS(bills: bills, plate: plate, total: total,
                                                           bank: request.bank ?? "", card: card, cvv: cvv,
                                                           submit: request.submit ?? false))
    guard filled.contains("\"filled\":true") else { throw Failure.unavailable }
    print("{\"filled\":true,\"submitted\":\(request.submit ?? false),\"payment_id\":\"\(paymentID)\"}")
}

/// Insert the one-shot claim. Returns the executor deadline for the payment.
func claimChromeFill(directory: URL, paymentID: String, bill: String,
                     plate: String, total: Int) throws -> Int64 {
    return try claimChromeFill(directory:directory,paymentID:paymentID,bills:[bill],plate:plate,total:total)
}

func claimChromeFill(directory: URL, paymentID: String, bills: [String],
                              plate: String, total: Int) throws -> Int64 {
    let bills = try canonicalChromeBills(bills)
    let path = directory.appendingPathComponent("live-bills.sqlite3").path
    var db: OpaquePointer?
    guard sqlite3_open_v2(path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_NOFOLLOW, nil) == SQLITE_OK else {
        throw Failure.unavailable
    }
    defer { sqlite3_close(db) }
    guard sqlite3_busy_timeout(db, 5000) == SQLITE_OK,
          sqlite3_exec(db, "PRAGMA synchronous=FULL", nil, nil, nil) == SQLITE_OK,
          sqlite3_exec(db, "PRAGMA fullfsync=ON", nil, nil, nil) == SQLITE_OK,
          sqlite3_exec(db, "BEGIN IMMEDIATE", nil, nil, nil) == SQLITE_OK else {
        throw Failure.unavailable
    }
    defer { sqlite3_exec(db, "ROLLBACK", nil, nil, nil) }
    guard sqlite3_exec(db, "CREATE TABLE IF NOT EXISTS card_form_claims(id TEXT PRIMARY KEY)", nil, nil, nil) == SQLITE_OK else {
        throw Failure.unavailable
    }
    let query = """
    SELECT b.bill_ref,b.bill_refs,p.deadline FROM payments p JOIN live_bindings b ON p.id=b.id
    WHERE p.id=? AND b.plate=? AND p.merchant='fetc' AND p.amount_twd=?
      AND p.state='starting' AND p.deadline>? AND b.provider_ref IS NULL
    """
    var statement: OpaquePointer?
    defer { sqlite3_finalize(statement) }
    guard sqlite3_prepare_v2(db, query, -1, &statement, nil) == SQLITE_OK else { throw Failure.unavailable }
    let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
    for (offset, value) in [paymentID.lowercased(), plate].enumerated() {
        guard sqlite3_bind_text(statement, Int32(offset + 1), value, -1, transient) == SQLITE_OK else {
            throw Failure.unavailable
        }
    }
    guard sqlite3_bind_int64(statement, 3, Int64(total)) == SQLITE_OK,
          sqlite3_bind_int64(statement, 4, Int64(Date().timeIntervalSince1970 * 1000)) == SQLITE_OK,
          sqlite3_step(statement) == SQLITE_ROW,
          let scalarPtr=sqlite3_column_text(statement,0) else {
        throw Failure.unauthorizedInput
    }
    let scalar=String(cString:scalarPtr)
    let stored: [String]
    if let encoded=sqlite3_column_text(statement,1) {
        let raw=String(cString:encoded)
        stored=try JSONDecoder().decode([String].self,from:Data(raw.utf8))
        guard try canonicalChromeBills(stored)==stored,
              scalar == (stored.count==1 ? stored[0] : "") else {throw Failure.unauthorizedInput}
    } else {stored=try canonicalChromeBills([scalar])}
    guard stored == bills else {throw Failure.unauthorizedInput}
    let deadline=sqlite3_column_int64(statement,2)
    sqlite3_finalize(statement)
    statement=nil
    var claim:OpaquePointer?
    defer {sqlite3_finalize(claim)}
    guard sqlite3_prepare_v2(db,"INSERT INTO card_form_claims(id) VALUES(?)",-1,&claim,nil)==SQLITE_OK,
          sqlite3_bind_text(claim,1,paymentID.lowercased(),-1,transient)==SQLITE_OK,
          sqlite3_step(claim)==SQLITE_DONE,sqlite3_changes(db)==1 else {throw Failure.unauthorizedInput}
    guard sqlite3_exec(db, "COMMIT", nil, nil, nil) == SQLITE_OK else { throw Failure.unavailable }
    return deadline
}

/// Run one JavaScript program in the given Chrome tab. The program travels as
/// base64 on stdin, so no secret ever reaches argv or a file.
private func chromeScript(tabID: String, javascript: String) throws -> String {
    let encoded = Data(javascript.utf8).base64EncodedString()
    let script = """
    tell application "Google Chrome"
      set jsCode to "eval(decodeURIComponent(escape(atob('\(encoded)'))))"
      set res to ""
      repeat with w in windows
        repeat with t in tabs of w
          if (id of t as text) is "\(tabID)" then
            set res to (execute t javascript jsCode)
          end if
        end repeat
      end repeat
      if res is "" then return "{\\"error\\":\\"tab_not_found\\"}"
      return res
    end tell
    """
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
    let input = Pipe()
    let output = Pipe()
    process.standardInput = input
    process.standardOutput = output
    process.standardError = Pipe()
    try process.run()
    input.fileHandleForWriting.write(Data(script.utf8))
    input.fileHandleForWriting.closeFile()
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    guard process.terminationStatus == 0 else { throw Failure.unavailable }
    return String(decoding: data, as: UTF8.self)
}

private func jsonLiteral(_ value: String) -> String {
    let encoded = try! JSONSerialization.data(withJSONObject: [value])
    let array = String(decoding: encoded, as: UTF8.self)
    return String(array.dropFirst().dropLast())
}

/// Shared page checks: origin, the site's card form, and the visible binding.
private let chromeChecks = """
const visible = node => node && node.getClientRects().length > 0 &&
    getComputedStyle(node).visibility === 'visible';
if (window !== top || location.origin !== 'https://www.fetc.net.tw' ||
    location.pathname !== '/Member') return { ok: false, reason: 'origin' };
const forms = [...document.forms].filter(form => visible(form) && form.method === 'post' &&
    form.action === 'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm');
if (forms.length !== 1) return { ok: false, reason: 'form' };
const form = forms[0];
const refs = [...form.querySelectorAll('input[name="billNumber"],input[name="billNumberchk"],input[name^="billNumber["]')]
    .filter(node => !node.disabled && (/^billNumber(?:chk)?$/.test(node.name) || /^billNumber\\[[0-9]+\\]\\.billNo$/.test(node.name)) &&
        (!['checkbox','radio'].includes(node.type) || node.checked));
const billValues = refs.map(node => node.value).sort();
if (!billValues.length || billValues.length > 100 || new Set(billValues).size !== billValues.length ||
    billValues.some(v => !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(v))) return {ok:false,reason:'bill_ids'};
let visibleConflict = false;
const valueFor = label => {
    const labels = [...document.querySelectorAll('td,th,dt,label')].filter(node =>
        visible(node) && node.textContent.trim().replace(/[：:]$/, '') === label);
    if (labels.length === 0) return ''; // Genuinely absent on hidden-only card pages.
    const value = labels.length === 1 && labels[0].nextElementSibling;
    if (labels.length !== 1 || !visible(value) || !value.textContent.trim()) {
        visibleConflict = true;
        return '';
    }
    return value.textContent.trim();
};
const totalText = valueFor('刷卡總額'), baseText = valueFor('交易金額');
const money = text => {
    const match = /^(?:NT\\$|新臺幣|新台幣)?\\s*((?:0|[1-9][0-9]*)|(?:[1-9][0-9]{0,2}(?:,[0-9]{3})+))\\s*元?$/.exec(text);
    const value = match ? Number(match[1].replaceAll(',', '')) : NaN;
    return Number.isSafeInteger(value) && value > 0 && value <= 1000000 ? value : null;
};
const visibleTotal = totalText ? money(totalText) : null;
const visibleBase = baseText ? money(baseText) : null;
if (visibleConflict || (totalText && visibleTotal === null) || (baseText && visibleBase === null))
    return {ok:false,reason:'visible_amount_unreadable'};
let hiddenConflict = false;
const hidden = name => {
    const nodes = [...form.querySelectorAll('input[name="' + name + '"]')].filter(n=>!n.disabled);
    if (nodes.length > 1) hiddenConflict = true;
    return nodes.length === 1 ? nodes[0].value : null;
};
const positiveInteger = raw => {
    if (typeof raw !== 'string' || !/^[1-9][0-9]*$/.test(raw)) return null;
    const value = Number(raw);
    return Number.isSafeInteger(value) && value <= 1000000 ? value : null;
};
// Presence is not truthiness. An invalid submitted total can never be repaired
// with another field or visible text. Base toll and fee-inclusive total differ.
const totalRaw = hidden('totalAmount'), baseRaw = hidden('amount');
const hiddenTotal = totalRaw === null ? null : positiveInteger(totalRaw);
const hiddenBase = baseRaw === null ? null : positiveInteger(baseRaw);
if (hiddenConflict || (totalRaw !== null && hiddenTotal === null) || (baseRaw !== null && hiddenBase === null))
    return {ok:false,reason:'hidden_amount_invalid'};
const visiblePlate = valueFor('交易車輛'), hiddenPlate = hidden('cln');
const observed = {
    ...(billValues.length === 1 ? {bill:billValues[0]} : {bill_refs:billValues}),
    plate: hiddenPlate === null ? visiblePlate : hiddenPlate,
    total: hiddenTotal !== null ? hiddenTotal : (visibleTotal !== null ? visibleTotal : hiddenBase),
    bank: hidden('creditCardBank')
};
if (visibleConflict || hiddenConflict || !observed.plate || !Number.isSafeInteger(observed.total) || observed.total <= 0 || observed.total > 1000000) {
    return {ok:false,reason:'binding',observed:observed};
}
if (visiblePlate && visiblePlate !== observed.plate) return {ok:false,reason:'plate_conflict',observed:observed};
if (visibleTotal !== null && visibleTotal !== observed.total) return {ok:false,reason:'total_conflict',observed:observed};
if ((visibleBase !== null && hiddenBase !== null && visibleBase !== hiddenBase) ||
    (hiddenBase !== null && hiddenBase > observed.total) || (visibleBase !== null && visibleBase > observed.total))
    return {ok:false,reason:'base_conflict',observed:observed};
if (BILLS.length && JSON.stringify(billValues) !== JSON.stringify(BILLS)) return { ok: false, reason: 'bill', observed: observed };
if (PLATE && observed.plate !== PLATE) return { ok: false, reason: 'plate', observed: observed };
if (TOTAL && observed.total !== TOTAL) return { ok: false, reason: 'total', observed: observed };
if (BANK && observed.bank !== BANK) return { ok: false, reason: 'bank', observed: observed };
const inputs = [...form.querySelectorAll('input[name=tempcardNo]')];
const unique = selector => {
    const matches = form.querySelectorAll(selector);
    return matches.length === 1 && visible(matches[0]) && !matches[0].disabled ? matches[0] : null;
};
const month = unique('select#expireMonth'), year = unique('select#expireYear');
const code = unique('input#checkCode');
if (inputs.length !== 4 || inputs.some(node => node.maxLength !== 4 ||
    !visible(node) || node.disabled || node.readOnly || node.form !== form) ||
    !month || !year || !code || code.readOnly || code.form !== form) {
    return { ok: false, reason: 'fields', observed: observed };
}
"""

func chromeVerifyJS(bill: String, plate: String, total: Int, bank: String) -> String {
    return chromeVerifyJS(bills:bill.isEmpty ? [] : [bill],plate:plate,total:total,bank:bank)
}

func chromeVerifyJS(bills: [String], plate: String, total: Int, bank: String) -> String {
    let billLiteral = String(decoding:try! JSONEncoder().encode(bills.sorted()),as:UTF8.self)
    let plateLiteral = jsonLiteral(plate)
    let bankLiteral = jsonLiteral(bank)
    return """
    (function () {
    const BILLS = \(billLiteral), PLATE = \(plateLiteral), TOTAL = \(total), BANK = \(bankLiteral);
    \(chromeChecks)
    return JSON.stringify(Object.assign({ ok: true, reason: 'card_form' }, observed));
    })()
    """
}

func chromeWriteJS(bills: [String], plate: String, total: Int, bank: String,
                           card: Card, cvv: String, submit: Bool) -> String {
    let billLiteral = String(decoding:try! JSONEncoder().encode(bills.sorted()),as:UTF8.self)
    let plateLiteral = jsonLiteral(plate)
    let bankLiteral = jsonLiteral(bank)
    let parts = card.expiry.split(separator: "/")
    let pan = jsonLiteral(card.pan)
    let mm = jsonLiteral(String(parts[0]))
    let yy = jsonLiteral(String(parts[1]))
    let cvvLiteral = jsonLiteral(cvv)
    let submitLiteral = submit ? "true" : "false"
    return """
    (function () {
    const BILLS = \(billLiteral), PLATE = \(plateLiteral), TOTAL = \(total), BANK = \(bankLiteral);
    const PAN = \(pan), MM = \(mm), YY = \(yy), CVV = \(cvvLiteral), SUBMIT = \(submitLiteral);
    \(chromeChecks)
    const monthOptions = [...month.options].filter(item => !item.disabled && /^\\d{1,2}$/.test(item.value)
        && Number(item.value) === Number(MM));
    const yearOptions = [...year.options].filter(item => !item.disabled &&
        (item.value === YY || item.value === '20' + YY));
    if (monthOptions.length !== 1 || yearOptions.length !== 1) return JSON.stringify({ filled: false, reason: 'expiry' });
    const write = (node, value) => {
        node.focus();
        node.value = value;
        node.dispatchEvent(new Event('input', { bubbles: true }));
        node.dispatchEvent(new Event('change', { bubbles: true }));
        node.dispatchEvent(new Event('blur', { bubbles: true }));
        node.blur();
    };
    inputs.forEach((node, index) => write(node, PAN.slice(index * 4, index * 4 + 4)));
    write(month, monthOptions[0].value);
    write(year, yearOptions[0].value);
    write(code, CVV);
    if (SUBMIT) {
        const sent = (() => {
            // Input/change handlers may have changed the DOM during the writes.
            // Recheck binding and effective submit target synchronously at click.
            \(chromeChecks)
            const confirm = [...document.querySelectorAll('a,button,input[type=submit]')].filter(node =>
                visible(node) && (node.innerText || node.value || '').trim() === '確定');
            if (confirm.length !== 1) return {submitted:false};
            const button = confirm[0];
            if (button.disabled || button.form !== form || !['BUTTON','INPUT'].includes(button.tagName) || button.type !== 'submit')
                return {submitted:false};
            const action = button.getAttribute('formaction') === null ? form.action : button.formAction;
            const method = button.getAttribute('formmethod') === null ? form.method : button.formMethod;
            if (action !== 'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm' || method.toLowerCase() !== 'post')
                return {submitted:false};
            button.click();
            return {submitted:true};
        })();
        if (sent.submitted !== true) return JSON.stringify({filled:false,reason:'submit_binding'});
    }
    return JSON.stringify({ filled: true, submitted: SUBMIT });
    })()
    """
}
