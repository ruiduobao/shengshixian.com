"""本机普通用户账号系统（邮箱验证码 / GitHub OAuth）。

路由（由 serve.py 的模块分发调用 ``handle(handler, query)``）
------------------------------------------------------------
GET  /api/auth/session
POST /api/auth/email/start      {"email": "..."}
POST /api/auth/email/verify     {"email": "...", "code": "......"}
POST /api/auth/logout
GET  /api/auth/github?returnTo=/...
GET  /api/auth/callback/github（兼容旧别名 /api/auth/github/callback）

对外契约
--------
* ``handle(handler, query) -> bool``：不匹配的路径返回 False 且不写响应。
* ``current_user(handler) -> {"id", "name"} | None``：只读当前会话，不授予任何
  审核/管理权限；用户 id 为随机稳定 ID，不含邮箱。
* ``login_required() -> bool``：配置了公众登录或账号配置不完整/异常时为 True；
  四个登录凭据全部为空（仅配置 AUTH_ORIGIN 的调试场景）时为 False。

安全约束
--------
* 配置统一经 ``account_config.auth_config()`` 读取；邮箱登录需
  RESEND_API_KEY + AUTH_EMAIL_FROM，GitHub 登录需 GITHUB_CLIENT_ID +
  GITHUB_CLIENT_SECRET + AUTH_ORIGIN；不完整则禁用对应方式并返回 503。
* 验证码仅通过邮件发送，接口响应/日志/数据库均不保存或回显明文验证码；
  数据库只存 PBKDF2 哈希，短期有效、单次使用、限制尝试次数与发送频率。
* OAuth 使用一次性 state（哈希入库）、浏览器绑定 Cookie 与 PKCE S256；
  callback 不依赖同源 Origin，依靠 state + 绑定 Cookie + PKCE 防护。
* 会话令牌只在 Cookie 中明文出现，数据库仅存 SHA-256；Cookie 为
  HttpOnly + SameSite=Lax，HTTPS 时加 Secure；登录轮换旧会话，登出撤销。
* 所有业务表以 ``auth_`` 为前缀，写入 ``proposals.db_path()`` 指向的
  SQLite，不触碰 proposals 表。所有错误响应只返回通用中文信息。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

import account_config as _account_config_module
import proposals


SESSION_COOKIE = "ctamap_session"
OAUTH_COOKIE = "ctamap_oauth"

SESSION_TTL = 30 * 24 * 3600
CODE_TTL = 600
CODE_LENGTH = 6
CODE_MAX_ATTEMPTS = 5
OAUTH_STATE_TTL = 600
PBKDF2_ITERATIONS = 50_000
HTTP_TIMEOUT = 10
MAX_JSON_BODY = 16 * 1024
MAX_PROVIDER_BYTES = 256 * 1024
RATE_WINDOW = 600
EMAIL_START_PER_EMAIL = 5
EMAIL_START_PER_IP = 30
EMAIL_VERIFY_PER_EMAIL = 20
EMAIL_VERIFY_PER_IP = 60
GITHUB_START_PER_IP = 60

AUTH_KEYS = (
    "RESEND_API_KEY",
    "AUTH_EMAIL_FROM",
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "AUTH_ORIGIN",
)
CREDENTIAL_KEYS = AUTH_KEYS[:4]

RESEND_API_URL = "https://api.resend.com/emails"
GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"
GITHUB_EMAILS_URL = "https://api.github.com/user/emails"
GITHUB_CALLBACK_PATH = "/api/auth/callback/github"
GITHUB_LEGACY_CALLBACK_PATH = "/api/auth/github/callback"
OAUTH_COOKIE_PATH = "/api/auth"
GITHUB_EMAILS_PAGE_SIZE = 100
GITHUB_EMAILS_MAX_PAGES = 20
GITHUB_SCOPE = "read:user user:email"
# 仅用于拒绝自审的邮箱不可逆摘要域分隔前缀（绝不存储或回显明文邮箱）。
REVIEW_EMAIL_DIGEST_PREFIX = "ctamap-review-email-v1:"

_SESSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_STATE_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS auth_users (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_identities (
        user_id TEXT NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
        provider TEXT NOT NULL,
        subject TEXT NOT NULL,
        verified INTEGER NOT NULL DEFAULT 1,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (provider, subject),
        UNIQUE (user_id, provider)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_auth_identities_user
    ON auth_identities(user_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_email_digests (
        user_id TEXT NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
        provider TEXT NOT NULL,
        subject TEXT NOT NULL,
        email_digest TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, email_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_github_email_state (
        user_id TEXT PRIMARY KEY REFERENCES auth_users(id) ON DELETE CASCADE,
        subject TEXT NOT NULL,
        complete INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_sessions (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        revoked_at INTEGER
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_auth_sessions_user
    ON auth_sessions(user_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_email_codes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL,
        salt TEXT NOT NULL,
        code_hash TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL,
        consumed_at INTEGER
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_auth_email_codes_email
    ON auth_email_codes(email, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_oauth_states (
        state_hash TEXT PRIMARY KEY,
        verifier TEXT NOT NULL,
        binding_hash TEXT NOT NULL,
        return_to TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_rate_limits (
        key TEXT PRIMARY KEY,
        window_start INTEGER NOT NULL,
        count INTEGER NOT NULL
    )
    """,
)


class AuthError(Exception):
    """带 HTTP 状态码的通用认证错误；消息绝不包含秘密或用户输入回显。"""

    def __init__(self, status: int, message: str, headers=None):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.headers = dict(headers or {})


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _now() -> int:
    return int(time.time())


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _new_user_id() -> str:
    return "u_" + secrets.token_hex(16)


def _hash_code(code: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", code.encode("utf-8"), salt, PBKDF2_ITERATIONS
    ).hex()


def _generate_code() -> str:
    return str(secrets.randbelow(10 ** CODE_LENGTH)).zfill(CODE_LENGTH)


def _token_hash(value: str) -> str:
    return _sha256(value)


def _review_email_digest(canonical_email: str) -> str:
    """规范化邮箱的不可逆摘要；仅用于拒绝自审的相等性匹配，绝不回显。"""
    material = (REVIEW_EMAIL_DIGEST_PREFIX + canonical_email).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _normalize_email(value) -> str | None:
    if not isinstance(value, str):
        return None
    if len(value) > 254:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value):
        return None
    email = value.strip().lower()
    if not email or len(email) > 254:
        return None
    local, sep, domain = email.partition("@")
    if not sep or not local or not domain or "@" in domain:
        return None
    if len(local) > 64 or local.startswith(".") or local.endswith("."):
        return None
    if ".." in local:
        return None
    if not _EMAIL_RE.match(email):
        return None
    return email


