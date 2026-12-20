"""本机线索公开投影读取与私有写入测试接口（仅回环、标准库、无云写入）。

路由
----
GET  /api/clues/public[?limit=&offset=&threads=1]
    匿名只读公开投影，行为与 Cloud Worker ``cloud/clues.mjs`` 的
    ``GET /api/clues/public`` 一致：只读取 ``public_clues`` 中
    ``status='accepted'`` 的行；默认按 id 倒序扁平分页，``threads=1`` 时
    按顶层线程（根）分页并同页返回全部可展示后代；响应只输出
    ``sourceKey/body/author/time/source/sourceUrl/parentSourceKey`` 白名单字段，
    其中 ``sourceUrl`` 恒为 null（原帖来源 URL 不进入匿名投影）。
POST /api/clues/public
    本机普通账号登录会话（``accounts.current_user``）可直出公开留言，语义与
    Cloud 登录后的直接公开留言一致（JSON 或 multipart，字段白名单同
    ``cloud/clues.mjs``；只写本地 ``public_clues``，不进入私有审核队列，
    不触发任何云通知/云写入）。未登录返回 401。
POST /__ctamap/clues/public/test-write   （私有，``X-Review-Token``）
    本地测试数据写入：按严格字段白名单向本地 ``public_clues`` 插入一条测试行，
    可指定 ``sourceKey``/``parentSourceKey``/``status`` 以复现线程与状态边界。
POST /__ctamap/clues/public/test-remove  （私有，``X-Review-Token``）
    本地测试撤下：按 ``sourceKey`` 或 ``id`` 将 accepted 测试行标记为 rejected，
    与 Cloud 审核员撤下公开留言的状态变化一致。

安全边界
--------
- 所有路由仅允许本机回环客户端与回环 Host（复用 ``review._check_local``）；
  写操作额外拒绝跨站 Origin/Referer/Sec-Fetch-Site（复用 ``review._check_csrf``）。
- 私有测试写入/撤下必须携带 ``X-Review-Token``，复用 ``review._verify_token``
  （环境变量 ``CTAMAP_REVIEW_TOKEN``/``CTAMAP_REVIEW_PASSWORD`` 或本机口令文件），
  口令不进入响应、日志或数据库。
- 本地状态复用 ``proposals.db_path()``（``CTAMAP_PROPOSALS_DB``）。只读 GET
  使用 ``mode=ro`` SQLite URI，缺失库/表时返回空列表且绝不创建数据库/表；
  写入只创建/使用 ``public_clues`` 与 ``clue_rate_limits``，不触碰 proposals、
  审核、账号或拓扑表，不读取云配置/凭据，不发起任何网络请求。
- 请求/响应字段均严格白名单；未知字段、重复 JSON 键、控制字符、超限文本和
  重复查询参数均返回 400。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_policy_default
from functools import cmp_to_key

import accounts
import proposals
import review

API_PATH = "/api/clues/public"
TEST_WRITE_PATH = "/__ctamap/clues/public/test-write"
TEST_REMOVE_PATH = "/__ctamap/clues/public/test-remove"

PUBLIC_PAGE_DEFAULT = 20
PUBLIC_PAGE_MAX = 100
PUBLIC_CREATE_LIMIT_PER_HOUR = 20
MAX_SAFE_INTEGER = 9007199254740991

MAX_PUBLIC_BODY = 5000
MAX_PUBLIC_AUTHOR = 120
MAX_PUBLIC_TIME = 120
MAX_PUBLIC_SOURCE = 1000
MAX_PUBLIC_SOURCE_URL = 2000
MAX_SOURCE_KEY = 200
MAX_PUBLIC_MESSAGE_JSON_BYTES = 16384
MAX_PUBLIC_MESSAGE_MULTIPART_BYTES = 32768
MAX_TEST_WRITE_BYTES = 32768

PUBLIC_MESSAGE_FIELDS = frozenset({"body", "author", "nickname", "source", "sourceUrl"})
TEST_WRITE_FIELDS = frozenset(
    {
        "body",
        "author",
        "time",
        "source",
        "sourceUrl",
        "sourceKey",
        "parentSourceKey",
        "status",
    }
)
STATUS_VALUES = frozenset({"accepted", "pending", "rejected"})

SINGLE_LINE_CTRL = re.compile(r"[\x00-\x1f\x7f]")
MULTILINE_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SOURCE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
_DIGITS_RE = re.compile(r"^[0-9]+$")

_PUBLIC_ROW_COLUMNS = (
    "id, source_key, source_url, parent_source_key, body, author, public_time, "
    "source, status, created_at, published_at"
)

# cloud/clues.sql 中 public_clues 与 clue_rate_limits 的相同 DDL（仅本地使用）。
_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS public_clues (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      source_key TEXT NOT NULL UNIQUE,
      source_url TEXT,
      parent_source_key TEXT,
      clue_id INTEGER UNIQUE,
      kind TEXT NOT NULL DEFAULT 'clue' CHECK(kind IN ('clue','legacy')),
      body TEXT NOT NULL,
      author TEXT,
      public_time TEXT,
      source TEXT,
      status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
      created_at TEXT NOT NULL,
      published_at TEXT,
      CHECK (length(trim(body)) > 0),
      CHECK (parent_source_key IS NULL OR parent_source_key <> source_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS public_clues_status ON public_clues(status, id DESC)",
    "CREATE INDEX IF NOT EXISTS public_clues_parent ON public_clues(parent_source_key)",
    """
    CREATE TABLE IF NOT EXISTS clue_rate_limits (
      subject TEXT NOT NULL,
      window INTEGER NOT NULL,
      count INTEGER NOT NULL,
      PRIMARY KEY(subject, window)
    )
    """,
)


class CluesError(Exception):
    """带 HTTP 状态码的通用错误（响应只输出中文 error）。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def _fail(status: int, message: str):
    raise CluesError(status, message)


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------


