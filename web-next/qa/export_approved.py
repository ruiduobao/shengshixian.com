#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline QA handoff exporter for approved unified contribution items.

Deliberately small, stdlib-only, read-only candidate tool.  It reads one
explicitly named isolated SQLite file (never a live database), selects
``contribution_items`` rows whose status is ``approved`` plus their matching
``contribution_decisions``, and writes ONE new JSON candidate file.

Safety properties:
  * Source is opened ``mode=ro`` / ``query_only=ON`` and must be a standalone
    regular file: symlink components, sidecars, and changed source bytes are
    rejected.  Source SHA-256 is checked before and after.
  * SQLite-side length checks pre-limit every row, cumulative input, decision
    counts, and cumulative per-row output before/while materialising data.
  * JSON parsing rejects non-finite values (NaN/Infinity), excessive integer
    literals, excessive nesting, and output expansion beyond strict limits.
  * Output must not exist; it is created exclusively (``xb``), fsynced, read
    back-verified, and removed on any failure.  Output is UTF-8 LF.
  * No contact table is read.  Contact-shaped strings, absolute paths, URL
    query/fragment/userinfo, and sensitive structured keys are redacted or
    omitted.
  * Output is explicitly NON-PUBLISHABLE and NOT AUTO-APPLIED; every item is
    marked for independent human recheck.  Missing baseline, decision mismatch,
    contested history (reject/revert), duplicate approved target, etc. become
    HOLD entries.

Schema: ctamap.offline-approved-contribution-candidate.v1
Usage:
  python -I -B export_approved.py --source ISOLATED.sqlite --out NEW.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

SCHEMA = "ctamap.offline-approved-contribution-candidate.v1"
TOOL_VERSION = "0.2.0"

MAX_ITEMS = 500
MAX_DECISIONS_PER_ITEM = 64
MAX_TOTAL_DECISIONS = 4096
MAX_COLUMN_INPUT_BYTES = 2_000_000
MAX_ITEM_INPUT_BYTES = 2_000_000
MAX_TOTAL_INPUT_BYTES = 16_000_000
MAX_DECISION_REASON_BYTES = 8192
MAX_DECISION_INPUT_BYTES = 65_536
MAX_TOTAL_DECISION_INPUT_BYTES = 1_000_000
MAX_ITEM_OUTPUT_BYTES = 2_500_000
MAX_TOTAL_ITEM_OUTPUT_BYTES = 12_000_000
MAX_OUTPUT_BYTES = 16_000_000
MAX_INT_DIGITS = 100
MAX_JSON_DEPTH = 40
MAX_JSON_EXPANSION_FACTOR = 8
MAX_JSON_EXPANSION_SLACK = 4096

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d(?:[-\s]?\d{4}){2}(?!\d)")
ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
WIN_ABS_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>]*")
UNC_ABS_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\[^\s\"'<>]*")
HOME_ABS_RE = re.compile(
    r"(?<![\w:])/(?:home|Users|root|mnt|volumes|private|tmp)/[^\s\"'<>]*", re.I)
AUTH_ASSIGN_RE = re.compile(
    r"(?i)\b(username|user|email|e-mail|phone|mobile|contact|token|secret|"
    r"password|authorization)\s*[=:]\s*\S+")
SENSITIVE_KEY_RE = re.compile(
    r"^(?:e-?mail|username|user_name|contact.*|phone.*|mobile.*|subject_?id|"
    r"idempotency.*|dedupe.*|content_hash|actor.*|owner.*|token.*|secret.*|"
    r"password.*|authorization.*|agent.*)$", re.I)

