#!/usr/bin/env python3
"""fetc-autopay 安裝精靈（互動式，在終端機執行）。

    python3 tools/setup.py            一步一步安裝與設定
    python3 tools/setup.py --check    只檢查目前狀態，不做任何修改
    python3 tools/setup.py --step 名稱  只跑其中一步（名稱見 --check 的輸出）

每一步先檢查是否已完成；已完成的會問你要不要重做。任何會覆寫既有檔案、
重啟服務或建立排程的動作，都會先問你。卡號、安全碼、車主證號只用隱藏輸入，
不會顯示在畫面上，也不會寫進記錄。

只用 Python 標準函式庫，macOS 內建的 python3 就能執行。
"""
import argparse
import getpass
import json
import os
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / 'skill/fetc-query/scripts'))
import fetc_mode  # noqa: E402  (stdlib only; shared with the skill)
PLATE = re.compile(r'[A-Z0-9]{2,4}-[A-Z0-9]{2,4}')
LINE_ID = re.compile(r'U[0-9a-f]{32}')
LINE_BASIC_ID = re.compile(r'@[0-9a-z]{4,20}')
ORIGIN = re.compile(r'https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+')
CRON = re.compile(r'[0-9*/,-]+( [0-9*/,-]+){4}')
CVV_PORT = 8651
CVV_LABEL = 'local.fetc-autopay.cvv'
DEFAULT_SCHEDULE = '0 11 * * 1,3,5'
DEFAULT_LIMIT = 1000
APP_FILES = ('executor.py', 'cvv_web.py', 'chrome_worker.py', 'site_config.py')
TAISHIN = {
    'code': '812', 'name': '台新', 'option_pattern': '台新',
    'push_method_pattern': 'Richart.*推播', 'issuer_origin': 'https://webauthen.nccc.com.tw',
    'app_name': '台新 Richart Life App',
}

LINE_HELP = """\
這套系統要透過 LINE 通知你、讓你按按鈕核准付款，所以 Hermes 必須先接好
LINE 官方帳號（Messaging API）。目前還沒設定好。

你可以把下面這段交給你的 AI（例如 Claude Code），請它幫你設定：

------------------------------------------------------------------
請幫我把 Hermes 接上 LINE（default profile）：
1. 在 LINE Developers 建立 Provider 與 Messaging API channel，取得
   Channel secret 與 Channel access token（long-lived）。
2. 寫入 ~/.hermes/.env：LINE_CHANNEL_SECRET、LINE_CHANNEL_ACCESS_TOKEN、
   LINE_ALLOWED_USERS（我自己的 LINE user ID，U 開頭 33 碼）、
   LINE_PUBLIC_URL（對外 HTTPS 網址，例如 Cloudflare Tunnel 或 ngrok）。
3. 讓對外網址轉到 Hermes 的 LINE webhook（預設 127.0.0.1:8646），並在
   LINE Developers 把 Webhook URL 設成 <LINE_PUBLIC_URL>/line/webhook、
   開啟 Use webhook、關閉自動回覆訊息。
4. 重啟 Hermes gateway，確認我傳訊息給機器人會收到回覆。
------------------------------------------------------------------

設定好之後，再執行一次 python3 tools/setup.py。"""

TUNNEL_HELP = """\
安全碼（CVV）輸入頁需要一個對外的 HTTPS 網址，轉到這台 Mac 的
http://127.0.0.1:{port}。可以和 LINE 共用同一個 tunnel：
  ・Cloudflare Tunnel：新增一個子網域（例如 pay.你的網域）→ http://127.0.0.1:{port}。
    不要替這個網址開 Cloudflare Access／「Protect with Access」，
    否則 LINE 裡的連結會打不開。
  ・ngrok：在同一個網域用路徑分流，或另開一個網域。
設定好之後執行：python3 tools/setup.py --step cvv_service"""

