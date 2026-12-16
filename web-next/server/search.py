"""Year-specific, read-only search of the configured feature catalogue."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import catalog

MAX_RESULTS = 50
MAX_QUERY_LENGTH = 64


def _respond(handler, status, body):
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _one(query, name):
    value = query.get(name)
    if isinstance(value, (list, tuple)):
        return value[0] if len(value) == 1 else None
    return value if isinstance(value, str) else None


def handle(handler, path, query):
    """Handle /api/search; return False for paths owned by other handlers."""
    if path != "/api/search":
        return False
    if getattr(handler, "command", "GET") != "GET":
        _respond(handler, 405, {"error": "仅支持 GET 请求"})
        return True
    year = _one(query, "year")
    term = _one(query, "q")
    if year is None or len(year) != 4 or not year.isascii() or not year.isdigit() or not 1949 <= int(year) <= 2026:
        _respond(handler, 400, {"error": "year 必须是 1949 至 2026 的四位年份"})
        return True
    if term is None:
        _respond(handler, 400, {"error": "请提供一个搜索关键词"})
        return True
    invalid_length = len(term) > MAX_QUERY_LENGTH
    invalid_control = any(ord(ch) < 32 or ord(ch) == 127 for ch in term)
    term = term.strip()
    if not term or invalid_length or invalid_control:
        _respond(handler, 400, {"error": "搜索关键词须为 1 至 64 个有效字符"})
        return True
    try:
        uri = Path(catalog.CATALOG_PATH).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            rows = connection.execute(
                """
                SELECT feature_id, level, year,
                       json_extract(properties, '$.code'),
                       json_extract(properties, '$.name'),
                       json_extract(properties, '$.provinceCode'),
                       json_extract(properties, '$.provinceName'),
                       json_extract(properties, '$.kind')
                FROM feature
                WHERE year = ? AND (
                    json_extract(properties, '$.code') = ? OR
                    instr(json_extract(properties, '$.name'), ?) > 0
                )
                ORDER BY CASE WHEN json_extract(properties, '$.code') = ? THEN 0
                              WHEN json_extract(properties, '$.name') = ? THEN 1
                              ELSE 2 END,
                         json_extract(properties, '$.name') COLLATE BINARY,
                         json_extract(properties, '$.provinceCode') COLLATE BINARY,
                         level, json_extract(properties, '$.code') COLLATE BINARY,
                         feature_id
                LIMIT ?
                """, (int(year), term, term, term, term, MAX_RESULTS)
            ).fetchall()
        results = [dict(featureId=r[0], code=r[3], name=r[4], level=r[1],
                        provinceCode=r[5], provinceName=r[6], year=r[2], kind=r[7])
                   for r in rows]
    except (OSError, ValueError, sqlite3.Error):
        _respond(handler, 503, {"error": "目录暂不可用"})
        return True
    _respond(handler, 200, {"results": results})
    return True