ITEM_COLUMNS = (
    "id", "kind", "origin", "target_json", "field", "new_value_json", "reason",
    "evidence_json", "baseline_json", "status", "version", "created_at", "updated_at",
)
DECISION_COLUMNS = (
    "id", "item_id", "actor_role", "actor_self", "decision", "expected_version",
    "previous_status", "new_status", "reason", "created_at",
)
ITEM_TEXT_COLUMNS = (
    "id", "kind", "origin", "target_json", "field", "new_value_json", "reason",
    "evidence_json", "baseline_json", "status", "created_at", "updated_at",
)
REQUIRED_ITEM_TABLE_COLUMNS = set(ITEM_COLUMNS) | {
    "subject_id", "legacy_intake_id", "dedupe_key", "idempotency_key", "content_hash",
}
REQUIRED_DECISION_TABLE_COLUMNS = set(DECISION_COLUMNS)
VALID_KINDS = {"attribute", "geometry", "topology", "message"}
# Mirrors contribution-review.mjs / 010 migration: only attribute has a field;
# geometry/topology/message rows from the real Worker store NULL on the DB path.
VALID_FIELD_BY_KIND = {
    "attribute": {"name", "code", "note"},
    "geometry": {None},
    "topology": {None},
    "message": {None},
}


class ExportError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _has_symlink_component(path: Path) -> bool:
    current = Path(os.path.abspath(path))
    while True:
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
        if current.parent == current:
            break
        current = current.parent
    return False


def _reject_symlink_path(path: Path, code: str, message: str, *, must_exist_parent: bool) -> None:
    absolute = Path(os.path.abspath(path))
    if _has_symlink_component(absolute):
        raise ExportError(code, message)
    try:
        resolved = absolute.resolve(strict=must_exist_parent)
    except OSError as exc:
        raise ExportError(code, message) from exc
    if os.path.normcase(str(resolved)) != os.path.normcase(str(absolute)):
        raise ExportError(code, message)


def _redact_text(value: str) -> str:
    value = EMAIL_RE.sub("[email-redacted]", value)
    value = PHONE_RE.sub("[phone-redacted]", value)
    value = ID_CARD_RE.sub("[id-redacted]", value)
    value = WIN_ABS_RE.sub("[path-redacted]", value)
    value = UNC_ABS_RE.sub("[path-redacted]", value)
    value = HOME_ABS_RE.sub("[path-redacted]", value)
    value = AUTH_ASSIGN_RE.sub(lambda m: m.group(1) + "=[redacted]", value)
    return value


def _sanitize_url(raw) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return _redact_text(text)
    if parts.scheme.lower() in ("http", "https") and parts.hostname:
        # Drop username/password, query and fragment: they often carry tokens or
        # contact identifiers.
        host = parts.hostname
        if not isinstance(host, str) or not host:
            return None
        path = _redact_text(parts.path or "")
        return f"{parts.scheme.lower()}://{host}{path}"
    return _redact_text(text)


def _sanitize_value(value, depth: int = 0):
    if depth > MAX_JSON_DEPTH:
        raise ExportError("json_too_deep", "候选内容嵌套过深")
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ExportError("non_finite_value", "候选内容含非有限数值")
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, list):
        return [_sanitize_value(v, depth + 1) for v in value]
    if isinstance(value, dict):
        out = {}
        for key, val in value.items():
            if not isinstance(key, str):
                continue
            if SENSITIVE_KEY_RE.match(key):
                continue
            if key in ("baseHash", "baseRef") and isinstance(val, str) and HEX64_RE.fullmatch(val):
                out[key] = val
                continue
            clean_key = _redact_text(key)
            if clean_key != key:
                # A key carrying contact/path/secret-shaped content is dropped.
                continue
            out[clean_key] = _sanitize_value(val, depth + 1)
        return out
    return value


