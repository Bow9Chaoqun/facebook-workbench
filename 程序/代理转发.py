"""Local SOCKS5 authentication forwarder, IP refresh URL trigger, exit IP/Country verifier, and NetworkStateManager."""

from datetime import datetime, timezone
from enum import Enum
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PROGRAM_DIR = Path(__file__).resolve().parent
ROOT = PROGRAM_DIR.parent
PROXY_CONFIG_PATH = ROOT / "配置资料" / "代理设置.json"
TASK_LOCK_PATH = ROOT / "运行记录" / ".注册任务.lock"

DEFAULT_PROXY_CONFIG = {
    "enabled": False,
    "raw_input": "",
    "refresh_url": "",
    "host": "",
    "port": 0,
    "username": "",
    "password": "",
    "verify_ip_before_account": True,
    "require_ip_change": False,
    "max_refresh_retries": 3,
    "connect_timeout_seconds": 8.0,
    "read_timeout_seconds": 8.0,
    "verify_timeout_seconds": 15.0,
}


class NetworkState(str, Enum):
    IDLE = "IDLE"
    REFRESHING = "REFRESHING"
    VERIFYING = "VERIFYING"
    READY = "READY"
    FAILED = "FAILED"


class ProxyNetworkError(RuntimeError):
    """Base exception for structured proxy and network state failures."""

    def __init__(self, message, *, error_code="NETWORK_ERROR", retryable=True, cause=None):
        super().__init__(message)
        self.error_code = error_code
        self.retryable = bool(retryable)
        self.cause = cause


class ProxyConfigError(ProxyNetworkError):
    def __init__(self, message):
        super().__init__(message, error_code="PROXY_CONFIG_ERROR", retryable=False)


class ProxyAuthError(ProxyNetworkError):
    def __init__(self, message):
        super().__init__(message, error_code="PROXY_AUTH_ERROR", retryable=False)


class ProxyDnsError(ProxyNetworkError):
    def __init__(self, message, cause=None):
        super().__init__(message, error_code="PROXY_DNS_ERROR", retryable=True, cause=cause)


class ProxyTimeoutError(ProxyNetworkError):
    def __init__(self, message, cause=None):
        super().__init__(message, error_code="PROXY_TIMEOUT", retryable=True, cause=cause)


class ProxyConnectionError(ProxyNetworkError):
    def __init__(self, message, cause=None):
        super().__init__(message, error_code="PROXY_CONNECTION_ERROR", retryable=True, cause=cause)


class ProxyRefreshError(ProxyNetworkError):
    def __init__(self, message, *, retryable=True, status_code=None, cause=None):
        super().__init__(message, error_code="PROXY_REFRESH_ERROR", retryable=retryable, cause=cause)
        self.status_code = status_code


class ProxyProbeError(ProxyNetworkError):
    def __init__(self, message, *, retryable=True, cause=None):
        super().__init__(message, error_code="PROXY_PROBE_ERROR", retryable=retryable, cause=cause)


class ProxyBusyError(ProxyNetworkError):
    def __init__(self, message):
        super().__init__(message, error_code="PROXY_BUSY_CONFLICT", retryable=False)


def sanitize_sensitive_text(text, secrets_to_mask=None):
    """Mask passwords, tokens, and sensitive query parameters from diagnostic logs."""
    raw = str(text or "")
    if not raw:
        return ""
    for item in (secrets_to_mask or ()):
        s = str(item or "").strip()
        if s and len(s) >= 2:
            raw = raw.replace(s, "***")
    raw = re.sub(
        r"(?i)((?:pass(?:word)?|pwd|token|secret|key|auth|sign|signature)=)([^&\s\"']+)",
        r"\1***",
        raw,
    )
    raw = re.sub(r"(socks5h?://[^:\s]+:)([^@\s]+)(@)", r"\1***\3", raw, flags=re.I)
    return raw


def is_valid_ip_address(value):
    """Validate that value is a syntactically valid IPv4 or IPv6 address (and not unspecified 0.0.0.0)."""
    text = str(value or "").strip()
    if not text:
        return False
    try:
        addr = ipaddress.ip_address(text)
        return not addr.is_unspecified
    except ValueError:
        return False


def is_registration_task_lock_held(lock_path=None):
    """Check whether a background batch registration process currently holds .注册任务.lock."""
    target = Path(lock_path or TASK_LOCK_PATH)
    if not target.exists():
        return False
    try:
        with target.open("a+b") as handle:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    return False
                except OSError:
                    return True
            else:
                import fcntl
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    return False
                except OSError:
                    return True
    except OSError:
        return False


def parse_proxy_string(raw_text):
    """Parse common proxy string formats into (host, port, username, password).
    Supported formats:
      - socks5://user:pass@host:port
      - socks5h://user:pass@host:port
      - user:pass@host:port
      - host:port:user:pass
      - host:port
    """
    s = str(raw_text or "").strip()
    if not s:
        return "", 0, "", ""

    for prefix in ("socks5h://", "socks5://", "http://", "https://"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):]
            break

    if "@" in s:
        auth_part, host_part = s.rsplit("@", 1)
        if ":" not in host_part:
            raise ValueError("代理地址缺少端口号（格式如 user:pass@host:port）。")
        host, port_str = host_part.rsplit(":", 1)
        try:
            port_num = int(port_str.strip())
        except ValueError:
            raise ValueError("代理端口必须是整数。") from None
        if not (1 <= port_num <= 65535):
            raise ValueError("代理端口必须在 1 到 65535 之间。")
        if ":" in auth_part:
            user, pwd = auth_part.split(":", 1)
        else:
            user, pwd = auth_part, ""
        return host.strip(), port_num, user.strip(), pwd.strip()

    parts = s.split(":")
    if len(parts) == 2:
        try:
            port_num = int(parts[1].strip())
        except ValueError:
            raise ValueError("代理端口必须是整数。") from None
        if not (1 <= port_num <= 65535):
            raise ValueError("代理端口必须在 1 到 65535 之间。")
        return parts[0].strip(), port_num, "", ""
    if len(parts) >= 4:
        host = parts[0].strip()
        try:
            port_num = int(parts[1].strip())
        except ValueError:
            raise ValueError("代理端口必须是整数。") from None
        if not (1 <= port_num <= 65535):
            raise ValueError("代理端口必须在 1 到 65535 之间。")
        user = parts[2].strip()
        pwd = ":".join(parts[3:]).strip()
        return host, port_num, user, pwd

    raise ValueError("无法识别的代理格式，请使用 host:port:账号:密码 或 socks5://账号:密码@host:port")


