"""FYUI & 162i (EwoMail/RainLoop) mailbox adapter. Never logs credentials, mail bodies, or verification codes."""

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parseaddr
import hashlib
import html
from http.cookiejar import CookieJar
import json
import os
import re
import socket
import time
from urllib import error, parse, request
from 本地配置 import default_mailbox_password


API_URL = "https://fyui.top/api/batch"
WEBMAIL_162I_URL = os.environ.get("WEBMAIL_URL", "http://mail.162i.com:8000")
DEFAULT_162I_PASSWORD = default_mailbox_password()
RAINLOOP_SENDER_DOMAINS = ("facebookmail.com", "facebook.com", "meta.com")


class MailboxError(RuntimeError):
    pass


class MailboxConnectionError(MailboxError):
    pass


class MailboxWaitTimeout(MailboxError):
    """The mailbox was readable, but no matching new message arrived in time."""


@dataclass(frozen=True)
class CodeMessage:
    code: str
    received_at: datetime
    fingerprint: str


def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except ValueError:
        return None


def account_matches(returned, expected):
    """Accept FYUI's masked local part only when its visible parts and full domain match."""
    if not isinstance(returned, str):
        return False
    returned, expected = returned.strip().casefold(), expected.casefold()
    if returned == expected:
        return True
    if returned.count("@") != 1 or expected.count("@") != 1:
        return False
    local, domain = returned.split("@")
    expected_local, expected_domain = expected.split("@")
    if domain != expected_domain or "*" not in local or len(local.replace("*", "")) < 2:
        return False
    # Treat each consecutive run of masking stars as one unknown non-empty section.
    pattern = "[^@]+".join(re.escape(part) for part in re.split(r"\*+", local))
    return re.fullmatch(pattern, expected_local) is not None


def extract_messages(payload, mailbox, sender_domains=("facebookmail.com",)):
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise MailboxError("邮箱接口返回结构不符合已确认的格式。")
    matches = [
        result for result in payload["results"]
        if isinstance(result, dict)
        and account_matches(result.get("account"), mailbox["email"])
        and str(result.get("id", "")) == mailbox["id"]
    ]
    if len(matches) != 1:
        raise MailboxError("接口没有返回唯一匹配的邮箱记录，请检查返回记录 ID、脱敏邮箱可见字符和域名是否与本套资料对应。")
    result = matches[0]
    if result.get("ok") is not True:
        raise MailboxError("邮箱读取失败，请检查本机邮箱授权信息是否有效。")
    codes = result.get("codes", [])
    if not isinstance(codes, list):
        raise MailboxError("邮箱接口的 codes 字段格式错误。")
    messages = []
    for item in codes:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{4,8}", code):
            continue  # CHECK-EMAIL and similar markers are not verification codes.
        sender = parseaddr(str(item.get("from", "")))[1]
        domain = sender.rpartition("@")[2].casefold()
        if not any(domain == allowed or domain.endswith("." + allowed) for allowed in sender_domains):
            continue
        received_at = parse_time(item.get("time"))
        if received_at is None:
            continue  # No timestamp means freshness cannot be established.
        fingerprint = hashlib.sha256(
            json.dumps([mailbox["email"].casefold(), code, item.get("time"), sender], ensure_ascii=False).encode()
        ).hexdigest()
        messages.append(CodeMessage(code, received_at, fingerprint))
    return sorted(messages, key=lambda message: message.received_at, reverse=True)


def is_162i_mailbox(mailbox):
    """Return True if the mailbox belongs to the 162i.com self-hosted RainLoop/EwoMail server."""
    email_addr = str(mailbox.get("email", "")).strip().casefold()
    client_id = str(mailbox.get("clientId", "")).strip().casefold()
    return email_addr.endswith("@162i.com") or client_id in {"162i", "162i.com", "ewomail", "rainloop"}


def decode_html_text(raw_text):
    text = str(raw_text or "")
    text = re.sub(r"<br\b[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(?:div|p|li|tr|td|th|table|h\d)>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s+", "\n", text)
    return text.strip()


_OTP_LABELS_PATTERN = (
    r"(?:验证码|校验码|动态码|驗證碼|認證碼|検証コード|認証コード|確認コード|인증\s*코드|확인\s*코드|"
    r"رمز\s*(?:التحقق|التأكيد)|код\s*(?:подтверждения|проверки)|doğrulama\s*kodu|onay\s*kodu|"
    r"kode\s*(?:verifikasi|keamanan)|verification\s*code|security\s*code|confirmation\s*code|"
    r"confirm(?:ation)?\s+code|login\s+code|log\s*in\s*code|authentication\s*code|one[ -]time\s*code|"
    r"facebook\s*code|passcode|FB-\d{4,8}|c[oó]digo\s*(?:de\s*)?(?:verificaci[oó]n|confirmaci[oó]n|seguridad)|"
    r"code\s+de\s+(?:v[eé]rification|confirmation)|Best[aä]tigungs(?:code|nummer)|Sicherheitscode|Anmeldecode|"
    r"codice\s+(?:di\s+)?(?:verifica|conferma|sicurezza)|verificatiecode|\bOTP\b)"
)