def _sanitize_evidence(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    out = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        clean = {}
        if isinstance(entry.get("title"), str):
            clean["title"] = _redact_text(entry["title"].strip())
        if entry.get("url") not in (None, ""):
            url = _sanitize_url(entry["url"])
            if url:
                clean["url"] = url
        if isinstance(entry.get("locator"), str) and entry["locator"].strip():
            clean["locator"] = _redact_text(entry["locator"].strip())
        out.append(clean)
    return out


def _strict_parse_json(text, column: str, item_id: str):
    if text is None:
        return None
    if not isinstance(text, str):
        raise ExportError("invalid_json", f"{column} 非字符串：{item_id}")

    def reject_constant(token):
        raise ValueError(f"non_finite_json_constant:{token}")

    def parse_float(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError("non_finite_json_number")
        return value

    def parse_int(token):
        digits = token.lstrip("+-")
        if len(digits) > MAX_INT_DIGITS:
            raise ValueError("json_integer_too_large")
        return int(token)

    try:
        obj = json.loads(
            text, parse_constant=reject_constant, parse_float=parse_float, parse_int=parse_int)
    except RecursionError as exc:
        raise ExportError("json_too_deep", f"{column} 嵌套过深：{item_id}") from exc
    except MemoryError as exc:
        raise ExportError("json_too_large", f"{column} 过大：{item_id}") from exc
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExportError("invalid_json", f"{column} JSON 无效或含非有限值：{item_id}") from exc
    _assert_finite_and_depth(obj, column, item_id, 0)
    return obj


def _assert_finite_and_depth(value, column: str, item_id: str, depth: int) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ExportError("json_too_deep", f"{column} 嵌套过深：{item_id}")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ExportError("non_finite_value", f"{column} 含非有限数值：{item_id}")
        return
    if isinstance(value, list):
        for v in value:
            _assert_finite_and_depth(v, column, item_id, depth + 1)
    elif isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ExportError("invalid_json", f"{column} 键类型无效：{item_id}")
            _assert_finite_and_depth(v, column, item_id, depth + 1)


def _compact_json_bytes(value, code: str, message: str) -> bytes:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (RecursionError, MemoryError) as exc:
        raise ExportError("json_too_large", message) from exc
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExportError(code, message) from exc
    return text.encode("utf-8")


def _check_expansion(value, raw_bytes: int, label: str, item_id: str) -> bytes:
    encoded = _compact_json_bytes(
        value, "invalid_json", f"{label} 输出无法序列化：{item_id}")
    if len(encoded) > MAX_ITEM_OUTPUT_BYTES:
        raise ExportError("item_too_large", f"{label} 候选过大：{item_id}")
    expansion_limit = max(MAX_JSON_EXPANSION_SLACK,
                          raw_bytes * MAX_JSON_EXPANSION_FACTOR)
    if len(encoded) > expansion_limit:
        raise ExportError("json_expansion_limit", f"{label} JSON 扩张超限：{item_id}")
    return encoded


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")')
    return {row[1] for row in rows}


def _require_schema(conn: sqlite3.Connection) -> None:
    for table, required in (
        ("contribution_items", REQUIRED_ITEM_TABLE_COLUMNS),
        ("contribution_decisions", REQUIRED_DECISION_TABLE_COLUMNS),
    ):
        cols = _table_columns(conn, table)
        if not cols:
            raise ExportError("missing_table", f"缺少数据表 {table}")
        missing = sorted(required - cols)
        if missing:
            raise ExportError("missing_column", f"{table} 缺少字段：{','.join(missing)}")


def _connect_readonly(source: Path) -> sqlite3.Connection:
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(source) + suffix).exists():
            raise ExportError("source_sidecar_present", "源 SQLite 必须为独立文件（存在 sidecar）")
    uri = source.as_uri() + "?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ExportError("source_unreadable", "无法只读打开源 SQLite") from exc
    conn.row_factory = sqlite3.Row
    try:
        if hasattr(conn, "setlimit"):
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_ITEM_INPUT_BYTES * 2)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error as exc:
        conn.close()
        raise ExportError("source_unreadable", "无法设置只读查询") from exc
    return conn