def _mask_email(email: str) -> str:
    """生成不回显完整邮箱的掩码昵称（如 a***@example.com）。"""
    local, _sep, domain = email.partition("@")
    masked = (local[:1] if local else "") + "***@" + domain
    if masked.lower() == email:
        masked = "***@" + domain
    if masked.lower() == email:
        masked = "***"
    return masked[:120]


def _github_display_name(data: dict) -> str:
    for key in ("name", "login"):
        value = data.get(key)
        if isinstance(value, str):
            cleaned = "".join(
                ch for ch in value if ord(ch) >= 32 and ord(ch) != 127
            )
            cleaned = " ".join(cleaned.split())
            if cleaned:
                return cleaned[:80]
    return "GitHub 用户"


def _reject_constant(token: str):
    raise ValueError("non-finite JSON constant: %s" % token)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def _load_config() -> dict:
    """读取账号配置；任何读取异常由调用方按 fail-closed 处理。"""
    data = _account_config_module.auth_config()
    if not isinstance(data, dict):
        raise ValueError("invalid auth config")
    result = {}
    for key in AUTH_KEYS:
        value = data.get(key, "")
        result[key] = value.strip() if isinstance(value, str) else ""
    return result


def _normalize_origin(value) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > 512:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    host = parts.hostname
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    host = host.lower()
    host_display = "[" + host + "]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return f"{scheme}://{host_display}"
    return f"{scheme}://{host_display}:{port}"


def _origin_from_url(value) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > 2048:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return None
    return _normalize_origin(scheme + "://" + parts.netloc)


def _configured_origin() -> str | None:
    try:
        cfg = _load_config()
    except Exception:
        return None
    raw = cfg.get("AUTH_ORIGIN", "")
    if not raw:
        return None
    return _normalize_origin(raw)


def _email_config_from(cfg) -> dict | None:
    if not isinstance(cfg, dict):
        return None
    key = cfg.get("RESEND_API_KEY", "")
    sender = cfg.get("AUTH_EMAIL_FROM", "")
    if not key or not sender:
        return None
    if len(key) > 512 or len(sender) > 320:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in sender):
        return None
    return {"api_key": key, "from": sender}


def _github_config_from(cfg) -> dict | None:
    if not isinstance(cfg, dict):
        return None
    client_id = cfg.get("GITHUB_CLIENT_ID", "")
    client_secret = cfg.get("GITHUB_CLIENT_SECRET", "")
    origin_raw = cfg.get("AUTH_ORIGIN", "")
    if not client_id or not client_secret or not origin_raw:
        return None
    if len(client_id) > 256 or len(client_secret) > 512:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in client_id + client_secret):
        return None
    origin = _normalize_origin(origin_raw)
    if origin is None:
        return None
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "origin": origin,
        "callback": origin + GITHUB_CALLBACK_PATH,
    }


def _current_email_config() -> dict | None:
    try:
        return _email_config_from(_load_config())
    except Exception:
        return None


def _current_github_config() -> dict | None:
    try:
        return _github_config_from(_load_config())
    except Exception:
        return None


def _providers() -> dict:
    try:
        cfg = _load_config()
        return {
            "email": _email_config_from(cfg) is not None,
            "github": _github_config_from(cfg) is not None,
        }
    except Exception:
        return {"email": False, "github": False}


def login_required() -> bool:
    """公众登录已配置或凭据配置不完整/异常时返回 True（拒绝匿名写）。"""
    try:
        cfg = _load_config()
    except Exception:
        return True
    return any(bool(cfg.get(key, "").strip()) for key in CREDENTIAL_KEYS)


# ---------------------------------------------------------------------------
# 来源校验
# ---------------------------------------------------------------------------


def _header(headers, name: str):
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except Exception:
            value = None
        if value is not None:
            return value if isinstance(value, str) else str(value)
    try:
        items = headers.items()
    except Exception:
        return None
    target = name.lower()
    for key, value in items:
        if isinstance(key, str) and key.lower() == target:
            return value if isinstance(value, str) else str(value)
    return None


def _is_loopback_host(host: str) -> bool:
    host = (host or "").strip().lower().strip("[]")
    if host in ("localhost", "::1", "::ffff:127.0.0.1"):
        return True
    if host.startswith("127."):
        parts = host.split(".")
        if len(parts) != 4:
            return False
        return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts[1:])
    return False


def _allowed_origins(handler) -> set:
    origins = set()
    auth_origin = _configured_origin()
    if auth_origin:
        origins.add(auth_origin)
    host = _header(getattr(handler, "headers", None), "Host")
    if isinstance(host, str) and host.strip():
        host = host.strip()
        if (
            len(host) <= 255
            and not any(
                ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in host
            )
            and "/" not in host
            and "\\" not in host
            and "@" not in host
        ):
            for scheme in ("http", "https"):
                origin = _normalize_origin(scheme + "://" + host)
                if origin:
                    origins.add(origin)
    return origins


def _origin_allowed(handler, origin) -> bool:
    if not isinstance(origin, str):
        return False
    if origin.strip().lower() == "null":
        return False
    candidate = _normalize_origin(origin)
    if candidate is None:
        return False
    allowed = _allowed_origins(handler)
    if candidate in allowed:
        return True
    host = _header(getattr(handler, "headers", None), "Host")
    # 仅用于无 Host/AUTH_ORIGIN 的单元测试桩：允许本机回环来源。
    if not allowed and not (isinstance(host, str) and host.strip()):
        parsed = urllib.parse.urlsplit(candidate)
        return _is_loopback_host(parsed.hostname or "")
    return False


def _check_post_origin(handler) -> str | None:
    headers = getattr(handler, "headers", None)
    fetch_site = _header(headers, "Sec-Fetch-Site")
    if fetch_site is not None:
        fetch_site = fetch_site.strip().lower()
        if fetch_site not in ("same-origin", "none"):
            return "拒绝跨站请求"
    origin = _header(headers, "Origin")
    if origin is not None and origin.strip() != "":
        if not _origin_allowed(handler, origin):
            return "拒绝跨站请求"
        return None
    referer = _header(headers, "Referer")
    if referer is not None and referer.strip() != "":
        if not _origin_allowed(handler, _origin_from_url(referer)):
            return "拒绝跨站请求"
        return None
    if fetch_site is not None and fetch_site.strip().lower() in (
        "same-origin",
        "none",
    ):
        return None
    return "缺少来源信息，拒绝请求"