def extract_rainloop_code(subject, from_str, body):
    """Extract a 4-8 digit OTP code from subject + sender + body (ported from mail-otp-hub)."""
    subj_str = str(subject or "")
    fb_prefix = re.search(r"\bFB-(\d{4,8})\b", subj_str, flags=re.IGNORECASE)
    if fb_prefix:
        return fb_prefix.group(1)

    full = re.sub(r"\s+", " ", f"{subj_str} {from_str or ''} {body or ''}")
    m1 = re.search(f"{_OTP_LABELS_PATTERN}[^0-9]{{0,64}}(\\d{{4,8}})", full, flags=re.IGNORECASE)
    if m1:
        return m1.group(1)
    m2 = re.search(f"(\\d{{4,8}})[^\\d]{{0,36}}{_OTP_LABELS_PATTERN}", full, flags=re.IGNORECASE)
    if m2:
        return m2.group(1)
    m3 = re.search(r"(?:enter|use|type|submit)\s+(?:this\s+|the\s+)?(?:following\s+)?code[^0-9]{0,32}(\d{4,8})", full, flags=re.IGNORECASE)
    if m3:
        return m3.group(1)

    for raw_line in str(body or "").splitlines():
        cleaned = raw_line.strip()
        m_line = re.fullmatch(r"(\d{4,8})[\s.!,:：;；]*", cleaned)
        if m_line:
            candidate = m_line.group(1)
            if not re.fullmatch(r"(?:19|20)\d{2}", candidate):
                return candidate
    return None


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MailboxError("邮箱接口发生重定向，已停止发送邮箱凭据。")