def _baseline_status(baseline) -> tuple[list[str], str | None]:
    holds: list[str] = []
    if not isinstance(baseline, dict) or not baseline:
        holds.append("missing_baseline")
        return holds, None
    anchor = None
    for key in ("baseHash", "baseRef"):
        value = baseline.get(key)
        if isinstance(value, str) and HEX64_RE.match(value):
            anchor = f"{key}:{value[:12]}…"
            break
    if anchor is None:
        holds.append("missing_baseline_digest")
    return holds, anchor


def _decision_check(item: dict, decisions: list[dict]) -> tuple[list[str], bool, int | None]:
    holds: list[str] = []
    if not decisions:
        holds.append("decision_missing")
        return holds, False, None
    latest = decisions[-1]
    expected_version = item["version"] - 1 if isinstance(item["version"], int) else None
    matches = (
        latest["decision"] == "approve"
        and latest["new_status"] == "approved"
        and latest["previous_status"] in ("pending", "advised")
        and latest["expected_version"] == expected_version
        and latest["actor_role"] == "admin"
        and latest["actor_self"] == 0
    )
    if not matches:
        holds.append("decision_mismatch")
    if any(d["decision"] in ("reject", "revert") for d in decisions):
        holds.append("disputed_history")
    if any(d["actor_role"] != "admin" or d["actor_self"] != 0 for d in decisions):
        holds.append("invalid_actor")
    return holds, matches, latest["id"]


def _length_expr(column: str) -> str:
    return f"COALESCE(length(CAST({column} AS BLOB)),0)"


def _prelimit_items(conn: sqlite3.Connection):
    total = conn.execute(
        "SELECT count(*) AS n FROM contribution_items WHERE status='approved'").fetchone()["n"]
    if total > MAX_ITEMS:
        raise ExportError("too_many_items", f"已批准条目超过 {MAX_ITEMS}")

    # Reject any oversized row in SQLite before selecting its content columns.
    predicates = " OR ".join(
        f"{_length_expr(col)} > ?" for col in ITEM_TEXT_COLUMNS)
    row_expr = " + ".join(_length_expr(col) for col in ITEM_TEXT_COLUMNS)
    params = [MAX_COLUMN_INPUT_BYTES] * len(ITEM_TEXT_COLUMNS) + [MAX_ITEM_INPUT_BYTES]
    oversized = conn.execute(
        f"SELECT 1 FROM contribution_items WHERE status='approved' AND "
        f"({predicates} OR ({row_expr}) > ?) LIMIT 1", params).fetchone()
    if oversized is not None:
        raise ExportError("input_row_too_large", "存在超过单行上限的已批准条目")

    lengths_sql = ", ".join(
        f"{_length_expr(col)} AS len_{i}" for i, col in enumerate(ITEM_TEXT_COLUMNS))
    meta = []
    cumulative_input = 0
    cursor = conn.execute(
        f"SELECT id, {lengths_sql} FROM contribution_items "
        "WHERE status='approved' ORDER BY created_at ASC, id ASC")
    for row in cursor:
        item_id = row["id"]
        if not isinstance(item_id, str) or not item_id or len(item_id) > 64:
            raise ExportError("invalid_item_id", "条目 ID 无效")
        lens = {col: int(row[f"len_{i}"]) for i, col in enumerate(ITEM_TEXT_COLUMNS)}
        row_bytes = sum(lens.values())
        if row_bytes > MAX_ITEM_INPUT_BYTES:
            raise ExportError("input_row_too_large", "存在超过单行上限的已批准条目")
        cumulative_input += row_bytes
        if cumulative_input > MAX_TOTAL_INPUT_BYTES:
            raise ExportError("input_total_too_large", "累计输入超过上限")
        meta.append((row["id"], lens))
    return meta, cumulative_input