FLOW_A_PROMPT = """排程執行 fetc-query 技能的「流程 A：排程初查」，只查詢、不付款。依 vehicles.json 的順序逐車處理，使用一般 Chrome／AppleScript。

0. 先執行 scripts/fetc_mode.py，記下 mode（query 或 query_and_pay）。
1. 只有 query_and_pay：執行 scripts/fetc_clear_stuck.py（卡住的交易備份後刪除，不當阻擋），再執行 fetc_waiting.py check；回 held 才停止並簡短回報。
2. 只有 query_and_pay：確認 http://127.0.0.1:{port}/line/fetc-payment/health 的 started、live_available 為 true、waiting_flow_version=1；不符就回報「付款流程未啟用」並停止，不得自寫推播。
3. 開新的遠通分頁，用 fetc_car_form.py、fetc_query.py submit／read 查詢該車。0 元且頁面明確顯示查無欠費：登出，換下一台。有欠費時：query_and_pay 用 fetc_waiting.py notice 發一次［現在處理］／［稍後］（--total 填查詢欠費），然後結束本次排程，不查下一台；query 只記下車牌、帳單張數與查詢欠費，登出，換下一台。讀不到金額是未知，不是 0。
4. 排程內禁止：開付款頁、執行 fetc_live_start.py、建立交易、產生安全碼連結、等待本人回覆、自寫推播。
5. 結束前執行 scripts/fetc_tabs.py cleanup。

最後回覆會送到本人 LINE：有送出按鈕卡片時只寫 [SILENT]；其他情況依技能「回報」一節的固定一行格式。"""


class Abort(Exception):
    """Stop the wizard with a message for the user (not a crash)."""


class Paths:
    def __init__(self, home):
        self.home = Path(home)
        self.private = self.home / 'Library/Application Support/PaymentExecutor'
        self.app = self.private / 'app'
        self.venv = self.private / 'venv'
        self.native = self.private / 'native-security'
        self.config = self.private / 'config.json'
        self.policy = self.private / 'policy.json'
        self.access = self.private / 'access.json'
        self.vault = self.private / 'card.aesgcm'
        self.hermes = self.home / '.hermes'
        self.hermes_env = self.hermes / '.env'
        self.skill = self.hermes / 'skills/fetc-query'
        self.plugin = self.hermes / 'plugins/fetc-payment'
        self.vehicles = self.skill / 'vehicles.json'
        self.owner = self.home / '.config/fetc-autopay/owner.json'
        self.settings = self.home / '.config/fetc-autopay/settings.json'
        self.agent_plist = self.home / 'Library/LaunchAgents' / (CVV_LABEL + '.plist')


class Console:
    """Terminal I/O. Tests replace it with a scripted fake."""

    def say(self, text=''):
        print(text)

    def ask(self, prompt, default=None):
        suffix = f'［{default}］' if default not in (None, '') else ''
        value = input(f'{prompt}{suffix}：').strip()
        return value or (default if default is not None else '')

    def secret(self, prompt):
        return getpass.getpass(f'{prompt}（輸入時不會顯示）：').strip()

    def confirm(self, prompt, default=True):
        hint = 'Y/n' if default else 'y/N'
        while True:
            value = input(f'{prompt} [{hint}]：').strip().lower()
            if not value:
                return default
            if value in ('y', 'yes', '是', '好'):
                return True
            if value in ('n', 'no', '否', '不'):
                return False


class Runner:
    """Runs external commands. Tests replace it with a fake."""

    def run(self, cmd, check=True, interactive=False, timeout=600, env=None):
        if interactive:  # fully attached to the terminal (its own prompts + hidden card input)
            p = subprocess.run(cmd, timeout=timeout, env=env, text=True)
        else:
            p = subprocess.run(cmd, timeout=timeout, env=env, capture_output=True, text=True)
        if check and p.returncode != 0:
            raise Abort('指令失敗：%s\n%s' % (' '.join(map(str, cmd[:3])), (p.stderr or p.stdout or '')[-800:]))
        return p

    def which(self, name):
        return shutil.which(name)

    def http(self, url, headers=None, timeout=10):
        """(status, body) or (None, error text)."""
        req = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(65536).decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            return e.code, ''
        except Exception as e:  # noqa: BLE001 — reported to the user, never fatal here
            return None, type(e).__name__


# -- small file helpers ---------------------------------------------------------
def read_env(path):
    values = {}
    try:
        lines = Path(path).read_text('utf-8').splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip().strip('"\'')
    return values


def set_env_value(path, key, value):
    """Add or replace KEY=value in a .env file, keeping its permissions."""
    path = Path(path)
    lines = path.read_text('utf-8').splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if line.split('=', 1)[0].strip() == key:
            if not done:
                out.append(f'{key}={value}')
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f'{key}={value}')
    write_private(path, '\n'.join(out) + '\n', mode=(path.stat().st_mode & 0o777) if path.exists() else 0o600)


