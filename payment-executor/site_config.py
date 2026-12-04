"""Owner-specific settings: config.json in the PaymentExecutor private folder.

Nothing in here is secret (card UUID, last four digits, bank code, the public
CVV page origin), but the file must be owned by the user and not writable by
anyone else, because it decides which card and which bank page are accepted.
The card number itself only ever lives in the encrypted vault (card.aesgcm).

Stdlib only: loaded by the payment executor, the Chrome worker and the Hermes
skill scripts (Hermes' own Python), always from this file next to them.

  {
    "version": 1,
    "cvv_origin": "https://pay.example.com",
    "card": {"card_id": "<UUID from `native-security vault-summary`>",
             "vault_bank": "<bank label stored in the vault>", "last4": "1234"},
    "bank": {"code": "812", "name": "台新", "option_pattern": "台新",
             "push_method_pattern": "Richart.*推播",
             "issuer_origin": "https://webauthen.nccc.com.tw",
             "app_name": "台新 Richart Life App"},
    "hermes": {"schedule_job_id": "<id from `hermes cron list`>"}
  }

"bank" may be left out: the defaults below are the issuer the full flow was
verified with (Taishin). PAYMENT_EXECUTOR_CONFIG overrides the path (tests).

A missing file is not an error at import time: every value that payment
depends on then stays unconfigured and the operations that need it refuse
(fail closed) instead of guessing.
"""
import json
import os
import pwd
import re
import stat
from pathlib import Path

PRIVATE_DIR = Path(pwd.getpwuid(os.getuid()).pw_dir) / "Library/Application Support/PaymentExecutor"
UNCONFIGURED_ORIGIN = "https://unconfigured.invalid"
SIZE_LIMIT = 16384

DEFAULT_BANK = {
    "code": "812",
    "name": "台新",
    "option_pattern": "台新",
    "push_method_pattern": "Richart.*推播",
    "issuer_origin": "https://webauthen.nccc.com.tw",
    "app_name": "台新 Richart Life App",
}

ORIGIN = r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"


class ConfigError(Exception):
    pass


def _match(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _pattern(value):
    # Used inside JavaScript regex literals and Python re: keep it simple text.
    if not isinstance(value, str) or not 1 <= len(value) <= 100 or "/" in value or "\n" in value:
        return False
    try:
        re.compile(value)
    except re.error:
        return False
    return True


class Config:
    def __init__(self, data):
        if not isinstance(data, dict) or data.get("version", 1) != 1:
            raise ConfigError("invalid_config")
        self.cvv_origin = data.get("cvv_origin")
        if self.cvv_origin is not None and not _match(ORIGIN, self.cvv_origin):
            raise ConfigError("invalid_cvv_origin")
        card = data.get("card")
        if card is not None:
            if (not isinstance(card, dict)
                    or not _match(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}", card.get("card_id"))
                    or not _match(r"[0-9]{4}", card.get("last4"))
                    or not isinstance(card.get("vault_bank"), str) or not 1 <= len(card["vault_bank"]) <= 64):
                raise ConfigError("invalid_card")
            card = {k: card[k] for k in ("card_id", "vault_bank", "last4")}
        self.card = card
        bank = dict(DEFAULT_BANK, **(data.get("bank") or {}))
        if (set(bank) != set(DEFAULT_BANK) or not _match(r"[0-9]{3}", bank["code"])
                or not _match(ORIGIN, bank["issuer_origin"])
                or not all(isinstance(bank[k], str) and 1 <= len(bank[k]) <= 40 for k in ("name", "app_name"))
                or not _pattern(bank["option_pattern"]) or not _pattern(bank["push_method_pattern"])):
            raise ConfigError("invalid_bank")
        self.bank = bank
        hermes = data.get("hermes") or {}
        self.schedule_job_id = hermes.get("schedule_job_id")
        if self.schedule_job_id is not None and not _match(r"[0-9a-f]{6,32}", self.schedule_job_id):
            raise ConfigError("invalid_schedule_job_id")

    def require_card(self):
        if not self.card:
            raise ConfigError("card_not_configured")
        return self.card

    @property
    def origin_or_unconfigured(self):
        return self.cvv_origin or UNCONFIGURED_ORIGIN


def config_path():
    override = os.environ.get("PAYMENT_EXECUTOR_CONFIG")
    return Path(override) if override else PRIVATE_DIR / "config.json"


def load(path=None):
    path = Path(path) if path else config_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return Config({})
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > SIZE_LIMIT):
        raise ConfigError("unsafe_config")
    try:
        data = json.loads(path.read_bytes())
    except ValueError as error:
        raise ConfigError("invalid_config") from error
    return Config(data)