def _check_navigation_origin(handler) -> str | None:
    headers = getattr(handler, "headers", None)
    fetch_site = _header(headers, "Sec-Fetch-Site")
    if fetch_site is not None and fetch_site.strip().lower() not in (
        "same-origin",
        "none",
    ):
        return "拒绝跨站请求"
    origin = _header(headers, "Origin")
    if origin is not None and origin.strip() != "":
        if not _origin_allowed(handler, origin):
            return "拒绝跨站请求"
    referer = _header(headers, "Referer")
    if (
        referer is not None
        and referer.strip() != ""
        and (origin is None or origin.strip() == "")
    ):
        if not _origin_allowed(handler, _origin_from_url(referer)):
            return "拒绝跨站请求"
    return None


def _safe_return_to(value):
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if raw == "" or len(raw) > 512:
        return None
    if not raw.startswith("/") or raw.startswith("//"):
        return None
    if "\\" in raw:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    if parts.path.startswith("//"):
        return None
    lowered = raw.lower()
    if any(token in lowered for token in ("%5c", "%0d", "%0a", "%00")):
        return None
    if lowered.startswith("/%2f") or lowered.startswith("/%5c"):
        return None
    return raw


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------


def _ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)


def _connect() -> sqlite3.Connection:
    path = proposals.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    _ensure_schema(conn)
    return conn


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _lookup_session_token(conn: sqlite3.Connection, token: str) -> dict | None:
    row = conn.execute(
        """
        SELECT u.id AS id, u.name AS name
        FROM auth_sessions s
        JOIN auth_users u ON u.id = s.user_id
        WHERE s.token_hash = ?
          AND s.revoked_at IS NULL
          AND s.expires_at > ?
        """,
        (_token_hash(token), _now()),
    ).fetchone()
    if row is None:
        return None
    return {"id": row["id"], "name": row["name"]}


def _issue_session(
    conn: sqlite3.Connection, user_id: str, handler
) -> str:
    now = _now()
    old_token = _session_token(handler)
    if old_token is not None:
        conn.execute(
            "UPDATE auth_sessions SET revoked_at = ? "
            "WHERE token_hash = ? AND revoked_at IS NULL",
            (now, _token_hash(old_token)),
        )
    # 新登录轮换该用户全部既有会话，避免旧 Cookie 继续有效。
    conn.execute(
        "UPDATE auth_sessions SET revoked_at = ? "
        "WHERE user_id = ? AND revoked_at IS NULL",
        (now, user_id),
    )
    conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now,))
    token = secrets.token_urlsafe(32)
    conn.execute(
        """
        INSERT INTO auth_sessions
            (token_hash, user_id, created_at, expires_at, revoked_at)
        VALUES (?, ?, ?, ?, NULL)
        """,
        (_token_hash(token), user_id, now, now + SESSION_TTL),
    )
    return token


def current_user(handler) -> dict | None:
    """只读解析当前会话；任何无效/过期/撤销状态或读取异常都返回 None。"""
    token = _session_token(handler)
    if token is None:
        return None
    try:
        path = proposals.db_path()
        if not path.is_file():
            return None
        conn = sqlite3.connect(str(path), timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 3000")
        try:
            return _lookup_session_token(conn, token)
        finally:
            conn.close()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Cookie 与 HTTP
# ---------------------------------------------------------------------------


def _cookie_values(handler, name: str) -> list:
    headers = getattr(handler, "headers", None)
    raw_list = []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        try:
            values = get_all("Cookie")
            if values:
                raw_list.extend(str(value) for value in values if value)
        except Exception:
            pass
    if not raw_list:
        value = _header(headers, "Cookie")
        if value:
            raw_list.append(value)
    found = []
    for raw in raw_list:
        for part in raw.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            key, value = part.split("=", 1)
            if key.strip() == name:
                found.append(value.strip())
    return found


def _session_token(handler) -> str | None:
    values = _cookie_values(handler, SESSION_COOKIE)
    if len(values) != 1:
        return None
    token = values[0]
    if not _SESSION_TOKEN_RE.fullmatch(token):
        return None
    return token


def _is_secure_request(handler) -> bool:
    origin = _configured_origin()
    if origin and origin.startswith("https://"):
        return True
    proto = _header(getattr(handler, "headers", None), "X-Forwarded-Proto")
    if proto:
        first = proto.split(",", 1)[0].strip().lower()
        if first == "https":
            return True
    return False


def _cookie_header(
    handler, name: str, value: str, path: str, max_age: int
) -> str:
    parts = [
        f"{name}={value}",
        f"Path={path}",
        "HttpOnly",
        "SameSite=Lax",
        f"Max-Age={int(max_age)}",
    ]
    if max_age <= 0:
        parts.append("Expires=Thu, 01 Jan 1970 00:00:00 GMT")
    if _is_secure_request(handler):
        parts.append("Secure")
    return "; ".join(parts)


def _send_json(handler, status: int, payload: dict, extra_headers=None, cookies=None) -> None:
    data = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if extra_headers:
        for key, value in extra_headers.items():
            handler.send_header(str(key), str(value))
    for cookie in cookies or []:
        handler.send_header("Set-Cookie", cookie)
    handler.end_headers()
    handler.wfile.write(data)


def _send_redirect(handler, location: str, cookies=None) -> None:
    handler.send_response(302)
    handler.send_header("Location", location)
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("X-Content-Type-Options", "nosniff")
    for cookie in cookies or []:
        handler.send_header("Set-Cookie", cookie)
    handler.end_headers()


def _open_url(request: urllib.request.Request):
    """本机回环端点绕过系统代理（便于本地测试），外部端点保持默认行为。"""
    try:
        host = urllib.parse.urlsplit(request.full_url).hostname or ""
    except ValueError:
        host = ""
    if _is_loopback_host(host):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=HTTP_TIMEOUT)
    return urllib.request.urlopen(request, timeout=HTTP_TIMEOUT)


def _read_json_body(handler) -> dict:
    headers = getattr(handler, "headers", None)
    content_type = _header(headers, "Content-Type") or ""
    if content_type.split(";", 1)[0].strip().lower() != "application/json":
        raise AuthError(415, "仅接受 application/json 请求")
    length_raw = _header(headers, "Content-Length")
    if length_raw is None:
        raise AuthError(411, "缺少 Content-Length")
    try:
        length = int(str(length_raw).strip())
    except (TypeError, ValueError):
        raise AuthError(400, "Content-Length 无效")
    if length < 0:
        raise AuthError(400, "Content-Length 无效")
    if length > MAX_JSON_BODY:
        raise AuthError(413, "请求体过大")
    if length == 0:
        raise AuthError(400, "请求体不能为空")
    try:
        body = handler.rfile.read(length)
    except Exception:
        raise AuthError(400, "无法读取请求体")
    if not isinstance(body, (bytes, bytearray)) or len(body) != length:
        raise AuthError(400, "请求体不完整")
    try:
        text = bytes(body).decode("utf-8")
    except UnicodeDecodeError:
        raise AuthError(400, "请求体必须为 UTF-8 编码")
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError, TypeError):
        raise AuthError(400, "请求体不是有效的 JSON")
    if not isinstance(data, dict):
        raise AuthError(400, "请求体必须为 JSON 对象")
    return data