def _prelimit_decisions(conn: sqlite3.Connection, item_id: str,
                        totals: dict) -> list[tuple]:
    stats = conn.execute(
        "SELECT count(*) AS n, COALESCE(SUM(length(CAST(reason AS BLOB))),0) AS rb, "
        "COALESCE(MAX(length(CAST(reason AS BLOB))),0) AS maxr "
        "FROM contribution_decisions WHERE item_id=?", (item_id,)).fetchone()
    count = int(stats["n"])
    if count > MAX_DECISIONS_PER_ITEM:
        raise ExportError("too_many_decisions", f"条目决策过多：{item_id}")
    if int(stats["maxr"]) > MAX_DECISION_REASON_BYTES:
        raise ExportError("decision_input_too_large", f"决策文本过大：{item_id}")
    reason_bytes = int(stats["rb"])
    if reason_bytes > MAX_DECISION_INPUT_BYTES:
        raise ExportError("decision_input_too_large", f"条目决策文本累计过大：{item_id}")
    totals["count"] += count
    totals["bytes"] += reason_bytes
    if totals["count"] > MAX_TOTAL_DECISIONS:
        raise ExportError("too_many_decisions", "累计决策数超过上限")
    if totals["bytes"] > MAX_TOTAL_DECISION_INPUT_BYTES:
        raise ExportError("decision_input_too_large", "累计决策文本超过上限")
    rows = []
    cursor = conn.execute(
        f"SELECT {', '.join(DECISION_COLUMNS)} FROM contribution_decisions "
        "WHERE item_id=? ORDER BY id ASC LIMIT ?", (item_id, MAX_DECISIONS_PER_ITEM + 1))
    for row in cursor:
        rows.append(dict(row))
        if len(rows) > MAX_DECISIONS_PER_ITEM:
            raise ExportError("too_many_decisions", f"条目决策过多：{item_id}")
    return rows


