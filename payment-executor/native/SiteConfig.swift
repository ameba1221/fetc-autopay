import Foundation

// Which stored card the controlled fill may use, from config.json in the
// private PaymentExecutor folder (same file and rules as site_config.py).
// The vault's public summary (card UUID / bank label / last four digits) must
// match this pin exactly, and the request's issuing-bank code must equal the
// configured one; otherwise nothing is decrypted or written.

struct SiteCardPin {
    let cardID: String
    let vaultBank: String
    let last4: String
    let bankCode: String
}

// Same default as site_config.DEFAULT_BANK["code"] (the issuer the full flow
// was verified with).
let defaultBankCode = "812"

func loadSiteCardPin(directory: URL) throws -> SiteCardPin {
    let url = directory.appendingPathComponent("config.json")
    var info = stat()
    guard lstat(url.path, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
          info.st_uid == getuid(), info.st_mode & 0o022 == 0, info.st_size <= 16384 else {
        throw Failure.unsafeDirectory
    }
    struct Card: Decodable { let card_id: String; let vault_bank: String; let last4: String }
    struct Bank: Decodable { let code: String? }
    struct Root: Decodable { let card: Card?; let bank: Bank? }
    let root = try JSONDecoder().decode(Root.self, from: Data(contentsOf: url))
    let code = root.bank?.code ?? defaultBankCode
    guard let card = root.card,
          let uuid = UUID(uuidString: card.card_id),
          !card.vault_bank.isEmpty, card.vault_bank.count <= 64,
          card.last4.range(of: #"^[0-9]{4}$"#, options: .regularExpression) != nil,
          code.range(of: #"^[0-9]{3}$"#, options: .regularExpression) != nil else {
        throw Failure.unauthorizedInput
    }
    return SiteCardPin(cardID: uuid.uuidString, vaultBank: card.vault_bank, last4: card.last4, bankCode: code)
}