def _one(query, name: str):
    if not isinstance(query, dict):
        return None
    value = query.get(name)
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        if len(value) == 1 and isinstance(value[0], str):
            return value[0]
        return None
    return None


# ---------------------------------------------------------------------------
# 限流
# ---------------------------------------------------------------------------


def _client_ip(handler) -> str:
    address = getattr(handler, "client_address", None)
    if isinstance(address, (tuple, list)) and address:
        return str(address[0])
    if isinstance(address, str):
        return address
    return ""


def _rate_key(purpose: str, value: str) -> str:
    return "auth:" + purpose + ":" + _sha256(value)[:32]


def _rate_checks(
    handler,
    purpose: str,
    *,
    email: str | None = None,
    email_limit: int = 0,
    ip_limit: int = 0,
):
    checks = []
    if email is not None and email_limit:
        checks.append(
            (_rate_key(purpose + ":email", email), email_limit)
        )
    if ip_limit:
        checks.append(
            (_rate_key(purpose + ":ip", _client_ip(handler)), ip_limit)
        )
    return checks


def _enforce_rates(handler, checks) -> None:
    if not checks:
        return
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = _now()
            for key, limit in checks:
                row = conn.execute(
                    "SELECT window_start, count FROM auth_rate_limits WHERE key = ?",
                    (key,),
                ).fetchone()
                if (
                    row is not None
                    and row["window_start"] <= now < row["window_start"] + RATE_WINDOW
                ):
                    if row["count"] >= limit:
                        retry = max(
                            1, int(row["window_start"] + RATE_WINDOW - now)
                        )
                        raise AuthError(
                            429,
                            "请求过于频繁，请稍后再试",
                            {"Retry-After": str(retry)},
                        )
                    conn.execute(
                        "UPDATE auth_rate_limits SET count = count + 1 WHERE key = ?",
                        (key,),
                    )
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO auth_rate_limits "
                        "(key, window_start, count) VALUES (?, ?, 1)",
                        (key, now),
                    )
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise


# ---------------------------------------------------------------------------
# 邮箱验证码登录
# ---------------------------------------------------------------------------