def load_proxy_config():
    """Load proxy configuration from 配置资料/代理设置.json."""
    if not PROXY_CONFIG_PATH.exists():
        return dict(DEFAULT_PROXY_CONFIG)
    try:
        data = json.loads(PROXY_CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return dict(DEFAULT_PROXY_CONFIG)
        cfg = {**DEFAULT_PROXY_CONFIG, **data}
        if cfg.get("raw_input") and not cfg.get("host"):
            try:
                h, p, u, pw = parse_proxy_string(cfg["raw_input"])
                cfg["host"], cfg["port"], cfg["username"], cfg["password"] = h, p, u, pw
            except Exception:
                pass
        return cfg
    except Exception:
        return dict(DEFAULT_PROXY_CONFIG)


def save_proxy_config(payload):
    """Validate and save proxy configuration to 配置资料/代理设置.json."""
    PROXY_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = load_proxy_config()
    enabled = bool(payload.get("enabled", existing.get("enabled", False)))
    raw_input = str(payload.get("raw_input", existing.get("raw_input", ""))).strip()
    refresh_url = str(payload.get("refresh_url", existing.get("refresh_url", ""))).strip()
    host = str(payload.get("host", existing.get("host", ""))).strip()
    port_val = payload.get("port", existing.get("port", 0))
    username = str(payload.get("username", existing.get("username", ""))).strip()
    password = str(payload.get("password", existing.get("password", ""))).strip()
    verify_ip = bool(payload.get("verify_ip_before_account", existing.get("verify_ip_before_account", True)))
    require_ip_change = bool(payload.get("require_ip_change", existing.get("require_ip_change", False)))

    if raw_input:
        host, port_val, username, password = parse_proxy_string(raw_input)
    else:
        try:
            port_val = int(port_val or 0)
        except ValueError:
            raise ValueError("代理端口必须是整数。") from None

    if refresh_url and not refresh_url.lower().startswith(("http://", "https://")):
        raise ValueError("刷新 IP 链接必须以 http:// 或 https:// 开头。")

    if enabled:
        if not host or not (1 <= int(port_val) <= 65535):
            raise ValueError("启用代理时，必须填写有效的 SOCKS5 代理地址和端口（1-65535）。")

    if host and port_val and not raw_input:
        if username:
            raw_input = f"{host}:{port_val}:{username}:{password}"
        else:
            raw_input = f"{host}:{port_val}"

    cfg = {
        **DEFAULT_PROXY_CONFIG,
        **existing,
        "enabled": enabled,
        "raw_input": raw_input,
        "refresh_url": refresh_url,
        "host": host,
        "port": int(port_val or 0),
        "username": username,
        "password": password,
        "verify_ip_before_account": verify_ip,
        "require_ip_change": require_ip_change,
    }
    PROXY_CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


def _urlopen_with_ssl_fallback(req, timeout=10.0):
    """Open URL with standard verification first; on macOS missing local issuer or proxy API self-signed certs,
    retry with macOS system /etc/ssl/cert.pem and then unverified SSL context so HTTPS refresh URLs work reliably.
    """
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as err:
        reason = getattr(err, "reason", None)
        is_cert_err = isinstance(reason, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(err)
        if not is_cert_err:
            raise
        for cafile in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem"):
            if os.path.isfile(cafile):
                try:
                    ctx = ssl.create_default_context(cafile=cafile)
                    return urllib.request.urlopen(req, timeout=timeout, context=ctx)
                except Exception:
                    pass
        unverified_ctx = ssl._create_unverified_context()
        return urllib.request.urlopen(req, timeout=timeout, context=unverified_ctx)
    except ssl.SSLError:
        unverified_ctx = ssl._create_unverified_context()
        return urllib.request.urlopen(req, timeout=timeout, context=unverified_ctx)


def trigger_refresh_url(refresh_url, wait_seconds=0.0, timeout=10.0):
    """Call the dynamic proxy IP refresh URL and validate HTTP status and response payload.

    Returns (True, response_summary_dict) on success, or raises ProxyRefreshError on failure.
    """
    url = str(refresh_url or "").strip()
    if not url:
        return False, {"http_status": 0, "body": "", "new_proxy": None}
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) ProxyRotator/2.0",
            "Cache-Control": "no-cache, no-store",
            "Pragma": "no-cache",
        },
    )
    try:
        with _urlopen_with_ssl_fallback(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode() or 200
            raw_bytes = resp.read(2048)
            body = raw_bytes.decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as err:
        raise ProxyRefreshError(
            f"刷新接口返回 HTTP {err.code}",
            retryable=err.code in (408, 429, 500, 502, 503, 504),
            status_code=err.code,
            cause=err,
        ) from None
    except urllib.error.URLError as err:
        reason = err.reason
        if isinstance(reason, socket.timeout) or "timed out" in str(reason).lower():
            raise ProxyTimeoutError(f"刷新接口请求超时（>{timeout}s）", cause=err) from None
        if isinstance(reason, socket.gaierror):
            raise ProxyDnsError(f"刷新接口域名解析失败：{reason}", cause=err) from None
        raise ProxyRefreshError(f"刷新接口网络异常：{reason}", retryable=True, cause=err) from None
    except socket.timeout as err:
        raise ProxyTimeoutError(f"刷新接口读取超时（>{timeout}s）", cause=err) from None
    except Exception as err:
        raise ProxyRefreshError(f"刷新接口调用异常（{type(err).__name__}）", retryable=True, cause=err) from None

    if not (200 <= int(status) < 300):
        raise ProxyRefreshError(
            f"刷新接口返回非成功状态码 HTTP {status}",
            retryable=int(status) >= 500 or int(status) == 429,
            status_code=int(status),
        )

    # Check if body is JSON indicating an explicit API failure
    if body.startswith("{") and body.endswith("}"):
        try:
            doc = json.loads(body)
            if isinstance(doc, dict):
                if doc.get("success") is False or doc.get("ok") is False:
                    err_msg = doc.get("msg") or doc.get("message") or doc.get("error") or body[:100]
                    raise ProxyRefreshError(f"刷新接口返回业务失败：{err_msg}", retryable=True, status_code=status)
                code_val = doc.get("code")
                if code_val is not None and str(code_val) not in ("0", "200", "True", "true"):
                    err_msg = doc.get("msg") or doc.get("message") or doc.get("error") or f"code={code_val}"
                    raise ProxyRefreshError(f"刷新接口返回错误码 {code_val}：{err_msg}", retryable=True, status_code=status)
        except ValueError:
            pass

    new_proxy = None
    first_line = body.splitlines()[0].strip() if body else ""
    if first_line and not first_line.startswith("{") and ":" in first_line:
        try:
            rh, rp, ru, rpw = parse_proxy_string(first_line)
            if rh and rp:
                new_proxy = {"host": rh, "port": rp, "username": ru, "password": rpw}
        except ValueError:
            pass

    if wait_seconds and wait_seconds > 0:
        time.sleep(wait_seconds)

    return True, {
        "http_status": int(status),
        "body": sanitize_sensitive_text(body[:120]),
        "new_proxy": new_proxy,
    }


def resolve_session_credentials(username, password, session_id):
    """Replace {session} or {rand} placeholders in username/password with the current account's session ID."""
    u = str(username or "").replace("{session}", session_id).replace("{rand}", session_id)
    p = str(password or "").replace("{session}", session_id).replace("{rand}", session_id)
    return u, p


def _recv_exact(sock, n, deadline=None):
    buf = bytearray()
    while len(buf) < n:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProxyTimeoutError("SOCKS5 数据读取超时")
            sock.settimeout(max(0.1, remaining))
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout as err:
            raise ProxyTimeoutError("SOCKS5 握手或读取超时", cause=err) from None
        if not chunk:
            raise ProxyConnectionError("SOCKS5 连接意外关闭")
        buf.extend(chunk)
    return bytes(buf)


def dial_upstream_socks5(
    upstream_host,
    upstream_port,
    username,
    password,
    target_host,
    target_port,
    connect_timeout=8.0,
    read_timeout=8.0,
    timeout=None,
):
    """Connect to upstream SOCKS5 proxy, authenticate (RFC 1929), and issue CONNECT to (target_host, target_port)."""
    if timeout is not None:
        connect_timeout = float(timeout)
        read_timeout = float(timeout)
    total_deadline = time.monotonic() + float(connect_timeout) + float(read_timeout)
    try:
        remote = socket.create_connection((upstream_host, int(upstream_port)), timeout=float(connect_timeout))
    except socket.gaierror as err:
        raise ProxyDnsError(f"无法解析 SOCKS5 代理服务器域名 {upstream_host}", cause=err) from None
    except socket.timeout as err:
        raise ProxyTimeoutError(f"连接 SOCKS5 代理服务器 {upstream_host}:{upstream_port} 超时", cause=err) from None
    except OSError as err:
        raise ProxyConnectionError(f"无法连接 SOCKS5 代理服务器 {upstream_host}:{upstream_port}（{err}）", cause=err) from None

    try:
        remote.settimeout(float(read_timeout))
        if username or password:
            remote.sendall(b"\x05\x02\x00\x02")
        else:
            remote.sendall(b"\x05\x01\x00")

        ver, method = _recv_exact(remote, 2, deadline=total_deadline)
        if ver != 5:
            raise ProxyConnectionError(f"上游代理不是有效的 SOCKS5 服务（返回版本 {ver}）")

        if method == 0x02:
            u_bytes = (username or "").encode("utf-8")
            p_bytes = (password or "").encode("utf-8")
            if len(u_bytes) > 255 or len(p_bytes) > 255:
                raise ProxyConfigError("SOCKS5 账号或密码长度超过 255 字节。")
            auth_pkt = b"\x01" + bytes([len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes
            remote.sendall(auth_pkt)
            _auth_ver, auth_status = _recv_exact(remote, 2, deadline=total_deadline)
            if auth_status != 0x00:
                raise ProxyAuthError("SOCKS5 代理账密认证失败，请检查代理账号和密码是否正确。")
        elif method == 0xFF:
            raise ProxyAuthError("SOCKS5 代理拒绝了认证方式。")
        elif method != 0x00:
            raise ProxyAuthError(f"SOCKS5 代理返回了不支持的认证方式：{method}")

        host_bytes = target_host.encode("idna")
        req = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack("!H", int(target_port))
        remote.sendall(req)

        _r_ver, rep, _rsv, atyp = _recv_exact(remote, 4, deadline=total_deadline)
        if rep != 0x00:
            raise ProxyConnectionError(f"SOCKS5 代理连接目标 {target_host}:{target_port} 失败（SOCKS5 错误码 {rep}）")
        if atyp == 0x01:
            _recv_exact(remote, 4, deadline=total_deadline)
        elif atyp == 0x03:
            dlen = _recv_exact(remote, 1, deadline=total_deadline)[0]
            _recv_exact(remote, dlen, deadline=total_deadline)
        elif atyp == 0x04:
            _recv_exact(remote, 16, deadline=total_deadline)
        _recv_exact(remote, 2, deadline=total_deadline)
        return remote
    except Exception:
        try:
            remote.close()
        except Exception:
            pass
        raise


def _http_get_json_via_socks5(
    host,
    port,
    user,
    pwd,
    target_host,
    path,
    connect_timeout=8.0,
    read_timeout=8.0,
    timeout=None,
):
    if timeout is not None:
        connect_timeout = float(timeout)
        read_timeout = float(timeout)
    sock = dial_upstream_socks5(
        host,
        port,
        user,
        pwd,
        target_host,
        80,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )
    read_deadline = time.monotonic() + float(read_timeout)
    try:
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {target_host}\r\n"
            "User-Agent: curl/8.0\r\n"
            "Accept: application/json\r\n"
            "Cache-Control: no-cache, no-store\r\n"
            "Pragma: no-cache\r\n"
            "Connection: close\r\n\r\n"
        )
        sock.sendall(req.encode("utf-8"))
        resp = bytearray()
        while len(resp) < 65536:
            remaining = read_deadline - time.monotonic()
            if remaining <= 0:
                if resp:
                    break
                raise ProxyTimeoutError(f"通过代理读取 {target_host} 响应超时")
            sock.settimeout(max(0.1, min(remaining, 3.5)))
            try:
                chunk = sock.recv(4096)
            except socket.timeout as err:
                if resp:
                    break
                raise ProxyTimeoutError(f"通过代理读取 {target_host} 响应超时", cause=err) from None
            if not chunk:
                break
            resp.extend(chunk)
            if b"\r\n\r\n" in resp and b"}" in resp:
                _, _, maybe_body = resp.decode("utf-8", errors="replace").partition("\r\n\r\n")
                m_try = re.search(r"\{.*\}", maybe_body.strip(), re.S)
                if m_try:
                    try:
                        json.loads(m_try.group(0))
                        break
                    except ValueError:
                        pass
        raw_text = resp.decode("utf-8", errors="replace")
        header_part, _, body = raw_text.partition("\r\n\r\n")
        status_line = header_part.splitlines()[0] if header_part else ""
        status_match = re.match(r"HTTP/\d\.\d\s+(\d{3})", status_line)
        if status_match:
            http_code = int(status_match.group(1))
            if not (200 <= http_code < 300):
                raise ProxyProbeError(f"IP 检测服务 {target_host} 返回 HTTP {http_code}")
        body = body.strip()
        m = re.search(r"\{.*\}", body, re.S)
        if not m:
            raise ProxyProbeError(f"IP 检测服务 {target_host} 未返回有效 JSON")
        return json.loads(m.group(0))
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _probe_single_exit_ip_once(
    dial_host,
    dial_port,
    dial_user,
    dial_pwd,
    connect_timeout=8.0,
    read_timeout=8.0,
):
    """Query exit IP & country through the specified SOCKS5 endpoint (local forwarder or upstream) and validate IP format."""
    errors = []

    per_conn_timeout = min(float(connect_timeout), 5.0)
    per_read_timeout = min(float(read_timeout), 5.0)

    # 1. ip-api.com
    try:
        info = _http_get_json_via_socks5(
            dial_host,
            dial_port,
            dial_user,
            dial_pwd,
            "ip-api.com",
            "/json/?fields=status,message,country,countryCode,regionName,city,timezone,isp,query&lang=zh-CN",
            connect_timeout=per_conn_timeout,
            read_timeout=per_read_timeout,
        )
        ip_candidate = str(info.get("query") or "").strip()
        if info.get("status") == "success" and is_valid_ip_address(ip_candidate):
            country = info.get("country") or info.get("countryCode") or "未知国家"
            loc = " ".join(x for x in (info.get("country"), info.get("regionName"), info.get("city")) if x)
            return {
                "ok": True,
                "ip": ip_candidate,
                "country": country,
                "country_code": info.get("countryCode") or "",
                "timezone": info.get("timezone") or "",
                "location": loc or country,
                "isp": info.get("isp", ""),
                "source": "ip-api.com",
            }
        errors.append(f"ip-api.com: {info.get('message') or 'invalid ip'}")
    except ProxyAuthError:
        raise
    except Exception as err:
        errors.append(f"ip-api.com: {err}")

    # 2. ipwho.is
    try:
        info = _http_get_json_via_socks5(
            dial_host,
            dial_port,
            dial_user,
            dial_pwd,
            "ipwho.is",
            "/?lang=zh-CN",
            connect_timeout=per_conn_timeout,
            read_timeout=per_read_timeout,
        )
        ip_candidate = str(info.get("ip") or "").strip()
        if info.get("success", True) is not False and is_valid_ip_address(ip_candidate):
            country = info.get("country") or info.get("country_code") or "未知国家"
            loc = " ".join(x for x in (info.get("country"), info.get("region"), info.get("city")) if x)
            tz_val = (info.get("timezone") or {}).get("id") if isinstance(info.get("timezone"), dict) else (info.get("timezone") or "")
            return {
                "ok": True,
                "ip": ip_candidate,
                "country": country,
                "country_code": info.get("country_code") or "",
                "timezone": tz_val or "",
                "location": loc or country,
                "isp": (info.get("connection") or {}).get("isp", ""),
                "source": "ipwho.is",
            }
        errors.append(f"ipwho.is: {info.get('message') or 'invalid ip'}")
    except ProxyAuthError:
        raise
    except Exception as err:
        errors.append(f"ipwho.is: {err}")

    # 3. api.ipify.org
    try:
        info = _http_get_json_via_socks5(
            dial_host,
            dial_port,
            dial_user,
            dial_pwd,
            "api.ipify.org",
            "/?format=json",
            connect_timeout=per_conn_timeout,
            read_timeout=per_read_timeout,
        )
        ip_candidate = str(info.get("ip") or "").strip()
        if is_valid_ip_address(ip_candidate):
            return {
                "ok": True,
                "ip": ip_candidate,
                "country": "未知国家",
                "location": "未知国家",
                "isp": "",
                "source": "api.ipify.org",
            }
        errors.append("api.ipify.org: invalid ip")
    except ProxyAuthError:
        raise
    except Exception as err:
        errors.append(f"api.ipify.org: {err}")

    summary = "；".join(errors[:3]) if errors else "所有检测源无响应"
    if any("超时" in e or "timed out" in e.lower() for e in errors):
        raise ProxyTimeoutError(f"出口 IP 检测超时（{summary}）")
    if any("无法解析" in e for e in errors):
        raise ProxyDnsError(f"代理域名解析失败（{summary}）")
    raise ProxyProbeError(f"出口 IP 检测失败（{summary}）")


class LocalSocks5Forwarder:
    """Local unauthenticated SOCKS5 server on 127.0.0.1 that bridges Chromium to an authenticated upstream SOCKS5 proxy."""

    def __init__(self, proxy_cfg):
        self.proxy_cfg = dict(proxy_cfg)
        self.session_id = secrets.token_hex(4)
        self._lock = threading.RLock()
        self._active_sockets = set()
        self._running = False
        self._server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_sock.bind(("127.0.0.1", 0))
        self._server_sock.listen(128)
        self.local_port = self._server_sock.getsockname()[1]

    @property
    def playwright_proxy(self):
        return {"server": f"socks5://127.0.0.1:{self.local_port}"}

    def start(self):
        with self._lock:
            if self._running:
                return self
            self._running = True
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return self

    def update_upstream(self, new_cfg):
        """Atomically update the upstream SOCKS5 configuration used by this forwarder."""
        with self._lock:
            self.proxy_cfg.update(new_cfg)

    def rotate_session(self, new_session_id=None):
        """Generate a fresh session ID for the next account and close all previous sockets to force a new upstream connection."""
        with self._lock:
            self.session_id = new_session_id or secrets.token_hex(4)
            old_sockets = list(self._active_sockets)
            self._active_sockets.clear()
        for s in old_sockets:
            try:
                s.close()
            except Exception:
                pass
        return self.session_id

    def stop(self):
        with self._lock:
            self._running = False
        try:
            self._server_sock.close()
        except Exception:
            pass
        self.rotate_session()

    def _register_sock(self, sock, expected_sid=None):
        with self._lock:
            if not self._running or (expected_sid is not None and self.session_id != expected_sid):
                try:
                    sock.close()
                except Exception:
                    pass
                return False
            self._active_sockets.add(sock)
            return True

    def _unregister_sock(self, sock):
        with self._lock:
            self._active_sockets.discard(sock)

    def _accept_loop(self):
        while self._running:
            try:
                client_sock, _ = self._server_sock.accept()
            except OSError:
                break
            with self._lock:
                sid = self.session_id
            if not self._register_sock(client_sock, expected_sid=sid):
                continue
            threading.Thread(target=self._handle_client, args=(client_sock, sid), daemon=True).start()

    def _handle_client(self, client_sock, initial_sid):
        remote_sock = None
        try:
            client_sock.settimeout(15.0)
            ver, nmethods = _recv_exact(client_sock, 2)
            if ver != 5:
                return
            _recv_exact(client_sock, nmethods)
            client_sock.sendall(b"\x05\x00")

            ver, cmd, _rsv, atyp = _recv_exact(client_sock, 4)
            if ver != 5 or cmd != 1:
                client_sock.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                return

            if atyp == 0x01:
                target_host = socket.inet_ntoa(_recv_exact(client_sock, 4))
            elif atyp == 0x03:
                dlen = _recv_exact(client_sock, 1)[0]
                target_host = _recv_exact(client_sock, dlen).decode("utf-8", errors="replace")
            elif atyp == 0x04:
                target_host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client_sock, 16))
            else:
                return
            target_port = struct.unpack("!H", _recv_exact(client_sock, 2))[0]

            with self._lock:
                sid = self.session_id
                cfg = dict(self.proxy_cfg)
                running = self._running

            if not running or sid != initial_sid:
                return

            user, pwd = resolve_session_credentials(cfg.get("username", ""), cfg.get("password", ""), sid)
            connect_timeout = float(cfg.get("connect_timeout_seconds") or 8.0)
            read_timeout = float(cfg.get("read_timeout_seconds") or 8.0)
            remote_sock = dial_upstream_socks5(
                cfg["host"],
                cfg["port"],
                user,
                pwd,
                target_host,
                target_port,
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
            )
            if not self._register_sock(remote_sock, expected_sid=sid):
                return

            client_sock.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            client_sock.settimeout(None)
            remote_sock.settimeout(None)

            sockets = [client_sock, remote_sock]
            while self._running:
                readable, _, exceptional = select.select(sockets, [], sockets, 60.0)
                if exceptional or not readable:
                    break
                for r in readable:
                    data = r.recv(16384)
                    if not data:
                        return
                    if r is client_sock:
                        remote_sock.sendall(data)
                    else:
                        client_sock.sendall(data)
        except Exception:
            try:
                client_sock.sendall(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
            except Exception:
                pass
        finally:
            self._unregister_sock(client_sock)
            try:
                client_sock.close()
            except Exception:
                pass
            if remote_sock is not None:
                self._unregister_sock(remote_sock)
                try:
                    remote_sock.close()
                except Exception:
                    pass


class NetworkStateManager:
    """Thread-safe coordinator managing network states (IDLE -> REFRESHING -> VERIFYING -> READY / FAILED),
    deduplicating concurrent refresh calls, verifying exit IP via the actual browser forwarder path,
    and emitting sanitized diagnostic logs.
    """

    def __init__(
        self,
        proxy_cfg=None,
        forwarder=None,
        *,
        log_fn=None,
        trigger_fn=None,
        probe_fn=None,
        direct_probe_fn=None,
        lock_check_fn=None,
        min_refresh_interval_seconds=0.8,
    ):
        self._lock = threading.RLock()
        self.proxy_cfg = dict(proxy_cfg or load_proxy_config())
        self.forwarder = forwarder
        self.state = NetworkState.IDLE
        self.last_ip = ""
        self.last_country = ""
        self.last_location = ""
        self.last_session_id = ""
        self.last_refresh_monotonic = 0.0
        self.consecutive_failures = 0
        self._log_fn = log_fn or (lambda msg: print(msg, flush=True))
        self._trigger_fn = trigger_fn or trigger_refresh_url
        self._probe_fn = probe_fn or _probe_single_exit_ip_once
        self._direct_probe_fn = direct_probe_fn or probe_direct_ip
        self._lock_check_fn = lock_check_fn or is_registration_task_lock_held
        self.min_refresh_interval_seconds = float(min_refresh_interval_seconds)
        self.history = []

    def _transition(self, next_state, *, task_id="-", op="state_change", detail=""):
        prev_state = self.state
        self.state = next_state
        ts = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        secrets_list = [self.proxy_cfg.get("password", ""), self.proxy_cfg.get("username", "")]
        safe_detail = sanitize_sensitive_text(detail, secrets_list)
        entry = {
            "time": ts,
            "task_id": str(task_id or "-"),
            "op": op,
            "state_from": prev_state.value,
            "state_to": next_state.value,
            "detail": safe_detail,
        }
        self.history.append(entry)
        if len(self.history) > 200:
            self.history = self.history[-150:]

    def _emit_diagnostic_log(
        self,
        *,
        task_id,
        op,
        started_iso,
        ended_iso,
        duration_ms,
        refresh_status,
        prev_ip,
        curr_ip,
        country,
        verify_result,
        error_type="-",
        error_reason="-",
        retry_count=0,
        final_state=None,
    ):
        secrets_list = [self.proxy_cfg.get("password", "")]
        safe_reason = sanitize_sensitive_text(error_reason, secrets_list)
        safe_refresh = sanitize_sensitive_text(refresh_status, secrets_list)
        final_st = (final_state or self.state).value
        msg = (
            f"[NET-DIAG] time={ended_iso} | task_id={task_id} | op={op} | "
            f"window={started_iso}~{ended_iso} ({duration_ms}ms) | "
            f"refresh_status={safe_refresh} | ip={prev_ip or '无'}->{curr_ip or '未知'} ({country or '未知'}) | "
            f"verify={verify_result} | err={error_type}:{safe_reason} | "
            f"retries={retry_count} | state={final_st}"
        )
        # 写入运行记录/网络诊断.log，彻底静默终端输出
        try:
            diag_file = ROOT / "运行记录" / "网络诊断.log"
            diag_file.parent.mkdir(parents=True, exist_ok=True)
            with open(diag_file, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass
        # 若单元测试指定了非标准输出的测试收集器，依然保留回调
        if self._log_fn and self._log_fn is not print and getattr(self._log_fn, "__name__", "") not in ("<lambda>", "print"):
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def refresh_and_verify(
        self,
        *,
        task_id="default",
        call_refresh=True,
        is_manual=False,
        max_retries=None,
        verify_timeout=None,
        timeout=None,
        require_ip_change=None,
        poll_interval=0.5,
        backoff_base=0.6,
    ):
        """Execute a complete, thread-safe network refresh and exit IP verification cycle.

        - If `is_manual=True` and `call_refresh=True` while a background registration process holds
          `.注册任务.lock`, raises `ProxyBusyError` so manual refresh cannot hijack an active registration's IP.
        - Verifies exit IP through `self.forwarder` (`127.0.0.1:<local_port>`) when attached so the
          probe path is identical to Chrome's proxy configuration.
        """
        if is_manual and call_refresh and self._lock_check_fn():
            raise ProxyBusyError("后台注册任务正在运行中，为防止中途切换 IP 导致当前账号触发风控，已拒绝手动刷新 IP。")

        with self._lock:
            start_wall = datetime.now(timezone.utc).astimezone()
            started_iso = start_wall.strftime("%H:%M:%S.%f")[:-3]
            start_mono = time.monotonic()
            prev_ip = self.last_ip
            cfg = dict(self.proxy_cfg)

            if not cfg.get("enabled") and not is_manual:
                # Direct mode verification
                self._transition(NetworkState.VERIFYING, task_id=task_id, op="direct_verify", detail="直连模式检测出口 IP")
                direct_info = self._direct_probe_fn(timeout=float(cfg.get("read_timeout_seconds") or 6.0))
                end_wall = datetime.now(timezone.utc).astimezone()
                ended_iso = end_wall.strftime("%H:%M:%S.%f")[:-3]
                dur_ms = int((time.monotonic() - start_mono) * 1000)
                if direct_info.get("ok") and is_valid_ip_address(direct_info.get("ip")):
                    self.last_ip = direct_info["ip"]
                    self.last_country = direct_info.get("country") or "未知国家"
                    self.last_location = direct_info.get("location") or self.last_country
                    self.consecutive_failures = 0
                    self._transition(NetworkState.READY, task_id=task_id, op="direct_verify", detail=f"ip={self.last_ip}")
                    self._emit_diagnostic_log(
                        task_id=task_id,
                        op="direct_verify",
                        started_iso=started_iso,
                        ended_iso=ended_iso,
                        duration_ms=dur_ms,
                        refresh_status="SKIPPED_DIRECT",
                        prev_ip=prev_ip,
                        curr_ip=self.last_ip,
                        country=self.last_country,
                        verify_result="DIRECT_OK",
                        retry_count=0,
                        final_state=NetworkState.READY,
                    )
                    return {
                        **direct_info,
                        "state": NetworkState.READY.value,
                        "ip_changed": bool(prev_ip and prev_ip != self.last_ip),
                        "previous_ip": prev_ip,
                    }
                else:
                    self._transition(NetworkState.FAILED, task_id=task_id, op="direct_verify", detail="直连出口 IP 无法确认")
                    self._emit_diagnostic_log(
                        task_id=task_id,
                        op="direct_verify",
                        started_iso=started_iso,
                        ended_iso=ended_iso,
                        duration_ms=dur_ms,
                        refresh_status="SKIPPED_DIRECT",
                        prev_ip=prev_ip,
                        curr_ip="",
                        country="",
                        verify_result="DIRECT_FAILED",
                        error_type="ProxyProbeError",
                        error_reason="直连出口 IP 检测不可用",
                        retry_count=0,
                        final_state=NetworkState.FAILED,
                    )
                    raise ProxyProbeError("直连模式下无法确认当前出口 IP 与网络连通性。")

            host = str(cfg.get("host", "")).strip()
            port = int(cfg.get("port") or 0)
            if not host or not (1 <= port <= 65535):
                self._transition(NetworkState.FAILED, task_id=task_id, op="proxy_refresh_verify", detail="缺少代理地址或端口")
                raise ProxyConfigError("尚未配置有效的 SOCKS5 代理地址和端口。")

            max_attempts = int(max_retries if max_retries is not None else cfg.get("max_refresh_retries", 3))
            max_attempts = max(1, min(6, max_attempts))
            eff_verify_timeout = verify_timeout if verify_timeout is not None else timeout
            v_timeout = float(eff_verify_timeout if eff_verify_timeout is not None else cfg.get("verify_timeout_seconds", 15.0))
            c_timeout = float(cfg.get("connect_timeout_seconds", 8.0))
            r_timeout = float(cfg.get("read_timeout_seconds", 8.0))
            require_change = bool(require_ip_change if require_ip_change is not None else cfg.get("require_ip_change", False))

            last_err = None
            refresh_status_str = "NOT_REQUESTED"
            refreshed_flag = False
            retries_used = 0

            for attempt in range(max_attempts):
                retries_used = attempt
                try:
                    # Step 1: REFRESHING
                    self._transition(
                        NetworkState.REFRESHING,
                        task_id=task_id,
                        op="proxy_refresh_verify",
                        detail=f"attempt={attempt + 1}/{max_attempts}",
                    )
                    if self.forwarder is not None:
                        sid = self.forwarder.rotate_session()
                    else:
                        sid = secrets.token_hex(4)
                    self.last_session_id = sid

                    refresh_url = str(cfg.get("refresh_url") or "").strip()
                    now_mono = time.monotonic()
                    if call_refresh and refresh_url:
                        if self.last_refresh_monotonic > 0 and (now_mono - self.last_refresh_monotonic) < self.min_refresh_interval_seconds and attempt == 0:
                            refresh_status_str = "DEDUP_SKIPPED"
                            refreshed_flag = True
                        else:
                            ok_ref, ref_meta = self._trigger_fn(refresh_url, wait_seconds=1.0, timeout=max(c_timeout, r_timeout))
                            self.last_refresh_monotonic = time.monotonic()
                            refreshed_flag = bool(ok_ref)
                            refresh_status_str = f"HTTP_{ref_meta.get('http_status', 200)}"
                            new_proxy = ref_meta.get("new_proxy")
                            if new_proxy and new_proxy.get("host") and new_proxy.get("port"):
                                cfg["host"] = new_proxy["host"]
                                cfg["port"] = int(new_proxy["port"])
                                if new_proxy.get("username"):
                                    cfg["username"] = new_proxy["username"]
                                    cfg["password"] = new_proxy.get("password", "")
                                self.proxy_cfg.update(cfg)
                                if self.forwarder is not None:
                                    self.forwarder.update_upstream(cfg)
                    else:
                        refresh_status_str = "SESSION_ROTATED_ONLY"

                    # Step 2: VERIFYING (poll until valid IP and optional IP change within v_timeout)
                    self._transition(
                        NetworkState.VERIFYING,
                        task_id=task_id,
                        op="proxy_refresh_verify",
                        detail=f"sid={sid} refresh={refresh_status_str}",
                    )

                    verify_deadline = time.monotonic() + v_timeout
                    probe_result = None
                    last_probe_err = None

                    while time.monotonic() < verify_deadline:
                        # Always probe through LocalSocks5Forwarder if attached so Chrome's exact proxy path is verified
                        if self.forwarder is not None:
                            dial_host = "127.0.0.1"
                            dial_port = self.forwarder.local_port
                            dial_user = ""
                            dial_pwd = ""
                        else:
                            dial_host = cfg["host"]
                            dial_port = int(cfg["port"])
                            dial_user, dial_pwd = resolve_session_credentials(
                                cfg.get("username", ""), cfg.get("password", ""), sid
                            )

                        try:
                            res = self._probe_fn(
                                dial_host,
                                dial_port,
                                dial_user,
                                dial_pwd,
                                connect_timeout=min(c_timeout, max(1.0, verify_deadline - time.monotonic())),
                                read_timeout=min(r_timeout, max(1.0, verify_deadline - time.monotonic())),
                            )
                            candidate_ip = str(res.get("ip") or "").strip()
                            if not is_valid_ip_address(candidate_ip):
                                raise ProxyProbeError(f"检测返回的 IP 格式无效：{candidate_ip}")

                            # If refresh URL was called and previous IP exists, wait briefly on first poll if IP hasn't switched yet
                            if (
                                call_refresh
                                and refresh_url
                                and prev_ip
                                and candidate_ip == prev_ip
                                and (time.monotonic() + poll_interval) < verify_deadline
                            ):
                                if require_change:
                                    last_probe_err = ProxyProbeError(f"出口 IP 未发生变化（仍为 {candidate_ip}）")
                                    time.sleep(poll_interval)
                                    continue
                                # Even if require_change is False, give dynamic tunnel one brief poll opportunity to finish switching
                                if res.get("_retried_same_ip") is None:
                                    res["_retried_same_ip"] = True
                                    probe_result = res
                                    time.sleep(min(poll_interval, 0.4))
                                    try:
                                        res2 = self._probe_fn(
                                            dial_host,
                                            dial_port,
                                            dial_user,
                                            dial_pwd,
                                            connect_timeout=c_timeout,
                                            read_timeout=r_timeout,
                                        )
                                        if is_valid_ip_address(res2.get("ip")):
                                            probe_result = res2
                                    except Exception:
                                        pass
                                    break
                            probe_result = res
                            break
                        except ProxyAuthError:
                            raise
                        except Exception as p_err:
                            last_probe_err = p_err
                            if (time.monotonic() + poll_interval) >= verify_deadline:
                                break
                            time.sleep(poll_interval)

                    if probe_result is None:
                        if isinstance(last_probe_err, ProxyNetworkError):
                            raise last_probe_err
                        raise ProxyProbeError(str(last_probe_err or "出口 IP 验证超时未就绪"))

                    curr_ip = probe_result["ip"]
                    ip_changed = bool(prev_ip and curr_ip != prev_ip)
                    if require_change and prev_ip and not ip_changed:
                        raise ProxyProbeError(f"刷新后出口 IP 未发生变化（仍为 {curr_ip}）")

                    # Step 3: READY
                    self.last_ip = curr_ip
                    self.last_country = probe_result.get("country") or "未知国家"
                    self.last_location = probe_result.get("location") or self.last_country
                    self.consecutive_failures = 0
                    verify_tag = "IP_CHANGED_OK" if ip_changed else ("INITIAL_IP_OK" if not prev_ip else "IP_UNCHANGED_OK")
                    self._transition(
                        NetworkState.READY,
                        task_id=task_id,
                        op="proxy_refresh_verify",
                        detail=f"ip={curr_ip} country={self.last_country} ({verify_tag})",
                    )
                    end_wall = datetime.now(timezone.utc).astimezone()
                    ended_iso = end_wall.strftime("%H:%M:%S.%f")[:-3]
                    dur_ms = int((time.monotonic() - start_mono) * 1000)
                    self._emit_diagnostic_log(
                        task_id=task_id,
                        op="proxy_refresh_verify",
                        started_iso=started_iso,
                        ended_iso=ended_iso,
                        duration_ms=dur_ms,
                        refresh_status=refresh_status_str,
                        prev_ip=prev_ip,
                        curr_ip=curr_ip,
                        country=self.last_country,
                        verify_result=verify_tag,
                        retry_count=retries_used,
                        final_state=NetworkState.READY,
                    )
                    return {
                        "ok": True,
                        "ip": curr_ip,
                        "country": self.last_country,
                        "location": self.last_location,
                        "isp": probe_result.get("isp", ""),
                        "session_id": sid,
                        "refreshed": refreshed_flag,
                        "refresh_status": refresh_status_str,
                        "ip_changed": ip_changed,
                        "previous_ip": prev_ip,
                        "state": NetworkState.READY.value,
                        "retries": retries_used,
                    }

                except ProxyNetworkError as net_err:
                    last_err = net_err
                    if not net_err.retryable or attempt >= max_attempts - 1:
                        break
                    sleep_sec = backoff_base * (2 ** attempt)
                    time.sleep(sleep_sec)
                except Exception as unexpected:
                    last_err = ProxyNetworkError(
                        f"网络刷新或验证异常（{type(unexpected).__name__}: {unexpected}）",
                        retryable=True,
                        cause=unexpected,
                    )
                    if attempt >= max_attempts - 1:
                        break
                    time.sleep(backoff_base * (2 ** attempt))

            # Step 4: FAILED
            self.consecutive_failures += 1
            err_type = type(last_err).__name__ if last_err else "ProxyNetworkError"
            err_reason = str(last_err) if last_err else "未知网络错误"
            self._transition(
                NetworkState.FAILED,
                task_id=task_id,
                op="proxy_refresh_verify",
                detail=f"{err_type}: {err_reason}",
            )
            end_wall = datetime.now(timezone.utc).astimezone()
            ended_iso = end_wall.strftime("%H:%M:%S.%f")[:-3]
            dur_ms = int((time.monotonic() - start_mono) * 1000)
            self._emit_diagnostic_log(
                task_id=task_id,
                op="proxy_refresh_verify",
                started_iso=started_iso,
                ended_iso=ended_iso,
                duration_ms=dur_ms,
                refresh_status=refresh_status_str,
                prev_ip=prev_ip,
                curr_ip="",
                country="",
                verify_result="FAILED",
                error_type=err_type,
                error_reason=err_reason,
                retry_count=retries_used,
                final_state=NetworkState.FAILED,
            )
            raise last_err


# Shared default manager for manual console checks
_DEFAULT_MANAGER_LOCK = threading.RLock()
_DEFAULT_MANAGER = None


def get_default_network_manager(cfg=None):
    global _DEFAULT_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = NetworkStateManager(proxy_cfg=cfg or load_proxy_config())
        elif cfg is not None:
            _DEFAULT_MANAGER.proxy_cfg = dict(cfg)
        return _DEFAULT_MANAGER


def probe_exit_ip(
    cfg=None,
    session_id=None,
    call_refresh=False,
    timeout=12.0,
    *,
    forwarder=None,
    task_id="probe",
    is_manual=False,
    max_retries=2,
):
    """Backward-compatible entry point that executes state-managed IP refresh and exit verification."""
    resolved_cfg = dict(cfg or load_proxy_config())
    resolved_cfg["enabled"] = True
    if forwarder is not None:
        mgr = NetworkStateManager(proxy_cfg=resolved_cfg, forwarder=forwarder)
    else:
        mgr = get_default_network_manager(resolved_cfg)
        mgr.proxy_cfg = resolved_cfg
    return mgr.refresh_and_verify(
        task_id=task_id,
        call_refresh=bool(call_refresh),
        is_manual=bool(is_manual),
        max_retries=max_retries,
        verify_timeout=float(timeout or 12.0),
    )


def probe_direct_ip(timeout=6.0):
    """Query current direct exit IP and Country when SOCKS5 proxy is not enabled."""
    for url in (
        "http://ip-api.com/json/?fields=status,country,countryCode,regionName,city,timezone,isp,query&lang=zh-CN",
        "http://ipwho.is/?lang=zh-CN",
        "https://api.ipify.org/?format=json",
    ):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "curl/8.0", "Cache-Control": "no-cache"},
            )
            with _urlopen_with_ssl_fallback(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode() or 200
                if not (200 <= int(status) < 300):
                    continue
                info = json.loads(resp.read(8192).decode("utf-8", errors="replace"))
                ip = str(info.get("query") or info.get("ip") or "").strip()
                if is_valid_ip_address(ip):
                    country = info.get("country") or info.get("countryCode") or info.get("country_code") or "未知国家"
                    country_code = str(info.get("countryCode") or info.get("country_code") or "").strip()
                    tz_raw = info.get("timezone")
                    tz_str = tz_raw if isinstance(tz_raw, str) else ((tz_raw or {}).get("id") if isinstance(tz_raw, dict) else "")
                    loc = " ".join(
                        x for x in (country, info.get("regionName") or info.get("region"), info.get("city")) if x
                    )
                    return {
                        "ok": True,
                        "ip": ip,
                        "country": country,
                        "country_code": country_code,
                        "timezone": tz_str or "",
                        "location": loc or country,
                    }
        except Exception:
            continue
    return {"ok": False, "ip": "", "country": "未知国家", "country_code": "", "timezone": "", "location": "未知国家"}


# Static pool configuration is independent from legacy single-proxy settings.
PROXY_POOL_CONFIG_PATH = ROOT / '配置资料' / '代理池.json'
_POOL_THREAD_LOCK = threading.RLock()
_POOL_TEST_LOCK = threading.Lock()
from contextlib import contextmanager as _contextmanager


def normalize_static_proxy(value):
    import hashlib
    if not isinstance(value, dict):
        raise ValueError('代理配置格式无效。')
    raw = str(value.get('raw_input', '')).strip()
    if not raw or any(ord(c) < 32 for c in raw):
        raise ValueError('请填写代理地址。')
    if '://' in raw or raw.startswith('['):
        parsed = urllib.parse.urlsplit(raw if '://' in raw else 'socks5://' + raw)
        if parsed.scheme not in ('socks5', 'socks5h'):
            raise ValueError('只支持 SOCKS5 代理。')
        if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            raise ValueError('代理地址不能包含路径或查询参数。')
        host, port = parsed.hostname or '', parsed.port or 0
        username, password = urllib.parse.unquote(parsed.username or ''), urllib.parse.unquote(parsed.password or '')
    else:
        host, port, username, password = parse_proxy_string(raw)
    if not host or any(c.isspace() for c in host) or any(c in host for c in '/@?#') or not 1 <= port <= 65535:
        raise ValueError('主机或端口无效，请使用 host:port:user:pass。')
    if '{session}' in username or '{session}' in password:
        raise ValueError('静态代理不能包含动态会话占位符。')
    canonical = json.dumps([host.casefold(), port, username, password], ensure_ascii=False)
    return {'id': hashlib.sha256(canonical.encode()).hexdigest()[:24], 'raw_input': raw,
            'host': host, 'port': port, 'username': username, 'password': password}


def parse_proxy_pool_text(text):
    if not isinstance(text, str):
        raise ValueError('请粘贴多行代理文本。')
    nodes, seen = [], set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            node = normalize_static_proxy({'raw_input': line})
        except ValueError:
            raise ValueError(f'第 {number} 行格式不合法，请使用 host:port:user:pass。') from None
        if node['id'] not in seen:
            seen.add(node['id']); nodes.append(node)
    return nodes


def load_proxy_pool_config():
    """Read only, including one-time compatibility with the old single endpoint."""
    if not PROXY_POOL_CONFIG_PATH.exists():
        legacy = load_proxy_config()
        raw = legacy.get('raw_input', '')
        if not raw and legacy.get('host'):
            host = legacy['host']; authority = f'[{host}]' if ':' in host else host
            auth = ''
            if legacy.get('username'):
                auth = urllib.parse.quote(legacy['username'], safe='') + ':' + urllib.parse.quote(legacy.get('password', ''), safe='') + '@'
            raw = f"socks5://{auth}{authority}:{legacy.get('port', 0)}"
        data = {'enabled': bool(legacy.get('enabled')), 'strategy': 'round_robin', 'next_index': 0,
                'nodes': [{'raw_input': raw}] if raw else []}
    else:
        try:
            data = json.loads(PROXY_POOL_CONFIG_PATH.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise ProxyConfigError('代理池文件无法读取；已停止分配，不会自动直连。') from None
    try:
        if (not isinstance(data, dict) or not isinstance(data.get('enabled'), bool)
                or not isinstance(data.get('nodes'), list)
                or data.get('strategy', 'round_robin') not in ('round_robin', 'random')
                or type(data.get('next_index', 0)) is not int or data.get('next_index', 0) < 0):
            raise ValueError('invalid pool')
        nodes, seen = [], set()
        for item in data['nodes']:
            normalized = normalize_static_proxy(item)
            status = item.get('status', 'untested' if item.get('enabled', True) else 'dead')
            checked = item.get('last_checked_at')
            if status not in ('untested', 'alive', 'dead') or checked is not None and not isinstance(checked, str):
                raise ValueError('invalid health state')
            if normalized['id'] not in seen:
                seen.add(normalized['id'])
                nodes.append({'id': normalized['id'], 'raw_input': normalized['raw_input'],
                              'status': status, 'last_checked_at': checked})
        return {'enabled': data['enabled'], 'strategy': data.get('strategy', 'round_robin'),
                'next_index': data.get('next_index', 0), 'nodes': nodes}
    except (ValueError, TypeError, AttributeError):
        raise ProxyConfigError('代理池配置无效，请检查代理格式；不会自动回退到直连。') from None


@_contextmanager
def _proxy_pool_lock():
    PROXY_POOL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _POOL_THREAD_LOCK, PROXY_POOL_CONFIG_PATH.with_suffix('.lock').open('a+b') as handle:
        handle.seek(0, os.SEEK_END)
        if not handle.tell():
            handle.write(b'\0'); handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_proxy_pool(data):
    import tempfile
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=PROXY_POOL_CONFIG_PATH.parent,
                                         prefix='.代理池-', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, PROXY_POOL_CONFIG_PATH)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _assert_pool_admin_idle():
    if is_registration_task_lock_held():
        raise ProxyBusyError('任务执行期间不能修改或批量检测代理池，请等待任务结束。')
    if _POOL_TEST_LOCK.locked():
        raise ProxyBusyError('代理池正在测活，请等待检测完成。')


def save_proxy_pool_config(payload):
    _assert_pool_admin_idle()
    strategy = payload.get('strategy', 'round_robin')
    if strategy not in ('round_robin', 'random') or not isinstance(payload.get('enabled'), bool):
        raise ValueError('代理池开关或调度策略无效。')
    parsed = parse_proxy_pool_text(payload.get('proxy_text'))
    with _proxy_pool_lock():
        _assert_pool_admin_idle()
        old = load_proxy_pool_config()
        previous = {n['id']: n for n in old['nodes']}
        nodes = []
        for n in parsed:
            health = previous.get(n['id'], {})
            nodes.append({'id': n['id'], 'raw_input': n['raw_input'], 'status': health.get('status', 'untested'),
                          'last_checked_at': health.get('last_checked_at')})
        cfg = {'enabled': payload['enabled'], 'strategy': strategy,
               'next_index': old['next_index'], 'nodes': nodes}
        _write_proxy_pool(cfg)
    return cfg


def proxy_pool_status():
    cfg = load_proxy_pool_config()
    nodes = cfg['nodes']
    return {**cfg, 'summary': {'total': len(nodes), 'available': sum(n['status'] != 'dead' for n in nodes),
                              'dead': sum(n['status'] == 'dead' for n in nodes),
                              'untested': sum(n['status'] == 'untested' for n in nodes)}}


def select_pool_proxy(exclude_ids=()):
    """alive and untested both participate; only dead nodes are excluded."""
    with _proxy_pool_lock():
        cfg = load_proxy_pool_config()
        if not cfg['enabled']:
            return None
        candidates = [n for n in cfg['nodes'] if n['status'] != 'dead' and n['id'] not in exclude_ids]
        if not candidates:
            raise ProxyConfigError('代理池没有可用节点，请测活或补充代理；不会自动直连。')
        if cfg['strategy'] == 'random':
            selected = secrets.choice(candidates)
            cfg['next_index'] += 1
        else:
            allowed = {n['id'] for n in candidates}
            start = cfg['next_index']
            for step in range(len(cfg['nodes'])):
                selected = cfg['nodes'][(start + step) % len(cfg['nodes'])]
                if selected['id'] in allowed:
                    cfg['next_index'] = start + step + 1
                    break
        _write_proxy_pool(cfg)
        return {**DEFAULT_PROXY_CONFIG, **normalize_static_proxy(selected), 'enabled': True,
                'refresh_url': '', 'require_ip_change': False, 'max_refresh_retries': 1}


def mark_proxy_health(identifier, alive):
    with _proxy_pool_lock():
        cfg = load_proxy_pool_config()
        node = next((n for n in cfg['nodes'] if n['id'] == identifier), None)
        if node is not None:
            node.update(status='alive' if alive else 'dead', last_checked_at=datetime.now(timezone.utc).isoformat())
            _write_proxy_pool(cfg)


def clear_dead_proxies():
    _assert_pool_admin_idle()
    with _proxy_pool_lock():
        _assert_pool_admin_idle()
        cfg = load_proxy_pool_config()
        old_count = len(cfg['nodes'])
        cfg['nodes'] = [n for n in cfg['nodes'] if n['status'] != 'dead']
        _write_proxy_pool(cfg)
        return old_count - len(cfg['nodes'])


def test_static_proxy(value):
    cfg = {**DEFAULT_PROXY_CONFIG, **normalize_static_proxy(value), 'enabled': True,
           'refresh_url': '', 'require_ip_change': False, 'connect_timeout_seconds': 3.0,
           'read_timeout_seconds': 3.0}
    # A separate manager prevents concurrent probes from overwriting a global proxy config.
    manager = NetworkStateManager(proxy_cfg=cfg)
    return manager.refresh_and_verify(call_refresh=False, max_retries=1, verify_timeout=6.0,
                                      is_manual=True, task_id='pool-health-check')


def test_proxy_pool():
    from concurrent.futures import ThreadPoolExecutor
    _assert_pool_admin_idle()
    if not _POOL_TEST_LOCK.acquire(blocking=False):
        raise ProxyBusyError('代理池正在测活，请等待检测完成。')
    try:
        cfg = load_proxy_pool_config()
        def check(node):
            try:
                info = test_static_proxy(normalize_static_proxy(node))
                # A failed probe must never be recorded as alive.
                if not is_valid_ip_address(info.get('ip')):
                    raise ProxyProbeError('未获取有效出口 IP。')
                return node['id'], True
            except (ProxyNetworkError, OSError, ValueError):
                return node['id'], False
        with ThreadPoolExecutor(max_workers=8) as workers:
            for identifier, alive in workers.map(check, cfg['nodes']):
                mark_proxy_health(identifier, alive)
        return proxy_pool_status()
    finally:
        _POOL_TEST_LOCK.release()
