"""本机维护者审阅接口（本地回环、标准库、持久化可回退）。

路由
----
GET  /api/reviews?status=pending|accepted|rejected|all[&year=YYYY][&featureId=...]
GET  /api/reviews?status=accepted&history=1[&year=YYYY][&featureId=...]
POST /api/reviews   (application/json: {"id": ..., "decision": "accept"|"reject"|"revert", "reason": "..."})

鉴权与安全
----------
- 仅允许本机回环地址访问；校验 Host / Origin / Referer / Sec-Fetch-Site，拒绝跨站。
- 读取/审阅非公开状态与所有写操作必须携带 ``X-Review-Token`` 请求头。
  兼容环境变量 ``CTAMAP_REVIEW_TOKEN`` / ``CTAMAP_REVIEW_PASSWORD``；否则验证
  ``runtime/review_secret.txt`` 中的随机盐 PBKDF2 记录，旧明文文件在验证时迁移。
  新安装须通过本机设置工具初始化。口令不出现在响应、错误信息或日志中。
- GET status=accepted 允许本机地图免口令读取，但只返回已采纳的脱敏字段。
- GET status=accepted&history=1 返回当前已采纳变更历史，支持 year、featureId、
  cursor（上一批末条 id）与 nextCursor 分页；几何条目仅保留关联元数据并标记未核验，
  不返回坐标；自由文本、代码与来源经安全格式过滤，口令绝不进入响应或错误信息。
- 写操作仅接受 application/json、拒绝未知字段与重复 JSON 键；驳回时原因必填，
  采纳/撤回时原因可为空（与审阅页交互一致），但仍会写入审计记录。

状态与持久化
------------
复用 ``runtime/proposals.sqlite``（环境变量 ``CTAMAP_PROPOSALS_DB`` 可覆盖）。
审阅状态以提案表 ``proposals.status`` 为准，并在同一事务内同步更新：
accept: pending -> accepted，reject: pending -> rejected，revert: accepted/rejected -> pending。
审阅记录追加写入 ``site_review_event``，当前视图保存在 ``site_review_state``；
仅写这两张审阅表与 proposals.status，绝不修改研究基线、目录或 GeoPackage。
若回退为 pending 会与按 status='pending' 的去重唯一索引冲突，则返回 409。
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
import threading
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "runtime" / "proposals.sqlite"
DB_ENV_VAR = "CTAMAP_PROPOSALS_DB"

DEFAULT_SECRET_PATH = PROJECT_ROOT / "runtime" / "review_secret.txt"
SECRET_ENV_VAR = "CTAMAP_REVIEW_SECRET_FILE"
TOKEN_ENV_VARS = ("CTAMAP_REVIEW_TOKEN", "CTAMAP_REVIEW_PASSWORD")

API_PATH = "/api/reviews"
TOKEN_HEADER = "X-Review-Token"
REQUEST_ID_HEADER = "X-Request-Id"

STATUSES = ("pending", "accepted", "rejected")
FILTER_STATUSES = ("pending", "accepted", "rejected", "all")
DECISIONS = ("accept", "reject", "revert")
REVIEWER = "local-maintainer"

YEAR_MIN = 1949
YEAR_MAX = 2026

MAX_BODY_BYTES = 64 * 1024
MAX_REASON = 1000
MAX_REQUEST_ID = 128

PROPOSAL_ID_RE = re.compile(r"^[0-9]{1,18}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
FEATURE_ID_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{1,64}$")
CURSOR_RE = re.compile(r"^[1-9][0-9]{0,15}$")
HISTORY_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HISTORY_SIX_DIGITS_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
HISTORY_CREDENTIAL_RE = re.compile(
    r"(?i)(?:ctamap-pbkdf2-sha256-v1\$|pbkdf2(?:[_-]sha256)?\$|scrypt\$|"
    r"(?:password|passwd|token|secret|口令|密码)\s*[:=])"
)
HISTORY_DOC_RE = re.compile(
    r"^[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{1,12}"
    r"(?:发|函|令|公告)〔\d{4}〕\d{1,6}号$"
)
HISTORY_GOV_URL_RE = re.compile(
    r"^https://[a-z0-9.-]+\.gov\.cn(?:/[A-Za-z0-9._/-]*)?$", re.IGNORECASE
)

HISTORY_PAGE_SIZE = 1000
MAX_SAFE_INTEGER = 9007199254740991
ALLOWED_QUERY_KEYS = frozenset(
    {"status", "year", "featureId", "history", "cursor"}
)

PROPOSAL_COLUMNS = (
    "id, year, level, province, feature_id, name, field, old_value, "
    "new_value, reason, source, status, dedupe_key, created_at"
)

PUBLIC_KEYS = (
    "id",
    "year",
    "level",
    "province",
    "featureId",
    "name",
    "field",
    "oldValue",
    "newValue",
    "status",
    "reviewReason",
    "reviewedAt",
    "geometryVerified",
    "geometryWarning",
)

GEOMETRY_WARNING = (
    "几何改动未完成完整拓扑核验，仅作本机用户修订叠加参考，未并入研究基线。"
)

LOOPBACK_NAMES = frozenset({"localhost", "::1", "::ffff:127.0.0.1"})


# ---------------------------------------------------------------------------
# 路径与口令
# ---------------------------------------------------------------------------


def db_path() -> Path:
    override = os.environ.get(DB_ENV_VAR)
    if override:
        return Path(override).expanduser().resolve()
    return DEFAULT_DB_PATH


def secret_path() -> Path:
    override = os.environ.get(SECRET_ENV_VAR)
    if override:
        return Path(override).expanduser().resolve()
    return DEFAULT_SECRET_PATH


HASH_PREFIX = "ctamap-pbkdf2-sha256-v1"
HASH_ITERATIONS = 600_000
_AUTH_LOCK = threading.RLock()
_FAILURES = 0
_BLOCKED_UNTIL = 0.0


def make_password_hash(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, HASH_ITERATIONS)
    return f"{HASH_PREFIX}${HASH_ITERATIONS}${salt.hex()}${digest.hex()}"


def _matches_hash(password, record):
    try:
        algorithm, iterations, salt, digest = record.split("$")
        iterations = int(iterations)
        salt, digest = bytes.fromhex(salt), bytes.fromhex(digest)
        if algorithm != HASH_PREFIX or not 600_000 <= iterations <= 2_000_000 or len(salt) != 16 or len(digest) != 32:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual, digest)
    except (ValueError, UnicodeError, OverflowError):
        return False


def _write_password_hash(path, password):
    record = make_password_hash(password)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".review-auth-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(record + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _ensure_secret_ready():
    # Legacy plaintext is migrated only as part of a verification attempt.
    pass


def _verify_token(headers):
    """Verify both review endpoints against a shared process-wide throttle."""
    global _FAILURES, _BLOCKED_UNTIL
    provided = _header(headers, TOKEN_HEADER)
    if provided is None or not provided.strip():
        return 401, "缺少审核口令"
    provided = provided.strip()
    if len(provided.encode("utf-8")) > 1024:
        return 401, "审核口令错误"
    with _AUTH_LOCK:
        if time.monotonic() < _BLOCKED_UNTIL:
            return 429, "尝试次数过多，请稍后再试"
        try:
            env_secret = next((os.environ[name] for name in TOKEN_ENV_VARS if os.environ.get(name)), None)
            if env_secret:
                record = make_password_hash(env_secret)
            else:
                path = secret_path()
                record = path.read_text(encoding="utf-8").strip()
                if not record:
                    return 503, "审阅口令暂不可用"
                if not record.startswith(HASH_PREFIX + "$"):
                    _write_password_hash(path, record)
                    record = path.read_text(encoding="utf-8").strip()
            valid = _matches_hash(provided, record)
        except (OSError, UnicodeError, ValueError):
            return 503, "审阅口令暂不可用"
        if valid:
            _FAILURES = 0
            _BLOCKED_UNTIL = 0.0
            return None, None
        _FAILURES += 1
        if _FAILURES >= 5:
            _BLOCKED_UNTIL = time.monotonic() + min(300, 30 * (2 ** min(_FAILURES - 5, 4)))
        return 401, "审核口令错误"


# ---------------------------------------------------------------------------
# HTTP 工具与来源校验
# ---------------------------------------------------------------------------


def _send_json(handler, status, payload, extra_headers=None):
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if extra_headers:
        for key, value in extra_headers.items():
            handler.send_header(key, value)
    handler.end_headers()
    try:
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _header(headers, name):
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


def _one(query, name):
    """从单值 query 中取值；兼容 parse_qs 的单元素列表。"""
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


def _extract_host(value):
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        return value[1:end].lower() if end != -1 else ""
    if value.count(":") == 1:
        value = value.rsplit(":", 1)[0]
    return value.lower()


def _is_loopback_host(host):
    if not host:
        return False
    host = str(host).strip().lower().strip("[]")
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _client_host(handler):
    address = getattr(handler, "client_address", None)
    if isinstance(address, (tuple, list)) and address:
        return str(address[0])
    if isinstance(address, str):
        return address
    return ""


def _url_is_local(url):
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    if not parts.hostname:
        return False
    return _is_loopback_host(parts.hostname)


def _check_local(handler):
    if not _is_loopback_host(_client_host(handler)):
        return "仅允许本机维护者访问"
    headers = getattr(handler, "headers", None)
    host_header = _header(headers, "Host")
    if host_header:
        if not _is_loopback_host(_extract_host(host_header)):
            return "仅允许通过本机地址访问"
    return None


def _check_csrf(handler):
    headers = getattr(handler, "headers", None)
    origin = _header(headers, "Origin")
    if origin is not None and not _url_is_local(origin):
        return "拒绝跨站请求"
    referer = _header(headers, "Referer")
    if referer is not None and not _url_is_local(referer):
        return "拒绝跨站请求"
    site = _header(headers, "Sec-Fetch-Site")
    if site and site.strip().lower() == "cross-site":
        return "拒绝跨站请求"
    return None


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------


def _connect_write():
    path = db_path()
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _connect_read():
    path = db_path()
    if not path.exists():
        return None
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _table_exists(conn, name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _ensure_review_schema(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS site_review_state (
            proposal_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected')),
            reason TEXT,
            reviewed_at TEXT,
            reviewer TEXT NOT NULL,
            content_hash TEXT,
            event_id INTEGER,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS site_review_event (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposal_id INTEGER NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('accept', 'reject', 'revert')),
            prev_status TEXT NOT NULL,
            new_status TEXT NOT NULL,
            reason TEXT NOT NULL,
            reviewer TEXT NOT NULL,
            content_hash TEXT,
            request_id TEXT,
            request_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_site_review_event_request
        ON site_review_event(request_id) WHERE request_id IS NOT NULL
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_site_review_event_proposal
        ON site_review_event(proposal_id)
        """
    )