def _load_approved(source: Path):
    if not source.is_file():
        if source.is_symlink():
            raise ExportError("source_symlink", "拒绝符号链接源文件")
        raise ExportError("source_missing", "源 SQLite 不存在或不是文件")
    _reject_symlink_path(source, "source_symlink", "拒绝符号链接源文件", must_exist_parent=True)
    source_before = _sha256_file(source)
    source_bytes = source.stat().st_size
    conn = _connect_readonly(source)
    try:
        _require_schema(conn)
        meta, cumulative_input = _prelimit_items(conn)
        decisions_total = {"count": 0, "bytes": 0}
        items = []
        total_item_output = 0
        for item_id, raw_lengths in meta:
            # One content row at a time, after SQL length pre-limits.
            row = conn.execute(
                f"SELECT {', '.join(ITEM_COLUMNS)} FROM contribution_items "
                "WHERE id=? AND status='approved' LIMIT 1", (item_id,)).fetchone()
            if row is None:
                raise ExportError("source_changed", f"条目读取时状态变化：{item_id}")
            item = dict(row)
            if item["id"] != item_id:
                raise ExportError("source_changed", f"条目 ID 不一致：{item_id}")
            if item["kind"] not in VALID_KINDS:
                raise ExportError("invalid_kind", f"条目 kind 无效：{item_id}")
            if item["field"] not in VALID_FIELD_BY_KIND.get(item["kind"], set()):
                raise ExportError("invalid_field", f"条目 field 与 kind 不匹配：{item_id}")
            target_raw = raw_lengths["target_json"]
            new_raw = raw_lengths["new_value_json"]
            baseline_raw = raw_lengths["baseline_json"]
            evidence_raw = raw_lengths["evidence_json"]
            target = _strict_parse_json(item["target_json"], "target_json", item_id)
            if not isinstance(target, dict) or not target:
                raise ExportError("invalid_target", f"target_json 无效：{item_id}")
            new_value = _strict_parse_json(item["new_value_json"], "new_value_json", item_id)
            baseline = _strict_parse_json(item["baseline_json"], "baseline_json", item_id)
            evidence = _strict_parse_json(item["evidence_json"], "evidence_json", item_id)
            decisions = _prelimit_decisions(conn, item_id, decisions_total)
            if cumulative_input + decisions_total["bytes"] > MAX_TOTAL_INPUT_BYTES:
                raise ExportError("input_total_too_large", "累计输入超过上限")

            holds = []
            if not isinstance(item["version"], int) or item["version"] < 1:
                holds.append("invalid_version")
            if item["kind"] == "message":
                holds.append("non_mutation_kind")
            base_holds, baseline_anchor = _baseline_status(baseline)
            holds.extend(base_holds)
            dec_holds, matches, latest_decision_id = _decision_check(item, decisions)
            holds.extend(dec_holds)
            clean_evidence = _sanitize_evidence(evidence)
            if clean_evidence is None:
                holds.append("invalid_evidence")
                clean_evidence = []

            clean_target = _sanitize_value(target)
            clean_new_value = _sanitize_value(new_value)
            clean_baseline = _sanitize_value(baseline)
            _check_expansion(clean_target, target_raw, "target", item_id)
            _check_expansion(clean_new_value, new_raw, "new_value", item_id)
            _check_expansion(clean_baseline, baseline_raw, "baseline", item_id)
            _check_expansion(clean_evidence, evidence_raw, "evidence", item_id)

            clean_decisions = [{
                "id": d["id"],
                "decision": d["decision"],
                "expected_version": d["expected_version"],
                "previous_status": d["previous_status"],
                "new_status": d["new_status"],
                "actor_role": d["actor_role"],
                "actor_self": d["actor_self"],
                "reason": _redact_text(str(d["reason"] or "")),
                "created_at": d["created_at"],
            } for d in decisions]
            item_out = {
                "item_id": item_id,
                "kind": item["kind"],
                "origin": item["origin"],
                "target": clean_target,
                "field": item["field"],
                "new_value": clean_new_value,
                "reason": _redact_text(str(item["reason"] or "")),
                "evidence": clean_evidence,
                "baseline": clean_baseline,
                "baseline_anchor": baseline_anchor,
                "source_status": item["status"],
                "source_version": item["version"],
                "decision_matches_source_version": matches,
                "latest_decision_id": latest_decision_id,
                "decisions": clean_decisions,
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
                "holds": sorted(set(holds)),
                "requires_human_recheck": True,
                "publishable": False,
                "auto_apply": False,
            }
            encoded_item = _compact_json_bytes(
                item_out, "invalid_json", f"条目输出无法序列化：{item_id}")
            if len(encoded_item) > MAX_ITEM_OUTPUT_BYTES:
                raise ExportError("item_too_large", f"条目候选过大：{item_id}")
            total_item_output += len(encoded_item)
            if total_item_output > MAX_TOTAL_ITEM_OUTPUT_BYTES:
                raise ExportError("output_too_large", "候选条目累计输出超过上限")
            items.append(item_out)
        by_target = {}
        for index, item_out in enumerate(items):
            target = item_out["target"]
            key = json.dumps(
                [target.get("year"), target.get("level"), target.get("province"),
                 target.get("featureId")], ensure_ascii=False, allow_nan=False)
            by_target.setdefault(key, []).append(index)
        for indexes in by_target.values():
            if len(indexes) > 1:
                for index in indexes:
                    items[index]["holds"] = sorted(
                        set(items[index]["holds"]) | {"multiple_approved_items_for_target"})
    finally:
        conn.close()
    source_after = _sha256_file(source)
    if source_after != source_before:
        raise ExportError("source_changed", "导出期间源 SQLite 发生变化")
    return source_before, source_bytes, items, cumulative_input, decisions_total