def _send_resend_email(email: str, code: str, cfg: dict) -> None:
    minutes = max(1, CODE_TTL // 60)
    text = (
        f"你的 CTAmap 登录验证码是 {code}，{minutes} 分钟内有效且仅可使用一次。"
        "如非本人操作请忽略此邮件。"
    )
    html = (
        f"<p>你的 CTAmap 登录验证码是 <strong>{code}</strong>，"
        f"{minutes} 分钟内有效且仅可使用一次。</p>"
    )
    payload = {
        "from": cfg["from"],
        "to": [email],
        "subject": "CTAmap 登录验证码",
        "text": text,
        "html": html,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": "Bearer " + cfg["api_key"],
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "CTAmap-Auth/1.0",
    }
    request = urllib.request.Request(
        RESEND_API_URL, data=data, headers=headers, method="POST"
    )
    try:
        with _open_url(request) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if not (200 <= int(status) < 300):
                raise AuthError(503, "验证码发送失败，请稍后重试")
            response.read(MAX_PROVIDER_BYTES)
    except AuthError:
        raise
    except Exception:
        raise AuthError(503, "验证码发送失败，请稍后重试")


def _handle_email_start(handler, query) -> None:
    denied = _check_post_origin(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return
    cfg = _current_email_config()
    if cfg is None:
        _send_json(handler, 503, {"error": "邮箱登录未配置"})
        return
    data = _read_json_body(handler)
    extra = sorted(set(data.keys()) - {"email"})
    if extra:
        raise AuthError(400, "包含不支持的字段")
    if "email" not in data:
        raise AuthError(400, "缺少邮箱")
    email = _normalize_email(data.get("email"))
    if email is None:
        raise AuthError(400, "邮箱格式无效")

    _enforce_rates(
        handler,
        _rate_checks(
            handler,
            "email_start",
            email=email,
            email_limit=EMAIL_START_PER_EMAIL,
            ip_limit=EMAIL_START_PER_IP,
        ),
    )

    code = _generate_code()
    salt = secrets.token_bytes(16)
    code_hash = _hash_code(code, salt)
    now = _now()
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "DELETE FROM auth_email_codes "
                "WHERE email = ? AND consumed_at IS NULL",
                (email,),
            )
            cursor = conn.execute(
                """
                INSERT INTO auth_email_codes
                    (email, salt, code_hash, created_at, expires_at,
                     attempts, max_attempts, consumed_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, NULL)
                """,
                (
                    email,
                    salt.hex(),
                    code_hash,
                    now,
                    now + CODE_TTL,
                    CODE_MAX_ATTEMPTS,
                ),
            )
            code_id = cursor.lastrowid
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise

    try:
        _send_resend_email(email, code, cfg)
    except AuthError:
        try:
            with closing(_connect()) as conn:
                conn.execute(
                    "DELETE FROM auth_email_codes WHERE id = ?", (code_id,)
                )
        except Exception:
            pass
        raise

    _send_json(handler, 200, {"ok": True})


def _handle_email_verify(handler, query) -> None:
    denied = _check_post_origin(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return
    if _current_email_config() is None:
        _send_json(handler, 503, {"error": "邮箱登录未配置"})
        return
    data = _read_json_body(handler)
    extra = sorted(set(data.keys()) - {"email", "code"})
    if extra:
        raise AuthError(400, "包含不支持的字段")
    missing = [key for key in ("email", "code") if key not in data]
    if missing:
        raise AuthError(400, "缺少必要字段")
    email = _normalize_email(data.get("email"))
    if email is None:
        raise AuthError(400, "邮箱格式无效")
    code_raw = data.get("code")
    if not isinstance(code_raw, str):
        raise AuthError(400, "验证码无效或已过期")
    code = code_raw.strip()
    if (
        len(code) != CODE_LENGTH
        or not code.isascii()
        or not code.isdigit()
    ):
        raise AuthError(400, "验证码无效或已过期")

    _enforce_rates(
        handler,
        _rate_checks(
            handler,
            "email_verify",
            email=email,
            email_limit=EMAIL_VERIFY_PER_EMAIL,
            ip_limit=EMAIL_VERIFY_PER_IP,
        ),
    )

    now = _now()
    user_id = ""
    user_name = ""
    token = ""
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                """
                SELECT id, salt, code_hash, expires_at, attempts, max_attempts
                FROM auth_email_codes
                WHERE email = ? AND consumed_at IS NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (email,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                _send_json(handler, 400, {"error": "验证码无效或已过期"})
                return
            if row["attempts"] >= row["max_attempts"]:
                conn.execute("ROLLBACK")
                _send_json(handler, 429, {"error": "尝试次数过多，请重新获取验证码"})
                return
            if now >= row["expires_at"]:
                conn.execute(
                    "UPDATE auth_email_codes SET consumed_at = ? "
                    "WHERE id = ? AND consumed_at IS NULL",
                    (now, row["id"]),
                )
                conn.execute("COMMIT")
                _send_json(handler, 400, {"error": "验证码无效或已过期"})
                return

            try:
                salt = bytes.fromhex(row["salt"])
            except ValueError:
                salt = b""
            computed = _hash_code(code, salt) if salt else ""
            if not hmac.compare_digest(computed, row["code_hash"]):
                attempts = row["attempts"] + 1
                conn.execute(
                    "UPDATE auth_email_codes SET attempts = ? WHERE id = ?",
                    (attempts, row["id"]),
                )
                conn.execute("COMMIT")
                if attempts >= row["max_attempts"]:
                    _send_json(
                        handler, 429, {"error": "尝试次数过多，请重新获取验证码"}
                    )
                else:
                    _send_json(handler, 400, {"error": "验证码无效或已过期"})
                return

            cursor = conn.execute(
                "UPDATE auth_email_codes SET consumed_at = ? "
                "WHERE id = ? AND consumed_at IS NULL",
                (now, row["id"]),
            )
            if cursor.rowcount != 1:
                conn.execute("ROLLBACK")
                _send_json(handler, 400, {"error": "验证码无效或已过期"})
                return

            identity = conn.execute(
                "SELECT user_id, verified FROM auth_identities "
                "WHERE provider = 'email' AND subject = ?",
                (email,),
            ).fetchone()
            if identity is not None:
                user_id = identity["user_id"]
                if not identity["verified"]:
                    conn.execute(
                        "UPDATE auth_identities SET verified = 1 "
                        "WHERE provider = 'email' AND subject = ?",
                        (email,),
                    )
                user = conn.execute(
                    "SELECT id, name FROM auth_users WHERE id = ?",
                    (user_id,),
                ).fetchone()
                if user is None:
                    raise sqlite3.IntegrityError("identity without user")
                user_name = user["name"]
            else:
                user_id = _new_user_id()
                user_name = _mask_email(email)
                conn.execute(
                    "INSERT INTO auth_users (id, name, created_at) "
                    "VALUES (?, ?, ?)",
                    (user_id, user_name, now),
                )
                conn.execute(
                    "INSERT INTO auth_identities "
                    "(user_id, provider, subject, verified, created_at) "
                    "VALUES (?, 'email', ?, 1, ?)",
                    (user_id, email, now),
                )

            token = _issue_session(conn, user_id, handler)
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise

    cookie = _cookie_header(
        handler, SESSION_COOKIE, token, "/", SESSION_TTL
    )
    _send_json(
        handler,
        200,
        {"user": {"id": user_id, "name": user_name}},
        cookies=[cookie],
    )


def _handle_logout(handler, query) -> None:
    denied = _check_post_origin(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return
    token = _session_token(handler)
    if token is not None:
        try:
            with closing(_connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "UPDATE auth_sessions SET revoked_at = ? "
                        "WHERE token_hash = ? AND revoked_at IS NULL",
                        (_now(), _token_hash(token)),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    _rollback(conn)
                    raise
        except (sqlite3.Error, OSError):
            _send_json(handler, 503, {"error": "登录服务暂不可用"})
            return
    cookie = _cookie_header(handler, SESSION_COOKIE, "", "/", 0)
    _send_json(handler, 200, {"ok": True}, cookies=[cookie])


# ---------------------------------------------------------------------------
# GitHub OAuth
# ---------------------------------------------------------------------------


def _read_provider_json_payload(request: urllib.request.Request):
    try:
        with _open_url(request) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if not (200 <= int(status) < 300):
                raise AuthError(503, "GitHub 登录服务暂不可用")
            raw = response.read(MAX_PROVIDER_BYTES + 1)
    except AuthError:
        raise
    except Exception:
        raise AuthError(503, "GitHub 登录服务暂不可用")
    if len(raw) > MAX_PROVIDER_BYTES:
        raise AuthError(503, "GitHub 登录服务暂不可用")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        raise AuthError(503, "GitHub 登录服务暂不可用")


def _read_provider_json(request: urllib.request.Request) -> dict:
    data = _read_provider_json_payload(request)
    if not isinstance(data, dict):
        raise AuthError(503, "GitHub 登录服务暂不可用")
    return data


def _github_exchange_code(code: str, verifier: str, cfg: dict) -> str:
    form = urllib.parse.urlencode(
        {
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "code": code,
            "redirect_uri": cfg["callback"],
            "code_verifier": verifier,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        GITHUB_TOKEN_URL,
        data=form,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "CTAmap-Auth/1.0",
        },
    )
    data = _read_provider_json(request)
    if data.get("error"):
        raise AuthError(503, "GitHub 登录服务暂不可用")
    token = data.get("access_token")
    if (
        not isinstance(token, str)
        or not token
        or len(token) > 4096
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in token)
    ):
        raise AuthError(503, "GitHub 登录服务暂不可用")
    return token


def _github_fetch_user(token: str) -> tuple:
    request = urllib.request.Request(
        GITHUB_USER_URL,
        method="GET",
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "User-Agent": "CTAmap-Auth/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    data = _read_provider_json(request)
    uid = data.get("id")
    subject = None
    if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
        subject = str(uid)
    elif isinstance(uid, str) and uid.isascii() and uid.isdigit() and int(uid) > 0:
        subject = str(int(uid))
    if subject is None:
        raise AuthError(503, "GitHub 登录服务暂不可用")
    return subject, _github_display_name(data)


def _link_has_next(value) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    for match in re.finditer(r"<[^>]*>\s*;\s*([^,]*?)(?=<|$)", value):
        params = match.group(1)
        rel_match = re.search(
            r"rel\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s;,]+))",
            params,
            re.IGNORECASE,
        )
        if rel_match:
            rel = (
                rel_match.group(1)
                or rel_match.group(2)
                or rel_match.group(3)
                or ""
            ).lower()
            if "next" in rel.split():
                return True
    return False


def _github_email_page(url: str, token: str):
    request = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "User-Agent": "CTAmap-Auth/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with _open_url(request) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if not (200 <= int(status) < 300):
                raise AuthError(503, "GitHub 登录服务暂不可用")
            raw = response.read(MAX_PROVIDER_BYTES + 1)
            link_header = _header(getattr(response, "headers", None), "Link")
    except AuthError:
        raise
    except Exception:
        raise AuthError(503, "GitHub 登录服务暂不可用")
    if len(raw) > MAX_PROVIDER_BYTES:
        raise AuthError(503, "GitHub 登录服务暂不可用")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        raise AuthError(503, "GitHub 登录服务暂不可用")
    if not isinstance(data, list):
        raise AuthError(503, "GitHub 登录服务暂不可用")
    return data, _link_has_next(link_header)


def _github_fetch_verified_email_digests(token: str):
    """分页取全 /user/emails 的 verified 规范邮箱。

    返回 ``(digests, complete)``；任何一页失败/超过页数上限都返回
    ``complete=False``，调用方不得把部分结果当作完整证据。
    """
    digests = set()
    page = 1
    while True:
        if page > GITHUB_EMAILS_MAX_PAGES:
            return sorted(digests), False
        separator = "&" if "?" in GITHUB_EMAILS_URL else "?"
        url = GITHUB_EMAILS_URL + separator + urllib.parse.urlencode(
            {"per_page": GITHUB_EMAILS_PAGE_SIZE, "page": page}
        )
        data, has_next = _github_email_page(url, token)
        for entry in data:
            if not isinstance(entry, dict):
                continue
            if entry.get("verified") is not True:
                continue
            email = _normalize_email(entry.get("email"))
            if email is None:
                continue
            digests.add(_review_email_digest(email))
        if not has_next:
            return sorted(digests), True
        page += 1


def _consume_oauth_state(handler, state: str):
    state_hash = _token_hash(state)
    binding_values = _cookie_values(handler, OAUTH_COOKIE)
    binding = binding_values[0] if len(binding_values) == 1 else None
    now = _now()
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                """
                SELECT verifier, binding_hash, return_to, expires_at
                FROM auth_oauth_states
                WHERE state_hash = ?
                """,
                (state_hash,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            if now >= row["expires_at"]:
                conn.execute(
                    "DELETE FROM auth_oauth_states WHERE state_hash = ?",
                    (state_hash,),
                )
                conn.execute("COMMIT")
                return None
            if (
                binding is None
                or len(binding) > 256
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in binding)
            ):
                conn.execute("ROLLBACK")
                return None
            if not hmac.compare_digest(
                row["binding_hash"], _token_hash(binding)
            ):
                conn.execute("ROLLBACK")
                return None
            verifier = row["verifier"]
            return_to = row["return_to"]
            conn.execute(
                "DELETE FROM auth_oauth_states WHERE state_hash = ?",
                (state_hash,),
            )
            conn.execute("COMMIT")
            return verifier, return_to
        except BaseException:
            _rollback(conn)
            raise


def _handle_github_start(handler, query) -> None:
    denied = _check_navigation_origin(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return
    cfg = _current_github_config()
    if cfg is None:
        _send_json(handler, 503, {"error": "GitHub 登录未配置"})
        return
    raw_return = _one(query, "returnTo")
    if raw_return is None or raw_return == "":
        return_to = "/"
    else:
        return_to = _safe_return_to(raw_return)
        if return_to is None:
            _send_json(handler, 400, {"error": "returnTo 参数无效"})
            return

    _enforce_rates(
        handler,
        _rate_checks(handler, "github_start", ip_limit=GITHUB_START_PER_IP),
    )

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = _pkce_challenge(verifier)
    binding = secrets.token_urlsafe(32)
    now = _now()
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "DELETE FROM auth_oauth_states WHERE expires_at <= ?", (now,)
            )
            conn.execute(
                """
                INSERT INTO auth_oauth_states
                    (state_hash, verifier, binding_hash, return_to,
                     created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    _token_hash(state),
                    verifier,
                    _token_hash(binding),
                    return_to,
                    now,
                    now + OAUTH_STATE_TTL,
                ),
            )
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise

    location = GITHUB_AUTHORIZE_URL + "?" + urllib.parse.urlencode(
        {
            "client_id": cfg["client_id"],
            "redirect_uri": cfg["callback"],
            "scope": GITHUB_SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    cookie = _cookie_header(
        handler, OAUTH_COOKIE, binding, OAUTH_COOKIE_PATH, OAUTH_STATE_TTL
    )
    _send_redirect(handler, location, cookies=[cookie])


def _handle_github_callback(handler, query) -> None:
    cfg = _current_github_config()
    if cfg is None:
        _send_json(handler, 503, {"error": "GitHub 登录未配置"})
        return
    error = _one(query, "error")
    if error is not None and error.strip() != "":
        _send_json(handler, 400, {"error": "GitHub 授权失败"})
        return
    code = _one(query, "code")
    state = _one(query, "state")
    if (
        not isinstance(code, str)
        or not code
        or len(code) > 512
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in code)
    ):
        _send_json(handler, 400, {"error": "授权参数无效"})
        return
    if not isinstance(state, str) or not _STATE_RE.fullmatch(state):
        _send_json(handler, 400, {"error": "授权状态无效或已过期"})
        return

    try:
        consumed = _consume_oauth_state(handler, state)
    except (sqlite3.Error, OSError):
        _send_json(handler, 503, {"error": "登录服务暂不可用"})
        return
    if consumed is None:
        _send_json(handler, 400, {"error": "授权状态无效或已过期"})
        return
    verifier, return_to = consumed
    safe_return = _safe_return_to(return_to) or "/"

    try:
        access_token = _github_exchange_code(code, verifier, cfg)
        subject, display_name = _github_fetch_user(access_token)
    except AuthError:
        raise
    except Exception:
        raise AuthError(503, "GitHub 登录服务暂不可用")

    verified_digests = []
    emails_complete = False
    try:
        verified_digests, emails_complete = _github_fetch_verified_email_digests(
            access_token
        )
    except AuthError:
        verified_digests, emails_complete = [], False
    except Exception:
        verified_digests, emails_complete = [], False
    if not emails_complete:
        verified_digests = []

    now = _now()
    user_id = ""
    token = ""
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            identity = conn.execute(
                "SELECT user_id FROM auth_identities "
                "WHERE provider = 'github' AND subject = ?",
                (subject,),
            ).fetchone()
            if identity is not None:
                user_id = identity["user_id"]
                conn.execute(
                    "UPDATE auth_users SET name = ? WHERE id = ?",
                    (display_name, user_id),
                )
            else:
                user_id = _new_user_id()
                conn.execute(
                    "INSERT INTO auth_users (id, name, created_at) "
                    "VALUES (?, ?, ?)",
                    (user_id, display_name, now),
                )
                conn.execute(
                    "INSERT INTO auth_identities "
                    "(user_id, provider, subject, verified, created_at) "
                    "VALUES (?, 'github', ?, 1, ?)",
                    (user_id, subject, now),
                )
            # 只追加历史摘要，不因换邮箱丢失既有冲突关联；绝不合并账户。
            for digest in verified_digests:
                conn.execute(
                    "INSERT OR IGNORE INTO auth_email_digests "
                    "(user_id, provider, subject, email_digest, created_at) "
                    "VALUES (?, 'github', ?, ?, ?)",
                    (user_id, subject, digest, now),
                )
            conn.execute(
                "INSERT INTO auth_github_email_state "
                "(user_id, subject, complete, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "subject = excluded.subject, complete = excluded.complete, "
                "updated_at = excluded.updated_at",
                (user_id, subject, 1 if emails_complete else 0, now),
            )
            token = _issue_session(conn, user_id, handler)
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise

    clear_oauth = _cookie_header(
        handler, OAUTH_COOKIE, "", OAUTH_COOKIE_PATH, 0
    )
    session_cookie = _cookie_header(
        handler, SESSION_COOKIE, token, "/", SESSION_TTL
    )
    _send_redirect(
        handler, safe_return, cookies=[clear_oauth, session_cookie]
    )


# ---------------------------------------------------------------------------
# 会话接口与入口
# ---------------------------------------------------------------------------


def _handle_session(handler, query) -> None:
    token = _session_token(handler)
    try:
        if token is None:
            user = None
        else:
            with closing(_connect()) as conn:
                user = _lookup_session_token(conn, token)
    except (sqlite3.Error, OSError):
        _send_json(handler, 503, {"error": "登录服务暂不可用"})
        return
    _send_json(handler, 200, {"user": user, "providers": _providers()})


# ---------------------------------------------------------------------------
# 审核独立性（同人跨提供商自审防护；绝不合并账户或授予权限）
# ---------------------------------------------------------------------------


def _normalize_reviewer_id(value):
    """返回 (归一化 ID 或 None, 是否有效)。None/空值代表本机/无身份流程。"""
    if value is None:
        return None, True
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None, False
    if not text:
        return None, True
    if len(text) > 256:
        return None, False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None, False
    return text, True


def _sqlite_connection_main_file(conn):
    if not isinstance(conn, sqlite3.Connection):
        return None
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    for row in rows:
        try:
            name = row[1]
            path = row[2]
        except Exception:
            continue
        if name == "main":
            return path or ""
    return ""


def _same_current_account_db(conn) -> bool:
    main = _sqlite_connection_main_file(conn)
    if not main:
        return False
    try:
        actual = Path(main).expanduser().resolve()
        expected = Path(proposals.db_path()).expanduser().resolve()
    except Exception:
        return False
    return actual == expected


def _open_account_lookup_connection(conn):
    """优先复用 review/clues 传入的同库连接；否则自行只读打开账号库。

    返回 (lookup_conn, owned)。lookup_conn 为 None 表示账号库不存在
    （按本机/旧记录流程处理），不等同于数据库错误。
    """
    if _same_current_account_db(conn):
        return conn, False
    try:
        path = Path(proposals.db_path()).expanduser()
    except Exception:
        raise sqlite3.OperationalError("account db path unavailable")
    if not path.exists():
        return None, False
    uri = path.resolve().as_uri() + "?mode=ro"
    lookup = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        lookup.execute("PRAGMA busy_timeout = 3000")
    except BaseException:
        lookup.close()
        raise
    return lookup, True


def _account_table_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _collect_user_review_evidence(conn, user_id: str, flags: dict):
    user_exists = False
    if flags.get("auth_users"):
        row = conn.execute(
            "SELECT 1 FROM auth_users WHERE id = ? LIMIT 1", (user_id,)
        ).fetchone()
        user_exists = row is not None
    identities = []
    if flags.get("auth_identities"):
        identities = conn.execute(
            "SELECT provider, subject, verified FROM auth_identities "
            "WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    known = bool(user_exists or identities)
    digests = set()
    unresolved = False
    if identities and not flags.get("auth_users"):
        # 身份记录存在但用户表缺失：关联不完整。
        unresolved = True
    elif identities and flags.get("auth_users") and not user_exists:
        # 身份悬挂到不存在的用户：关联不完整。
        unresolved = True
    if known and not identities:
        unresolved = True
    for row in identities:
        try:
            provider = row[0]
            subject = row[1]
            verified = row[2]
        except Exception:
            unresolved = True
            continue
        if provider == "email":
            email = _normalize_email(subject)
            if bool(verified) and email is not None:
                digests.add(_review_email_digest(email))
            else:
                unresolved = True
        elif provider == "github":
            found = False
            if flags.get("auth_email_digests"):
                digest_rows = conn.execute(
                    "SELECT email_digest FROM auth_email_digests "
                    "WHERE user_id = ? AND provider = 'github' AND subject = ?",
                    (user_id, subject),
                ).fetchall()
                for digest_row in digest_rows:
                    value = digest_row[0]
                    if (
                        isinstance(value, str)
                        and len(value) == 64
                        and value.isascii()
                        and all(
                            ch in "0123456789" or ch in "abcdef" for ch in value
                        )
                    ):
                        digests.add(value)
                        found = True
            complete = True
            if flags.get("auth_github_email_state"):
                state_row = conn.execute(
                    "SELECT subject, complete FROM auth_github_email_state "
                    "WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                if state_row is not None:
                    state_subject = state_row[0]
                    state_complete = state_row[1]
                    if str(state_subject) != str(subject) or not bool(
                        state_complete
                    ):
                        complete = False
            if not found or not complete:
                unresolved = True
        else:
            unresolved = True
    return known, digests, unresolved


def _resolve_reviewer_evidence(conn, author, actor):
    flags = {
        name: _account_table_exists(conn, name)
        for name in (
            "auth_users",
            "auth_identities",
            "auth_email_digests",
            "auth_github_email_state",
        )
    }
    if not flags["auth_users"] and not flags["auth_identities"]:
        return None
    author_info = (False, set(), False)
    if author is not None:
        author_info = _collect_user_review_evidence(conn, author, flags)
    actor_info = (False, set(), False)
    if actor is not None:
        actor_info = _collect_user_review_evidence(conn, actor, flags)
    return author_info, actor_info


def _looks_like_account_id(value: str) -> bool:
    return isinstance(value, str) and value.startswith("u_")


def _login_required_safe() -> bool:
    try:
        return bool(login_required())
    except Exception:
        return True


def ensure_independent_reviewer(conn, author_id, actor_id) -> bool:
    """判断 actor 是否可确认为与 author 互相独立的审核者。

    * 正常独立返回 True；自审（含跨提供商同人、同原 ID）返回 False。
    * 真实公众身份缺少可信证据（如未知 GitHub 无已验证邮箱/分页不全）返回 False。
    * 数据库读取错误 fail-closed 返回 False，绝不放行。
    * ``u_`` 账号或已启用登录时，账号消失、缺文件/缺表、关联不完整一律不放行。
    * 仅明确的本机维护流（未启用登录且 actor 为空/``local-maintainer``）
      与真实旧非账户记录保留兼容。
    * 仅比较已验证规范邮箱与 GitHub 已验证邮箱不可逆摘要，绝不合并账户、
      授予权限、给会话增加审核权限或泄露邮箱。
    """
    author, author_valid = _normalize_reviewer_id(author_id)
    actor, actor_valid = _normalize_reviewer_id(actor_id)
    if not author_valid or not actor_valid:
        return False
    if author is not None and actor is not None and author == actor:
        return False

    login_enabled = _login_required_safe()
    actor_is_local = actor is None or actor == "local-maintainer"
    if actor_is_local and login_enabled:
        # 已启用登录时不得把空/本机审核者当兼容流放过。
        return False
    author_account_like = author is not None and _looks_like_account_id(author)
    actor_account_like = actor is not None and _looks_like_account_id(actor)

    lookup = None
    owned = False
    try:
        lookup, owned = _open_account_lookup_connection(conn)
        resolved = None
        if lookup is not None:
            resolved = _resolve_reviewer_evidence(lookup, author, actor)
        if lookup is None or resolved is None:
            # 账号文件或账号表缺失：不得直接降级为旧账号/本机维护者。
            if login_enabled:
                return False
            if author_account_like or actor_account_like:
                return False
            # 登录未启用的本机调试流程，非账号 ID 保留兼容。
            return True
        author_info, actor_info = resolved
    except Exception:
        return False
    finally:
        if owned and lookup is not None:
            try:
                lookup.close()
            except Exception:
                pass

    author_known, author_digests, author_unresolved = author_info
    actor_known, actor_digests, actor_unresolved = actor_info

    if author_account_like and not author_known:
        # 常规 u_ 账号在库中消失：不得当旧账号放过。
        return False
    if actor_account_like and not actor_known:
        return False

    if actor_is_local:
        # 仅未启用登录时可达（login_enabled 分支已拒绝）；保留本机维护流。
        if author is None:
            return True
        if author_account_like:
            return bool(
                author_known and not author_unresolved and author_digests
            )
        if not author_known:
            return True
        if author_unresolved or not author_digests:
            return False
        return True

    if not actor_known:
        if login_enabled:
            # 已启用登录时非账号审核者不能被信任为旧/本机流。
            return False
        return True
    if actor_unresolved or not actor_digests:
        # 未知 GitHub 无证据/分页不全或公众身份无法可信核实：不准审核相关条目。
        return False
    if author is None or not author_known:
        # 真实旧非账户记录/无作者记录：审核者自身已有可信证据即可。
        return True
    if author_unresolved or not author_digests:
        # 作者公众身份无法可信核实，无法排除同人自审。
        return False
    return not (actor_digests & author_digests)


_ROUTES = {
    "/api/auth/session": "GET",
    "/api/auth/email/start": "POST",
    "/api/auth/email/verify": "POST",
    "/api/auth/logout": "POST",
    "/api/auth/github": "GET",
    "/api/auth/callback/github": "GET",
    "/api/auth/github/callback": "GET",
}


def _handler_path(handler) -> str:
    raw = getattr(handler, "path", "/")
    if not isinstance(raw, str):
        return ""
    try:
        path = urllib.parse.urlsplit(raw).path or "/"
    except ValueError:
        return ""
    try:
        path = urllib.parse.unquote(path)
    except Exception:
        return ""
    if not path.startswith("/"):
        return ""
    if len(path) > 256 or "\x00" in path or "\\" in path:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return ""
    return path.rstrip("/") or "/"


def _query_from(handler, query) -> dict:
    if isinstance(query, dict) and query:
        return query
    raw = getattr(handler, "path", "")
    query_string = ""
    if isinstance(raw, str):
        try:
            query_string = urllib.parse.urlsplit(raw).query
        except ValueError:
            query_string = ""
    if not query_string:
        return query if isinstance(query, dict) else {}
    pairs = urllib.parse.parse_qs(query_string, keep_blank_values=True)
    return {key: values[0] for key, values in pairs.items() if values}


def handle(handler, query=None) -> bool:
    """处理 /api/auth/*；不匹配的路径返回 False 且不写任何响应。"""
    path = _handler_path(handler)
    allowed_method = _ROUTES.get(path)
    if allowed_method is None:
        return False
    method = str(getattr(handler, "command", "GET") or "GET").upper()
    try:
        if method != allowed_method:
            _send_json(
                handler,
                405,
                {"error": "不支持的请求方法"},
                extra_headers={"Allow": allowed_method},
            )
            return True
        q = _query_from(handler, query)
        if path == "/api/auth/session":
            _handle_session(handler, q)
        elif path == "/api/auth/email/start":
            _handle_email_start(handler, q)
        elif path == "/api/auth/email/verify":
            _handle_email_verify(handler, q)
        elif path == "/api/auth/logout":
            _handle_logout(handler, q)
        elif path == "/api/auth/github":
            _handle_github_start(handler, q)
        else:
            _handle_github_callback(handler, q)
    except AuthError as exc:
        try:
            _send_json(
                handler,
                exc.status,
                {"error": exc.message},
                extra_headers=exc.headers,
            )
        except Exception:
            pass
    except (BrokenPipeError, ConnectionResetError):
        raise
    except (sqlite3.Error, OSError):
        try:
            _send_json(handler, 503, {"error": "登录服务暂不可用"})
        except Exception:
            pass
    except Exception:
        try:
            _send_json(handler, 500, {"error": "服务器内部错误"})
        except Exception:
            pass
    return True
