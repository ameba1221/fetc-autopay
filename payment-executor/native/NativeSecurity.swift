import CryptoKit
import Darwin
import Foundation
import Security

enum Failure: Error {
    case unauthorizedInput, unsafeDirectory, unavailable, alreadyExists, emptyVault
}

let service = "local.paymentexecutor"
let vaultAccount = "vault-aes256-v1"
let lineAccount = "line-channel-secret-v1"
let vaultContext = Data("payment-executor/card-v1".utf8)
let vaultHeader = Data("payment-executor/card-v2\n".utf8)
let vaultLimit = 4096

func runtimeDirectory() throws -> URL {
    guard let user = getpwuid(getuid()) else { throw Failure.unavailable }
    let directory = URL(fileURLWithPath: String(cString: user.pointee.pw_dir))
        .appendingPathComponent("Library/Application Support/PaymentExecutor", isDirectory: true)
    if mkdir(directory.path, 0o700) != 0 && errno != EEXIST { throw Failure.unavailable }
    var info = stat()
    guard lstat(directory.path, &info) == 0,
          info.st_mode & S_IFMT == S_IFDIR,
          info.st_uid == getuid(), info.st_mode & 0o077 == 0 else {
        throw Failure.unsafeDirectory
    }
    return directory
}

func itemQuery(_ account: String) -> [String: Any] {
    [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: service,
        kSecAttrAccount as String: account,
    ]
}

func loadSecret(_ account: String) throws -> Data? {
    var query = itemQuery(account)
    query[kSecReturnData as String] = true
    query[kSecMatchLimit as String] = kSecMatchLimitOne
    var result: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &result)
    if status == errSecItemNotFound { return nil }
    guard status == errSecSuccess, let secret = result as? Data else { throw Failure.unavailable }
    return secret
}

func addSecret(_ secret: Data, account: String) throws {
    var query = itemQuery(account)
    query[kSecValueData as String] = secret
    if account == vaultAccount {
        var access: SecAccess?
        guard SecAccessCreate("Payment Executor 卡片保管庫" as CFString, [] as CFArray, &access) == errSecSuccess,
              let access else { throw Failure.unavailable }
        query[kSecAttrAccess as String] = access
    }
    let status = SecItemAdd(query as CFDictionary, nil)
    if status == errSecDuplicateItem { throw Failure.alreadyExists }
    guard status == errSecSuccess else { throw Failure.unavailable }
}

func vaultKey(create: Bool) throws -> SymmetricKey {
    if let secret = try loadSecret(vaultAccount) {
        guard secret.count == 32 else { throw Failure.unavailable }
        return SymmetricKey(data: secret)
    }
    guard create else { throw Failure.unavailable }
    let key = SymmetricKey(size: .bits256)
    do {
        try addSecret(key.withUnsafeBytes { Data($0) }, account: vaultAccount)
    } catch Failure.alreadyExists {
        return try vaultKey(create: false)
    }
    return try vaultKey(create: false)
}

struct Card: Codable, Equatable {
    let pan: String
    let expiry: String
    let name: String
    let nickname: String?

    var valid: Bool {
        Self.validPAN(pan) && Self.normalizedExpiry(expiry) == expiry
            && Self.validName(name) && (nickname.map(validLabel) ?? true)
    }

    static func validName(_ name: String) -> Bool {
        validLabel(name) && name.rangeOfCharacter(from: .decimalDigits) == nil
    }

    static func validPAN(_ pan: String) -> Bool {
        guard pan.range(of: #"^[0-9]{13,19}\z"#, options: .regularExpression) != nil else {
            return false
        }
        let sum = pan.utf8.reversed().enumerated().reduce(0) { total, entry in
            let digit = Int(entry.element - 48)
            let doubled = digit * 2
            return total + (entry.offset.isMultiple(of: 2) ? digit : (doubled > 9 ? doubled - 9 : doubled))
        }
        return sum.isMultiple(of: 10) && Set(pan).count > 1
    }

    static func normalizedPAN(_ input: String) -> String {
        halfwidth(input).filter { !$0.isWhitespace && !"-‐‑–—−".contains($0) }
    }