def build_candidate(source: Path):
    source_sha, source_bytes, items, cumulative_input, decisions_total = _load_approved(source)
    hold_codes = sorted({code for item in items for code in item["holds"]})
    body = {
        "schema": SCHEMA,
        "schema_version": 1,
        "tool_version": TOOL_VERSION,
        "purpose": "OFFLINE_QA_HANDOFF_ONLY",
        "state": "PENDING_HUMAN_RECHECK",
        "warning": "仅供离线人工复核的候选文件；不可直接发布，不可自动应用；须另行核验并走正式发布流程。",
        "publishable": False,
        "auto_apply": False,
        "source": {
            "sqlite_sha256": source_sha,
            "sqlite_bytes": source_bytes,
            "contact_table_read": False,
            "sensitive_columns_omitted": [
                "subject_id", "legacy_intake_id", "idempotency_key", "dedupe_key",
                "content_hash",
            ],
            "redaction": ["email", "phone", "id_card", "absolute_path",
                          "url_query_fragment_userinfo", "auth_assignment",
                          "sensitive_keys_in_structured_fields"],
            "prelimits": {
                "approved_items_scanned": len(items),
                "cumulative_input_bytes": cumulative_input,
                "decisions_scanned": decisions_total["count"],
                "decision_text_bytes": decisions_total["bytes"],
            },
        },
        "summary": {
            "approved_items": len(items),
            "held_items": sum(1 for item in items if item["holds"]),
            "hold_codes": hold_codes,
        },
        "items": items,
    }
    canonical = _compact_json_bytes(
        body, "invalid_json", "候选内容无法序列化")
    payload_sha = _sha256_bytes(canonical)
    final = dict(body)
    final["integrity"] = {
        "algorithm": "sha256",
        "scope": "canonical-json-without-integrity",
        "payload_sha256": payload_sha,
    }
    output_text = json.dumps(final, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
    output = (output_text + "\n").encode("utf-8")
    if len(output) > MAX_OUTPUT_BYTES:
        raise ExportError("candidate_too_large", "候选文件超过大小上限")
    return final, output


def export_candidate(source: Path, out: Path) -> dict:
    source = Path(os.path.abspath(Path(source)))
    out = Path(os.path.abspath(Path(out)))
    if os.path.lexists(out):
        raise ExportError("output_exists", "输出文件已存在")
    parent = out.parent
    if not parent.is_dir():
        raise ExportError("output_parent_missing", "输出目录不存在")
    _reject_symlink_path(out, "output_symlink", "拒绝符号链接输出路径",
                         must_exist_parent=False)
    if os.path.abspath(source) == os.path.abspath(out):
        raise ExportError("source_equals_output", "输出不能覆盖源文件")
    candidate, output = build_candidate(source)
    written = False
    try:
        with out.open("xb") as stream:
            written = True
            stream.write(output)
            stream.flush()
            os.fsync(stream.fileno())
        # Read back and verify the new artifact before returning success.
        if out.is_symlink() or not out.is_file() or out.stat().st_size != len(output):
            raise ExportError("output_verify_failed", "候选文件写回校验失败")
        if _sha256_file(out) != _sha256_bytes(output):
            raise ExportError("output_verify_failed", "候选文件摘要校验失败")
    except FileExistsError as exc:
        raise ExportError("output_exists", "输出文件已存在") from exc
    except ExportError:
        if written:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    except BaseException as exc:
        if written:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(exc, OSError):
            raise ExportError("output_write_failed", "候选文件写入失败") from exc
        raise
    return {
        "status": "exported",
        "candidate_sha256": _sha256_bytes(output),
        "payload_sha256": candidate["integrity"]["payload_sha256"],
        "source_sqlite_sha256": candidate["source"]["sqlite_sha256"],
        "approved_items": candidate["summary"]["approved_items"],
        "held_items": candidate["summary"]["held_items"],
        "hold_codes": candidate["summary"]["hold_codes"],
        "publishable": False,
        "auto_apply": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Export approved unified contribution items into a new offline QA candidate file.")
    parser.add_argument("--source", required=True, help="explicit isolated read-only SQLite path")
    parser.add_argument("--out", required=True, help="new output JSON path (must not exist)")
    args = parser.parse_args(argv)
    try:
        summary = export_candidate(Path(args.source), Path(args.out))
    except ExportError as exc:
        print(json.dumps({"status": "error", "code": exc.code, "message": exc.message},
                         ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception:
        print(json.dumps({"status": "error", "code": "internal_error",
                          "message": "导出失败"}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
