import base64
import hashlib
import logging
import os
import re
import resource
import sys
import threading
from html import escape
from urllib.parse import urlsplit

import jwt
from waitress import serve

from executor import (CVV_ORIGIN, CVV_REQUEST_ID, PRIVATE_DIR, SITE, LiveExecutor, Policy, Rejected,
                      matches, private_directory, private_json)


HOST = urlsplit(CVV_ORIGIN).hostname
PORT = 8651
BODY_LIMIT = 32
STYLE = """
:root { color-scheme: light dark; font: 1rem system-ui, sans-serif; }
main { max-width: 25rem; margin: 12vh auto 0; padding: 1.25rem; }
form { display: grid; gap: 0.75rem; }
input, button { box-sizing: border-box; padding: 0.75rem; font: inherit; }
button { cursor: pointer; }
"""
STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode("ascii")).digest()).decode("ascii")
HEADERS = (
    ("Content-Type", "text/html; charset=utf-8"),
    ("Cache-Control", "no-store, max-age=0"),
    ("Cloudflare-CDN-Cache-Control", "no-store"),
    ("Content-Security-Policy", f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; "
                                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
    ("Referrer-Policy", "same-origin"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("X-Robots-Tag", "noindex, nofollow"),
)


class Access:
    def __init__(self, settings):
        self.issuer = settings["issuer"]
        self.audience = settings["audience"]
        self.email = settings["email"]
        if (not matches(r"https://[a-z0-9][a-z0-9-]{0,62}\.cloudflareaccess\.com", self.issuer)
                or not matches(r"[0-9a-f]{64}", self.audience)
                or not matches(r"[^\s@]+@[^\s@]+", self.email)):
            raise Rejected("invalid_access_configuration")
        self.keys = jwt.PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", timeout=3)

    def __call__(self, assertion):
        if not matches(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", assertion) or len(assertion) > 8192:
            return False
        try:
            header = jwt.get_unverified_header(assertion)
            if header.get("alg") != "RS256" or not matches(r"[A-Za-z0-9_-]{1,128}", header.get("kid")):
                return False
            key = self.keys.get_signing_key(header["kid"])
            claims = jwt.decode(
                assertion, key.key, algorithms=["RS256"], issuer=self.issuer, audience=self.audience,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "email", "type"]},
            )
        except (jwt.PyJWTError, ValueError, OSError):
            return False
        return claims["type"] == "app" and bool(claims["sub"]) and claims["email"] == self.email


def link_only(_assertion):
    """No Cloudflare Access in front of the page (owner's choice, 2026-12-03).
    The credential is the link itself: 128-bit random, stored only as a hash,
    valid 5 minutes, one CVV submission; Host, path and Origin checks stay.
    Someone who gets the link can at most send a wrong CVV once, which stops
    this payment before any charge."""
    return True


def load_authenticator(settings):
    if settings.get("mode") == "link_only":
        return link_only
    return Access(settings)


def response(start_response, status, heading, content="", head=""):
    page = (
        f'<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">{head}'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{heading}｜PaymentExecutor</title><style>{STYLE}</style></head>'
        f'<body><main><h1>{heading}</h1>{content}</main></body></html>'
    ).encode("utf-8")
    start_response(status, [*HEADERS, ("Content-Length", str(len(page)))])
    return [page]


def cvv_form(details):
    merchant = escape(details["merchant"])
    amount = details["amount_twd"]
    card = SITE.card or {}
    detail = f"{escape(details['plate'])}・{escape(SITE.bank['name'])} ••••{escape(card.get('last4', '????'))}"
    return (
        f'<p>{detail}・{merchant}・新臺幣 {amount:,} 元</p>'
        '<p>請輸入信用卡背面的 3 碼安全碼（CVV）。</p>'
        '<form method="post" autocomplete="off">'
        '<label for="cvv">卡片安全碼（CVV）</label>'
        '<input id="cvv" name="cvv" type="password" inputmode="numeric" '
        'pattern="[0-9]{3,4}" minlength="3" maxlength="4" autocomplete="off" required>'
        '<button type="submit">送出安全碼</button></form>'
    )


# Live submissions run in the background: filling the card, the confirmation
# page, the final submit and the bank page take minutes, and the phone used to
# sit on a blank request until then (and a second tap was told "expired").
# Keyed by request id; values never hold the CVV.
_LIVE_SUBMITTED = set()
_LIVE_LOCK = threading.Lock()
RECEIVED = (
    "<p>正在填卡並送出（約 1–2 分鐘），<strong>請不要重新整理或再按一次</strong>。</p>"
    f"<p>接下來{escape(SITE.bank['app_name'])} 會跳出推播，請在 App 核准，再回 LINE 按［已在 App 核准］。</p>"
    "<p>如果這筆沒有完成，LINE 會通知你。</p>"
)
LINE_BASIC_ID = r"@[0-9a-z]{4,20}"
RETURN_DELAY_S = 3


def line_return_url(basic_id):
    """Chat URL of the bot that sent the CVV link, or None when not configured.
    In LINE's in-app browser this hands over to the LINE app's chat, so the
    browser view does not stay open after the CVV is sent ."""
    if basic_id is None:
        return None
    if not matches(LINE_BASIC_ID, basic_id):
        raise Rejected("invalid_line_basic_id")
    return f"https://line.me/R/oaMessage/{basic_id}/"


def received(start_response, return_url):
    # A meta refresh, not script: the CSP keeps default-src 'none'.
    if not return_url:
        return response(start_response, "200 OK", "已收到安全碼", RECEIVED)
    url = escape(return_url)
    return response(start_response, "200 OK", "已收到安全碼",
                    RECEIVED + f'<p><a href="{url}">回到 LINE</a></p>',
                    head=f'<meta http-equiv="refresh" content="{RETURN_DELAY_S};url={url}">')


def _run_live_submit(loader, request_id, cvv):
    try:
        loader().submit_cvv(request_id, cvv)
    except Exception:
        pass  # submit_cvv freezes the payment itself; the gateway reports it on LINE


def read_cvv(environ):
    if (environ.get("CONTENT_TYPE") != "application/x-www-form-urlencoded"
            or environ.get("CONTENT_LENGTH") not in {"7", "8"}):
        raise Rejected("invalid_cvv")
    body = environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"]))
    if not re.fullmatch(rb"cvv=[0-9]{3,4}", body):
        raise Rejected("invalid_cvv")
    return body[4:].decode("ascii")


def application(authenticate, load_live_executor, return_url=None):
    """Serves only the live one-time CVV links (/live/cvv/<id>)."""
    def handle(environ, start_response):
        try:
            if environ.get("HTTP_HOST") != HOST or not authenticate(environ.get("HTTP_CF_ACCESS_JWT_ASSERTION")):
                return response(start_response, "403 Forbidden", "無法存取")
            method = environ["REQUEST_METHOD"]
            path = environ["PATH_INFO"]
            if path == "/" and method == "GET":
                return response(start_response, "200 OK", "付款安全碼", "<p>請開啟 LINE 訊息裡的付款連結。</p>")
            request = re.fullmatch(f"/live/cvv/({CVV_REQUEST_ID})", path)
            if not request or environ["QUERY_STRING"]:
                return response(start_response, "404 Not Found", "此頁面無法使用")
            request_id = request[1]
            with _LIVE_LOCK:
                already = request_id in _LIVE_SUBMITTED
            if already and method in ("GET", "POST"):
                return received(start_response, return_url)
            if method == "GET":
                details = load_live_executor().cvv_details(request_id)
                return response(start_response, "200 OK", "輸入付款安全碼", cvv_form(details))
            if method != "POST":
                return response(start_response, "405 Method Not Allowed", "此操作無法使用")
            if environ.get("HTTP_ORIGIN") != CVV_ORIGIN:
                return response(start_response, "403 Forbidden", "無法存取")
            cvv = read_cvv(environ)
            with _LIVE_LOCK:
                if request_id in _LIVE_SUBMITTED:
                    return received(start_response, return_url)
                load_live_executor().cvv_details(request_id)  # still awaiting this CVV, else Rejected
                _LIVE_SUBMITTED.add(request_id)
            threading.Thread(target=_run_live_submit, args=(load_live_executor, request_id, cvv),
                             name="live-cvv-submit").start()
            del cvv
            return received(start_response, return_url)
        except Rejected as error:
            if str(error) == "invalid_cvv":
                return response(start_response, "400 Bad Request", "請返回並輸入 3 或 4 位數字")
            return response(start_response, "410 Gone", "此連結已失效或無法使用",
                            f"<p>如果你剛剛已經送出安全碼，不用再送；請留意{escape(SITE.bank['app_name'])} 推播和 LINE 訊息。</p>")
        except Exception:
            return response(start_response, "503 Service Unavailable", "服務暫時無法使用")
    return handle


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    logging.disable(logging.CRITICAL)
    private_directory(PRIVATE_DIR)
    access_settings = private_json(PRIVATE_DIR / "access.json")
    access = load_authenticator(access_settings)
    return_url = line_return_url(access_settings.get("line_basic_id"))

    def load_live_executor():
        # The live executor owns the controlled browser worker; the card is
        # filled by native-security only after the CVV arrives here.
        from chrome_worker import ChromeWorker
        return LiveExecutor(PRIVATE_DIR, Policy(private_json(PRIVATE_DIR / "policy.json")),
                            worker=ChromeWorker())

    if not Policy(private_json(PRIVATE_DIR / "policy.json")).require_cvv:
        raise Rejected("cvv_not_enabled")
    serve(
        application(access, load_live_executor, return_url), listen=f"127.0.0.1:{PORT}",
        max_request_header_size=32768, max_request_body_size=BODY_LIMIT,
        channel_timeout=10, cleanup_interval=5, connection_limit=32,
        log_socket_errors=False, expose_tracebacks=False,
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception:
        sys.exit("cvv_service_unavailable")