    static func normalizedExpiry(_ input: String) -> String? {
        let compact = halfwidth(input).filter { !$0.isWhitespace }
        let parts = compact.split(whereSeparator: { $0 == "/" || $0 == "-" })
        let month: Substring
        let year: Substring
        if parts.count == 2, compact.filter({ $0 == "/" || $0 == "-" }).count == 1,
           compact.first?.isNumber == true, compact.last?.isNumber == true {
            if parts[0].count == 4 {
                (month, year) = (parts[1], parts[0])
            } else {
                (month, year) = (parts[0], parts[1])
            }
        } else if parts.count == 1, [4, 6].contains(compact.count) {
            month = compact.prefix(2)
            year = compact.dropFirst(2)
        } else {
            return nil
        }
        guard month.range(of: #"^[0-9]{1,2}\z"#, options: .regularExpression) != nil,
              let monthNumber = Int(month), (1...12).contains(monthNumber),
              year.range(of: #"^(?:[0-9]{2}|20[0-9]{2})\z"#, options: .regularExpression) != nil else {
            return nil
        }
        return String(format: "%02d", monthNumber) + "/" + year.suffix(2)
    }
}

func halfwidth(_ input: String) -> String {
    input.folding(options: .widthInsensitive, locale: Locale(identifier: "en_US_POSIX"))
}

func validLabel(_ value: String) -> Bool {
    !value.isEmpty && value.utf8.count <= 100
        && value.rangeOfCharacter(from: .controlCharacters) == nil
        && value.rangeOfCharacter(from: .letters) != nil
}

struct CardSummary: Codable, Equatable {
    let card_id: UUID
    let bank: String
    let last4: String

    var valid: Bool {
        Self.validBank(bank)
            && last4.range(of: #"^[0-9]{4}\z"#, options: .regularExpression) != nil
    }

    static func validBank(_ bank: String) -> Bool {
        validLabel(bank) && bank.unicodeScalars.filter { CharacterSet.decimalDigits.contains($0) }.count <= 4
    }
}

struct CardVault: Codable {
    let summary: CardSummary
    let ciphertext: Data