class MailboxClient:
    def __init__(self, timeout_seconds=20, api_headers=None, *, api_url=API_URL, webmail_url=WEBMAIL_162I_URL):
        self.timeout_seconds = timeout_seconds
        self.api_headers = dict(api_headers or {})
        self.api_url = api_url
        self.webmail_url = webmail_url.rstrip("/")
        self.opener = request.build_opener(NoRedirect())
        self._rainloop_sessions = {}

    def _rainloop_password(self, mailbox):
        raw_token = str(mailbox.get("refreshToken", "")).strip()
        if not raw_token or raw_token.casefold() in {"162i", "ewomail", "rainloop", "default"}:
            return DEFAULT_162I_PASSWORD
        return raw_token

    def _rainloop_request(self, session, action, payload=None, query="", timeout=15):
        opener = session["opener"]
        if not session.get("token"):
            req = request.Request(f"{self.webmail_url}/?/AppData@no-mobile-0/")
            with opener.open(req, timeout=timeout) as resp:
                app_text = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            m_tok = re.search(r'"token":"([^"]+)"', app_text)
            if not m_tok:
                raise MailboxError("无法读取 8000 邮件端会话令牌。")
            session["token"] = m_tok.group(1)

        auth_hash = session.get("auth_hash") or "0"
        url = f"{self.webmail_url}/?/Ajax/&q[]=/{auth_hash}/{action}/{query}"
        form_data = {"Action": action, "XToken": session["token"]}
        if payload:
            form_data.update(payload)
        encoded_body = parse.urlencode(form_data).encode("utf-8")
        req = request.Request(
            url,
            data=encoded_body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
            },
            method="POST",
        )
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)
            data = json.loads(raw.decode("utf-8-sig"))
        if data.get("ErrorCode"):
            err_code = data.get("ErrorCode")
            if int(err_code) == 102:
                raise MailboxError("162i 邮件账户认证失败（ErrorCode 102），请核对邮箱是否已在 8010 后台创建且密码正确。")
            raise MailboxError(f"162i 邮件端 {action} 操作失败（ErrorCode {err_code}）。")
        return data

    def _update_rainloop_appdata(self, session, timeout=15):
        opener = session["opener"]
        req = request.Request(f"{self.webmail_url}/?/AppData@no-mobile-0/")
        with opener.open(req, timeout=timeout) as resp:
            app_text = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        tok = re.search(r'"token":"([^"]+)"', app_text)
        ah = re.search(r'"AuthAccountHash":"([^"]*)"', app_text)
        ph = re.search(r'"ProjectHash":"([^"]+)"', app_text)
        session["token"] = tok.group(1) if tok else ""
        session["auth_hash"] = ah.group(1) if ah else ""
        session["project_hash"] = ph.group(1) if ph else ""
        if not session["token"] or not session["auth_hash"] or not session["project_hash"]:
            raise MailboxError("8000 邮件端会话已过期。")

    def _login_rainloop(self, email_addr, password, timeout=15):
        cj = CookieJar()
        opener = request.build_opener(request.HTTPCookieProcessor(cj))
        session = {
            "cj": cj,
            "opener": opener,
            "token": "",
            "auth_hash": "0",
            "project_hash": "",
            "messages_by_uid": {},
        }
        login_res = self._rainloop_request(
            session,
            "Login",
            {
                "Email": email_addr,
                "Login": email_addr,
                "Password": password,
                "Language": "zh_CN",
                "AdditionalCode": "",
                "AdditionalCodeSignMe": "0",
                "SignMe": "0",
            },
            timeout=timeout,
        )
        if not login_res.get("Result"):
            raise MailboxError("162i 邮箱登录失败，请检查该邮箱是否已在 8010 创建或密码是否正确。")
        self._update_rainloop_appdata(session, timeout=timeout)
        return session

    def _fetch_rainloop(self, mailbox, *, timeout_seconds=None):
        email_addr = str(mailbox["email"]).strip().lower()
        password = self._rainloop_password(mailbox)
        session_key = f"{email_addr}:{hashlib.sha256(password.encode('utf-8')).hexdigest()}"
        budget = timeout_seconds or self.timeout_seconds
        deadline = time.monotonic() + budget

        for attempt in range(2):
            try:
                remaining = max(2.0, deadline - time.monotonic())
                session = self._rainloop_sessions.get(session_key)
                if session is not None:
                    try:
                        self._update_rainloop_appdata(session, timeout=min(10.0, remaining))
                    except Exception:
                        self._rainloop_sessions.pop(session_key, None)
                        session = None
                if session is None:
                    session = self._login_rainloop(email_addr, password, timeout=min(12.0, remaining))
                    self._rainloop_sessions[session_key] = session

                list_res = self._rainloop_request(
                    session,
                    "MessageList",
                    {
                        "Folder": "INBOX",
                        "Offset": "0",
                        "Limit": "12",
                        "Search": "",
                        "UidNext": "",
                        "UseThreads": "0",
                        "ThreadUid": "",
                    },
                    timeout=max(2.0, deadline - time.monotonic()),
                )
                rows = (list_res.get("Result") or {}).get("@Collection") or []
                if not isinstance(rows, list):
                    rows = []

                messages = []
                for row in rows[:8]:
                    if not isinstance(row, dict) or "Uid" not in row:
                        continue
                    uid = str(row["Uid"])
                    cached = session["messages_by_uid"].get(uid)
                    if cached is None:
                        raw_q = "\0".join(["INBOX", uid, session["project_hash"], "0"]).encode("utf-8")
                        encoded_q = base64.urlsafe_b64encode(raw_q).decode("ascii").rstrip("=")
                        msg_res = self._rainloop_request(
                            session,
                            "Message",
                            {"Folder": "INBOX", "Uid": uid},
                            query=f"&q[]={encoded_q}",
                            timeout=max(2.0, deadline - time.monotonic()),
                        )
                        m = msg_res.get("Result")
                        if not isinstance(m, dict):
                            continue
                        subject = str(m.get("Subject") or "")
                        from_list = m.get("From") if isinstance(m.get("From"), list) else []
                        sender_emails = [
                            str(item.get("Email") or "").strip().lower()
                            for item in from_list
                            if isinstance(item, dict) and item.get("Email")
                        ]
                        sender_str = ", ".join(
                            str(item.get("Email") or item.get("Name") or "")
                            for item in from_list
                            if isinstance(item, dict)
                        )
                        body_text = decode_html_text(m.get("Plain") or m.get("Html") or "")
                        code = extract_rainloop_code(subject, sender_str, body_text)
                        ts_utc = m.get("DateTimeStampInUTC")
                        now_utc = datetime.now(timezone.utc)
                        if isinstance(ts_utc, (int, float)) and ts_utc > 0:
                            server_dt = datetime.fromtimestamp(ts_utc, tz=timezone.utc)
                            # Guard against slight clock skew between mail.162i.com and local host
                            if abs((now_utc - server_dt).total_seconds()) < 1800:
                                received_at = max(server_dt, now_utc)
                            else:
                                received_at = server_dt
                        else:
                            received_at = now_utc

                        cached = {
                            "uid": uid,
                            "code": code,
                            "sender_emails": sender_emails,
                            "sender_str": sender_str,
                            "subject": subject,
                            "received_at": received_at,
                        }
                        session["messages_by_uid"][uid] = cached

                    code = cached.get("code")
                    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{4,8}", code):
                        continue

                    sender_emails = cached.get("sender_emails") or []
                    domain_matched = False
                    for s_email in sender_emails:
                        dom = s_email.rpartition("@")[2].casefold()
                        if any(dom == allowed or dom.endswith("." + allowed) for allowed in RAINLOOP_SENDER_DOMAINS):
                            domain_matched = True
                            break
                    if not domain_matched:
                        # Also accept if subject/from explicitly mentions Facebook and contains a valid OTP
                        combined_meta = f"{cached.get('subject', '')} {cached.get('sender_str', '')}".casefold()
                        if "facebook" in combined_meta or "fb-" in combined_meta:
                            domain_matched = True
                    if not domain_matched:
                        continue

                    fp = hashlib.sha256(
                        json.dumps(
                            [email_addr, uid, code, cached.get("sender_str", "")],
                            ensure_ascii=False,
                        ).encode("utf-8")
                    ).hexdigest()
                    messages.append(CodeMessage(code, cached["received_at"], fp))

                return sorted(messages, key=lambda item: item.received_at, reverse=True)
            except MailboxError as err:
                if "102" in str(err) and attempt == 0:
                    self._rainloop_sessions.pop(session_key, None)
                    continue
                raise
            except (error.URLError, socket.timeout, TimeoutError, OSError):
                self._rainloop_sessions.pop(session_key, None)
                if attempt == 0 and deadline - time.monotonic() > 1.5:
                    time.sleep(1)
                    continue
                raise MailboxConnectionError("连接 162i 邮件端 (8000) 失败或超时，一次重试后仍未恢复。") from None
            except (UnicodeError, ValueError):
                raise MailboxError("162i 邮件端没有返回有效 JSON。") from None
        return []

    def fetch(self, mailbox, *, timeout_seconds=None):
        if is_162i_mailbox(mailbox):
            return self._fetch_rainloop(mailbox, timeout_seconds=timeout_seconds)

        body = {
            "mode": "mixed", "mailbox": "both", "endpoint": "mail-new",
            "fastMode": True, "includeBody": False, "returnMessages": False,
            "returnRefreshToken": False, "top": 1,
            "accounts": [{
                "id": mailbox["id"], "email": mailbox["email"],
                "clientId": mailbox["clientId"], "refreshToken": mailbox["refreshToken"],
                "mode": "oauth2",
            }],
        }
        headers = {**self.api_headers, "Accept": "application/json", "Content-Type": "application/json"}
        req = request.Request(self.api_url, json.dumps(body).encode(), headers, method="POST")
        deadline = time.monotonic() + (timeout_seconds or self.timeout_seconds)
        for attempt in range(2):
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                with self.opener.open(req, timeout=remaining) as response:
                    raw = response.read(4 * 1024 * 1024 + 1)
                    if len(raw) > 4 * 1024 * 1024:
                        raise MailboxError("邮箱接口响应过大，已停止读取。")
                    payload = json.loads(raw.decode("utf-8-sig"))
                break
            except error.HTTPError as failure:
                if failure.code == 429:
                    raise MailboxError("邮箱接口限流（HTTP 429），请稍后再运行；不会连续重试。") from None
                raise MailboxError(f"邮箱接口返回 HTTP {failure.code}。") from None
            except (error.URLError, socket.timeout, TimeoutError, OSError):
                # This POST only reads mail. Retry one transient connection failure,
                # within the same time budget; never retry registration submissions.
                if attempt == 0 and deadline - time.monotonic() > 1:
                    time.sleep(1)
                    continue
                raise MailboxConnectionError("邮箱接口连接失败或超时，一次连接重试后仍未恢复。") from None
            except (UnicodeError, ValueError):
                raise MailboxError("邮箱接口没有返回有效 JSON。") from None
        return extract_messages(payload, mailbox)

    def wait_for_new_code(self, mailbox, since, seen, timeout_seconds=240, interval_seconds=4, *, on_poll=None):
        deadline = time.monotonic() + timeout_seconds
        last_connection_error = None
        while True:
            if on_poll is not None:
                on_poll()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if last_connection_error is not None:
                    raise last_connection_error
                raise MailboxWaitTimeout("等待本次新邮件验证码超时；没有使用旧邮件或非数字标记。")
            try:
                messages = self.fetch(mailbox, timeout_seconds=min(self.timeout_seconds, remaining))
                last_connection_error = None
            except MailboxConnectionError as failure:
                last_connection_error = failure
                messages = []
            if on_poll is not None:
                on_poll()
            for message in messages:
                if message.received_at >= since and message.fingerprint not in seen:
                    return message.code
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if last_connection_error is not None:
                    raise last_connection_error
                raise MailboxWaitTimeout("等待本次新邮件验证码超时；没有使用旧邮件或非数字标记。")
            time.sleep(min(interval_seconds, remaining))
