import argparse
import hashlib
import json
import os
import pwd
import re
import resource
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path


def _load_site_config():
    # Loaded by path: the gateway and the worker load this module via spec,
    # without this directory on sys.path. Only the adjacent trusted file.
    import importlib.util
    path = Path(__file__).resolve().with_name("site_config.py")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise RuntimeError("untrusted_site_config_code")
    spec = importlib.util.spec_from_file_location("payment_executor_site_config", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


site_config = _load_site_config()
SITE = site_config.load()
PROMPT_TTL = 15 * 60 * 1000
CVV_TTL = 5 * 60 * 1000
# Unconfigured -> an origin that can never match a real request (fail closed).
CVV_ORIGIN = SITE.origin_or_unconfigured
CVV_REQUEST_ID = r"[0-9a-f]{32}"
WEBHOOK_LIMIT = 256 * 1024
PENDING = {"awaiting_first": 1, "awaiting_final": 2}
PRIVATE_DIR = Path(pwd.getpwuid(os.getuid()).pw_dir) / "Library/Application Support/PaymentExecutor"
SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY, merchant TEXT NOT NULL, bill_key TEXT NOT NULL,
    amount_twd INTEGER NOT NULL, state TEXT NOT NULL,
    token TEXT UNIQUE, sent_id TEXT UNIQUE, sent_at INTEGER, deadline INTEGER,
    bank_at INTEGER, updated_at INTEGER NOT NULL,
    UNIQUE(merchant, bill_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_payment ON payments ((1))
    WHERE state NOT IN ('simulated_paid', 'cancelled');
CREATE TABLE IF NOT EXISTS line_events (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS line_prompts (message_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS simulated_gateway (
    id TEXT PRIMARY KEY REFERENCES payments(id),
    bank_at INTEGER, paid INTEGER NOT NULL DEFAULT 0
);
"""


class Rejected(Exception):
    pass


def now_ms():
    return time.time_ns() // 1_000_000


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def message_id(value):
    if type(value) is int:
        value = str(value)
    if not matches(r"[1-9][0-9]{0,24}", value):
        raise Rejected("invalid_message_id")
    return value


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Rejected("unsafe_runtime")


class Policy:
    def __init__(self, data):
        self.user = data["line_user_id"]
        self.bot = data["line_bot_id"]
        self.merchants = data["merchants"]
        self.require_cvv = data.get("require_cvv", False)
        self.live_limit = data.get("fetc_live_limit_twd", 0)
        if type(self.live_limit) is not int or not 0 <= self.live_limit <= 1_000_000_000:
            raise Rejected("invalid_policy")
        if type(self.require_cvv) is not bool:
            raise Rejected("invalid_policy")
        if not all(matches(r"U[0-9a-f]{32}", value) for value in (self.user, self.bot)):
            raise Rejected("invalid_policy")
        if not isinstance(self.merchants, dict) or any(
            not matches(r"[a-z][a-z0-9_-]{1,31}", merchant)
            or type(limit) is not int or not 1 <= limit <= 1_000_000_000
            for merchant, limit in self.merchants.items()
        ):
            raise Rejected("invalid_policy")

    def check(self, merchant, amount):
        if not matches(r"[a-z][a-z0-9_-]{1,31}", merchant) or merchant not in self.merchants:
            raise Rejected("merchant_not_allowed")
        if type(amount) is not int or not 1 <= amount <= self.merchants[merchant]:
            raise Rejected("amount_not_allowed")


class Simulator:
    def start(self, db, payment_id):
        with db() as connection:
            connection.execute("INSERT INTO simulated_gateway (id) VALUES (?)", (payment_id,))

    def start_with_cvv(self, db, payment_id, cvv):
        if not matches(r"[0-9]{3,4}", cvv):
            raise Rejected("invalid_cvv")
        self.start(db, payment_id)

    def finish(self, db, payment_id):
        with db() as connection:
            changed = connection.execute(
                "UPDATE simulated_gateway SET paid=1 WHERE id=? AND bank_at IS NOT NULL AND paid=0",
                (payment_id,),
            ).rowcount
            if changed != 1:
                raise Rejected("gateway_confirmation_missing")


class Executor:
    mode = "simulation"
    prompt_prefix = "pe:v1"
    cvv_path = "/cvv/"

    def __init__(self, directory, policy, clock=now_ms, simulator=None):
        private_directory(directory)
        self.path = directory / "state.sqlite3"
        if self.path.is_symlink():
            raise Rejected("unsafe_runtime")
        self.policy = policy
        self.clock = clock
        self.simulator = Simulator() if simulator is None else simulator
        with self.db() as connection:
            connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA fullfsync=ON")
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def find(self, connection, payment_id):
        row = connection.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
        if row is None:
            raise Rejected("payment_not_found")
        return row

    @classmethod
    def public(cls, row):
        return {
            "mode": cls.mode,
            **{key: row[key] for key in ("id", "merchant", "amount_twd", "state", "updated_at")},
        }

    def move(self, connection, payment_id, state, deadline=None, bank_at=None):
        connection.execute(
            """UPDATE payments SET state=?, token=NULL, sent_id=NULL, sent_at=NULL,
               deadline=?, bank_at=?, updated_at=? WHERE id=?""",
            (state, deadline, bank_at, self.clock(), payment_id),
        )

    def propose(self, merchant, bill_ref, amount):
        self.policy.check(merchant, amount)
        if not matches(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", bill_ref):
            raise Rejected("invalid_bill_ref")
        bill_key = hashlib.sha256(bill_ref.encode("ascii")).hexdigest()
        with self.db() as connection:
            row = connection.execute(
                "SELECT * FROM payments WHERE merchant=? AND bill_key=?", (merchant, bill_key),
            ).fetchone()
            if row:
                if row["amount_twd"] != amount:
                    raise Rejected("bill_amount_conflict")
                return self.public(row)
            if connection.execute(
                "SELECT 1 FROM payments WHERE state NOT IN ('simulated_paid', 'cancelled')"
            ).fetchone():
                raise Rejected("active_payment_exists")
            payment_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO payments (id, merchant, bill_key, amount_twd, state, updated_at)
                   VALUES (?, ?, ?, ?, 'awaiting_first', ?)""",
                (payment_id, merchant, bill_key, amount, self.clock()),
            )
            return self.public(self.find(connection, payment_id))

    def status(self, payment_id):
        with self.db() as connection:
            return self.public(self.find(connection, payment_id))

    def prompt_text(self, connection, row, stage):
        action = "同意開始付款流程" if stage == 1 else "銀行 App 已核准，繼續網頁流程"
        return f"{self.prompt_detail(connection, row)}\n第 {stage} 階段：{action}。請點 OK，或引用此訊息回覆 OK。"

    def prompt_detail(self, connection, row):
        return f"【模擬】{row['merchant']}，新臺幣 {row['amount_twd']} 元。"

    def check_row(self, row):
        self.policy.check(row["merchant"], row["amount_twd"])

    def prompt(self, payment_id):
        with self.db() as connection:
            row = self.find(connection, payment_id)
            stage = PENDING.get(row["state"])
            if stage is None:
                raise Rejected("approval_not_pending")
            self.check_row(row)
            now = self.clock()
            retry_key = row["token"]
            deadline = row["deadline"]
            sent_id = row["sent_id"]
            if retry_key is None or now > deadline:
                retry_key = str(uuid.uuid4())
                deadline = now + PROMPT_TTL
                sent_id = None
                connection.execute(
                    "UPDATE payments SET token=?, sent_id=NULL, sent_at=NULL, deadline=? WHERE id=?",
                    (retry_key, deadline, payment_id),
                )
            data = f"{self.prompt_prefix}:{stage}:{retry_key}"
            text = self.prompt_text(connection, row, stage)
            return {
                "mode": self.mode, "stage": stage, "retry_key": retry_key,
                "sent": sent_id is not None, "expires_at": deadline,
                "push": {
                    "to": self.policy.user,
                    "messages": [{
                        "type": "text",
                        "text": text,
                        "quickReply": {"items": [{"type": "action", "action": {
                            "type": "postback", "label": "OK", "data": data,
                        }}]},
                    }],
                },
            }

    def mark_sent(self, payment_id, retry_key, sent_id, sent_at):
        sent_id = message_id(sent_id)
        with self.db() as connection:
            row = self.find(connection, payment_id)
            now = self.clock()
            if (row["state"] not in PENDING or not row["token"] or row["token"] != retry_key
                    or now > row["deadline"]):
                raise Rejected("stale_prompt")
            if row["sent_id"] is not None:
                if row["sent_id"] != sent_id:
                    raise Rejected("prompt_already_registered")
                return {"registered": True}
            if (type(sent_at) is not int or
                    not row["deadline"] - PROMPT_TTL <= sent_at <= now):
                raise Rejected("invalid_send_time")
            if not connection.execute("INSERT OR IGNORE INTO line_prompts VALUES (?)", (sent_id,)).rowcount:
                raise Rejected("line_message_already_used")
            connection.execute(
                "UPDATE payments SET sent_id=?, sent_at=? WHERE id=?", (sent_id, sent_at, payment_id),
            )
            return {"registered": True}

    def webhook(self, body, signature, verify):
        if len(body) > WEBHOOK_LIMIT or not verify(body, signature):
            raise Rejected("invalid_line_signature")
        envelope = json.loads(body.decode("utf-8"))
        if not isinstance(envelope, dict) or envelope.get("destination") != self.policy.bot:
            raise Rejected("unexpected_line_destination")
        events = envelope.get("events")
        if not isinstance(events, list) or len(events) > 100:
            raise Rejected("invalid_line_events")
        with self.db() as connection:
            return {"approved": [
                result for event in events
                for result in [self.approve_event(connection, event)] if result is not None
            ]}

    def approve_event(self, connection, event):
        if not isinstance(event, dict) or event.get("mode") != "active":
            return None
        source = event.get("source")
        if not isinstance(source, dict) or source != {"type": "user", "userId": self.policy.user}:
            return None
        event_id = event.get("webhookEventId")
        timestamp = event.get("timestamp")
        if not matches(r"[0-9A-HJKMNP-TV-Z]{26}", event_id) or type(timestamp) is not int:
            return None
        row = connection.execute(
            "SELECT * FROM payments WHERE sent_id IS NOT NULL AND state IN ('awaiting_first','awaiting_final')"
        ).fetchone()
        now = self.clock()
        if row is None or not row["sent_at"] < timestamp <= min(now, row["deadline"]) or now > row["deadline"]:
            return None
        stage = PENDING[row["state"]]
        if stage == 2 and timestamp <= row["bank_at"]:
            return None
        if event.get("type") == "postback":
            postback = event.get("postback")
            if not isinstance(postback, dict) or postback.get("data") != f"{self.prompt_prefix}:{stage}:{row['token']}":
                return None
        elif event.get("type") == "message":
            message = event.get("message")
            if (not isinstance(message, dict) or message.get("type") != "text"
                    or message.get("text") != "OK" or message.get("quotedMessageId") != row["sent_id"]):
                return None
        else:
            return None
        self.check_row(row)
        if not connection.execute("INSERT OR IGNORE INTO line_events VALUES (?)", (event_id,)).rowcount:
            return None
        state = "approved_first" if stage == 1 else "approved_final"
        self.move(connection, row["id"], state, deadline=row["deadline"], bank_at=row["bank_at"])
        return self.public(self.find(connection, row["id"]))

    def advance(self, payment_id):
        transitions = {
            "approved_first": ("starting", "awaiting_bank", self.simulator.start),
            "approved_final": ("finishing", "simulated_paid", self.simulator.finish),
        }
        with self.db() as connection:
            row = self.find(connection, payment_id)
            if row["state"] == "awaiting_cvv":
                if self.clock() >= row["deadline"]:
                    self.move(connection, payment_id, "awaiting_first")
                return self.public(self.find(connection, payment_id))
            if row["state"] not in transitions:
                return self.public(row)
            self.policy.check(row["merchant"], row["amount_twd"])
            if self.clock() > row["deadline"]:
                pending = "awaiting_first" if row["state"] == "approved_first" else "awaiting_final"
                self.move(connection, payment_id, pending, bank_at=row["bank_at"])
                return self.public(self.find(connection, payment_id))
            if row["state"] == "approved_first" and self.policy.require_cvv:
                return self.public(row)
            claimed, completed, operation = transitions[row["state"]]
            self.move(connection, payment_id, claimed, bank_at=row["bank_at"])
        return self.perform(payment_id, completed, row["bank_at"], operation)

    def cvv_link(self, payment_id):
        with self.db() as connection:
            row = self.find(connection, payment_id)
            now = self.clock()
            if not self.policy.require_cvv or row["state"] != "approved_first" or now >= row["deadline"]:
                raise Rejected("cvv_not_available")
            self.check_row(row)
            request_id = secrets.token_hex(16)
            deadline = min(now + CVV_TTL, row["deadline"])
            self.move(connection, payment_id, "awaiting_cvv", deadline=deadline)
            connection.execute(
                "UPDATE payments SET token=? WHERE id=?",
                (self.cvv_request_key(request_id), payment_id),
            )
        return {"mode": self.mode, "url": f"{CVV_ORIGIN}{self.cvv_path}{request_id}", "expires_at": deadline}

    @staticmethod
    def cvv_request_key(request_id):
        if not matches(CVV_REQUEST_ID, request_id):
            raise Rejected("cvv_not_available")
        return hashlib.sha256(request_id.encode("ascii")).hexdigest()

    def find_cvv_request(self, connection, request_id):
        row = connection.execute(
            "SELECT * FROM payments WHERE token=? AND state='awaiting_cvv'",
            (self.cvv_request_key(request_id),),
        ).fetchone()
        if not self.policy.require_cvv or row is None or self.clock() >= row["deadline"]:
            raise Rejected("cvv_not_available")
        self.check_row(row)
        return row

    def cvv_details(self, request_id):
        with self.db() as connection:
            row = self.find_cvv_request(connection, request_id)
            return {"merchant": row["merchant"], "amount_twd": row["amount_twd"]}

    def submit_cvv(self, request_id, cvv):
        if not matches(r"[0-9]{3,4}", cvv):
            raise Rejected("invalid_cvv")
        with self.db() as connection:
            row = self.find_cvv_request(connection, request_id)
            payment_id = row["id"]
            self.move(connection, payment_id, "starting")
        return self.perform(payment_id, "awaiting_bank", None, self.simulator.start_with_cvv, cvv)

    def perform(self, payment_id, completed, bank_at, operation, *args):
        try:
            operation(self.db, payment_id, *args)
        except Exception:
            completed = "needs_review"
        finally:
            del args
        with self.db() as connection:
            self.move(connection, payment_id, completed, bank_at=bank_at)
            return self.public(self.find(connection, payment_id))

    def simulate_bank(self, payment_id):
        with self.db() as connection:
            row = self.find(connection, payment_id)
            if row["state"] != "awaiting_bank":
                raise Rejected("bank_confirmation_not_pending")
            self.policy.check(row["merchant"], row["amount_twd"])
            now = self.clock()
            changed = connection.execute(
                "UPDATE simulated_gateway SET bank_at=? WHERE id=? AND bank_at IS NULL AND paid=0",
                (now, payment_id),
            ).rowcount
            if changed != 1:
                raise Rejected("gateway_confirmation_missing")
            self.move(connection, payment_id, "awaiting_final", bank_at=now)
            return self.public(self.find(connection, payment_id))

    def cancel(self, payment_id):
        with self.db() as connection:
            row = self.find(connection, payment_id)
            if row["state"] not in {"awaiting_first", "approved_first", "awaiting_cvv", "cancelled"}:
                raise Rejected("cancellation_requires_review")
            if row["state"] != "cancelled":
                self.move(connection, payment_id, "cancelled")
            return self.public(self.find(connection, payment_id))


def canonical_bill_refs(value):
    refs = [value] if isinstance(value, str) else value
    if (type(refs) is not list or not 1 <= len(refs) <= 100
            or any(not matches(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", ref)
                   or ref.startswith("manual-simulation.") for ref in refs)
            or len(set(refs)) != len(refs)):
        raise Rejected("invalid_bill_refs")
    return sorted(refs)


def bill_scope(value):
    refs = canonical_bill_refs(value)
    return {"bill_ref": refs[0]} if len(refs) == 1 else {"bill_refs": refs}


def scope_refs(binding):
    if ("bill_ref" in binding) == ("bill_refs" in binding):
        raise Rejected("ambiguous_bill_scope")
    return canonical_bill_refs(binding.get("bill_refs", binding.get("bill_ref")))


def bill_identity(plate, refs):
    refs = canonical_bill_refs(refs)
    return hashlib.sha256(json.dumps(["fetc", plate, refs[0] if len(refs) == 1 else refs]).encode()).hexdigest()


def stored_bill_refs(scalar, encoded):
    try:
        raw=json.loads(encoded) if encoded is not None else [scalar]
        refs=canonical_bill_refs(raw)
        if raw!=refs or scalar!=(refs[0] if len(refs)==1 else ''):
            raise Rejected('stored_bill_scope_invalid')
        return refs
    except (ValueError, TypeError, Rejected):
        raise Rejected('stored_bill_scope_invalid') from None


def check_bill_overlap(connection, plate, refs, same_id=None):
    # Called under BEGIN IMMEDIATE by BOTH staging and activation. The JSON
    # column is the full persisted membership; old scalar rows remain valid.
    columns = {r[1] for r in connection.execute('PRAGMA table_info(live_bindings)')}
    if not columns:
        return
    membership = 'b.bill_refs' if 'bill_refs' in columns else 'NULL'
    for pid, old_plate, scalar, encoded in connection.execute(
            f"SELECT b.id,b.plate,b.bill_ref,{membership} FROM live_bindings b "
            "JOIN payments p ON p.id=b.id WHERE p.state!='cancelled'"):
        old_refs = stored_bill_refs(scalar, encoded)
        if old_plate == plate and set(refs).intersection(old_refs):
            if pid != same_id or old_refs != refs:
                raise Rejected('bill_overlap')


def stage_bill(directory, policy, bill):
    if bill["origin"] != "https://www.fetc.net.tw" or bill["merchant"] != "fetc":
        raise Rejected("merchant_not_allowed")
    amount = bill["amount_twd"]
    if (bill["currency"] != "TWD" or type(amount) is not int
            or not 1 <= amount <= policy.live_limit):
        raise Rejected("amount_not_allowed")
    if not policy.require_cvv:
        raise Rejected("live_cvv_required")
    if not matches(r"[A-Z0-9]{2,4}-[A-Z0-9]{2,4}", bill["plate"]):
        raise Rejected("invalid_plate")
    refs = scope_refs(bill)
    key = bill_identity(bill["plate"], refs)
    private_directory(directory)
    path = directory / "live-bills.sqlite3"
    if path.is_symlink():
        raise Rejected("unsafe_runtime")
    with closing(sqlite3.connect(path, isolation_level=None)) as connection, connection:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA fullfsync=ON")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS observed_bills (
                bill_key TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE, plate TEXT NOT NULL,
                amount_twd INTEGER NOT NULL CHECK(amount_twd > 0)
            )
        """)
        if 'bill_refs' not in {r[1] for r in connection.execute('PRAGMA table_info(observed_bills)')}:
            connection.execute('ALTER TABLE observed_bills ADD COLUMN bill_refs TEXT')
        row = connection.execute(
            "SELECT id, amount_twd, bill_refs, plate FROM observed_bills WHERE bill_key=?", (key,)
        ).fetchone()
        check_bill_overlap(connection, bill['plate'], refs, row[0] if row else None)
        if row is None:
            payment_id = str(uuid.uuid4())
            connection.execute("INSERT INTO observed_bills(bill_key,id,plate,amount_twd,bill_refs) VALUES (?,?,?,?,?)",
                               (key, payment_id, bill["plate"], amount, json.dumps(refs, separators=(',', ':'))))
        else:
            payment_id, previous_amount, encoded, observed_plate = row
            if (stored_bill_refs(refs[0] if len(refs)==1 else '', encoded) != refs
                    or observed_plate != bill["plate"]):
                raise Rejected("binding_mismatch")
            if previous_amount != amount:
                raise Rejected("bill_amount_conflict")
            connection.execute('UPDATE observed_bills SET bill_refs=COALESCE(bill_refs,?) WHERE id=?',
                               (json.dumps(refs,separators=(',', ':')), payment_id))
    return {"id": payment_id, "mode": "live", "state": "observed_only",
            "merchant": "fetc", "plate": bill["plate"], "currency": "TWD", "amount_twd": amount}


class LiveExecutor(Executor):
    mode = "live"

    def approve_event(self, connection, event):
        # Real money: only the button's postback approves. A typed "OK", even as a
        # reply to the card, never does (the gateway answers it with guidance).
        if not isinstance(event, dict) or event.get("type") != "postback":
            return None
        return super().approve_event(connection, event)
    prompt_prefix = "pe:live:v1"
    cvv_path = "/live/cvv/"
    card_id = (SITE.card or {}).get("card_id")
    last4 = (SITE.card or {}).get("last4")
    bank_name = SITE.bank["name"]

    def __init__(self, directory, policy, worker=None, clock=now_ms):
        if not self.card_id or not self.last4 or not SITE.cvv_origin:
            raise Rejected("site_not_configured")
        private_directory(directory)
        self.path = directory / "live-bills.sqlite3"
        if self.path.is_symlink():
            raise Rejected("unsafe_runtime")
        self.policy = policy
        self.worker = worker
        self.clock = clock
        with self.db() as connection:
            schema = SCHEMA.split("CREATE TABLE IF NOT EXISTS simulated_gateway")[0]
            connection.executescript("BEGIN IMMEDIATE;\n" + schema.replace("'simulated_paid'", "'paid'"))
            connection.execute("""CREATE TABLE IF NOT EXISTS live_bindings (
                id TEXT PRIMARY KEY REFERENCES payments(id), bill_ref TEXT NOT NULL, plate TEXT NOT NULL,
                provider_ref TEXT UNIQUE, bank_ref TEXT UNIQUE, receipt TEXT UNIQUE)""")
            if 'bill_refs' not in {r[1] for r in connection.execute('PRAGMA table_info(live_bindings)')}:
                connection.execute('ALTER TABLE live_bindings ADD COLUMN bill_refs TEXT')
            observed_columns={r[1] for r in connection.execute('PRAGMA table_info(observed_bills)')}
            if observed_columns and 'bill_refs' not in observed_columns:
                connection.execute('ALTER TABLE observed_bills ADD COLUMN bill_refs TEXT')

    def check_row(self, row):
        if (row["merchant"] != "fetc" or not self.policy.require_cvv
                or not 1 <= row["amount_twd"] <= self.policy.live_limit):
            raise Rejected("live_policy_denied")

    def propose(self, merchant, bill_ref, amount):
        raise Rejected("observed_bill_required")

    def simulate_bank(self, payment_id):
        raise Rejected("live_bank_evidence_required")

    def binding(self, connection, row):
        bound = connection.execute("SELECT * FROM live_bindings WHERE id=?", (row["id"],)).fetchone()
        if not bound:
            raise Rejected("binding_missing")
        refs = stored_bill_refs(bound['bill_ref'],bound['bill_refs'])
        return {"payment_id": row["id"], "origin": "https://www.fetc.net.tw", "merchant": "fetc",
                "plate": bound["plate"], **bill_scope(refs), "currency": "TWD",
                "amount_twd": row["amount_twd"], "card_id": self.card_id, "last4": self.last4}

    def activate(self, payment_id, bill_ref):
        if self.worker is None:
            raise Rejected("controlled_browser_unavailable")
        with self.db() as connection:
            row = connection.execute("SELECT * FROM observed_bills WHERE id=?", (payment_id,)).fetchone()
            if row is None:
                raise Rejected("observation_missing")
            refs = canonical_bill_refs(bill_ref)
            key = bill_identity(row['plate'], refs)
            if key != row["bill_key"]:
                raise Rejected("binding_mismatch")
            if stored_bill_refs(refs[0] if len(refs)==1 else '', row['bill_refs']) != refs:
                raise Rejected('binding_mismatch')
            if row['bill_refs'] is None:
                connection.execute('UPDATE observed_bills SET bill_refs=? WHERE id=?',
                                   (json.dumps(refs,separators=(',', ':')),payment_id))
            self.check_row({"merchant": "fetc", "amount_twd": row["amount_twd"]})
            check_bill_overlap(connection, row['plate'], refs, payment_id)
            existing = connection.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
            if existing:
                return self.public(existing)
            if connection.execute("SELECT 1 FROM payments WHERE state NOT IN ('cancelled','paid')").fetchone():
                raise Rejected("active_payment_exists")
            connection.execute("""INSERT INTO payments(id,merchant,bill_key,amount_twd,state,updated_at)
                VALUES (?,'fetc',?,?,'awaiting_first',?)""", (payment_id, key, row["amount_twd"], self.clock()))
            connection.execute("INSERT INTO live_bindings(id,bill_ref,plate,bill_refs) VALUES (?,?,?,?)",
                               (payment_id, refs[0] if len(refs) == 1 else '', row["plate"],
                                json.dumps(refs, separators=(',', ':'))))
            payment = self.find(connection, payment_id)
            self.verify_checkout(self.binding(connection, payment))
            return self.public(payment)

    def verify_checkout(self, binding):
        actual = self.worker.checkout(binding["payment_id"]) if self.worker is not None else None
        if not self.matches_evidence(actual, binding):
            raise Rejected("checkout_binding_mismatch")

    @staticmethod
    def matches_evidence(actual, expected):
        return (type(actual) is dict and actual == expected
                and all(type(actual[key]) is type(value) for key, value in expected.items()))

    # LINE buttons card text limit (no title / image). The Hermes runtime
    # turns this text into one card with a single button.
    PROMPT_TEXT_MAX = 160

    def prompt_text(self, connection, row, stage):
        """Short owner-facing card text: plate, bills, amount, card, and what to
        do. No internal ids or explanations."""
        amount = row["amount_twd"]
        if stage == 2:
            return f"請到{self.bank_name} App 核准 NT${amount}\n核准後按下方按鈕"
        bound = self.binding(connection, row)
        refs = scope_refs(bound)
        head = f"確認付款 {bound['plate']}\n"
        tail = f"\n刷卡 NT${amount}（{self.bank_name} ••••{self.last4}）"
        text = head + "帳單 " + ", ".join(refs) + tail
        if len(text) > self.PROMPT_TEXT_MAX:
            text = head + f"帳單 {len(refs)} 張" + tail
        return text

    def cvv_link(self, payment_id):
        if self.worker is None:
            raise Rejected("controlled_browser_unavailable")
        return super().cvv_link(payment_id)

    def cvv_details(self, request_id):
        with self.db() as connection:
            row = self.find_cvv_request(connection, request_id)
            bound = self.binding(connection, row)
            return {"mode": self.mode, "merchant": "遠通電收", "amount_twd": row["amount_twd"],
                    "plate": bound["plate"]}

    @staticmethod
    def reference(value):
        if not matches(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
            raise Rejected("provider_reference_missing")
        return value

    def submit_cvv(self, request_id, cvv):
        if self.worker is None or not matches(r"[0-9]{3,4}", cvv):
            raise Rejected("cvv_not_available")
        with self.db() as connection:
            row = self.find_cvv_request(connection, request_id)
            binding = self.binding(connection, row)
            self.move(connection, row["id"], "starting", deadline=row["deadline"])
        try:
            self.verify_checkout(binding)
            provider_ref = self.reference(self.worker.start_once(binding, cvv))
            with self.db() as connection:
                connection.execute("UPDATE live_bindings SET provider_ref=? WHERE id=?", (provider_ref,row["id"]))
                self.move(connection, row["id"], "awaiting_bank")
        except Exception:
            self.freeze(row["id"])
        return self.status(row["id"])

    def freeze(self, payment_id):
        with self.db() as connection:
            self.move(connection, payment_id, "needs_review")

    def advance(self, payment_id):
        with self.db() as connection:
            row = self.find(connection, payment_id)
            state = row["state"]
            if state in {"approved_first", "awaiting_cvv", "approved_final"} and self.clock() >= row["deadline"]:
                state = "awaiting_final" if state == "approved_final" else "awaiting_first"
                self.move(connection, payment_id, state, bank_at=row["bank_at"])
                return self.public(self.find(connection, payment_id))
            if state not in {"awaiting_bank", "approved_final"}:
                return self.public(row)
            self.check_row(row)
            if self.worker is None:
                raise Rejected("controlled_browser_unavailable")
            binding = self.binding(connection, row)
            refs = connection.execute("SELECT provider_ref,bank_ref FROM live_bindings WHERE id=?",
                                      (payment_id,)).fetchone()
            provider_ref = self.reference(refs["provider_ref"])
            expected = {**binding, "provider_ref": provider_ref}
            if state == "awaiting_bank":
                try:
                    proof = self.worker.bank_approval(expected)
                    if proof is None:
                        return self.public(row)
                    bank_ref = self.reference(proof.get("bank_ref"))
                    if not self.matches_evidence(proof, {**expected, "bank_ref": bank_ref, "result": "app_approved"}):
                        raise Rejected("bank_evidence_mismatch")
                    connection.execute("UPDATE live_bindings SET bank_ref=? WHERE id=?", (bank_ref,payment_id))
                    self.move(connection, payment_id, "awaiting_final", bank_at=self.clock())
                except Exception:
                    self.move(connection, payment_id, "needs_review")
                return self.public(self.find(connection, payment_id))
            expected["bank_ref"] = self.reference(refs["bank_ref"])
            self.move(connection, payment_id, "finishing", bank_at=row["bank_at"])
        try:
            approval = self.worker.bank_approval({key: value for key, value in expected.items() if key != "bank_ref"})
            if not self.matches_evidence(approval, {**expected, "result": "app_approved"}):
                raise Rejected("bank_evidence_mismatch")
            self.worker.resume_existing_challenge(expected)
            proof = self.worker.reconcile_read_only(expected)
            receipt = self.reference(proof.get("receipt"))
            if not self.matches_evidence(proof, {**expected, "receipt": receipt, "result": "paid", "remaining_twd": 0}):
                raise Rejected("receipt_mismatch")
            with self.db() as connection:
                connection.execute("UPDATE live_bindings SET receipt=? WHERE id=?", (receipt,payment_id))
                self.move(connection, payment_id, "paid", bank_at=row["bank_at"])
        except Exception:
            self.freeze(payment_id)
        return self.status(payment_id)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected("invalid_command")


FIELDS = {
    "stage-live-bill": {"origin", "merchant", "plate", "bill_ref", "currency", "amount_twd"},
    "propose": {"merchant", "bill_ref", "amount_twd"},
    "status": {"payment_id"},
    "prompt": {"payment_id"},
    "mark-sent": {"payment_id", "retry_key", "message_id", "sent_at"},
    "advance": {"payment_id"},
    "cvv-link": {"payment_id"},
    "simulate-bank": {"payment_id"},
    "cancel": {"payment_id"},
}


def private_json(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > 65536):
        raise Rejected("unsafe_configuration")
    return json.loads(path.read_bytes())


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    parser = Parser()
    parser.add_argument("command", choices=FIELDS)
    command = parser.parse_args().command
    limit = 8192
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) > limit:
        raise Rejected("invalid_request")
    request = json.loads(raw)
    allowed = [FIELDS[command]]
    if command == 'stage-live-bill':
        allowed.append((FIELDS[command] - {'bill_ref'}) | {'bill_refs'})
    if not isinstance(request, dict) or request.keys() not in allowed:
        raise Rejected("invalid_request")
    if "payment_id" in request and not matches(r"[0-9a-f-]{36}", request["payment_id"]):
        raise Rejected("invalid_payment_id")
    private_directory(PRIVATE_DIR)
    policy = Policy(private_json(PRIVATE_DIR / "policy.json"))
    if command == "stage-live-bill":
        return stage_bill(PRIVATE_DIR, policy, request)
    executor = Executor(PRIVATE_DIR, policy)
    payment_id = request.get("payment_id")
    if command == "propose":
        return executor.propose(request["merchant"], request["bill_ref"], request["amount_twd"])
    if command == "mark-sent":
        return executor.mark_sent(payment_id, request["retry_key"], request["message_id"], request["sent_at"])
    return getattr(executor, command.replace("-", "_"))(payment_id)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except Rejected as error:
        print(json.dumps({"error": str(error)}))
        sys.exit(1)
    except (Exception, KeyboardInterrupt):
        print('{"error":"executor_unavailable_or_invalid_input"}')
        sys.exit(1)