    static func read(_ data: Data) throws -> CardVault {
        guard data.starts(with: vaultHeader) else { throw Failure.unavailable }
        let vault = try JSONDecoder().decode(CardVault.self, from: data.dropFirst(vaultHeader.count))
        guard vault.summary.valid, vault.ciphertext.count >= 29 else { throw Failure.unavailable }
        return vault
    }
}

func hiddenInput(_ prompt: String) throws -> String {
    var buffer = [CChar](repeating: 0, count: 512)
    return try buffer.withUnsafeMutableBufferPointer { bytes in
        guard let address = bytes.baseAddress else { throw Failure.unavailable }
        defer { _ = memset_s(address, bytes.count, 0, bytes.count) }
        guard let value = readpassphrase(prompt, address, bytes.count, RPP_REQUIRE_TTY),
              let text = String(validatingUTF8: value), text.utf8.count < bytes.count - 1 else {
            throw Failure.unauthorizedInput
        }
        return text
    }
}

func cardInput(_ prompt: String, guidance: String, parse: (String) -> String?) throws -> String {
    while true {
        let input = try hiddenInput(prompt).trimmingCharacters(in: .whitespaces)
        if let value = parse(input) { return value }
        print(guidance)
    }
}

func sealCard(_ card: Card, key: SymmetricKey, context: Data = vaultContext) throws -> Data {
    guard card.valid,
          let combined = try AES.GCM.seal(JSONEncoder().encode(card), using: key,
                                          authenticating: context).combined else {
        throw Failure.unauthorizedInput
    }
    return combined
}

func openCard(_ data: Data, key: SymmetricKey, context: Data = vaultContext) throws -> Card {
    let box = try AES.GCM.SealedBox(combined: data)
    let plaintext = try AES.GCM.open(box, using: key, authenticating: context)
    let card = try JSONDecoder().decode(Card.self, from: plaintext)
    guard card.valid else { throw Failure.unauthorizedInput }
    return card
}

func summaryContext(_ summary: CardSummary) throws -> Data {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    return try vaultHeader + encoder.encode(summary)
}

func verifyCardVault(_ vault: CardVault, key: SymmetricKey) throws -> Card {
    let card = try openCard(vault.ciphertext, key: key, context: summaryContext(vault.summary))
    guard card.nickname != nil, card.pan.suffix(4) == vault.summary.last4 else {
        throw Failure.unavailable
    }
    return card
}

func readVaultFile(_ destination: URL) throws -> Data {
    let descriptor = open(destination.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    if descriptor < 0 && errno == ENOENT { throw Failure.emptyVault }
    guard descriptor >= 0 else { throw Failure.unsafeDirectory }
    let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
    defer { try? handle.close() }
    var info = stat()
    guard fstat(descriptor, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
          info.st_uid == getuid(), info.st_mode & 0o077 == 0,
          (29...vaultLimit).contains(Int(info.st_size)),
          let data = try handle.read(upToCount: vaultLimit + 1),
          data.count == info.st_size else { throw Failure.unsafeDirectory }
    return data
}

func writeNewVault(_ data: Data, to destination: URL) throws {
    let temporary = destination.deletingLastPathComponent()
        .appendingPathComponent(".vault-\(UUID().uuidString)")
    try data.write(to: temporary, options: .withoutOverwriting)
    defer { try? FileManager.default.removeItem(at: temporary) }
    let handle = try FileHandle(forWritingTo: temporary)
    defer { try? handle.close() }
    try handle.synchronize()
    if link(temporary.path, destination.path) != 0 {
        if errno == EEXIST { throw Failure.alreadyExists }
        throw Failure.unavailable
    }
}

func saveNewCard(_ card: Card, bank: String, key: SymmetricKey, to destination: URL) throws -> CardSummary {
    let summary = CardSummary(card_id: UUID(), bank: bank, last4: String(card.pan.suffix(4)))
    guard summary.valid, card.nickname != nil else { throw Failure.unauthorizedInput }
    let ciphertext = try sealCard(card, key: key, context: summaryContext(summary))
    let data = try vaultHeader + JSONEncoder().encode(CardVault(summary: summary, ciphertext: ciphertext))
    try writeNewVault(data, to: destination)
    let saved = try CardVault.read(readVaultFile(destination))
    guard try verifyCardVault(saved, key: key) == card, saved.summary == summary else {
        throw Failure.unavailable
    }
    return summary
}

func createCard() throws -> CardSummary {
    let destination = try runtimeDirectory().appendingPathComponent("card.aesgcm")
    var info = stat()
    guard lstat(destination.path, &info) != 0, errno == ENOENT else { throw Failure.alreadyExists }
    let bank = try cardInput("發卡銀行：", guidance: "請輸入發卡銀行的名稱。") {
        CardSummary.validBank($0) ? $0 : nil
    }
    let nickname = try cardInput("卡片暱稱：", guidance: "請輸入包含文字的簡短暱稱。") {
        validLabel($0) ? $0 : nil
    }
    let name = try cardInput("持卡人：", guidance: "請輸入持卡人姓名。") {
        Card.validName($0) ? $0 : nil
    }
    let pan = try cardInput("卡號：", guidance: "卡號未通過檢查，請核對後重填這一欄。") {
        let digits = Card.normalizedPAN($0)
        return Card.validPAN(digits) ? digits : nil
    }
    let expiry = try cardInput("有效期限（MM/YY）：", guidance: "請輸入有效月份和年份，例如 06/29。") {
        Card.normalizedExpiry($0)
    }
    let card = Card(pan: pan, expiry: expiry, name: name, nickname: nickname)
    return try saveNewCard(card, bank: bank, key: vaultKey(create: true), to: destination)
}

func printSummary(_ summary: CardSummary) throws {
    let data = try JSONEncoder().encode(summary)
    print(String(decoding: data, as: UTF8.self))
}

struct LineEnvelope: Decodable {
    let body_b64: String
    let signature: String
}

func lineSignatureValid(body: Data, signature: Data, secret: Data) -> Bool {
    HMAC<SHA256>.isValidAuthenticationCode(signature, authenticating: body, using: SymmetricKey(data: secret))
}

func verifyLine() throws {
    let limit = 400 * 1024
    var input = Data()
    while input.count <= limit {
        guard let chunk = try FileHandle.standardInput.read(upToCount: min(8192, limit + 1 - input.count)),
              !chunk.isEmpty else { break }
        input.append(chunk)
    }
    guard input.count <= limit,
          let envelope = try? JSONDecoder().decode(LineEnvelope.self, from: input),
          let body = Data(base64Encoded: envelope.body_b64), body.count <= 256 * 1024,
          let signature = Data(base64Encoded: envelope.signature), signature.count == 32 else {
        throw Failure.unauthorizedInput
    }
    guard let secret = try loadSecret(lineAccount) else { throw Failure.unavailable }
    guard lineSignatureValid(body: body, signature: signature, secret: secret) else {
        throw Failure.unauthorizedInput
    }
}

func selfTest() throws {
    let key = SymmetricKey(size: .bits256)
    let card = Card(pan: "4242424242424242", expiry: "12/39", name: "TEST CARD", nickname: nil)
    guard Card.normalizedPAN("４２４２‐４２４２ 4242-4242") == card.pan,
          Card.normalizedExpiry("１２／２０３９") == card.expiry,
          Card.normalizedExpiry("2039/12") == card.expiry,
          Card.normalizedExpiry("1239") == card.expiry,
          Card.normalizedExpiry("1/39") == "01/39",
          Card.normalizedExpiry("13/39") == nil,
          Card.normalizedExpiry("/1239") == nil,
          CardSummary.validBank("測試銀行 822"), !CardSummary.validBank("測試銀行 " + card.pan) else {
        throw Failure.unavailable
    }
    let encrypted = try sealCard(card, key: key)
    let encoded = try JSONEncoder().encode(card)
    let fields = try JSONSerialization.jsonObject(with: encoded) as? [String: Any]
    guard try openCard(encrypted, key: key) == card,
          Set(fields?.keys.map { $0 } ?? []) == ["pan", "expiry", "name"],
          encrypted.range(of: Data(card.pan.utf8)) == nil,
          try sealCard(card, key: key) != encrypted else { throw Failure.unavailable }
    var altered = encrypted
    altered[altered.startIndex] ^= 1
    guard (try? openCard(altered, key: key)) == nil,
          (try? openCard(encrypted, key: SymmetricKey(size: .bits256))) == nil else {
        throw Failure.unavailable
    }
    let testRoot = URL(fileURLWithPath: ProcessInfo.processInfo.environment["TMPDIR"] ?? NSTemporaryDirectory()).resolvingSymlinksInPath()
    let testDirectory = testRoot.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: testDirectory, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: testDirectory) }
    let destination = testDirectory.appendingPathComponent("card.aesgcm")
    let newCard = Card(pan: card.pan, expiry: card.expiry, name: card.name, nickname: "測試卡")
    let summary = try saveNewCard(newCard, bank: "測試銀行", key: key, to: destination)
    let data = try readVaultFile(destination)
    let vault = try CardVault.read(data)
    let publicFields = try JSONSerialization.jsonObject(with: JSONEncoder().encode(summary)) as? [String: Any]
    let forged = CardVault(summary: CardSummary(card_id: summary.card_id, bank: "另一家銀行",
                                                last4: summary.last4), ciphertext: vault.ciphertext)
    guard summary == vault.summary, summary.last4 == "4242",
          Set(publicFields?.keys.map { $0 } ?? []) == ["card_id", "bank", "last4"],
          [newCard.pan, newCard.expiry, newCard.name, "測試卡"].allSatisfy({ data.range(of: Data($0.utf8)) == nil }),
          (try? verifyCardVault(forged, key: key)) == nil,
          (try? saveNewCard(newCard, bank: "另一家銀行", key: key, to: destination)) == nil,
          try readVaultFile(destination) == data else { throw Failure.unavailable }
    let body = Data("Hi There".utf8)
    let secret = Data(repeating: 0x0b, count: 20)
    guard let signature = Data(base64Encoded: "sDRMYdjbOFNcqK/OrwvxK4gdwgDJgz2nJuk3bC4yz/c="),
          lineSignatureValid(body: body, signature: signature, secret: secret),
          !lineSignatureValid(body: body + Data([0]), signature: signature, secret: secret) else {
        throw Failure.unavailable
    }
}

umask(0o077)
var coreLimit = rlimit(rlim_cur: 0, rlim_max: 0)
guard setrlimit(RLIMIT_CORE, &coreLimit) == 0, CommandLine.arguments.count == 2 else { exit(1) }

do {
    switch CommandLine.arguments[1] {
    case "vault-create":
        try printSummary(createCard())
    case "vault-check":
        let destination = try runtimeDirectory().appendingPathComponent("card.aesgcm")
        let data = try readVaultFile(destination)
        let key = try vaultKey(create: false)
        if data.starts(with: vaultHeader) {
            _ = try verifyCardVault(CardVault.read(data), key: key)
        } else {
            _ = try openCard(data, key: key)
        }
        print("vault_ok")
    case "vault-summary":
        let destination = try runtimeDirectory().appendingPathComponent("card.aesgcm")
        try printSummary(CardVault.read(readVaultFile(destination)).summary)
    case "set-line-secret":
        let secret = try hiddenInput("LINE channel secret: ")
        guard secret.range(of: #"^[a-fA-F0-9]{32}\z"#, options: .regularExpression) != nil else {
            throw Failure.unauthorizedInput
        }
        try addSecret(Data(secret.utf8), account: lineAccount)
        print("line_secret_saved")
    case "verify-line":
        try verifyLine()
    case "self-test":
        try selfTest()
        print("native_security_ok")
    case "chrome-fill":
        try chromeFillMain()
    default:
        exit(1)
    }
} catch Failure.unauthorizedInput {
    if CommandLine.arguments[1] != "verify-line" { print("invalid_or_noninteractive_input") }
    exit(2)
} catch Failure.alreadyExists {
    print("already_exists")
    exit(1)
} catch Failure.emptyVault {
    print("vault_empty")
    exit(3)
} catch {
    print("native_security_unavailable")
    exit(1)
}