def write_private(path, text, mode=0o600):
    """Atomic write; parent created 700 if missing."""
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.setup-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_json(path, data, mode=0o600):
    write_private(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n', mode)


def load_json(path):
    try:
        return json.loads(Path(path).read_text('utf-8'))
    except (OSError, ValueError):
        return None


def copy_file(src, dst, mode):
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    os.chmod(dst, mode)


def same_tree(src, dst, ignore=()):
    """True when every file under src exists with identical bytes under dst."""
    for f in src.rglob('*'):
        rel = f.relative_to(src)
        if f.is_dir() or any(part in ignore for part in rel.parts) or f.suffix == '.pyc':
            continue
        g = dst / rel
        if not g.is_file() or g.read_bytes() != f.read_bytes():
            return False
    return True


def find_python(runner):
    """A python >= 3.10 for the PaymentExecutor venv (macOS' own python3 is older)."""
    candidates = [runner.which(n) for n in ('python3.13', 'python3.12', 'python3.11', 'python3.10', 'python3')]
    candidates += [str(p) for p in sorted(Path.home().glob('.hermes/tools/python-3.*/bin/python3'))]
    for c in candidates:
        if not c:
            continue
        p = runner.run([c, '-c', 'import sys;print(sys.version_info[:2]>=(3,10))'], check=False, timeout=30)
        if p.returncode == 0 and p.stdout.strip() == 'True':
            return c
    return None


# -- the wizard -----------------------------------------------------------------
class Wizard:
    STEPS = ('mode', 'prerequisites', 'install_files', 'vehicles', 'owner_id', 'card', 'line_policy',
             'site_config', 'cvv_service', 'hermes', 'schedule')
    PAY_ONLY = ('card', 'site_config', 'cvv_service')
    TITLES = {
        'mode': '使用模式', 'prerequisites': '必備條件', 'install_files': '安裝程式檔案', 'vehicles': '車輛清單',
        'owner_id': '車主證號', 'card': '信用卡', 'line_policy': 'LINE 設定',
        'site_config': '安全碼網址與銀行', 'cvv_service': '安全碼頁服務', 'hermes': 'Hermes 設定',
        'schedule': '自動查詢排程',
    }

    def __init__(self, home=None, console=None, runner=None, repo=REPO, system=None):
        self.p = Paths(home or Path.home())
        self.io = console or Console()
        self.run = runner or Runner()
        self.repo = Path(repo)
        self.system = system or platform.system()

    # -- mode --------------------------------------------------------------------
    def settings(self):
        return fetc_mode.load_settings(self.p.settings)

    def pays(self):
        return fetc_mode.pays(self.p.settings)

    # -- status (used by --check and to skip finished steps) ----------------
    def status(self):
        """True/False per step; None for a payment step that query-only mode skips."""
        p = self.p
        cfg = load_json(p.config) or {}
        env = read_env(p.hermes_env)
        settings = self.settings()
        if not self.pays():
            return {
                'mode': settings.get('mode') in fetc_mode.MODES,
                'prerequisites': self.system == 'Darwin' and p.hermes.is_dir() and bool(env.get('LINE_CHANNEL_ACCESS_TOKEN')),
                'install_files': (p.skill / 'scripts/fetc_mode.py').is_file(),
                'vehicles': bool((load_json(p.vehicles) or {}).get('vehicles')),
                'owner_id': p.owner.is_file(),
                'card': None, 'site_config': None, 'cvv_service': None,
                'line_policy': bool(LINE_ID.fullmatch(str(settings.get('line_user_id', '')))),
                'hermes': bool(settings.get('hermes_ready')),
                'schedule': bool(settings.get('schedule_job_id')),
            }
        return {
            'mode': True,
            'prerequisites': self.system == 'Darwin' and p.hermes.is_dir() and bool(env.get('LINE_CHANNEL_ACCESS_TOKEN')),
            'install_files': all((p.app / f).is_file() for f in APP_FILES) and p.native.is_file()
                             and (p.venv / 'bin/python').exists() and (p.skill / 'SKILL.md').is_file()
                             and (p.plugin / 'plugin.yaml').is_file(),
            'vehicles': bool((load_json(p.vehicles) or {}).get('vehicles')),
            'owner_id': p.owner.is_file(),
            'card': p.vault.is_file(),
            'line_policy': p.policy.is_file(),
            'site_config': bool(cfg.get('cvv_origin') and cfg.get('card')) and p.access.is_file(),
            'cvv_service': p.agent_plist.is_file(),
            'hermes': 'fetc-payment' in self.enabled_plugins(),
            'schedule': bool((cfg.get('hermes') or {}).get('schedule_job_id')),
        }

    def enabled_plugins(self):
        try:
            text = (self.p.hermes / 'config.yaml').read_text('utf-8')
        except OSError:
            return set()
        m = re.search(r'^plugins:\s*\n\s+enabled:\s*\n((?:\s+- .+\n)+)', text, re.M)
        return {line.strip()[2:].strip() for line in m.group(1).splitlines()} if m else set()

    def report(self):
        done = self.status()
        self.io.say('目前狀態：')
        self.io.say('  模式：%s' % ('查詢＋付款' if self.pays() else '只查詢'))
        for name in self.STEPS:
            mark = '–' if done[name] is None else ('✓' if done[name] else '·')
            note = '（只查詢模式不需要）' if done[name] is None else ''
            self.io.say('  %s %-14s %s%s' % (mark, name, self.TITLES[name], note))
        return done

    def main(self, only=None):
        self.io.say('fetc-autopay 安裝精靈。隨時可以按 Control-C 中止，已完成的步驟不會遺失。\n')
        for name in self.STEPS:
            if only and name != only:
                continue
            done = self.status()  # the mode step can change what the later steps need
            if done[name] is None:
                if only:
                    raise Abort('目前是「只查詢」模式，不需要這一步。要改成查詢＋付款，請執行：'
                                'python3 tools/setup.py --step mode')
                continue
            self.io.say('\n== %s ==' % self.TITLES[name])
            if done.get(name) and name != 'prerequisites' and not only:
                if not self.io.confirm('這一步之前已經完成。要重做嗎？', default=False):
                    continue
            getattr(self, 'step_' + name)()
        self.io.say('\n全部完成。到 LINE 傳「依照 fetc-query 技能的流程 A 跑一次」給機器人，試查一次。')

    # -- 0. mode -------------------------------------------------------------
    def step_mode(self):
        current = self.settings().get('mode')
        self.io.say('這套系統有兩種用法：')
        self.io.say('  1. 只查詢：定期查遠通欠費，用 LINE 通知你，自己去繳。不需要信用卡。')
        self.io.say('  2. 查詢＋付款：有欠費時，你在 LINE 按鈕核准、輸入安全碼、在銀行 App 核准後，')
        self.io.say('     由系統代你刷卡繳費。需要信用卡、安全碼網址，以及 Xcode Command Line Tools。')
        default = '2' if current == fetc_mode.QUERY_AND_PAY else '1'
        while True:
            choice = self.io.ask('要用哪一種？輸入 1 或 2', default=default)
            if choice in ('1', '2'):
                break
            self.io.say('請輸入 1 或 2。')
        mode = fetc_mode.QUERY_AND_PAY if choice == '2' else fetc_mode.QUERY
        fetc_mode.save_settings({'mode': mode}, self.p.settings)
        if mode == fetc_mode.QUERY and current == fetc_mode.QUERY_AND_PAY:
            self.io.say('已改成只查詢。已安裝的付款元件和卡片不會刪除，但不會再用到。')
        else:
            self.io.say('已設定：%s。之後想改，執行 python3 tools/setup.py --step mode。'
                        % ('查詢＋付款' if mode == fetc_mode.QUERY_AND_PAY else '只查詢'))

    # -- 1. prerequisites ----------------------------------------------------
    def step_prerequisites(self):
        problems = []
        if self.system != 'Darwin':
            raise Abort('這套系統只能在 macOS 上執行（控制 Chrome 與卡片保管都用到 macOS 專屬功能）。')
        if not Path('/Applications/Google Chrome.app').exists():
            problems.append('沒有找到 Google Chrome（/Applications/Google Chrome.app）。')
        if not self.run.which('hermes') or not self.p.hermes.is_dir():
            problems.append('沒有找到 Hermes（hermes 指令與 ~/.hermes）。請先安裝 Hermes 並完成第一次設定。')
        if self.pays():
            if not self.run.which('swiftc') and self.run.run(['xcrun', '--find', 'swiftc'], check=False).returncode != 0:
                problems.append('沒有 Swift 編譯器。請執行 xcode-select --install 安裝 Command Line Tools。')
            if not find_python(self.run):
                problems.append('需要 Python 3.10 以上（macOS 內建的版本太舊）。可用 Homebrew：brew install python。')
        if problems:
            raise Abort('還缺這些東西：\n  ・' + '\n  ・'.join(problems))
        env = read_env(self.p.hermes_env)
        missing = [k for k in ('LINE_CHANNEL_SECRET', 'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_PUBLIC_URL') if not env.get(k)]
        if missing:
            raise Abort(LINE_HELP)
        self.io.say('開始前請確認：')
        self.io.say('  ・這台 Mac 要一直開機，而且保持登入（不能只停在登入畫面）。')
        self.io.say('  ・Chrome 選單「顯示方式 → 開發者 → 允許來自 Apple 事件的 JavaScript」已勾選。')
        if self.pays():
            self.io.say('  ・目前只有台新信用卡完整實測過；其他銀行的步驟大致相同，但沒有驗證。')
        if not self.io.confirm('以上都沒問題？'):
            raise Abort('準備好之後再執行一次。')
        if env.get('LINE_SLOW_RESPONSE_THRESHOLD') != '0' and self.io.confirm(
                '建議關掉 LINE 的「Still thinking」卡片（它會讓較慢的回覆看起來卡住）。要關掉嗎？'):
            set_env_value(self.p.hermes_env, 'LINE_SLOW_RESPONSE_THRESHOLD', '0')
            self.io.say('已設定，Hermes 重啟後生效（第 9 步會重啟）。')

    # -- 2. files --------------------------------------------------------------
    def step_install_files(self):
        p, src = self.p, self.repo
        if not self.pays():
            self.install_skill(src / 'skill/fetc-query')
            self.io.say('查詢技能已安裝。')
            return
        p.private.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(p.private, 0o700)
        for name in APP_FILES:
            copy_file(src / 'payment-executor' / name, p.app / name, 0o600)
        os.chmod(p.app, 0o700)
        copy_file(src / 'payment-executor/AddCard.command', p.private / 'AddCard.command', 0o700)
        self.io.say('建置卡片保管程式（native-security），約需一分鐘…')
        self.run.run([str(src / 'tools/build_native.sh'), str(p.native)])
        if not (p.venv / 'bin/python').exists():
            py = find_python(self.run)
            if not py:
                raise Abort('需要 Python 3.10 以上。')
            self.io.say('建立 Python 環境並安裝套件…')
            self.run.run([py, '-m', 'venv', str(p.venv)])
        self.run.run([str(p.venv / 'bin/python'), '-m', 'pip', 'install', '--quiet', '-r',
                      str(src / 'payment-executor/requirements.txt')])
        skill_src = src / 'skill/fetc-query'
        self.install_skill(skill_src)
        copy_dir = p.plugin
        if copy_dir.exists():
            shutil.rmtree(copy_dir)
        shutil.copytree(skill_src / 'plugin', copy_dir)
        self.io.say('程式檔案已安裝。')

    def install_skill(self, skill_src):
        if self.p.skill.exists() and not same_tree(skill_src, self.p.skill, ignore=('plugin', 'tests')):
            if not self.io.confirm('Hermes 裡已經有 fetc-query 技能，要更新成這個版本嗎？（車輛清單會保留）'):
                raise Abort('沒有更新技能，安裝停止。')
        self.copy_skill(skill_src)

    def copy_skill(self, skill_src):
        keep = self.p.vehicles.read_bytes() if self.p.vehicles.is_file() else None
        if self.p.skill.exists():
            self.run.run(['hermes', 'curator', 'unlock', 'fetc-query'], check=False)
            shutil.rmtree(self.p.skill)
        shutil.copytree(skill_src, self.p.skill, ignore=shutil.ignore_patterns('plugin', '__pycache__', 'vehicles.json'))
        if keep is not None:
            self.p.vehicles.write_bytes(keep)

    # -- 3. vehicles -----------------------------------------------------------
    def step_vehicles(self):
        old = (load_json(self.p.vehicles) or {}).get('vehicles') or []
        if old:
            self.io.say('目前的車輛：' + '、'.join(v['plate'] for v in old))
        self.io.say('依查詢順序輸入車牌（例如 ABC-1234），全部輸入完直接按 Return。')
        vehicles = []
        while True:
            plate = self.io.ask('第 %d 台車牌' % (len(vehicles) + 1)).upper()
            if not plate:
                if vehicles:
                    break
                self.io.say('至少要一台。')
                continue
            if not PLATE.fullmatch(plate):
                self.io.say('格式不對，要像 ABC-1234（英數字，中間一個減號）。')
                continue
            if plate in (v['plate'] for v in vehicles):
                self.io.say('這台已經輸入過了。')
                continue
            alias = self.io.ask('這台車的暱稱（例如 家用車）', default=plate)
            vehicles.append({'alias': alias, 'plate': plate})
        write_json(self.p.vehicles, {'vehicles': vehicles}, mode=0o600)
        self.io.say('已儲存 %d 台車。' % len(vehicles))

    # -- 4. owner id -----------------------------------------------------------
    def step_owner_id(self):
        sys.path.insert(0, str(self.repo / 'skill/fetc-query/scripts'))
        import fetc_owner
        self.io.say('遠通查詢要填車主的身分證字號（公司車填統一編號）。')
        self.io.say('它只存在這台 Mac 的私人檔案（%s，只有你能讀），只在查詢時填進遠通網頁。' % self.p.owner)
        for _ in range(3):
            first = self.io.secret('車主身分證字號或統一編號').upper()
            if not fetc_owner.valid_cin(first):
                self.io.say('格式不對：身分證是 1 個英文字母加 9 個數字；統一編號是 8 個數字。')
                continue
            if self.io.secret('再輸入一次確認').upper() != first:
                self.io.say('兩次輸入不一樣，請重新輸入。')
                continue
            fetc_owner.save_owner_cin(first, self.p.owner)
            self.io.say('已儲存。')
            return
        raise Abort('車主證號沒有設定完成。')

    # -- 5. card -----------------------------------------------------------------
    def card_summary(self):
        p = self.run.run([str(self.p.native), 'vault-summary'], check=False)
        try:
            summary = json.loads((p.stdout or '').strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None
        ok = (isinstance(summary, dict) and isinstance(summary.get('card_id'), str)
              and re.fullmatch(r'[0-9]{4}', str(summary.get('last4', ''))) and summary.get('bank'))
        return summary if ok else None

    def step_card(self):
        if self.p.vault.is_file():
            summary = self.card_summary()
            if summary:
                self.io.say('已經有一張卡：%s ••••%s。要換卡，請先自行刪除 %s 再執行這一步。'
                            % (summary['bank'], summary['last4'], self.p.vault))
                return
        self.io.say('接下來輸入信用卡資料，存進這台 Mac 的加密保管庫（鑰匙圈保護）。')
        self.io.say('每一欄都是隱藏輸入；安全碼（CVV）不用現在輸入，每次付款時才在網頁輸入，也不會被儲存。')
        self.io.say('如果 macOS 跳出鑰匙圈授權視窗，請選「允許」。')
        if not self.io.confirm('開始輸入？'):
            raise Abort('沒有設定信用卡。')
        self.run.run([str(self.p.native), 'vault-create'], interactive=True)
        summary = self.card_summary()
        if not summary:
            raise Abort('卡片沒有存成功，請再執行一次這一步。')
        self.io.say('已儲存：%s ••••%s。' % (summary['bank'], summary['last4']))

    # -- 6. LINE + policy ----------------------------------------------------------
    def step_line_policy(self):
        env = read_env(self.p.hermes_env)
        status, body = self.run.http('https://api.line.me/v2/bot/info',
                                     {'Authorization': 'Bearer ' + env.get('LINE_CHANNEL_ACCESS_TOKEN', '')})
        bot = (json.loads(body).get('userId') if status == 200 else None) if body else None
        if not bot or not LINE_ID.fullmatch(bot):
            raise Abort('讀不到 LINE 機器人資料（HTTP %s）。請確認 ~/.hermes/.env 的 LINE_CHANNEL_ACCESS_TOKEN。' % status)
        allowed = [u for u in env.get('LINE_ALLOWED_USERS', '').split(',') if LINE_ID.fullmatch(u.strip())]
        user = allowed[0].strip() if len(allowed) == 1 else ''
        if user and not self.io.confirm('LINE 通知要發給 %s…（Hermes 允許的使用者）？' % user[:8]):
            user = ''
        while not user:
            value = self.io.ask('你自己的 LINE user ID（U 開頭 33 碼，LINE Developers 的 Basic settings 可看到）')
            user = value if LINE_ID.fullmatch(value) else ''
            if not user:
                self.io.say('格式不對。')
        fetc_mode.save_settings({'line_user_id': user}, self.p.settings)
        if not self.pays():
            self.io.say('已儲存。')
            return
        limit = None
        while limit is None:
            value = self.io.ask('單筆最多可以自動付多少元（超過就不會付）', default=str(DEFAULT_LIMIT))
            limit = int(value) if value.isdigit() and 1 <= int(value) <= 1_000_000 else None
            if limit is None:
                self.io.say('請輸入 1～1000000 的整數。')
        write_json(self.p.policy, {'line_user_id': user, 'line_bot_id': bot, 'merchants': {'fetc': limit},
                                   'require_cvv': True, 'fetc_live_limit_twd': limit})
        self.io.say('已儲存（單筆上限 NT$%d）。' % limit)

    def line_basic_id(self):
        """The bot's @ID for the CVV page's "back to LINE" link; None when unknown (optional)."""
        env = read_env(self.p.hermes_env)
        if not env.get('LINE_CHANNEL_ACCESS_TOKEN'):
            return None
        status, body = self.run.http('https://api.line.me/v2/bot/info',
                                     {'Authorization': 'Bearer ' + env['LINE_CHANNEL_ACCESS_TOKEN']})
        try:
            value = json.loads(body).get('basicId') if status == 200 else None
        except (ValueError, AttributeError):
            return None
        return value if isinstance(value, str) and LINE_BASIC_ID.fullmatch(value) else None

    # -- 7. config.json ----------------------------------------------------------
    def step_site_config(self):
        summary = self.card_summary()
        if not summary:
            raise Abort('還沒有信用卡，請先完成「信用卡」這一步。')
        cfg = load_json(self.p.config) or {}
        self.io.say(TUNNEL_HELP.format(port=CVV_PORT))
        origin = ''
        while not origin:
            value = self.io.ask('安全碼頁的對外網址（只要 https://網域，不要路徑）', default=cfg.get('cvv_origin')).lower().rstrip('/')
            origin = value if ORIGIN.fullmatch(value) else ''
            if not origin:
                self.io.say('格式不對，要像 https://pay.example.com。')
        bank = cfg.get('bank') or dict(TAISHIN)
        if not self.io.confirm('你的卡是台新銀行的嗎？（完整流程只用台新實測過）', default=bank.get('code') == '812'):
            self.io.say('其他銀行需要填發卡銀行頁的辨識資料，不確定就照預設，之後再請 AI 依實際畫面調整。')
            bank = {
                'code': self.io.ask('銀行代碼（3 碼）', default=bank.get('code')),
                'name': self.io.ask('銀行簡稱（訊息裡會寫「請到○○ App 核准」）', default=bank.get('name')),
                'option_pattern': self.io.ask('遠通付款頁選銀行時，選項上的文字', default=bank.get('option_pattern')),
                'push_method_pattern': self.io.ask('銀行驗證頁「App 推播」選項的文字（正規表示式）',
                                                   default=bank.get('push_method_pattern')),
                'issuer_origin': self.io.ask('銀行驗證頁網址（https://網域）', default=bank.get('issuer_origin')),
                'app_name': self.io.ask('銀行 App 名稱', default=bank.get('app_name')),
            }
        cfg.update({'version': 1, 'cvv_origin': origin, 'bank': bank,
                    'card': {'card_id': summary['card_id'].upper(), 'vault_bank': summary['bank'],
                             'last4': summary['last4']}})
        cfg.setdefault('hermes', {})
        write_json(self.p.config, cfg)
        access = {'mode': 'link_only'}
        basic_id = self.line_basic_id()
        if basic_id:
            access['line_basic_id'] = basic_id  # CVV page returns to this bot's chat after sending
        write_json(self.p.access, access)
        self.io.say('已儲存。')

    # -- 8. CVV page service -----------------------------------------------------
    def step_cvv_service(self):
        p = self.p
        plist = {'Label': CVV_LABEL, 'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 10,
                 'ProgramArguments': [str(p.venv / 'bin/python'), '-E', '-s', '-B', str(p.app / 'cvv_web.py')],
                 'StandardOutPath': '/dev/null', 'StandardErrorPath': '/dev/null'}
        p.agent_plist.parent.mkdir(parents=True, exist_ok=True)
        p.agent_plist.write_bytes(plistlib.dumps(plist))
        os.chmod(p.agent_plist, 0o644)
        domain = 'gui/%d' % os.getuid()
        self.run.run(['launchctl', 'bootout', '%s/%s' % (domain, CVV_LABEL)], check=False)
        self.run.run(['launchctl', 'bootstrap', domain, str(p.agent_plist)])
        local = None
        for _ in range(10):
            local, _ = self.run.http('http://127.0.0.1:%d/' % CVV_PORT)
            if local:
                break
            time.sleep(1)
        if not local:
            raise Abort('安全碼頁服務沒有啟動。請確認前面的步驟都完成了。')
        origin = (load_json(p.config) or {}).get('cvv_origin')
        public, _ = self.run.http(origin + '/') if origin else (None, None)
        if public == 200:
            self.io.say('安全碼頁服務已啟動，對外網址 %s 也連得到。' % origin)
        else:
            self.io.say('服務已在本機啟動，但對外網址 %s 連不到（%s）。' % (origin, public))
            self.io.say(TUNNEL_HELP.format(port=CVV_PORT))

    # -- 9. Hermes ------------------------------------------------------------------
    def step_hermes(self):
        pays = self.pays()
        if pays:
            self.run.run(['hermes', 'plugins', 'enable', 'fetc-payment'])
        self.run.run(['hermes', 'curator', 'lock', 'fetc-query'], check=False)
        if not self.io.confirm('要重啟 Hermes 讓設定生效嗎？（LINE 機器人會中斷幾秒）'):
            self.io.say('記得之後自己執行 hermes gateway restart --yes。')
            return
        self.run.run(['hermes', 'gateway', 'restart', '--yes'], timeout=180)
        port = read_env(self.p.hermes_env).get('LINE_PORT') or '8646'
        if not pays:
            for _ in range(30):
                status, _ = self.run.http('http://127.0.0.1:%s/line/webhook/health' % port)
                if status == 200:
                    fetc_mode.save_settings({'hermes_ready': True}, self.p.settings)
                    self.io.say('Hermes 已重啟，LINE 正常。')
                    return
                time.sleep(2)
            raise Abort('Hermes 的 LINE 沒有正常啟動。請看 ~/.hermes/logs/errors.log。')
        health = {}
        for _ in range(30):
            status, body = self.run.http('http://127.0.0.1:%s/line/fetc-payment/health' % port)
            if status == 200:
                health = json.loads(body)
                if health.get('started') and health.get('live_available'):
                    self.io.say('Hermes 外掛已啟用，付款功能可以使用。')
                    return
            time.sleep(2)
        raise Abort('Hermes 外掛沒有正常啟動（%s）。請看 ~/.hermes/logs/errors.log。'
                    % (health.get('live_error') or '沒有回應'))

    # -- 10. schedule -----------------------------------------------------------------
    def step_schedule(self):
        pays = self.pays()
        settings = self.settings()
        cfg = load_json(self.p.config)
        user = settings.get('line_user_id') or (load_json(self.p.policy) or {}).get('line_user_id')
        if not user or (pays and not cfg):
            raise Abort('請先完成前面的設定步驟。')
        old = settings.get('schedule_job_id') or ((cfg or {}).get('hermes') or {}).get('schedule_job_id')
        if old:
            self.io.say('已經有排程 %s。要改時間，請用 hermes cron edit %s。' % (old, old))
            return
        expr = ''
        while not expr:
            value = self.io.ask('多久自動查一次（cron 格式；預設是週一、三、五 11:00）', default=DEFAULT_SCHEDULE)
            expr = value if CRON.fullmatch(value) else ''
            if not expr:
                self.io.say('格式不對，例如 0 11 * * 1,3,5。')
        port = read_env(self.p.hermes_env).get('LINE_PORT') or '8646'
        p = self.run.run(['hermes', 'cron', 'create', expr, FLOW_A_PROMPT.format(port=port),
                          '--name', 'fetc-query 遠通欠費查詢', '--skill', 'fetc-query',
                          '--deliver', 'line:' + user, '--timezone', 'Asia/Taipei',
                          '--catch-up', 'off'])
        m = re.search(r'Created job: ([0-9a-f]{6,64})', re.sub(r'\x1b\[[0-9;]*m', '', p.stdout or ''))
        if not m:
            raise Abort('排程好像沒有建立成功，請用 hermes cron list 確認。')
        fetc_mode.save_settings({'schedule_job_id': m.group(1)}, self.p.settings)
        if pays:  # the payment re-query reuses this job's settings
            cfg.setdefault('hermes', {})['schedule_job_id'] = m.group(1)
            write_json(self.p.config, cfg)
        self.io.say('已建立排程 %s（%s）。' % (m.group(1), expr))


def main(argv=None):
    ap = argparse.ArgumentParser(description='fetc-autopay 安裝精靈')
    ap.add_argument('--check', action='store_true', help='只檢查狀態，不修改')
    ap.add_argument('--step', choices=Wizard.STEPS, help='只執行其中一步')
    args = ap.parse_args(argv)
    os.umask(0o077)
    wizard = Wizard()
    try:
        if args.check:
            wizard.report()
            return 0
        wizard.main(only=args.step)
        return 0
    except Abort as stop:
        print('\n' + str(stop))
        return 1
    except KeyboardInterrupt:
        print('\n已中止。之後再執行一次就會從還沒完成的步驟繼續。')
        return 130


if __name__ == '__main__':
    sys.exit(main())
