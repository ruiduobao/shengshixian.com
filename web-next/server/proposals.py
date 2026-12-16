"""本机草案式修正提案接口（只读核验目标，绝不写回原始数据）。

路由
----
GET  /api/proposals[?year=YYYY&featureId=...]
POST /api/proposals   (application/json)

所有提案仅保存到项目根目录下的 ``runtime/proposals.sqlite``（可用环境变量
``CTAMAP_PROPOSALS_DB`` 覆盖路径，供测试或部署使用）。提交只产生
``status = "pending"`` 的草案，不修改目录、原始 GeoPackage 或任何业务数据，
也不存在“采纳/写回”能力。复核侧可在同一数据库中直接把 ``proposals.status``
更新为 ``accepted`` / ``rejected``（取值见 ``STATUS_VALUES``）；GET 直接读取该列。

目标要素通过 ``catalog.lookup_feature(year, level, province, feature_id)``
只读核验；该函数返回 GeoJSON Feature 或 ``None``。

安全约束
--------
- 只接受本机回环地址的客户端；校验 Host / Origin / Referer / Sec-Fetch-Site，
  拒绝非本机、跨站写入。
- 仅接受 application/json；限制请求体、文本长度和几何大小；拒绝未知字段，
  不收密码、令牌等敏感信息。
- 内容相同的待审议提案由唯一索引拦重（409）。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "runtime" / "proposals.sqlite"
DB_ENV_VAR = "CTAMAP_PROPOSALS_DB"

API_PATH = "/api/proposals"

LEVELS = ("province", "prefecture", "county")
FIELDS = ("name", "code", "note", "geometry")
STATUS_PENDING = "pending"
STATUS_VALUES = ("pending", "accepted", "rejected")

YEAR_MIN = 1949
YEAR_MAX = 2026

MAX_BODY_BYTES = 4_000_000
MAX_GEOMETRY_BYTES = 2_000_000
MAX_GEOMETRY_POSITIONS = 100_000

MAX_NAME = 120
MAX_CODE = 64
MAX_NOTE = 2000
MAX_REASON = 1000
MAX_SOURCE = 200
MAX_PROVINCE = 64
MAX_FEATURE_ID = 64
MAX_OLD_VALUE = 10_000
MAX_EXTRA_KEY_ECHO = 32

# catalog.lookup_feature 约定 province 为六位省级代码（如 110000）。
_PROVINCE_RE = re.compile(r"^[0-9]{6}$")

REQUIRED_KEYS = (
    "year",
    "level",
    "province",
    "featureId",
    "field",
    "newValue",
    "reason",
    "source",
)
ALLOWED_KEYS = frozenset(REQUIRED_KEYS)

NAME_KEYS = ("name", "NAME", "Name", "名称", "featureName")
CODE_KEYS = ("code", "CODE", "Code", "adcode", "ADCODE", "adcode2020")
NOTE_KEYS = ("note", "NOTE", "Note", "备注", "remark", "REMARK", "remarks")

_CODE_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_FEATURE_ID_RE = re.compile(r"^[0-9A-Za-z_.:-]{1,64}$")

_PROPOSAL_COLUMNS = (
    "id, year, level, province, feature_id, name, field, old_value, "
    "new_value, reason, source, status, created_at"
)


# ---------------------------------------------------------------------------
# 路径与数据库
# ---------------------------------------------------------------------------


def db_path() -> Path:
    """返回 SQLite 绝对路径；默认位于项目根目录 runtime/proposals.sqlite。"""
    override = os.environ.get(DB_ENV_VAR)
    if override:
        return Path(override).expanduser().resolve()
    return DEFAULT_DB_PATH


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year INTEGER NOT NULL,
            level TEXT NOT NULL,
            province TEXT NOT NULL,
            feature_id TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            field TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT NOT NULL,
            reason TEXT NOT NULL,
            source TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            dedupe_key TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_proposals_pending_dedupe
        ON proposals(dedupe_key) WHERE status = 'pending'
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_proposals_year ON proposals(year)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_proposals_feature ON proposals(feature_id)"
    )
    conn.commit()


def _row_to_proposal(row: sqlite3.Row) -> dict:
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


def _dedupe_key(
    year: int, level: str, province: str, feature_id: str, field: str, new_value: str
) -> str:
    material = "\x1f".join(
        (str(year), level, province, feature_id, field, new_value)
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------


def _send_json(handler, status: int, payload: dict, extra_headers=None) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if extra_headers:
        for key, value in extra_headers.items():
            handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(data)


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


def _one(query, name: str):
    """从 query 中读取单值；兼容服务器传入单元素列表的情况。"""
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


def _extract_host(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        return value[1:end].lower() if end != -1 else ""
    if value.count(":") == 1:
        value = value.rsplit(":", 1)[0]
    return value.lower()


def _is_loopback_host(host: str) -> bool:
    if not host:
        return False
    host = str(host).strip().lower().strip("[]")
    if host in ("localhost", "::1", "::ffff:127.0.0.1"):
        return True
    if host.startswith("127."):
        parts = host.split(".")
        if len(parts) != 4:
            return False
        return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts[1:])
    return False


def _url_is_local(url: str) -> bool:
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    if not parts.hostname:
        return False
    return _is_loopback_host(parts.hostname)


def _client_host(handler) -> str:
    address = getattr(handler, "client_address", None)
    if isinstance(address, (tuple, list)) and address:
        return str(address[0])
    if isinstance(address, str):
        return address
    return ""


def _check_write_allowed(handler):
    """返回中文错误信息；允许写入时返回 None。"""
    if not _is_loopback_host(_client_host(handler)):
        return "仅允许本机提交提案"
    headers = getattr(handler, "headers", None)
    host_header = _header(headers, "Host")
    if host_header:
        if not _is_loopback_host(_extract_host(host_header)):
            return "仅允许通过本机地址提交提案"
    origin = _header(headers, "Origin")
    if origin is not None and _url_is_local(origin) is False:
        return "拒绝跨站写入"
    referer = _header(headers, "Referer")
    if referer is not None and _url_is_local(referer) is False:
        return "拒绝跨站写入"
    fetch_site = _header(headers, "Sec-Fetch-Site")
    if fetch_site and fetch_site.strip().lower() == "cross-site":
        return "拒绝跨站写入"
    return None


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def _has_forbidden_control(value: str, allow_multiline: bool = False) -> bool:
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127:
            if allow_multiline and ch in "\t\n\r":
                continue
            return True
    return False


def _parse_year(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        year = raw
    elif isinstance(raw, str):
        if len(raw) != 4 or not raw.isascii() or not raw.isdigit():
            return None
        year = int(raw)
    else:
        return None
    if not YEAR_MIN <= year <= YEAR_MAX:
        return None
    return year


def _normalize_feature_id(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        raw = str(raw)
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not _FEATURE_ID_RE.match(value):
        return None
    return value


def _clean_text(raw, label: str, max_len: int, allow_multiline: bool = False):
    if raw is None:
        return None, "%s不能为空" % label
    if not isinstance(raw, str):
        return None, "%s必须是字符串" % label
    value = raw.strip()
    if not value:
        return None, "%s不能为空" % label
    if len(value) > max_len:
        return None, "%s不能超过 %d 个字符" % (label, max_len)
    if _has_forbidden_control(value, allow_multiline=allow_multiline):
        return None, "%s包含非法控制字符" % label
    return value, None


def _reject_constant(token: str):
    raise ValueError("non-finite JSON constant: %s" % token)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_position(position) -> str | None:
    if not isinstance(position, list) or len(position) not in (2, 3):
        return "坐标点格式无效"
    for coordinate in position:
        if not _is_number(coordinate) or not math.isfinite(coordinate):
            return "坐标必须为有限数值"
    lon, lat = position[0], position[1]
    if not (-180.0 <= lon <= 180.0) or not (-90.0 <= lat <= 90.0):
        return "坐标超出经纬度范围"
    return None


def _validate_ring(ring):
    if not isinstance(ring, list) or len(ring) < 4:
        return "每个环至少需要 4 个坐标点"
    positions = 0
    for position in ring:
        error = _validate_position(position)
        if error:
            return error
        positions += 1
    first, last = ring[0], ring[-1]
    if first[0] != last[0] or first[1] != last[1]:
        return "环的首尾坐标必须闭合"
    return positions


def _validate_polygon(polygon):
    if not isinstance(polygon, list) or not polygon:
        return "多边形必须至少包含一个环"
    total = 0
    for ring in polygon:
        result = _validate_ring(ring)
        if isinstance(result, str):
            return result
        total += result
        if total > MAX_GEOMETRY_POSITIONS:
            return "几何坐标点过多"
    return total


def _validate_geometry_text(raw: str):
    """校验 GeoJSON Polygon/MultiPolygon 字符串，返回 (规范化文本, 错误)。"""
    if len(raw.encode("utf-8")) > MAX_GEOMETRY_BYTES:
        return None, "几何数据过大（上限 %d 字节）" % MAX_GEOMETRY_BYTES
    try:
        obj = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError, TypeError):
        return None, "几何必须是有效的 JSON"
    if not isinstance(obj, dict):
        return None, "几何必须是 GeoJSON 对象"
    geometry_type = obj.get("type")
    if geometry_type not in ("Polygon", "MultiPolygon"):
        return None, "几何类型仅支持 Polygon 或 MultiPolygon"
    coordinates = obj.get("coordinates")
    if geometry_type == "Polygon":
        polygons = [coordinates]
    else:
        if not isinstance(coordinates, list) or not coordinates:
            return None, "MultiPolygon 必须至少包含一个多边形"
        polygons = coordinates
    total = 0
    for polygon in polygons:
        result = _validate_polygon(polygon)
        if isinstance(result, str):
            return None, result
        total += result
        if total > MAX_GEOMETRY_POSITIONS:
            return None, "几何坐标点过多"
    try:
        canonical = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None, "几何无法序列化"
    if len(canonical.encode("utf-8")) > MAX_GEOMETRY_BYTES:
        return None, "几何数据过大（上限 %d 字节）" % MAX_GEOMETRY_BYTES
    return canonical, None


def _validate_new_value(field: str, raw):
    if not isinstance(raw, str):
        return None, "newValue 必须是字符串"
    if field == "name":
        return _clean_text(raw, "名称", MAX_NAME)
    if field == "code":
        value = raw.strip()
        if not value:
            return None, "代码不能为空"
        if not _CODE_RE.match(value):
            return None, "代码格式无效（仅允许字母、数字、下划线和连字符，最长 64 位）"
        return value, None
    if field == "note":
        return _clean_text(raw, "备注", MAX_NOTE, allow_multiline=True)
    if field == "geometry":
        return _validate_geometry_text(raw)
    return None, "字段无效"


# ---------------------------------------------------------------------------
# 只读目录核验
# ---------------------------------------------------------------------------


def _load_lookup():
    """延迟导入 catalog.lookup_feature，避免模块加载期产生副作用。"""
    from catalog import lookup_feature

    return lookup_feature


def _feature_properties(feature) -> dict:
    if not isinstance(feature, dict):
        return {}
    properties = feature.get("properties")
    if not isinstance(properties, dict):
        return {}
    return properties


def _stringify(value):
    if value is None:
        return None
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(value)
    return text[:MAX_OLD_VALUE]


def _pick(properties: dict, keys):
    for key in keys:
        if key in properties and properties[key] is not None:
            return _stringify(properties[key])
    return None


def _display_name(properties: dict) -> str:
    for key in NAME_KEYS:
        value = properties.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:MAX_NAME]
    for key in NAME_KEYS:
        value = properties.get(key)
        if value is not None:
            return _stringify(value)[:MAX_NAME] or ""
    return ""


# ---------------------------------------------------------------------------
# 业务处理
# ---------------------------------------------------------------------------


def _handle_get(handler, query) -> None:
    year = None
    if "year" in query:
        year = _parse_year(_one(query, "year"))
        if year is None:
            _send_json(
                handler,
                400,
                {"error": "year 必须是 1949 至 2026 的四位年份"},
            )
            return
    feature_id = None
    if "featureId" in query:
        feature_id = _normalize_feature_id(_one(query, "featureId"))
        if feature_id is None:
            _send_json(handler, 400, {"error": "featureId 无效"})
            return

    clauses = []
    params = []
    if year is not None:
        clauses.append("year = ?")
        params.append(year)
    if feature_id is not None:
        clauses.append("feature_id = ?")
        params.append(feature_id)
    sql = "SELECT %s FROM proposals" % _PROPOSAL_COLUMNS
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, id DESC"

    try:
        with closing(_connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
    except (sqlite3.Error, OSError):
        _send_json(handler, 503, {"error": "提案库暂不可用"})
        return

    _send_json(
        handler, 200, {"proposals": [_row_to_proposal(row) for row in rows]}
    )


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
        data = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError, TypeError):
        _send_json(handler, 400, {"error": "请求体不是有效的 JSON"})
        return None
    if not isinstance(data, dict):
        _send_json(handler, 400, {"error": "请求体必须为 JSON 对象"})
        return None
    return data


def _validate_payload(data):
    extra_keys = sorted(set(data.keys()) - ALLOWED_KEYS)
    if extra_keys:
        shown = [str(key)[:MAX_EXTRA_KEY_ECHO] for key in extra_keys[:5]]
        return None, "包含不支持的字段：" + ", ".join(shown)
    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        return None, "缺少字段：" + ", ".join(missing)

    year = _parse_year(data.get("year"))
    if year is None:
        return None, "year 必须是 1949 至 2026 的整数年份"

    level = data.get("level")
    if not isinstance(level, str) or level not in LEVELS:
        return None, "level 必须是 province、prefecture 或 county"

    province_raw = data.get("province")
    if not isinstance(province_raw, str) or not _PROVINCE_RE.match(
        province_raw.strip()
    ):
        return None, "province 必须是六位省级代码（如 110000）"
    province = province_raw.strip()

    feature_id = _normalize_feature_id(data.get("featureId"))
    if feature_id is None:
        return None, "featureId 无效（应为 1 至 64 位字母、数字、下划线、点、冒号或连字符）"

    field = data.get("field")
    if not isinstance(field, str) or field not in FIELDS:
        return None, "field 必须是 name、code、note 或 geometry"

    new_value, error = _validate_new_value(field, data.get("newValue"))
    if error:
        return None, error

    reason, error = _clean_text(
        data.get("reason"), "理由", MAX_REASON, allow_multiline=True
    )
    if error:
        return None, error

    source, error = _clean_text(data.get("source"), "来源", MAX_SOURCE)
    if error:
        return None, error

    return {
        "year": year,
        "level": level,
        "province": province,
        "featureId": feature_id,
        "field": field,
        "newValue": new_value,
        "reason": reason,
        "source": source,
    }, None


def _handle_post(handler) -> None:
    headers = getattr(handler, "headers", None)
    denied = _check_write_allowed(handler)
    if denied:
        _send_json(handler, 403, {"error": denied})
        return

    data = _read_json_body(handler, headers)
    if data is None:
        return

    payload, error = _validate_payload(data)
    if error:
        _send_json(handler, 400, {"error": error})
        return

    year = payload["year"]
    level = payload["level"]
    province = payload["province"]
    feature_id = payload["featureId"]
    field = payload["field"]
    new_value = payload["newValue"]

    try:
        lookup = _load_lookup()
    except Exception:
        _send_json(handler, 503, {"error": "目录暂不可用，无法核验目标要素"})
        return
    try:
        feature = lookup(year, level, province, feature_id)
    except Exception:
        _send_json(handler, 503, {"error": "目录暂不可用，无法核验目标要素"})
        return

    if feature is None:
        _send_json(handler, 404, {"error": "目标要素不存在"})
        return
    if not isinstance(feature, dict):
        _send_json(handler, 502, {"error": "目录返回的目标要素无效"})
        return

    properties = _feature_properties(feature)
    name = _display_name(properties)
    if field == "name":
        old_value = _pick(properties, NAME_KEYS)
    elif field == "code":
        old_value = _pick(properties, CODE_KEYS)
    elif field == "note":
        old_value = _pick(properties, NOTE_KEYS)
    else:
        # 原有几何可能很大，且提案不采纳任何数据，故不复制原始几何。
        old_value = None

    dedupe = _dedupe_key(year, level, province, feature_id, field, new_value)
    created_at = _utc_now()

    try:
        with closing(_connect()) as conn:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO proposals (
                        year, level, province, feature_id, name, field,
                        old_value, new_value, reason, source, status,
                        dedupe_key, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        year,
                        level,
                        province,
                        feature_id,
                        name,
                        field,
                        old_value,
                        new_value,
                        payload["reason"],
                        payload["source"],
                        STATUS_PENDING,
                        dedupe,
                        created_at,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                conn.rollback()
                _send_json(
                    handler,
                    409,
                    {"error": "已存在相同内容的待审议提案，请勿重复提交"},
                )
                return
            row = conn.execute(
                "SELECT %s FROM proposals WHERE id = ?" % _PROPOSAL_COLUMNS,
                (cursor.lastrowid,),
            ).fetchone()
    except (sqlite3.Error, OSError):
        _send_json(handler, 503, {"error": "提案库暂不可用"})
        return

    if row is None:
        _send_json(handler, 500, {"error": "提案写入后无法读取"})
        return
    _send_json(handler, 201, {"proposal": _row_to_proposal(row)})


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def handle(handler, path, query) -> bool:
    """处理 /api/proposals；不匹配的路径返回 False 且不写任何响应。"""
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