def _begin_immediate(conn):
    for attempt in range(4):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if attempt < 3 and ("locked" in text or "busy" in text):
                time.sleep(0.05 * (attempt + 1))
                continue
            raise


def _rollback(conn):
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------------------
# 审阅模型
# ---------------------------------------------------------------------------


def _utc_now():
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _content_hash(row):
    material = [
        row["id"],
        row["year"],
        row["level"],
        row["province"],
        row["feature_id"],
        row["name"],
        row["field"],
        row["old_value"],
        row["new_value"],
        row["reason"],
        row["source"],
        row["dedupe_key"],
        row["created_at"],
    ]
    text = json.dumps(material, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request_hash(proposal_id, decision, reason, content_hash):
    material = {
        "proposalId": proposal_id,
        "decision": decision,
        "reason": reason,
        "contentHash": content_hash,
    }
    text = json.dumps(material, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _base_proposal(row):
    return {
        "id": row["id"],
        "year": row["year"],
        "level": row["level"],
        "province": row["province"],
        "featureId": row["feature_id"],
        "name": row["name"],
        "field": row["field"],
        "oldValue": row["old_value"],
        "newValue": row["new_value"],
        "reason": row["reason"],
        "source": row["source"],
        "status": row["status"],
        "createdAt": row["created_at"],
    }


def _state_dict(row):
    if row is None:
        return None
    return {
        "status": row["status"],
        "reason": row["reason"],
        "reviewed_at": row["reviewed_at"],
        "content_hash": row["content_hash"],
    }


def _build_proposal(row, state, include_stale=True):
    proposal = _base_proposal(row)
    content_hash = _content_hash(row)
    row_status = row["status"]
    effective = row_status if row_status in STATUSES else "pending"
    stale = False
    review_reason = None
    reviewed_at = None

    if state is not None:
        if state["status"] in ("accepted", "rejected") and state["content_hash"]:
            if state["content_hash"] != content_hash:
                stale = True
                effective = "pending"
        if (
            not stale
            and state["status"] == row_status
            and state["status"] in ("accepted", "rejected")
            and state["content_hash"] == content_hash
        ):
            review_reason = state["reason"]
            reviewed_at = state["reviewed_at"]

    proposal["status"] = effective
    if review_reason:
        proposal["reviewReason"] = review_reason
    if reviewed_at is not None:
        proposal["reviewedAt"] = reviewed_at
    if include_stale and stale:
        proposal["reviewStale"] = True
    if row["field"] == "geometry":
        proposal["geometryVerified"] = False
        proposal["geometryWarning"] = GEOMETRY_WARNING
    return proposal


def _public_proposal(proposal):
    return {key: proposal[key] for key in PUBLIC_KEYS if key in proposal}


def _load_states(conn):
    if not _table_exists(conn, "site_review_state"):
        return {}
    rows = conn.execute(
        "SELECT proposal_id, status, reason, reviewed_at, content_hash "
        "FROM site_review_state"
    ).fetchall()
    states = {}
    for row in rows:
        states[row["proposal_id"]] = {
            "status": row["status"],
            "reason": row["reason"],
            "reviewed_at": row["reviewed_at"],
            "content_hash": row["content_hash"],
        }
    return states


def _list_proposals(status_filter, year, feature_id, public):
    conn = _connect_read()
    if conn is None:
        return []
    try:
        with closing(conn):
            if not _table_exists(conn, "proposals"):
                return []
            clauses = []
            params = []
            if year is not None:
                clauses.append("year = ?")
                params.append(year)
            if feature_id is not None:
                clauses.append("feature_id = ?")
                params.append(feature_id)
            sql = "SELECT %s FROM proposals" % PROPOSAL_COLUMNS
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY created_at DESC, id DESC"
            rows = conn.execute(sql, params).fetchall()
            states = _load_states(conn)
            result = []
            for row in rows:
                proposal = _build_proposal(row, states.get(row["id"]), include_stale=True)
                if status_filter != "all" and proposal["status"] != status_filter:
                    continue
                if public:
                    proposal = _public_proposal(proposal)
                result.append(proposal)
            return result
    except sqlite3.Error:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        raise


def _is_han(ch):
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2FA1F
        or code == 0x3007
    )


def _history_name(value):
    """姓名/名称仅允许常见中英文与排版符号，避免任意文本或控制字符外泄。"""
    if not isinstance(value, str) or not value or len(value) > 120:
        return None
    for ch in value:
        if ch in "（）()·._-" or _is_han(ch):
            continue
        if ch.isspace():
            if ch in "\r\n\t":
                return None
            continue
        if ch.isascii() and ch.isalnum():
            continue
        return None
    return value


def _history_code(value):
    if isinstance(value, str) and HISTORY_CODE_RE.fullmatch(value):
        return value
    return None


def _history_source(value):
    """来源仅保留规范公文编号或政府域名 HTTPS 链接。"""
    if not isinstance(value, str) or len(value) > 200:
        return None
    if HISTORY_DOC_RE.fullmatch(value):
        return value
    if not HISTORY_GOV_URL_RE.fullmatch(value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() != "https":
            return None
        if parts.username is not None or parts.password is not None:
            return None
        if parts.port is not None or parts.query or parts.fragment:
            return None
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host.endswith(".gov.cn") or host == ".gov.cn":
        return None
    return "https://" + host + (parts.path or "/")


def _history_value(field, value):
    if field == "code":
        return _history_code(value)
    if field == "name":
        return _history_name(value)
    return None


def _history_secret():
    """Return legacy environment secret or the stored verifier for redaction."""
    env_secret = next((os.environ[name] for name in TOKEN_ENV_VARS if os.environ.get(name)), None)
    if env_secret:
        return env_secret, None
    try:
        record = secret_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        record = None
    if record and not record.startswith(HASH_PREFIX + "$"):
        # Legacy plaintext is used only until verification migrates the file.
        return record, None
    return None, record


def _history_item(row, reviewed_at, secret=None, verifier=None):
    field = row["field"]
    item = {
        "id": row["id"],
        "year": row["year"],
        "level": row["level"],
        "province": row["province"],
        "featureId": row["feature_id"],
        "name": _history_name(row["name"]),
        "field": field,
        "oldValue": _history_value(field, row["old_value"]),
        "newValue": _history_value(field, row["new_value"]),
        "source": _history_source(row["source"]),
        "createdAt": row["created_at"],
        "reviewedAt": reviewed_at,
    }
    if field == "geometry":
        # 未完成拓扑核验的几何：只列关联记录，不返回任何坐标值。
        item["status"] = "accepted"
        item["geometryVerified"] = False
    for key, value in list(item.items()):
        if not isinstance(value, str):
            continue
        if ((secret and secret in value) or (verifier and verifier in value)
                or HISTORY_CREDENTIAL_RE.search(value)):
            item[key] = None
        elif (key in ("name", "source") or (key in ("oldValue", "newValue") and field != "code")) and HISTORY_SIX_DIGITS_RE.search(value):
            item[key] = None
    return item


def _list_history(year, feature_id, cursor):
    conn = _connect_read()
    if conn is None:
        return [], None
    try:
        with closing(conn):
            if not _table_exists(conn, "proposals"):
                return [], None
            secret, verifier = _history_secret()
            clauses = ["status = ?"]
            params = ["accepted"]
            if year is not None:
                clauses.append("year = ?")
                params.append(year)
            if feature_id is not None:
                clauses.append("feature_id = ?")
                params.append(feature_id)
            if cursor is not None:
                clauses.append("id < ?")
                params.append(cursor)
            sql = (
                "SELECT %s FROM proposals WHERE %s ORDER BY id DESC"
                % (PROPOSAL_COLUMNS, " AND ".join(clauses))
            )
            rows = conn.execute(sql, params).fetchall()
            states = _load_states(conn)
            page = []
            has_more = False
            for row in rows:
                proposal = _build_proposal(
                    row, states.get(row["id"]), include_stale=False
                )
                if proposal["status"] != "accepted":
                    continue
                if len(page) >= HISTORY_PAGE_SIZE:
                    has_more = True
                    break
                page.append(
                    _history_item(row, proposal.get("reviewedAt"), secret=secret, verifier=verifier)
                )
            next_cursor = page[-1]["id"] if has_more and page else None
            return page, next_cursor
    except sqlite3.Error:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        raise


# ---------------------------------------------------------------------------
# 请求解析与校验
# ---------------------------------------------------------------------------


def _parse_get_query(query):
    if not isinstance(query, dict):
        query = {}
    for key in query:
        if key not in ALLOWED_QUERY_KEYS:
            return None, "查询参数无效"
    if "status" in query:
        raw = _one(query, "status")
        if raw is None:
            return None, "status 必须是 pending、accepted、rejected 或 all"
        status_filter = raw.strip()
        if status_filter not in FILTER_STATUSES:
            return None, "status 必须是 pending、accepted、rejected 或 all"
    else:
        status_filter = "pending"

    year = None
    if "year" in query:
        raw = _one(query, "year")
        if raw is None or len(raw) != 4 or not raw.isascii() or not raw.isdigit():
            return None, "year 必须是 1949 至 2026 的四位年份"
        year = int(raw)
        if not YEAR_MIN <= year <= YEAR_MAX:
            return None, "year 必须是 1949 至 2026 的四位年份"

    feature_id = None
    if "featureId" in query:
        raw = _one(query, "featureId")
        if raw is None or not FEATURE_ID_RE.match(raw.strip()):
            return None, "featureId 无效"
        feature_id = raw.strip()

    history = False
    if "history" in query:
        raw = _one(query, "history")
        if raw != "1" or status_filter != "accepted":
            return None, "history 仅支持已采纳记录"
        history = True

    cursor = None
    if "cursor" in query:
        raw = _one(query, "cursor")
        if not history or raw is None or not CURSOR_RE.fullmatch(raw):
            return None, "cursor 无效"
        cursor = int(raw)
        if cursor > MAX_SAFE_INTEGER:
            return None, "cursor 无效"

    return (status_filter, year, feature_id, history, cursor), None


def _reject_constant(token):
    raise ValueError("non-finite JSON constant: %s" % token)


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_json_body(handler, headers):
    content_type = _header(headers, "Content-Type") or ""
    if content_type.split(";", 1)[0].strip().lower() != "application/json":
        _send_json(handler, 415, {"error": "仅接受 application/json 请求"})
        return None
    length_raw = _header(headers, "Content-Length")
    if length_raw is None:
        _send_json(handler, 411, {"error": "缺少 Content-Length"})
        return None
    try:
        length = int(length_raw.strip())
    except (AttributeError, ValueError):
        _send_json(handler, 400, {"error": "Content-Length 无效"})
        return None
    if length < 0:
        _send_json(handler, 400, {"error": "Content-Length 无效"})
        return None
    if length > MAX_BODY_BYTES:
        _send_json(handler, 413, {"error": "请求体过大"})
        return None
    if length == 0:
        _send_json(handler, 400, {"error": "请求体不能为空"})
        return None
    try:
        body = handler.rfile.read(length)
    except Exception:
        _send_json(handler, 400, {"error": "无法读取请求体"})
        return None
    if not isinstance(body, (bytes, bytearray)) or len(body) != length:
        _send_json(handler, 400, {"error": "请求体不完整"})
        return None
    try:
        text = bytes(body).decode("utf-8")
    except UnicodeDecodeError:
        _send_json(handler, 400, {"error": "请求体必须为 UTF-8 编码"})
        return None
    try:
        data = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError, TypeError):
        _send_json(handler, 400, {"error": "请求体不是有效的 JSON"})
        return None
    if not isinstance(data, dict):
        _send_json(handler, 400, {"error": "请求体必须为 JSON 对象"})
        return None
    return data


def _has_forbidden_control(value, allow_multiline=False):
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127:
            if allow_multiline and ch in "\t\n\r":
                continue
            return True
    return False


def _clean_reason(raw, required):
    if not isinstance(raw, str):
        return None, "reason 必须是字符串"
    value = raw.strip()
    if required and not value:
        return None, "reason 不能为空"
    if len(value) > MAX_REASON:
        return None, "reason 不能超过 %d 个字符" % MAX_REASON
    if _has_forbidden_control(value, allow_multiline=True):
        return None, "reason 包含非法控制字符"
    return value, None


def _validate_review_payload(data):
    extra = sorted(set(data) - {"id", "decision", "reason"})
    if extra:
        shown = [str(key)[:32] for key in extra[:5]]
        return None, "包含不支持的字段：" + ", ".join(shown)
    missing = [key for key in ("id", "decision", "reason") if key not in data]
    if missing:
        return None, "缺少字段：" + ", ".join(missing)

    raw_id = data.get("id")
    if isinstance(raw_id, bool):
        return None, "id 必须是正整数"
    if isinstance(raw_id, int):
        proposal_id = raw_id
    elif isinstance(raw_id, str):
        text = raw_id.strip()
        if not PROPOSAL_ID_RE.match(text):
            return None, "id 必须是正整数"
        proposal_id = int(text)
    else:
        return None, "id 必须是正整数"
    if proposal_id < 1:
        return None, "id 必须是正整数"

    decision = data.get("decision")
    if not isinstance(decision, str) or decision not in DECISIONS:
        return None, "decision 必须是 accept、reject 或 revert"

    reason, error = _clean_reason(data.get("reason"), required=(decision == "reject"))
    if error:
        return None, error

    return {
        "id": proposal_id,
        "decision": decision,
        "reason": reason,
    }, None


# ---------------------------------------------------------------------------
# 写操作
# ---------------------------------------------------------------------------


def _process_review(proposal_id, decision, reason, request_id):
    path = db_path()
    if not path.exists():
        return 404, {"error": "提案不存在"}
    conn = _connect_write()
    try:
        _begin_immediate(conn)
        try:
            _ensure_review_schema(conn)
            if not _table_exists(conn, "proposals"):
                _rollback(conn)
                return 404, {"error": "提案不存在"}
            row = conn.execute(
                "SELECT %s FROM proposals WHERE id = ?" % PROPOSAL_COLUMNS,
                (proposal_id,),
            ).fetchone()
            if row is None:
                _rollback(conn)
                return 404, {"error": "提案不存在"}

            content_hash = _content_hash(row)
            state_row = conn.execute(
                "SELECT status, reason, reviewed_at, content_hash "
                "FROM site_review_state WHERE proposal_id = ?",
                (row["id"],),
            ).fetchone()
            state = _state_dict(state_row)
            request_hash = _request_hash(row["id"], decision, reason, content_hash)

            if request_id is not None:
                existing = conn.execute(
                    "SELECT proposal_id, request_hash FROM site_review_event "
                    "WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["proposal_id"] != row["id"]
                        or existing["request_hash"] != request_hash
                    ):
                        _rollback(conn)
                        return 409, {"error": "重复请求标识已用于不同审阅内容"}
                    proposal = _build_proposal(row, state)
                    _rollback(conn)
                    return 200, {"proposal": proposal}

            current = row["status"]
            if current not in STATUSES:
                _rollback(conn)
                return 409, {"error": "提案状态异常，无法审阅"}

            stale = bool(
                state is not None
                and state["status"] in ("accepted", "rejected")
                and state["content_hash"]
                and state["content_hash"] != content_hash
            )

            if decision in ("accept", "reject"):
                if stale:
                    _rollback(conn)
                    return 409, {
                        "error": "提案内容已发生变化，原审阅结果已失效，请先回退"
                    }
                target = "accepted" if decision == "accept" else "rejected"
                if current == "pending":
                    new_status = target
                elif current == target:
                    if (
                        state is not None
                        and state["status"] == target
                        and state["content_hash"] == content_hash
                        and state["reason"] == reason
                    ):
                        proposal = _build_proposal(row, state)
                        _rollback(conn)
                        return 200, {"proposal": proposal}
                    label = "已采纳" if target == "accepted" else "已驳回"
                    _rollback(conn)
                    return 409, {"error": "提案%s，请先回退后再重新审阅" % label}
                elif current == "accepted":
                    _rollback(conn)
                    return 409, {"error": "提案已采纳，请先回退后再驳回"}
                else:
                    _rollback(conn)
                    return 409, {"error": "提案已驳回，请先回退后再采纳"}
            else:  # revert
                if current in ("accepted", "rejected"):
                    new_status = "pending"
                elif current == "pending":
                    last = conn.execute(
                        "SELECT action, reason FROM site_review_event "
                        "WHERE proposal_id = ? ORDER BY event_id DESC LIMIT 1",
                        (row["id"],),
                    ).fetchone()
                    if last is not None and last["action"] == "revert" and last["reason"] == reason:
                        proposal = _build_proposal(row, state)
                        _rollback(conn)
                        return 200, {"proposal": proposal}
                    _rollback(conn)
                    return 409, {"error": "提案当前为待审状态，没有可回退的审阅结果"}
                else:
                    _rollback(conn)
                    return 409, {"error": "提案状态异常，无法回退"}

            now = _utc_now()
            try:
                updated = conn.execute(
                    "UPDATE proposals SET status = ? WHERE id = ? AND status = ?",
                    (new_status, row["id"], current),
                )
            except sqlite3.IntegrityError:
                _rollback(conn)
                return 409, {
                    "error": "回退冲突：已存在相同内容的待审议提案，无法恢复为待审状态"
                }
            if updated.rowcount != 1:
                _rollback(conn)
                return 409, {"error": "提案状态已发生变化，请刷新后重试"}

            event = conn.execute(
                """
                INSERT INTO site_review_event (
                    proposal_id, action, prev_status, new_status, reason, reviewer,
                    content_hash, request_id, request_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    decision,
                    current,
                    new_status,
                    reason,
                    REVIEWER,
                    content_hash,
                    request_id,
                    request_hash,
                    now,
                ),
            )
            event_id = event.lastrowid

            active_reason = None if new_status == "pending" else reason
            active_reviewed_at = None if new_status == "pending" else now
            active_hash = None if new_status == "pending" else content_hash
            conn.execute(
                """
                INSERT INTO site_review_state (
                    proposal_id, status, reason, reviewed_at, reviewer,
                    content_hash, event_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    reviewed_at = excluded.reviewed_at,
                    reviewer = excluded.reviewer,
                    content_hash = excluded.content_hash,
                    event_id = excluded.event_id,
                    updated_at = excluded.updated_at
                """,
                (
                    row["id"],
                    new_status,
                    active_reason,
                    active_reviewed_at,
                    REVIEWER,
                    active_hash,
                    event_id,
                    now,
                ),
            )

            row2 = conn.execute(
                "SELECT %s FROM proposals WHERE id = ?" % PROPOSAL_COLUMNS,
                (row["id"],),
            ).fetchone()
            state2_row = conn.execute(
                "SELECT status, reason, reviewed_at, content_hash "
                "FROM site_review_state WHERE proposal_id = ?",
                (row["id"],),
            ).fetchone()
            proposal = _build_proposal(row2, _state_dict(state2_row))
            conn.execute("COMMIT")
            return 200, {"proposal": proposal}
        except BaseException:
            _rollback(conn)
            raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _handle_get(handler, query):
    headers = getattr(handler, "headers", None)
    denied = _check_local(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return
    _ensure_secret_ready()
    parsed, error = _parse_get_query(query if isinstance(query, dict) else {})
    if error:
        _send_json(handler, 400, {"error": error})
        return
    status_filter, year, feature_id, history, cursor = parsed

    token_header = _header(headers, TOKEN_HEADER)
    maintainer = False
    if token_header is not None:
        code, message = _verify_token(headers)
        if code:
            _send_json(handler, code, {"error": message})
            return
        maintainer = True
    elif status_filter != "accepted":
        _send_json(handler, 401, {"error": "缺少审核口令"})
        return

    try:
        if history:
            items, next_cursor = _list_history(year, feature_id, cursor)
            _send_json(
                handler, 200, {"history": items, "nextCursor": next_cursor}
            )
            return
        proposals = _list_proposals(
            status_filter, year, feature_id, public=not maintainer
        )
    except (sqlite3.Error, OSError):
        _send_json(handler, 503, {"error": "提案库暂不可用"})
        return
    _send_json(handler, 200, {"proposals": proposals})


def _handle_post(handler):
    headers = getattr(handler, "headers", None)
    denied = _check_local(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return
    _ensure_secret_ready()
    denied = _check_csrf(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return
    code, message = _verify_token(headers)
    if code:
        _send_json(handler, code, {"error": message})
        return

    request_id = None
    raw_request_id = _header(headers, REQUEST_ID_HEADER)
    if raw_request_id is not None:
        candidate = raw_request_id.strip()
        if not REQUEST_ID_RE.match(candidate):
            _send_json(handler, 400, {"error": "X-Request-Id 无效"})
            return
        request_id = candidate

    data = _read_json_body(handler, headers)
    if data is None:
        return
    payload, error = _validate_review_payload(data)
    if error:
        _send_json(handler, 400, {"error": error})
        return

    try:
        status, body = _process_review(
            payload["id"], payload["decision"], payload["reason"], request_id
        )
    except (sqlite3.Error, OSError):
        _send_json(handler, 503, {"error": "提案库暂不可用"})
        return
    _send_json(handler, status, body)


# 服务导入本模块即准备本机口令文件，避免全新环境首次打开审阅页时无口令可读。
_ensure_secret_ready()


def handle(handler, path, query) -> bool:
    """处理 /api/reviews；不匹配的路径返回 False 且不写响应。"""
    raw_path = path if isinstance(path, str) else ""
    if "?" in raw_path:
        raw_path = raw_path.split("?", 1)[0]
    if raw_path.rstrip("/") != API_PATH:
        return False

    method = getattr(handler, "command", "GET")
    try:
        if method == "GET":
            _handle_get(handler, query if isinstance(query, dict) else {})
        elif method == "POST":
            _handle_post(handler)
        else:
            _send_json(
                handler,
                405,
                {"error": "不支持的请求方法"},
                extra_headers={"Allow": "GET, POST"},
            )
    except Exception:
        try:
            _send_json(handler, 500, {"error": "服务器内部错误"})
        except Exception:
            pass
    return True