def _connect_read():
    """只读打开本地线索库；库不存在返回 None（绝不创建文件/表）。"""
    path = proposals.db_path()
    if not path.is_file():
        return None
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)
    conn.commit()


def _connect_write() -> sqlite3.Connection:
    path = proposals.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    _ensure_schema(conn)
    return conn


def _table_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'public_clues'"
    ).fetchone()
    return row is not None


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------


def _header(headers, name: str):
    return proposals._header(headers, name)


def _send_json(handler, status: int, payload: dict, extra_headers=None) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    for key, value in (extra_headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    if str(getattr(handler, "command", "GET")).upper() == "HEAD":
        return
    try:
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _reject_constant(token: str):
    raise ValueError("non-finite JSON constant: %s" % token)


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_limited_body(handler, headers, max_bytes: int, message: str):
    length_raw = _header(headers, "Content-Length")
    if length_raw is None:
        _send_json(handler, 411, {"error": "缺少 Content-Length"})
        return None
    try:
        length = int(str(length_raw).strip())
    except (TypeError, ValueError):
        _send_json(handler, 400, {"error": "Content-Length 无效"})
        return None
    if length < 0:
        _send_json(handler, 400, {"error": "Content-Length 无效"})
        return None
    if length > max_bytes:
        _send_json(handler, 413, {"error": message})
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
    return bytes(body)


def _read_json_body(handler, max_bytes: int, too_large: str = "请求体过大"):
    headers = getattr(handler, "headers", None)
    content_type = _header(headers, "Content-Type") or ""
    if content_type.split(";", 1)[0].strip().lower() != "application/json":
        _send_json(handler, 415, {"error": "仅接受 application/json 请求"})
        return None
    body = _read_limited_body(handler, headers, max_bytes, too_large)
    if body is None:
        return None
    try:
        text = body.decode("utf-8")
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


def _parse_multipart_message(handler, headers):
    content_type = _header(headers, "Content-Type") or ""
    if content_type.split(";", 1)[0].strip().lower() != "multipart/form-data":
        _send_json(handler, 415, {"error": "仅接受 application/json 或 multipart/form-data"})
        return None
    if not re.search(r"boundary\s*=", content_type, re.IGNORECASE):
        _send_json(handler, 400, {"error": "留言数据无效"})
        return None
    body = _read_limited_body(
        handler, headers, MAX_PUBLIC_MESSAGE_MULTIPART_BYTES, "请求体过大或长度无效"
    )
    if body is None:
        return None
    try:
        raw_headers = ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode(
            "latin-1"
        )
    except UnicodeEncodeError:
        _send_json(handler, 400, {"error": "留言数据无效"})
        return None
    try:
        message = BytesParser(policy=email_policy_default).parsebytes(raw_headers + body)
    except Exception:
        _send_json(handler, 400, {"error": "留言数据无效"})
        return None
    if not message.is_multipart():
        _send_json(handler, 400, {"error": "留言数据无效"})
        return None
    fields = {}
    try:
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not isinstance(name, str) or not name:
                _send_json(handler, 400, {"error": "留言数据无效"})
                return None
            if part.get_filename() is not None:
                _send_json(handler, 400, {"error": "留言不接受附件"})
                return None
            if name not in PUBLIC_MESSAGE_FIELDS:
                _send_json(handler, 400, {"error": "留言包含不支持的字段"})
                return None
            if name in fields:
                _send_json(handler, 400, {"error": "留言包含重复字段"})
                return None
            payload = part.get_payload(decode=True)
            if payload is None:
                payload = b""
            charset = part.get_content_charset() or "utf-8"
            try:
                value = payload.decode(charset)
            except (UnicodeDecodeError, LookupError):
                _send_json(handler, 400, {"error": "留言数据无效"})
                return None
            fields[name] = value
    except CluesError:
        raise
    except Exception:
        _send_json(handler, 400, {"error": "留言数据无效"})
        return None
    return fields


# ---------------------------------------------------------------------------
# 字段校验（与 cloud/clues.mjs 白名单/字符/长度规则一致）
# ---------------------------------------------------------------------------


def _clean_text(raw, max_length: int, label: str, *, required: bool = False, multiline: bool = False):
    if raw is None:
        if required:
            _fail(400, "%s不能为空" % label)
        return None
    if not isinstance(raw, str):
        _fail(400, "%s无效" % label)
    if len(raw) > max_length * 4:
        _fail(400, "%s内容无效" % label)
    value = raw.strip()
    if not value:
        if required:
            _fail(400, "%s不能为空" % label)
        return None
    pattern = MULTILINE_CTRL if multiline else SINGLE_LINE_CTRL
    if len(value) > max_length or pattern.search(value):
        _fail(400, "%s内容无效" % label)
    return value


def _normalize_public_message_data(data):
    if not isinstance(data, dict):
        _fail(400, "留言内容无效")
    for key in data.keys():
        if key not in PUBLIC_MESSAGE_FIELDS:
            _fail(400, "留言包含不支持的字段")
    if "author" in data and "nickname" in data:
        _fail(400, "留言包含重复字段")
    if "body" not in data:
        _fail(400, "body不能为空")
    body = _clean_text(
        data.get("body"),
        MAX_PUBLIC_BODY,
        "body",
        required=True,
        multiline=True,
    )
    author = None
    if "author" in data and data.get("author") is not None:
        author = _clean_text(data.get("author"), MAX_PUBLIC_AUTHOR, "author")
    elif "nickname" in data and data.get("nickname") is not None:
        author = _clean_text(data.get("nickname"), MAX_PUBLIC_AUTHOR, "author")
    source = None
    if data.get("source") is not None:
        source = _clean_text(data.get("source"), MAX_PUBLIC_SOURCE, "source")
    source_url = None
    if data.get("sourceUrl") is not None:
        source_url = _clean_text(data.get("sourceUrl"), MAX_PUBLIC_SOURCE_URL, "sourceUrl")
    return {"body": body, "author": author, "source": source, "sourceUrl": source_url}


def _normalize_source_key(raw, label: str):
    if raw is None:
        return None
    if not isinstance(raw, str):
        _fail(400, "%s无效" % label)
    value = raw.strip()
    if (
        not value
        or len(value) > MAX_SOURCE_KEY
        or not _SOURCE_KEY_RE.match(value)
        or _DIGITS_RE.match(value)
    ):
        _fail(400, "%s无效" % label)
    return value


def _normalize_test_write_data(data):
    if not isinstance(data, dict):
        _fail(400, "请求体必须为 JSON 对象")
    extra = sorted(set(data.keys()) - TEST_WRITE_FIELDS)
    if extra:
        shown = [str(key)[:32] for key in extra[:5]]
        _fail(400, "包含不支持的字段：" + ", ".join(shown))
    if "body" not in data:
        _fail(400, "body不能为空")
    body = _clean_text(
        data.get("body"),
        MAX_PUBLIC_BODY,
        "body",
        required=True,
        multiline=True,
    )
    author = _clean_text(data.get("author"), MAX_PUBLIC_AUTHOR, "author")
    public_time = _clean_text(data.get("time"), MAX_PUBLIC_TIME, "time")
    source = _clean_text(data.get("source"), MAX_PUBLIC_SOURCE, "source")
    source_url = _clean_text(data.get("sourceUrl"), MAX_PUBLIC_SOURCE_URL, "sourceUrl")
    source_key = _normalize_source_key(data.get("sourceKey"), "sourceKey")
    parent_source_key = _normalize_source_key(
        data.get("parentSourceKey"), "parentSourceKey"
    )
    if parent_source_key is not None and source_key is not None and parent_source_key == source_key:
        _fail(400, "parentSourceKey 不能等于 sourceKey")
    status = data.get("status", "accepted")
    if not isinstance(status, str) or status not in STATUS_VALUES:
        _fail(400, "status 必须是 accepted、pending 或 rejected")
    return {
        "body": body,
        "author": author,
        "time": public_time,
        "source": source,
        "sourceUrl": source_url,
        "sourceKey": source_key,
        "parentSourceKey": parent_source_key,
        "status": status,
    }


# ---------------------------------------------------------------------------
# 读取公开投影（与 cloud/clues.mjs listPublicClues/publicView 对齐）
# ---------------------------------------------------------------------------


def _row_sort_time(row) -> str:
    for key in ("public_time", "published_at", "created_at"):
        value = row[key]
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _compare_thread_rows_desc(a, b) -> int:
    time_a = _row_sort_time(a)
    time_b = _row_sort_time(b)
    if time_a != time_b:
        return -1 if time_a > time_b else 1
    diff = int(b["id"]) - int(a["id"])
    return -1 if diff < 0 else (1 if diff > 0 else 0)


def _public_view(row) -> dict:
    return {
        "sourceKey": row["source_key"],
        "body": row["body"],
        "author": row["author"] if row["author"] is not None else None,
        "time": _row_sort_time(row) or None,
        "source": row["source"] if row["source"] is not None else None,
        # 原帖来源 URL 属于私有溯源，匿名响应只保留兼容 null 占位。
        "sourceUrl": None,
        "parentSourceKey": (
            row["parent_source_key"] if row["parent_source_key"] is not None else None
        ),
    }


def _normalize_public_query(query):
    if not isinstance(query, dict):
        query = {}
    allowed = ("limit", "offset", "threads")
    for key in query.keys():
        if key not in allowed:
            _fail(400, "查询参数无效")
        value = query.get(key)
        if isinstance(value, (list, tuple)):
            if len(value) != 1 or not isinstance(value[0], str):
                _fail(400, "查询参数无效")
            value = value[0]
        if not isinstance(value, str):
            _fail(400, "查询参数无效")

    def _single(name):
        raw = query.get(name)
        if isinstance(raw, (list, tuple)):
            return raw[0]
        return raw

    def _safe_integer(name):
        raw = _single(name)
        if not _DIGITS_RE.match(raw):
            _fail(400, "查询参数无效")
        significant = raw.lstrip("0") or "0"
        # 贴合 Worker 的 Number.isSafeInteger：超长或超过 2^53-1 的整数拒绝。
        if len(significant) > 16:
            _fail(400, "查询参数无效")
        value = int(significant)
        if value > MAX_SAFE_INTEGER:
            _fail(400, "查询参数无效")
        return value

    limit = PUBLIC_PAGE_DEFAULT
    if "limit" in query:
        limit = _safe_integer("limit")
        if limit < 1 or limit > PUBLIC_PAGE_MAX:
            _fail(400, "查询参数无效")
    offset = 0
    if "offset" in query:
        offset = _safe_integer("offset")
    threaded = False
    if "threads" in query:
        if _single("threads") != "1":
            _fail(400, "查询参数无效")
        threaded = True
    return limit, offset, threaded


def _list_public_clues(db, limit, offset, threaded):
    if not threaded:
        rows = db.execute(
            "SELECT %s FROM public_clues WHERE status='accepted' "
            "ORDER BY id DESC LIMIT ? OFFSET ?" % _PUBLIC_ROW_COLUMNS,
            (limit + 1, offset),
        ).fetchall()
        results = [dict(row) for row in rows]
        has_more = len(results) > limit
        items = results[:limit]
        return {
            "items": [_public_view(row) for row in items],
            "nextOffset": offset + len(items) if has_more else None,
        }

    # threads=1：limit/offset 按顶层线程（根）计数；每页包含根及全部
    # accepted 后代，回复不会因分页与父项分离。
    root_rows = db.execute(
        """
        SELECT id, source_key, source_url, parent_source_key, body, author,
               public_time, source, status, created_at, published_at
        FROM public_clues AS c
        WHERE c.status='accepted' AND (
          c.parent_source_key IS NULL OR NOT EXISTS (
            SELECT 1 FROM public_clues AS p
            WHERE p.source_key=c.parent_source_key AND p.status='accepted'
          )
        )
        ORDER BY COALESCE(NULLIF(TRIM(c.public_time), ''), c.published_at, c.created_at) DESC,
                 c.id DESC
        LIMIT ? OFFSET ?
        """,
        (limit + 1, offset),
    ).fetchall()
    root_results = [dict(row) for row in root_rows]
    has_more = len(root_results) > limit
    page_roots = root_results[:limit]
    if not page_roots:
        return {"items": [], "nextOffset": None}
    root_keys = [row["source_key"] for row in page_roots]
    placeholders = ",".join("?" for _ in root_keys)
    descendant_rows = db.execute(
        """
        WITH RECURSIVE thread(source_key) AS (
          SELECT source_key FROM public_clues
          WHERE status='accepted' AND source_key IN (%s)
          UNION
          SELECT child.source_key FROM public_clues AS child
          JOIN thread AS parent ON child.parent_source_key=parent.source_key
          WHERE child.status='accepted'
        )
        SELECT c.id,c.source_key,c.source_url,c.parent_source_key,c.body,c.author,
               c.public_time,c.source,c.status,c.published_at,c.created_at
        FROM public_clues AS c
        JOIN thread AS t ON c.source_key=t.source_key
        WHERE c.status='accepted'
        ORDER BY c.id ASC
        """
        % placeholders,
        tuple(root_keys),
    ).fetchall()
    all_rows = [dict(row) for row in descendant_rows]
    row_by_key = {row["source_key"]: row for row in all_rows}
    children_by_parent = {}
    for row in all_rows:
        parent_key = row["parent_source_key"]
        if not parent_key or parent_key == row["source_key"] or parent_key not in row_by_key:
            continue
        children_by_parent.setdefault(parent_key, []).append(row)
    for children in children_by_parent.values():
        children.sort(key=cmp_to_key(_compare_thread_rows_desc))
    ordered = []
    visited = set()

    def visit(row):
        if row is None or row["source_key"] in visited:
            return
        visited.add(row["source_key"])
        ordered.append(row)
        for child in children_by_parent.get(row["source_key"], ()):
            visit(child)

    for root in page_roots:
        visit(row_by_key.get(root["source_key"], root))
    # 防御：若存储数据有环，也不静默丢弃 accepted 后代。
    for row in sorted(all_rows, key=cmp_to_key(_compare_thread_rows_desc)):
        visit(row)
    return {
        "items": [_public_view(row) for row in ordered],
        "nextOffset": offset + len(page_roots) if has_more else None,
    }


def _read_public_clues(query) -> dict:
    limit, offset, threaded = _normalize_public_query(query)
    try:
        conn = _connect_read()
        if conn is None:
            return {"items": [], "nextOffset": None}
        with closing(conn):
            if not _table_exists(conn):
                return {"items": [], "nextOffset": None}
            return _list_public_clues(conn, limit, offset, threaded)
    except (sqlite3.Error, OSError):
        _fail(503, "线索库暂不可用")


# ---------------------------------------------------------------------------
# 写入（本地登录公开留言 / 私有测试写入与撤下）
# ---------------------------------------------------------------------------


def _rate_limit(conn: sqlite3.Connection, subject: str, max_count: int) -> None:
    window = int(time.time() // 3600)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT count FROM clue_rate_limits WHERE subject = ? AND window = ?",
            (subject, window),
        ).fetchone()
        current = int(row["count"]) if row is not None else 0
        if current >= max_count:
            conn.rollback()
            _fail(429, "操作过于频繁，请稍后再试")
        if row is None:
            conn.execute(
                "INSERT INTO clue_rate_limits(subject, window, count) VALUES(?, ?, 1)",
                (subject, window),
            )
        else:
            conn.execute(
                "UPDATE clue_rate_limits SET count = count + 1 "
                "WHERE subject = ? AND window = ?",
                (subject, window),
            )
        conn.commit()
    except CluesError:
        raise
    except sqlite3.Error:
        conn.rollback()
        _fail(503, "留言服务暂不可用")


def _authorize_public_post(handler) -> dict:
    """与 Cloud 一致：公开留言仅接受已登录本机账号（复核口令不授予账号权限）。"""
    try:
        user = accounts.current_user(handler)
    except Exception:
        user = None
    if not isinstance(user, dict) or not isinstance(user.get("id"), str) or not user["id"]:
        _fail(401, "请先登录")
    return user


def _handle_public_post(handler, headers, account=None) -> None:
    headers = headers or {}
    content_type = _header(headers, "Content-Type") or ""
    media = content_type.split(";", 1)[0].strip().lower()
    if media == "application/json":
        data = _read_json_body(
            handler, MAX_PUBLIC_MESSAGE_JSON_BYTES, "请求体过大或长度无效"
        )
        if data is None:
            return
    elif media == "multipart/form-data":
        data = _parse_multipart_message(handler, headers)
        if data is None:
            return
    else:
        _send_json(handler, 415, {"error": "仅接受 application/json 或 multipart/form-data"})
        return
    message = _normalize_public_message_data(data)
    if account is None:
        account = _authorize_public_post(handler)
    source_key = "message:" + str(uuid.uuid4())
    created_at = _utc_now_iso()
    try:
        conn = _connect_write()
    except (sqlite3.Error, OSError):
        _fail(503, "留言服务暂不可用")
    try:
        with closing(conn):
            _rate_limit(conn, "clue:public:" + account["id"], PUBLIC_CREATE_LIMIT_PER_HOUR)
            conn.execute(
                """
                INSERT INTO public_clues(
                  source_key, source_url, parent_source_key, clue_id, kind, body,
                  author, public_time, source, status, created_at, published_at
                ) VALUES(?, ?, NULL, NULL, 'clue', ?, ?, NULL, ?, 'accepted', ?, ?)
                """,
                (
                    source_key,
                    message["sourceUrl"],
                    message["body"],
                    message["author"],
                    message["source"],
                    created_at,
                    created_at,
                ),
            )
            conn.commit()
    except CluesError:
        raise
    except (sqlite3.Error, OSError):
        _fail(503, "留言服务暂不可用")
    _send_json(handler, 201, {"sourceKey": source_key})


def _handle_test_write(handler) -> None:
    data = _read_json_body(handler, MAX_TEST_WRITE_BYTES)
    if data is None:
        return
    item = _normalize_test_write_data(data)
    source_key = item["sourceKey"] or ("message:" + str(uuid.uuid4()))
    created_at = _utc_now_iso()
    published_at = created_at if item["status"] == "accepted" else None
    kind = "legacy" if source_key.startswith("legacy:") else "clue"
    try:
        conn = _connect_write()
    except (sqlite3.Error, OSError):
        _fail(503, "线索库暂不可用")
    try:
        with closing(conn):
            try:
                conn.execute(
                    """
                    INSERT INTO public_clues(
                      source_key, source_url, parent_source_key, clue_id, kind, body,
                      author, public_time, source, status, created_at, published_at
                    ) VALUES(?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source_key,
                        item["sourceUrl"],
                        item["parentSourceKey"],
                        kind,
                        item["body"],
                        item["author"],
                        item["time"],
                        item["source"],
                        item["status"],
                        created_at,
                        published_at,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                conn.rollback()
                _fail(409, "测试留言已存在")
    except CluesError:
        raise
    except (sqlite3.Error, OSError):
        _fail(503, "线索库暂不可用")
    _send_json(handler, 201, {"sourceKey": source_key})


def _handle_test_remove(handler) -> None:
    data = _read_json_body(handler, MAX_TEST_WRITE_BYTES)
    if data is None:
        return
    if not isinstance(data, dict):
        _fail(400, "请求体必须为 JSON 对象")
    allowed = {"sourceKey", "id"}
    extra = sorted(set(data.keys()) - allowed)
    if extra:
        _fail(400, "包含不支持的字段")
    if ("sourceKey" in data) == ("id" in data):
        _fail(400, "必须且只能提供 sourceKey 或 id 之一")
    if "id" in data:
        raw_id = data.get("id")
        if isinstance(raw_id, bool):
            _fail(400, "id 必须是正整数")
        if isinstance(raw_id, int):
            target_id = raw_id
        elif isinstance(raw_id, str) and _DIGITS_RE.match(raw_id.strip()):
            if len(raw_id.strip()) > 16:
                _fail(404, "留言不存在")
            target_id = int(raw_id.strip())
        else:
            _fail(400, "id 必须是正整数")
        if target_id < 1 or target_id > MAX_SAFE_INTEGER:
            _fail(404, "留言不存在")
        target_sql = "id = ?"
        target_value = target_id
    else:
        raw_key = data.get("sourceKey")
        if not isinstance(raw_key, str):
            _fail(400, "sourceKey 无效")
        target = raw_key.strip()
        if not target or len(target) > 300 or SINGLE_LINE_CTRL.search(target):
            _fail(404, "留言不存在")
        target_sql = "source_key = ?"
        target_value = target
    try:
        conn = _connect_write()
    except (sqlite3.Error, OSError):
        _fail(503, "线索库暂不可用")
    row = None
    try:
        with closing(conn):
            row = conn.execute(
                "UPDATE public_clues SET status='rejected' WHERE %s AND status='accepted' "
                "RETURNING id, source_key" % target_sql,
                (target_value,),
            ).fetchone()
            if row is None:
                conn.rollback()
                _fail(404, "留言不存在")
            conn.commit()
    except CluesError:
        raise
    except (sqlite3.Error, OSError):
        _fail(503, "线索库暂不可用")
    _send_json(handler, 200, {"removed": True, "sourceKey": row["source_key"]})


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _write_guard(handler) -> None:
    denied = review._check_local(handler)
    if denied:
        _fail(403, denied)
    denied = review._check_csrf(handler)
    if denied:
        _fail(403, denied)


def _token_guard(handler) -> None:
    code, message = review._verify_token(getattr(handler, "headers", None))
    if code:
        _fail(code, message)


def _dispatch_public(handler, query) -> None:
    method = str(getattr(handler, "command", "GET") or "GET").upper()
    if method == "GET":
        denied = review._check_local(handler)
        if denied:
            _fail(403, denied)
        payload = _read_public_clues(query if isinstance(query, dict) else {})
        _send_json(handler, 200, payload)
        return
    if method == "POST":
        # 与 Cloud 一致：匿名 POST 先 401，再校验来源与内容；已登录/口令继续。
        account = _authorize_public_post(handler)
        _write_guard(handler)
        _handle_public_post(handler, getattr(handler, "headers", None), account)
        return
    _send_json(
        handler,
        405,
        {"error": "不支持的请求方法"},
        extra_headers={"Allow": "GET, POST"},
    )


def _dispatch_test_write(handler) -> None:
    method = str(getattr(handler, "command", "GET") or "GET").upper()
    if method != "POST":
        _write_guard_deny_or_405(handler)
        return
    _write_guard(handler)
    _token_guard(handler)
    _handle_test_write(handler)


def _dispatch_test_remove(handler) -> None:
    method = str(getattr(handler, "command", "GET") or "GET").upper()
    if method != "POST":
        _write_guard_deny_or_405(handler)
        return
    _write_guard(handler)
    _token_guard(handler)
    _handle_test_remove(handler)


def _write_guard_deny_or_405(handler) -> None:
    denied = review._check_local(handler)
    if denied:
        _fail(403, denied)
    _send_json(
        handler,
        405,
        {"error": "不支持的请求方法"},
        extra_headers={"Allow": "POST"},
    )


def handle(handler, path, query=None) -> bool:
    """处理 /api/clues/public 与内部私有测试写入路由；未命中返回 False。"""
    raw_path = path if isinstance(path, str) else ""
    if "?" in raw_path:
        raw_path = raw_path.split("?", 1)[0]
    route = raw_path.rstrip("/") or "/"
    try:
        if route == API_PATH:
            _dispatch_public(handler, query if isinstance(query, dict) else {})
            return True
        if route == TEST_WRITE_PATH:
            _dispatch_test_write(handler)
            return True
        if route == TEST_REMOVE_PATH:
            _dispatch_test_remove(handler)
            return True
        return False
    except CluesError as exc:
        try:
            _send_json(handler, exc.status, {"error": exc.message})
        except Exception:
            pass
        return True
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception:
        try:
            _send_json(handler, 500, {"error": "服务器内部错误"})
        except Exception:
            pass
        return True
