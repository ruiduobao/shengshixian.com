#!/usr/bin/env python3
"""Fixed local entry for admin-approved per-feature publish jobs.

This is the local side of the D1 admin-publish-job contract
(``ctamap.admin-publish-job.v1``).  It never executes arbitrary text from a
proposal, D1, or browser: only explicit structured fields and the fixed
mainline CLI (check / plan / dry-run / publish) are used with argv arrays and
``shell=False``.

Stages (no daemon, state kept in --work-root/state/job.json):
  verify   validate task + sealed source + parent guard; edit a NEW derived
           copy under --work-root/derived; run mainline check/plan/dry-run.
  publish  only on the unique cloud workstation (or --fixture fake transport):
           run mainline publish with the stored dry-run plan digest.
  readback verify real dual-domain readback evidence (fixed current version +
           true target after-image); POST /api/admin/publish/readback with the
           short-lived job/version credential and verify server proof binds
           actual job/version/active/generation/search before marking published.

Boundaries:
  * sealed source root is read-only and hash-pinned; nothing is written there.
  * source GPKG/catalog edits happen only on copies under --work-root.
  * topology / parent-guard failures stop before plan/dry-run/publish.
  * publish is not marked published until readback content verification passes.
  * short-lived job/version project credential comes only from --credential-stdin
    or a protected --credential-file; never from argv values, commands, logs,
    receipts/state, browser sessions, or any long-lived service key; server task state and
    a single successful readback consume/rotate it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import ssl
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

try:
    from shapely.geometry import shape as shapely_shape
except ImportError as exc:  # pragma: no cover - same dependency as plan tool
    raise SystemExit("父属/父面校验需要 shapely>=2") from exc

JOB_SCHEMA = "ctamap.admin-publish-job.v1"
TASK_SCHEMA = "ctamap.approval-local-task.v1"
EXPORT_SCHEMA = "ctamap.approval-local-task-export.v1"
EXPORT_PROVENANCE_SCHEMA = "ctamap.approval-local-task-provenance.v1"
LOCAL_CONFIG_SCHEMA = "ctamap.approval-local-config.v1"
RECEIPT_SCHEMA = "ctamap.admin-publish-local-receipt.v1"
PARENT_INDEX_SCHEMA = "ctamap.parent-index.v1"
PARENT_GUARD_SCHEMA = "ctamap-parent-guard-result-v1"
READBACK_SCHEMA = "ctamap.native-feature-admin-readback.v1"

EXPORT_PATH = "/api/admin/publish/export"
READBACK_PATH = "/api/admin/publish/readback"
PROD_EXPORT_ORIGINS = ("https://shengshixian.com", "https://www.shengshixian.com")
CREDENTIAL_TOKEN_RE = re.compile(r"^ctap1_[A-Za-z0-9_-]{40,120}$")
MAX_CREDENTIAL_BYTES = 4096
EXPECTED_LOCAL_CONFIG_REQUIRED = (
    "job.idempotency_key",
    "base.root_index_sha256",
    "base.manifest_sha256",
    "base.parent_version",
    "base.feature_sha256",
    "source",
    "parent_guard",
)
EXPECTED_FIELD_CONTRACT = {
    "schema": "ctamap.approval-local-task-field-contract.v1",
    "name": {"old_value": "string <=120", "new_value": "string <=120"},
    "code": {"old_value": "string <=64", "new_value": "string <=64"},
    "geometry": {
        "old_value": None,
        "new_value": "Polygon/MultiPolygon GeoJSON JSON string",
        "before_image": "read-only from sealed source at base.feature_sha256 / base.baseline_ref; never in target.old_value",
    },
}

STATUS_PENDING = "approved_pending_publish"
STATUS_PUBLISHED = "published"
STATUS_FAILED = "failed"

STAGE_VERIFY = "verify"
STAGE_PUBLISH = "publish"
STAGE_READBACK = "readback"

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
SAFE_JOB_RE = re.compile(r"^publish:(?:web|topology):([1-9][0-9]{0,15})$")
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
ENDPOINT_RE = re.compile(r"^https://[A-Za-z0-9-]+\.r2\.cloudflarestorage\.com$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
BASELINE_FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
PARENT_LEVEL = {"county": "prefecture", "prefecture": "province"}
TOL_OVERLAP_MIN = 1e-8
TOL_AREA_REL = 1e-8
TOL_MIN_AREA = 1e-12
MAX_TASK_BYTES = 4 * 1024 * 1024
MAX_READBACK_BYTES = 4 * 1024 * 1024
MAX_LOCAL_CONFIG_BYTES = 1024 * 1024
EXPORT_FETCH_TIMEOUT_SECONDS = 30


class EntryError(Exception):
    def __init__(self, code, message, *, stage=None, exit_code=2, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.stage = stage
        self.exit_code = int(exit_code)
        self.detail = detail or {}


# ---------------------------------------------------------------------------
# Canonical JSON / hashing (matches producer ECMAScript number formatting)
# ---------------------------------------------------------------------------


def _js_number(value: float) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid number")
    if isinstance(value, int):
        return str(value)
    if math.isnan(value) or math.isinf(value):
        raise ValueError("non-finite number")
    if value == 0:
        return "0"
    negative = value < 0
    ax = -value if negative else value
    text = repr(ax)
    if "e" in text or "E" in text:
        mantissa, exponent_text = re.split(r"[eE]", text, maxsplit=1)
        exponent = int(exponent_text)
    else:
        mantissa, exponent = text, 0
    if "." in mantissa:
        int_part, frac_part = mantissa.split(".", 1)
    else:
        int_part, frac_part = mantissa, ""
    digits = (int_part + frac_part).lstrip("0")
    if not digits:
        return "0"
    base_exp = exponent - len(frac_part)
    stripped = digits.rstrip("0")
    base_exp += len(digits) - len(stripped)
    digits = stripped
    k = len(digits)
    n = k + base_exp
    if k <= n <= 21:
        out = digits + "0" * (n - k)
    elif 0 < n <= 21:
        out = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + digits
    else:
        head = digits[0] if k == 1 else digits[0] + "." + digits[1:]
        out = head + "e" + ("+" if n - 1 >= 0 else "-") + str(abs(n - 1))
    return "-" + out if negative else out


def _canonical_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def canonical_json(value) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return _js_number(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("JSON object keys must be strings")
        return "{" + ",".join(
            _canonical_string(key) + ":" + canonical_json(value[key])
            for key in sorted(value)
        ) + "}"
    raise ValueError(f"unsupported JSON value: {type(value).__name__}")


def canonical_bytes(value) -> bytes:
    return canonical_json(value).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def file_sha256(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def feature_sha256(feature: dict) -> str:
    return sha256_text(canonical_json(feature))


def parent_guard_after_sha256(changes) -> str:
    rows = []
    if isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict) and isinstance(change.get("id"), str) and change["id"]:
                rows.append({"id": change["id"], "after": change.get("after")})
    rows.sort(key=lambda item: item["id"])
    return sha256_text(canonical_json(rows))


def baseline_projection(feature: dict) -> dict:
    props = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
    projected = {}
    for field in BASELINE_FIELDS:
        if field in props and props[field] is not None:
            projected[field] = props[field]
        elif field in props:
            projected[field] = props[field]
    feature_id = props.get("featureId", feature.get("id", ""))
    return {"type": "Feature", "featureId": str(feature_id), "properties": projected}


def baseline_hash(feature: dict) -> str:
    projection = baseline_projection(feature)
    return sha256_text(canonical_json({**projection, "geometry": feature.get("geometry")}))


def identity_hash(feature: dict) -> str:
    return sha256_text(canonical_json(baseline_projection(feature)))


# ---------------------------------------------------------------------------
# Strict JSON / field helpers
# ---------------------------------------------------------------------------


def parse_json_bytes_strict(raw: bytes, *, max_bytes=MAX_TASK_BYTES):
    if len(raw) > max_bytes:
        raise EntryError("json_too_large", "JSON 超过大小上限")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EntryError("json_invalid", f"JSON 不是 UTF-8：{exc}") from exc

    def pairs_hook(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise EntryError("json_duplicate_key", f"JSON 存在重复字段：{key}")
            obj[key] = value
        return obj

    try:
        data = json.loads(text, object_pairs_hook=pairs_hook)
    except EntryError:
        raise
    except ValueError as exc:
        raise EntryError("json_invalid", f"JSON 无效：{exc}") from exc
    if not isinstance(data, dict):
        raise EntryError("json_invalid", "JSON 顶层必须为对象")
    return data


def load_json_strict(path: Path, *, max_bytes=MAX_TASK_BYTES):
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise EntryError("json_unreadable", f"无法读取 JSON：{exc}") from exc
    return parse_json_bytes_strict(raw, max_bytes=max_bytes), raw


def require_keys(obj, expected, label, *, optional=()):
    if not isinstance(obj, dict):
        raise EntryError("task_invalid", f"{label} 必须是对象")
    required = set(expected) - set(optional)
    keys = set(obj)
    if not required <= keys or keys - (set(expected) | set(optional)):
        raise EntryError(
            "task_invalid",
            f"{label} 字段不完整或包含不支持的字段：required={sorted(required)} extra={sorted(keys - set(expected))}",
        )


def require_str(value, label, *, min_len=1, max_len=512, pattern=None, allow_empty=False):
    if not isinstance(value, str):
        raise EntryError("task_invalid", f"{label} 必须是字符串")
    if len(value) < min_len or len(value) > max_len:
        raise EntryError("task_invalid", f"{label} 长度无效")
    if not allow_empty and not value:
        raise EntryError("task_invalid", f"{label} 不能为空")
    if CONTROL_RE.search(value):
        raise EntryError("task_invalid", f"{label} 包含控制字符")
    if pattern is not None and not pattern.fullmatch(value):
        raise EntryError("task_invalid", f"{label} 格式无效")
    return value


def require_sha(value, label, *, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise EntryError("task_invalid", f"{label} 必须是 64 位小写十六进制 SHA-256")
    return value


def require_int(value, label, *, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise EntryError("task_invalid", f"{label} 必须是整数")
    if minimum is not None and value < minimum:
        raise EntryError("task_invalid", f"{label} 小于下限")
    if maximum is not None and value > maximum:
        raise EntryError("task_invalid", f"{label} 超过上限")
    return value


def require_relative_name(value, label):
    value = require_str(value, label, min_len=1, max_len=256)
    p = Path(value)
    if p.is_absolute() or ".." in p.parts or value.startswith(("/", "\\")):
        raise EntryError("task_invalid", f"{label} 必须是源根内的相对路径")
    return value.replace("\\", "/")


def validate_geometry_value(value: str) -> dict:
    try:
        obj = json.loads(value, object_pairs_hook=_reject_duplicate_pairs)
    except EntryError:
        raise
    except ValueError as exc:
        raise EntryError("task_invalid", f"new_value 几何 JSON 无效：{exc}") from exc
    if not isinstance(obj, dict) or obj.get("type") not in ("Polygon", "MultiPolygon"):
        raise EntryError("task_invalid", "new_value 几何类型无效")
    if set(obj) - {"type", "coordinates"} or "coordinates" not in obj:
        raise EntryError("task_invalid", "new_value 几何字段无效")
    polygons = [obj["coordinates"]] if obj["type"] == "Polygon" else obj["coordinates"]
    if not isinstance(polygons, list) or not polygons:
        raise EntryError("task_invalid", "new_value 几何坐标无效")
    count = 0
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise EntryError("task_invalid", "new_value 几何环无效")
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4:
                raise EntryError("task_invalid", "new_value 几何环无效")
            for point in ring:
                if (not isinstance(point, list) or len(point) not in (2, 3)
                        or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in point)):
                    raise EntryError("task_invalid", "new_value 几何坐标无效")
                if abs(point[0]) > 180 or abs(point[1]) > 90:
                    raise EntryError("task_invalid", "new_value 几何坐标越界")
                count += 1
                if count > 100000:
                    raise EntryError("task_invalid", "new_value 几何点数超限")
            if ring[0][0] != ring[-1][0] or ring[0][1] != ring[-1][1]:
                raise EntryError("task_invalid", "new_value 几何环未闭合")
    return obj


def _reject_duplicate_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise EntryError("json_duplicate_key", f"JSON 存在重复字段：{key}")
        obj[key] = value
    return obj


# ---------------------------------------------------------------------------
# Task validation / idempotency identity
# ---------------------------------------------------------------------------


TOP_FIELDS = (
    "schema", "kind", "job", "review", "scope", "feature_ids",
    "targets", "base", "source", "parent_guard", "export_digest_sha256",
    "user_data", "scope_lock",
)
JOB_FIELDS = ("job_id", "proposal_id", "version", "review_id", "idempotency_key", "command_text")
REVIEW_FIELDS = ("proposal_version", "decision", "approved_by", "approved_at")
SCOPE_FIELDS = ("year", "level", "province", "scope_key")
TARGET_FIELDS = ("feature_id", "field", "old_value", "new_value")
BASE_FIELDS = (
    "version", "root_index_sha256", "manifest_sha256", "parent_version",
    "root_version", "active_version", "feature_sha256", "baseline_ref", "identity_ref",
)
SOURCE_FIELDS = ("sealed", "root", "base_gpkg", "catalog", "files", "parent_version_file")
PARENT_GUARD_FIELDS = (
    "required", "year", "expected_base_version", "parent_index_id",
    "source_kind", "expected_parent_source_sha256", "expected_after_sha256",
)
TRUSTED_PARENT_INDEX_SCHEMA = "ctamap-trusted-parent-index-v1"
USER_DATA_FIELDS = ("reason", "source")


def compute_idempotency_key(task: dict) -> str:
    core = json.loads(json.dumps(task, ensure_ascii=False))
    if isinstance(core.get("job"), dict):
        core["job"].pop("idempotency_key", None)
    return sha256_text(canonical_json(core))


def task_feature_ids(task: dict):
    """Trusted export order for targets (single-target legacy callers supported)."""
    ids = task.get("feature_ids") if isinstance(task, dict) else None
    if isinstance(ids, list) and ids:
        return [str(fid) for fid in ids]
    targets = task.get("targets") if isinstance(task, dict) else None
    if isinstance(targets, list) and targets and isinstance(targets[0], dict):
        return [str(t.get("feature_id")) for t in targets]
    if isinstance(task, dict) and isinstance(task.get("feature_id"), str) and task["feature_id"]:
        return [task["feature_id"]]
    raise EntryError("task_invalid", "task 缺少 feature_ids")


def task_targets(task: dict):
    targets = task.get("targets") if isinstance(task, dict) else None
    if isinstance(targets, list) and targets:
        return targets
    if isinstance(task, dict) and isinstance(task.get("target"), dict):
        return [task["target"]]
    raise EntryError("task_invalid", "task 缺少 targets")


def aggregate_ref_sha(entries, key: str) -> str:
    """Backend aggregate baseline/identity ref for a multi-target batch:
    sha256(canonicalJson([{feature_id, <key>}, ...])) in trusted target order."""
    rows = [{"feature_id": entry["feature_id"], key: entry[key]} for entry in entries]
    return sha256_text(canonical_json(rows))


def sorted_id_value_sha(by_id: dict, value_key: str) -> str:
    """Backend multi-target canonicalStable(rows sorted by feature_id) digest."""
    rows = [
        {"feature_id": fid, value_key: by_id[fid]}
        for fid in sorted(by_id)
    ]
    return sha256_text(canonical_json(rows))


def feature_set_sha256(feature_sha_by_id: dict) -> str:
    """Backend multi-target featureHash aggregation (sorted by id)."""
    return sorted_id_value_sha(feature_sha_by_id, "feature_sha256")


def local_feature_pin_sha256(entries) -> str:
    rows = [
        {"feature_id": entry["feature_id"], "feature_sha256": entry["feature_sha256"]}
        for entry in entries
    ]
    return sha256_text(canonical_json(rows))


def validate_targets_list(raw_feature_ids, raw_targets, *, label="task", legacy_single=True):
    """Validate trusted export order, uniqueness, and per-field target shape.
    Returns (ids, targets) preserving the exact trusted order."""
    if not isinstance(raw_feature_ids, list) or not raw_feature_ids:
        raise EntryError("task_invalid", f"{label}.feature_ids 必须是非空数组")
    if not isinstance(raw_targets, list) or len(raw_targets) != len(raw_feature_ids):
        raise EntryError("task_invalid", f"{label}.targets 长度必须等于 feature_ids")
    ids = []
    seen = set()
    for index, raw_id in enumerate(raw_feature_ids):
        fid = require_str(raw_id, f"{label}.feature_ids[{index}]", max_len=64, pattern=SAFE_ID_RE)
        if fid in seen:
            raise EntryError("target_duplicate", f"{label}.feature_ids 含重复目标：{fid}")
        seen.add(fid)
        ids.append(fid)
    multi = len(ids) > 1
    targets = []
    for index, (fid, target) in enumerate(zip(ids, raw_targets)):
        require_keys(target, TARGET_FIELDS, f"{label}.targets[{index}]")
        if target["feature_id"] != fid:
            raise EntryError("target_order_mismatch",
                             f"{label}.targets[{index}].feature_id 与可信 feature_ids 顺序不一致")
        field = target["field"]
        if field not in ("name", "code", "geometry"):
            if field == "note":
                raise EntryError("unsupported_field", "note 不在 native-features 公开 8 字段，拒绝发布")
            raise EntryError("task_invalid", f"{label}.targets[{index}].field 无效")
        if multi and field != "geometry":
            raise EntryError("target_batch_invalid", "多目标拓扑批次仅允许 geometry 目标")
        if field == "geometry":
            if target["old_value"] is not None:
                raise EntryError("geometry_old_value_not_null",
                                 "geometry 目标 old_value 必须为 null（前像只来自封存源）")
            new_value = require_str(target["new_value"], f"{label}.targets[{index}].new_value", max_len=2_000_000)
            if len(new_value.encode("utf-8")) > 2_000_000:
                raise EntryError("task_invalid", "geometry new_value 过大")
            validate_geometry_value(new_value)
            old_value = None
        elif field == "name":
            old_value = require_str(target["old_value"], f"{label}.targets[{index}].old_value", max_len=120)
            new_value = require_str(target["new_value"], f"{label}.targets[{index}].new_value", max_len=120)
            if old_value == new_value:
                raise EntryError("task_invalid", "name 前后未变化")
        else:
            old_value = require_str(target["old_value"], f"{label}.targets[{index}].old_value", max_len=64,
                                    pattern=re.compile(r"^[A-Za-z0-9_-]+$"))
            new_value = require_str(target["new_value"], f"{label}.targets[{index}].new_value", max_len=64,
                                    pattern=re.compile(r"^[A-Za-z0-9_-]+$"))
            if old_value == new_value:
                raise EntryError("task_invalid", "code 前后未变化")
        targets.append({
            "feature_id": fid,
            "field": field,
            "old_value": old_value,
            "new_value": new_value,
        })
    return ids, targets


def validate_task(raw: dict) -> dict:
    require_keys(raw, TOP_FIELDS, "task", optional=("user_data", "scope_lock"))
    if raw.get("schema") != TASK_SCHEMA:
        raise EntryError("task_invalid", "task.schema 不支持")
    if raw.get("kind") != JOB_SCHEMA:
        raise EntryError("task_invalid", "task.kind 必须为 ctamap.admin-publish-job.v1")
    require_sha(raw.get("export_digest_sha256"), "task.export_digest_sha256")

    job = raw.get("job")
    require_keys(job, JOB_FIELDS, "task.job")
    match = SAFE_JOB_RE.fullmatch(require_str(job["job_id"], "job.job_id", max_len=128))
    if not match:
        raise EntryError("task_invalid", "job.job_id 格式无效")
    proposal_id = require_int(job["proposal_id"], "job.proposal_id", minimum=1, maximum=2**53 - 1)
    if str(proposal_id) != match.group(1):
        raise EntryError("task_invalid", "job.proposal_id 与 job_id 不一致")
    version = require_int(job["version"], "job.version", minimum=1, maximum=2**53 - 1)
    review_id = require_str(job["review_id"], "job.review_id", max_len=128, pattern=SAFE_TOKEN_RE)
    if review_id != job["job_id"]:
        raise EntryError("task_invalid", "job.review_id 必须等于 job_id（517 approval 行以 job_id 为键）")
    require_sha(job["idempotency_key"], "job.idempotency_key")
    expected_command = (
        f"ctamap-admin-publish --schema {JOB_SCHEMA} --job {job['job_id']} "
        f"--proposal {proposal_id} --version {version}"
    )
    if job["command_text"] != expected_command:
        raise EntryError("task_invalid", "job.command_text 与 517 固定命令模板不一致")

    review = raw.get("review")
    require_keys(review, REVIEW_FIELDS, "task.review")
    proposal_version = require_int(review["proposal_version"], "review.proposal_version", minimum=0)
    if version < proposal_version + 1:
        raise EntryError("task_invalid", "job.version 必须不小于 review.proposal_version + 1")
    if review["decision"] != "approved":
        raise EntryError("task_invalid", "review.decision 必须为 approved")
    require_str(review["approved_by"], "review.approved_by", max_len=512)
    approved_at = require_str(review["approved_at"], "review.approved_at", max_len=64)
    if not re.fullmatch(r"[0-9A-Za-z:._+\-]{4,64}", approved_at):
        raise EntryError("task_invalid", "review.approved_at 格式无效")

    scope = raw.get("scope")
    require_keys(scope, SCOPE_FIELDS, "task.scope")
    year = require_int(scope["year"], "scope.year", minimum=1949, maximum=2026)
    level = require_str(scope["level"], "scope.level", max_len=16)
    if level not in ("province", "prefecture", "county"):
        raise EntryError("task_invalid", "scope.level 无效")
    province = require_str(scope["province"], "scope.province", max_len=6, pattern=re.compile(r"^[0-9]{6}$"))
    if scope["scope_key"] != f"{year}/{level}":
        raise EntryError("task_invalid", "scope.scope_key 与 year/level 不一致")

    feature_ids, targets = validate_targets_list(raw.get("feature_ids"), raw.get("targets"), label="task")
    feature_id = feature_ids[0]
    target = targets[0]
    multi_target = len(feature_ids) > 1

    base = raw.get("base")
    base_required = list(BASE_FIELDS) + (["features"] if multi_target else [])
    require_keys(base, base_required, "task.base")
    require_sha(base["version"], "base.version")
    require_sha(base["root_index_sha256"], "base.root_index_sha256")
    require_sha(base["manifest_sha256"], "base.manifest_sha256")
    require_sha(base["parent_version"], "base.parent_version", nullable=True)
    require_sha(base["root_version"], "base.root_version", nullable=True)
    require_sha(base["active_version"], "base.active_version", nullable=True)
    require_sha(base["feature_sha256"], "base.feature_sha256")
    require_sha(base["baseline_ref"], "base.baseline_ref")
    require_sha(base["identity_ref"], "base.identity_ref")
    if multi_target:
        raw_base_features = base.get("features")
        if not isinstance(raw_base_features, list) or len(raw_base_features) != len(feature_ids):
            raise EntryError("task_invalid", "多目标 task.base.features 长度必须等于 feature_ids")
        base_features = []
        for index, (fid, entry) in enumerate(zip(feature_ids, raw_base_features)):
            require_keys(entry, BASE_FEATURE_FIELDS, f"task.base.features[{index}]")
            if entry["feature_id"] != fid:
                raise EntryError("base_features_order_mismatch",
                                 "task.base.features 必须按可信 feature_ids 顺序逐目标列出")
            require_sha(entry["baseline_ref"], f"task.base.features[{index}].baseline_ref")
            require_sha(entry["identity_ref"], f"task.base.features[{index}].identity_ref")
            base_features.append({
                "feature_id": fid,
                "baseline_ref": entry["baseline_ref"],
                "identity_ref": entry["identity_ref"],
            })
        if aggregate_ref_sha(base_features, "baseline_ref") != base["baseline_ref"]:
            raise EntryError("task_invalid", "多目标 task.base.baseline_ref 必须为逐目标聚合值")
        if aggregate_ref_sha(base_features, "identity_ref") != base["identity_ref"]:
            raise EntryError("task_invalid", "多目标 task.base.identity_ref 必须为逐目标聚合值")
    else:
        base_features = [{
            "feature_id": feature_id,
            "baseline_ref": base["baseline_ref"],
            "identity_ref": base["identity_ref"],
        }]

    source = raw.get("source")
    require_keys(source, SOURCE_FIELDS, "task.source")
    if source["sealed"] is not True:
        raise EntryError("task_invalid", "source.sealed 必须为 true")
    root_raw = require_str(source["root"], "source.root", max_len=1024)
    if not Path(root_raw).is_absolute():
        raise EntryError("task_invalid", "source.root 必须为绝对路径")
    base_gpkg = require_relative_name(source["base_gpkg"], "source.base_gpkg")
    catalog = require_relative_name(source["catalog"], "source.catalog")
    files = source["files"]
    if not isinstance(files, dict) or not files:
        raise EntryError("task_invalid", "source.files 必须为非空对象")
    for name, digest in files.items():
        require_relative_name(name, "source.files key")
        require_sha(digest, f"source.files[{name}]")
    if base_gpkg not in files or catalog not in files:
        raise EntryError("task_invalid", "source.files 必须列出 base_gpkg 与 catalog")
    parent_version_file = source.get("parent_version_file")
    if base["parent_version"] is not None:
        if parent_version_file is None:
            raise EntryError("task_invalid", "非空 base.parent_version 需要 source.parent_version_file")
        parent_version_file = require_relative_name(parent_version_file, "source.parent_version_file")
        if parent_version_file not in files:
            raise EntryError("task_invalid", "source.files 必须列出 parent_version_file")
    elif parent_version_file is not None:
        raise EntryError("task_invalid", "base.parent_version 为空时不应提供 source.parent_version_file")

    parent_guard = raw.get("parent_guard")
    require_keys(parent_guard, PARENT_GUARD_FIELDS, "task.parent_guard")
    if parent_guard["required"] is not True:
        raise EntryError("task_invalid", "parent_guard.required 必须为 true（缺父属证据拒绝发布）")
    guard_year = require_int(parent_guard["year"], "parent_guard.year", minimum=1949, maximum=2026)
    if guard_year != year:
        raise EntryError("task_invalid", "parent_guard.year 必须等于 scope.year（同年绑定）")
    require_sha(parent_guard["expected_base_version"], "parent_guard.expected_base_version")
    if parent_guard["expected_base_version"] != base["version"]:
        raise EntryError("task_invalid", "parent_guard.expected_base_version 必须等于 base.version")
    require_str(parent_guard["parent_index_id"], "parent_guard.parent_index_id", max_len=128, pattern=SAFE_TOKEN_RE)
    require_str(parent_guard["source_kind"], "parent_guard.source_kind", max_len=128)
    require_sha(parent_guard["expected_parent_source_sha256"], "parent_guard.expected_parent_source_sha256")
    require_sha(parent_guard["expected_after_sha256"], "parent_guard.expected_after_sha256")

    user_data = raw.get("user_data")
    if user_data is not None:
        require_keys(user_data, USER_DATA_FIELDS, "task.user_data")
        require_str(user_data["reason"], "user_data.reason", min_len=0, max_len=1000, allow_empty=True)
        require_str(user_data["source"], "user_data.source", min_len=0, max_len=400, allow_empty=True)
    # Scope lock is an optional explicit 64-hex existing mainline flag.
    scope_lock = raw.get("scope_lock")
    if scope_lock is not None:
        require_sha(scope_lock, "scope_lock")

    derived_key = compute_idempotency_key(raw)
    if derived_key != job["idempotency_key"]:
        raise EntryError("idempotency_key_mismatch", "job.idempotency_key 与结构化任务内容不一致")
    return {
        "raw": raw,
        "job": job,
        "review": review,
        "scope": scope,
        "feature_id": feature_id,
        "feature_ids": feature_ids,
        "target": target,
        "targets": targets,
        "base": base,
        "base_features": base_features,
        "source": source,
        "parent_guard": parent_guard,
        "user_data": user_data,
        "scope_lock": scope_lock,
        "idempotency_key": derived_key,
        "parent_version_file": parent_version_file,
    }


# ---------------------------------------------------------------------------
# Owner-only trusted approval export (517 contract) + local config binding
# ---------------------------------------------------------------------------

EXPORT_TOP_FIELDS = (
    "schema", "job", "review", "scope", "feature_ids", "targets", "base",
    "user_data", "field_contract", "geometry_before", "topology_base_hash",
    "export_digest_sha256", "provenance", "local_config_required",
)
EXPORT_JOB_FIELDS = (
    "schema", "job_id", "proposal_id", "proposal_kind", "version", "review_id",
    "command_text", "local_command_text", "status",
)
EXPORT_REVIEW_FIELDS = ("proposal_version", "decision", "approved_by", "approved_at")
EXPORT_SCOPE_FIELDS = ("year", "level", "province", "scope_key")
EXPORT_TARGET_FIELDS = ("feature_id", "field", "old_value", "new_value")
EXPORT_BASE_FIELDS = (
    "version", "root_version", "active_version", "baseline_ref", "identity_ref",
    "source", "precision",
)
EXPORT_USER_DATA_FIELDS = ("reason", "source")
EXPORT_PROVENANCE_FIELDS = (
    "schema", "source", "origin", "auth", "job_id", "job_version",
    "proposal_version", "approved_by", "approved_at", "export_digest_sha256",
    "credential_id", "credential_expires_at",
)
EXPORT_PROVENANCE_IDENTITY_FIELDS = (
    "schema", "source", "origin", "auth", "job_id", "job_version",
    "proposal_version", "approved_by", "approved_at", "export_digest_sha256",
)

GEOMETRY_BEFORE_FIELDS = ("feature_id", "source", "geometry_sha256")
GEOMETRY_BEFORE_BATCH_FIELDS = ("source", "features")
GEOMETRY_BEFORE_BATCH_ENTRY_FIELDS = ("feature_id", "geometry_sha256")
BASE_FEATURE_FIELDS = ("feature_id", "baseline_ref", "identity_ref")
BASE_FEATURE_PIN_FIELDS = ("feature_id", "feature_sha256")
LOCAL_CONFIG_FIELDS = ("schema", "job_id", "job_version", "export_digest_sha256", "base", "source", "parent_guard")
LOCAL_CONFIG_HISTORY_FIELDS = ("source_root", "source_manifest", "source_manifest_sha256", "version")
LOCAL_CONFIG_BASE_FIELDS = ("root_index_sha256", "manifest_sha256", "parent_version", "feature_sha256")
LOCAL_CONFIG_SOURCE_FIELDS = ("sealed", "root", "base_gpkg", "catalog", "parent_version_file", "files")
LOCAL_CONFIG_PARENT_GUARD_FIELDS = (
    "required", "year", "expected_base_version", "parent_index_id",
    "source_kind", "expected_parent_source_sha256", "expected_after_sha256",
)


def validate_export_origin(origin) -> str:
    if not isinstance(origin, str) or origin not in PROD_EXPORT_ORIGINS:
        raise EntryError("export_origin_invalid", "export-origin 必须为固定生产 HTTPS 同源")
    return origin


def d1_export_item_id(job_id: str, proposal_id: int) -> str:
    if job_id.startswith("publish:topology:"):
        return f"topology:{proposal_id}"
    return str(proposal_id)


def build_export_url(origin: str, item_id: str, version: int) -> str:
    validate_export_origin(origin)
    if not isinstance(item_id, str) or not re.fullmatch(r"(?:topology:)?[1-9][0-9]{0,15}", item_id):
        raise EntryError("export_params_invalid", "export id 参数无效")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise EntryError("export_params_invalid", "export version 参数无效")
    query = urllib.parse.urlencode([("id", item_id), ("version", str(version))], quote_via=urllib.parse.quote)
    return f"{origin}{EXPORT_PATH}?{query}"


def build_readback_url(origin: str) -> str:
    validate_export_origin(origin)
    return f"{origin}{READBACK_PATH}"


def fixed_local_command_texts(job_id: str, proposal_id: int, version: int):
    base = (
        f'python -I -B "$CTAMAP_REPO_CHECKOUT/web-next/tools/ctamap_admin_publish.py" '
        f"--schema {JOB_SCHEMA} --job {job_id} --proposal {proposal_id} --version {version}"
    )
    tail = (
        ' --work-root "$CTAMAP_APPROVAL_WORK_ROOT" --repo "$CTAMAP_REPO_CHECKOUT"'
        ' --bucket "$CTAMAP_R2_BUCKET" --endpoint-url "$CTAMAP_R2_ENDPOINT"'
        ' --aws-cli-json "$CTAMAP_R2_AWS_CLI_JSON" --stage verify'
    )
    credential_form = (
        base
        + ' --export-origin "$CTAMAP_ADMIN_PUBLISH_ORIGIN"'
        + ' --credential-stdin'
        + ' --local-config "$CTAMAP_APPROVAL_LOCAL_CONFIG"'
        + tail
    )
    return {credential_form}

def canonical_export_core(export: dict) -> dict:
    job = export["job"]
    review = export["review"]
    scope = export["scope"]
    base = export["base"]
    user_data = export["user_data"]
    base_core = {key: base[key] for key in EXPORT_BASE_FIELDS}
    if "features" in base:
        base_core["features"] = [
            {key: entry[key] for key in BASE_FEATURE_FIELDS}
            for entry in base["features"]
        ]
    return {
        "job": {key: job[key] for key in EXPORT_JOB_FIELDS},
        "review": {key: review[key] for key in EXPORT_REVIEW_FIELDS},
        "scope": {key: scope[key] for key in EXPORT_SCOPE_FIELDS},
        "feature_ids": export["feature_ids"],
        "targets": [
            {key: target[key] for key in EXPORT_TARGET_FIELDS}
            for target in export["targets"]
        ],
        "base": base_core,
        "user_data": {key: user_data[key] for key in EXPORT_USER_DATA_FIELDS},
        "field_contract": export["field_contract"],
    }


def validate_export_document(raw: dict, *, expected_origin: str, expected_job_id: str,
                             expected_proposal_id: int, expected_version: int,
                             credential_token: str) -> dict:
    require_keys(raw, EXPORT_TOP_FIELDS, "export")
    if raw.get("schema") != EXPORT_SCHEMA:
        raise EntryError("export_schema_invalid", "export.schema 不支持")
    multi_raw = isinstance(raw.get("feature_ids"), list) and len(raw.get("feature_ids")) > 1
    for key, fields, label in (
        ("job", EXPORT_JOB_FIELDS, "export.job"),
        ("review", EXPORT_REVIEW_FIELDS, "export.review"),
        ("scope", EXPORT_SCOPE_FIELDS, "export.scope"),
        ("user_data", EXPORT_USER_DATA_FIELDS, "export.user_data"),
        ("provenance", EXPORT_PROVENANCE_FIELDS, "export.provenance"),
    ):
        require_keys(raw[key], fields, label)
    require_keys(raw["base"], list(EXPORT_BASE_FIELDS) + (["features"] if multi_raw else []), "export.base")

    # Recompute the server canonical immutable-core digest before trusting any field.
    computed_digest = sha256_text(canonical_json(canonical_export_core(raw)))
    if not isinstance(raw["export_digest_sha256"], str) or not SHA_RE.fullmatch(raw["export_digest_sha256"]):
        raise EntryError("export_invalid", "export.export_digest_sha256 格式无效")
    if computed_digest != raw["export_digest_sha256"]:
        raise EntryError("export_digest_mismatch", "export 摘要与结构化字段重算不一致")

    job = raw["job"]
    if job["schema"] != JOB_SCHEMA:
        raise EntryError("export_invalid", "export.job.schema 不支持")
    match = SAFE_JOB_RE.fullmatch(require_str(job["job_id"], "export.job.job_id", max_len=128))
    if not match:
        raise EntryError("export_invalid", "export.job.job_id 格式无效")
    proposal_id = require_int(job["proposal_id"], "export.job.proposal_id", minimum=1, maximum=2**53 - 1)
    if str(proposal_id) != match.group(1):
        raise EntryError("export_invalid", "export.job.proposal_id 与 job_id 不一致")
    version = require_int(job["version"], "export.job.version", minimum=1, maximum=2**53 - 1)
    if job["job_id"] != expected_job_id or proposal_id != expected_proposal_id:
        raise EntryError("export_job_mismatch", "export job/proposal 与命令固定参数不一致")
    if version != expected_version:
        raise EntryError("export_version_mismatch", "export job.version 与命令 --version 不一致")
    proposal_kind = job["proposal_kind"]
    if proposal_kind not in ("web_proposal", "topology_proposal"):
        raise EntryError("export_invalid", "export.job.proposal_kind 无效")
    if (proposal_kind == "web_proposal") != job["job_id"].startswith("publish:web:"):
        raise EntryError("export_invalid", "export.job.proposal_kind 与 job_id 不一致")
    if job["review_id"] != job["job_id"]:
        raise EntryError("export_invalid", "export.job.review_id 必须等于 job_id")
    expected_command = (
        f"ctamap-admin-publish --schema {JOB_SCHEMA} --job {job['job_id']} "
        f"--proposal {proposal_id} --version {version}"
    )
    if job["command_text"] != expected_command:
        raise EntryError("export_invalid", "export.job.command_text 与固定模板不一致")
    require_str(job["local_command_text"], "export.job.local_command_text", max_len=2048)
    if job["local_command_text"] not in fixed_local_command_texts(job["job_id"], proposal_id, version):
        raise EntryError("export_invalid", "export.job.local_command_text 不是固定本机命令模板")
    if job["status"] != STATUS_PENDING:
        raise EntryError("export_invalid", "export.job.status 必须为 approved_pending_publish")

    review = raw["review"]
    proposal_version = require_int(review["proposal_version"], "export.review.proposal_version", minimum=0)
    if version < proposal_version + 1:
        raise EntryError("export_invalid", "export.job.version 必须不小于 review.proposal_version + 1")
    if review["decision"] != "approved":
        raise EntryError("export_invalid", "export.review.decision 必须为 approved")
    require_str(review["approved_by"], "export.review.approved_by", max_len=512)
    approved_at = require_str(review["approved_at"], "export.review.approved_at", max_len=64)
    if not re.fullmatch(r"[0-9A-Za-z:._+\-]{4,64}", approved_at):
        raise EntryError("export_invalid", "export.review.approved_at 格式无效")

    scope = raw["scope"]
    year = require_int(scope["year"], "export.scope.year", minimum=1949, maximum=2026)
    level = require_str(scope["level"], "export.scope.level", max_len=16)
    if level not in ("province", "prefecture", "county"):
        raise EntryError("export_invalid", "export.scope.level 无效")
    require_str(scope["province"], "export.scope.province", max_len=6, pattern=re.compile(r"^[0-9]{6}$"))
    if scope["scope_key"] != f"{year}/{level}":
        raise EntryError("export_invalid", "export.scope.scope_key 与 year/level 不一致")

    try:
        feature_ids, targets = validate_targets_list(raw["feature_ids"], raw["targets"], label="export")
    except EntryError as exc:
        code = "export_invalid" if exc.code == "task_invalid" else exc.code
        raise EntryError(code, exc.message) from exc
    feature_id = feature_ids[0]
    target = targets[0]
    multi_target = len(feature_ids) > 1
    if multi_target and proposal_kind != "topology_proposal":
        raise EntryError("export_invalid", "多目标批次仅支持 topology_proposal（同一 scope 相邻拓扑批次）")

    base = raw["base"]
    for key in ("version", "root_version", "active_version", "baseline_ref", "identity_ref"):
        require_sha(base[key], f"export.base.{key}")
    if base["version"] != base["root_version"]:
        raise EntryError("export_invalid", "export.base.version/root_version 不一致")
    if base["source"] != "native" or base["precision"] != "native":
        raise EntryError("unsupported_base_source", "本地发布仅支持 native/native 基线来源")
    if multi_target:
        raw_base_features = base.get("features")
        if not isinstance(raw_base_features, list) or len(raw_base_features) != len(feature_ids):
            raise EntryError("export_invalid", "多目标 export.base.features 数量与目标不一致")
        base_features = []
        for index, (fid, entry) in enumerate(zip(feature_ids, raw_base_features)):
            require_keys(entry, BASE_FEATURE_FIELDS, f"export.base.features[{index}]")
            if entry["feature_id"] != fid:
                raise EntryError("base_features_order_mismatch",
                                 "export.base.features 必须按可信 feature_ids 顺序逐目标列出")
            require_sha(entry["baseline_ref"], f"export.base.features[{index}].baseline_ref")
            require_sha(entry["identity_ref"], f"export.base.features[{index}].identity_ref")
            base_features.append({
                "feature_id": fid,
                "baseline_ref": entry["baseline_ref"],
                "identity_ref": entry["identity_ref"],
            })
    else:
        base_features = [{
            "feature_id": feature_id,
            "baseline_ref": base["baseline_ref"],
            "identity_ref": base["identity_ref"],
        }]
    user_data = raw["user_data"]
    require_str(user_data["reason"], "export.user_data.reason", min_len=0, max_len=1000, allow_empty=True)
    require_str(user_data["source"], "export.user_data.source", min_len=0, max_len=400, allow_empty=True)

    field_contract = raw["field_contract"]
    if not isinstance(field_contract, dict) or field_contract.get("schema") != EXPECTED_FIELD_CONTRACT["schema"]:
        raise EntryError("export_invalid", "export.field_contract.schema 无效")
    if not isinstance(field_contract.get("geometry"), dict) or field_contract["geometry"].get("old_value") is not None:
        raise EntryError("geometry_old_value_not_null", "field_contract.geometry.old_value 必须为 null")
    if field_contract != EXPECTED_FIELD_CONTRACT:
        raise EntryError("export_invalid", "export.field_contract 不是固定合同")

    geometry_before = raw["geometry_before"]
    geometry_before_map = {}
    if multi_target:
        if not isinstance(geometry_before, dict) or set(geometry_before) != set(GEOMETRY_BEFORE_BATCH_FIELDS):
            raise EntryError("export_invalid", "多目标 export.geometry_before 必须为批次逐目标前像对象")
        if geometry_before["source"] != "sealed_source_before_image":
            raise EntryError("export_invalid", "export.geometry_before.source 无效")
        before_features = geometry_before["features"]
        if not isinstance(before_features, list) or len(before_features) != len(feature_ids):
            raise EntryError("export_invalid", "多目标 export.geometry_before.features 数量与目标不一致")
        seen_before = set()
        for index, (fid, entry) in enumerate(zip(feature_ids, before_features)):
            require_keys(entry, GEOMETRY_BEFORE_BATCH_ENTRY_FIELDS, f"export.geometry_before.features[{index}]")
            if entry["feature_id"] != fid:
                raise EntryError("geometry_before_order_mismatch",
                                 "export.geometry_before.features 必须按可信 feature_ids 顺序逐目标列出（前像不得异位）")
            if fid in seen_before:
                raise EntryError("target_duplicate", "export.geometry_before.features 含重复目标")
            seen_before.add(fid)
            require_sha(entry["geometry_sha256"], f"export.geometry_before.features[{index}].geometry_sha256")
            geometry_before_map[fid] = entry["geometry_sha256"]
    elif target["field"] == "geometry":
        require_keys(geometry_before, GEOMETRY_BEFORE_FIELDS, "export.geometry_before")
        if geometry_before["feature_id"] != feature_id:
            raise EntryError("export_invalid", "export.geometry_before.feature_id 不一致")
        if geometry_before["source"] != "sealed_source_before_image":
            raise EntryError("export_invalid", "export.geometry_before.source 无效")
        require_sha(geometry_before["geometry_sha256"], "export.geometry_before.geometry_sha256")
        geometry_before_map[feature_id] = geometry_before["geometry_sha256"]
    elif geometry_before is not None:
        raise EntryError("export_invalid", "非几何目标不应提供 geometry_before")

    topology_base_hash = raw["topology_base_hash"]
    if topology_base_hash is not None:
        require_sha(topology_base_hash, "export.topology_base_hash")

    provenance = raw["provenance"]
    if provenance["schema"] != EXPORT_PROVENANCE_SCHEMA:
        raise EntryError("export_provenance_mismatch", "export.provenance.schema 无效")
    if provenance["source"] != "job-version-credential-https-export":
        raise EntryError("export_provenance_mismatch", "export.provenance.source 无效")
    if provenance["auth"] != "job-version-credential":
        raise EntryError("export_provenance_mismatch", "export.provenance.auth 无效")
    if provenance["origin"] != expected_origin or provenance["origin"] not in PROD_EXPORT_ORIGINS:
        raise EntryError("export_origin_mismatch", "export.provenance.origin 与固定 HTTPS 同源不一致")
    for key in ("job_id", "job_version", "proposal_version", "approved_by", "approved_at"):
        expected_key = {
            "job_id": job["job_id"], "job_version": version,
            "proposal_version": proposal_version,
            "approved_by": review["approved_by"], "approved_at": review["approved_at"],
        }[key]
        if provenance[key] != expected_key:
            raise EntryError("export_provenance_mismatch", f"export.provenance.{key} 与导出字段不一致")
    if provenance["export_digest_sha256"] != raw["export_digest_sha256"]:
        raise EntryError("export_provenance_mismatch", "export.provenance 摘要与 export 摘要不一致")
    if not isinstance(provenance["credential_id"], str) or not SAFE_TOKEN_RE.fullmatch(provenance["credential_id"]):
        raise EntryError("export_provenance_mismatch", "export.provenance.credential_id 无效")
    require_str(provenance["credential_expires_at"], "export.provenance.credential_expires_at",
                max_len=64, pattern=re.compile(r"^[0-9T:.\-+Z]{10,64}$"))

    required = raw["local_config_required"]
    if (not isinstance(required, list) or not all(isinstance(item, str) for item in required)
            or set(required) != set(EXPECTED_LOCAL_CONFIG_REQUIRED)):
        raise EntryError("export_invalid", "export.local_config_required 与本地配置合同不一致")
    credential_id = provenance["credential_id"]
    credential_expires_at = provenance["credential_expires_at"]

    return {
        "export": raw,
        "core_digest": computed_digest,
        "feature_id": feature_id,
        "feature_ids": feature_ids,
        "is_multi_target": multi_target,
        "proposal_kind": proposal_kind,
        "scope": dict(scope),
        "target": dict(target),
        "targets": targets,
        "base": dict(base),
        "base_features": base_features,
        "review": dict(review),
        "job": dict(job),
        "user_data": dict(user_data),
        "geometry_before": None if geometry_before is None else dict(geometry_before),
        "geometry_before_map": geometry_before_map,
        "topology_base_hash": topology_base_hash,
        "provenance": dict(provenance),
        "credential_id": credential_id,
        "credential_expires_at": credential_expires_at,
    }


def validate_local_config_shape(raw: dict, *, expected_job_id: str, expected_proposal_id: int,
                                expected_version: int) -> dict:
    require_keys(raw, LOCAL_CONFIG_FIELDS, "local_config", optional=("history",))
    if raw.get("schema") != LOCAL_CONFIG_SCHEMA:
        raise EntryError("local_config_invalid", "local_config.schema 不支持")
    job_id = require_str(raw["job_id"], "local_config.job_id", max_len=128)
    match = SAFE_JOB_RE.fullmatch(job_id)
    if not match:
        raise EntryError("local_config_invalid", "local_config.job_id 格式无效")
    proposal_id = int(match.group(1))
    if job_id != expected_job_id or proposal_id != expected_proposal_id:
        raise EntryError("local_config_mismatch", "local_config job/proposal 与命令固定参数不一致")
    version = require_int(raw["job_version"], "local_config.job_version", minimum=1, maximum=2**53 - 1)
    if version != expected_version:
        raise EntryError("local_config_mismatch", "local_config.job_version 与命令 --version 不一致")
    require_sha(raw["export_digest_sha256"], "local_config.export_digest_sha256")

    base = raw["base"]
    require_keys(base, list(LOCAL_CONFIG_BASE_FIELDS) + (["features"] if isinstance(base, dict) and "features" in base else []),
                 "local_config.base")
    require_sha(base["root_index_sha256"], "local_config.base.root_index_sha256")
    require_sha(base["manifest_sha256"], "local_config.base.manifest_sha256")
    require_sha(base["parent_version"], "local_config.base.parent_version", nullable=True)
    require_sha(base["feature_sha256"], "local_config.base.feature_sha256")
    if "features" in base:
        entries = base["features"]
        if not isinstance(entries, list) or not entries:
            raise EntryError("local_config_invalid", "local_config.base.features 必须是非空数组")
        seen_local = set()
        for index, entry in enumerate(entries):
            require_keys(entry, BASE_FEATURE_PIN_FIELDS, f"local_config.base.features[{index}]")
            fid = require_str(entry["feature_id"], f"local_config.base.features[{index}].feature_id",
                              max_len=64, pattern=SAFE_ID_RE)
            if fid in seen_local:
                raise EntryError("local_config_invalid", "local_config.base.features 含重复目标")
            seen_local.add(fid)
            require_sha(entry["feature_sha256"], f"local_config.base.features[{index}].feature_sha256")

    source = raw["source"]
    require_keys(source, LOCAL_CONFIG_SOURCE_FIELDS, "local_config.source", optional=("parent_version_file",))
    if source["sealed"] is not True:
        raise EntryError("local_config_invalid", "local_config.source.sealed 必须为 true")
    root_raw = require_str(source["root"], "local_config.source.root", max_len=1024)
    if not Path(root_raw).is_absolute():
        raise EntryError("local_config_invalid", "local_config.source.root 必须为绝对路径")
    base_gpkg = require_relative_name(source["base_gpkg"], "local_config.source.base_gpkg")
    catalog = require_relative_name(source["catalog"], "local_config.source.catalog")
    files = source["files"]
    if not isinstance(files, dict) or not files:
        raise EntryError("local_config_invalid", "local_config.source.files 必须为非空对象")
    for name, digest in files.items():
        require_relative_name(name, "local_config.source.files key")
        require_sha(digest, f"local_config.source.files[{name}]")
    if base_gpkg not in files or catalog not in files:
        raise EntryError("local_config_invalid", "local_config.source.files 必须列出 base_gpkg 与 catalog")
    parent_version_file = source.get("parent_version_file")
    if base["parent_version"] is not None:
        if parent_version_file is None:
            raise EntryError("local_config_invalid", "非空 base.parent_version 需要 source.parent_version_file")
        parent_version_file = require_relative_name(parent_version_file, "local_config.source.parent_version_file")
        if parent_version_file not in files:
            raise EntryError("local_config_invalid", "source.files 必须列出 parent_version_file")
    elif parent_version_file is not None:
        raise EntryError("local_config_invalid", "base.parent_version 为空时不应提供 source.parent_version_file")

    parent_guard = raw["parent_guard"]
    require_keys(parent_guard, LOCAL_CONFIG_PARENT_GUARD_FIELDS, "local_config.parent_guard",
                 optional=("expected_parent_source_sha256", "expected_after_sha256"))
    if parent_guard["required"] is not True:
        raise EntryError("local_config_invalid", "local_config.parent_guard.required 必须为 true")
    pg_year = require_int(parent_guard["year"], "local_config.parent_guard.year", minimum=1949, maximum=2026)
    require_sha(parent_guard["expected_base_version"], "local_config.parent_guard.expected_base_version")
    require_str(parent_guard["parent_index_id"], "local_config.parent_guard.parent_index_id",
                max_len=128, pattern=SAFE_TOKEN_RE)
    require_str(parent_guard["source_kind"], "local_config.parent_guard.source_kind", max_len=128)
    for key in ("expected_parent_source_sha256", "expected_after_sha256"):
        if key in parent_guard and parent_guard[key] is not None:
            require_sha(parent_guard[key], f"local_config.parent_guard.{key}")

    history_cfg = None
    if "history" in raw:
        history = raw["history"]
        require_keys(history, LOCAL_CONFIG_HISTORY_FIELDS, "local_config.history",
                     optional=("parent_meta",))
        history_source_root = require_str(history["source_root"], "local_config.history.source_root",
                                          max_len=1024)
        history_source_manifest = require_str(history["source_manifest"], "local_config.history.source_manifest",
                                              max_len=1024)
        if not Path(history_source_root).is_absolute():
            raise EntryError("local_config_invalid", "local_config.history.source_root 必须为绝对路径")
        if not Path(history_source_manifest).is_absolute():
            raise EntryError("local_config_invalid", "local_config.history.source_manifest 必须为绝对路径")
        require_sha(history["source_manifest_sha256"], "local_config.history.source_manifest_sha256")
        history_version = require_str(history["version"], "local_config.history.version", max_len=128)
        parent_meta = history.get("parent_meta")
        if parent_meta is not None:
            parent_meta = require_str(parent_meta, "local_config.history.parent_meta", max_len=1024)
            if not Path(parent_meta).is_absolute():
                raise EntryError("local_config_invalid", "local_config.history.parent_meta 必须为绝对路径")
        history_cfg = {
            "source_root": history_source_root,
            "source_manifest": history_source_manifest,
            "source_manifest_sha256": history["source_manifest_sha256"],
            "version": history_version,
            "parent_meta": parent_meta,
        }
    return {
        "raw": raw,
        "job_id": job_id,
        "proposal_id": proposal_id,
        "job_version": version,
        "export_digest_sha256": raw["export_digest_sha256"],
        "base": dict(base),
        "source": {
            "sealed": True,
            "root": root_raw,
            "base_gpkg": base_gpkg,
            "catalog": catalog,
            "parent_version_file": parent_version_file,
            "files": dict(files),
        },
        "parent_guard": {
            "required": True,
            "year": pg_year,
            "expected_base_version": parent_guard["expected_base_version"],
            "parent_index_id": parent_guard["parent_index_id"],
            "source_kind": parent_guard["source_kind"],
            "expected_parent_source_sha256": parent_guard.get("expected_parent_source_sha256"),
            "expected_after_sha256": parent_guard.get("expected_after_sha256"),
        },
        "history": history_cfg,
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise EntryError("export_redirect_rejected", "固定生产服务请求不允许重定向")


def validate_credential_token(token) -> str:
    if not isinstance(token, str) or not CREDENTIAL_TOKEN_RE.fullmatch(token):
        raise EntryError("credential_invalid", "项目发布凭据格式无效")
    return token


def _parse_credential_bytes(raw: bytes) -> str:
    if len(raw) > MAX_CREDENTIAL_BYTES:
        raise EntryError("credential_invalid", "项目发布凭据文件过大")
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise EntryError("credential_invalid", "项目发布凭据不是 UTF-8") from exc
    return validate_credential_token(token)


def load_credential_token(args, source_root, work_root) -> str:
    has_file = bool(getattr(args, "credential_file", None))
    has_stdin = bool(getattr(args, "credential_stdin", False))
    if has_file == has_stdin:
        raise EntryError("credential_input_required",
                         "必须且只能通过 --credential-file 或 --credential-stdin 提供项目发布凭据")
    if has_file:
        path = Path(os.path.abspath(args.credential_file))
        ensure_path_outside_trees(path, [(source_root, "source.root"), (work_root, "work-root")], "credential_file")
        if not path.is_file():
            raise EntryError("credential_file_unavailable", "项目发布凭据文件不存在或不是文件")
        if os.name != "nt":
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                raise EntryError("credential_file_permissions", "项目发布凭据文件必须仅所有者可读")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise EntryError("credential_file_unavailable", "项目发布凭据文件不可读") from exc
        return _parse_credential_bytes(raw)
    stream = sys.stdin
    if stream is None:
        raise EntryError("credential_stdin_unavailable", "stdin 不可用")
    try:
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            raw = buffer.read(MAX_CREDENTIAL_BYTES + 1)
        else:
            raw = stream.read(MAX_CREDENTIAL_BYTES + 1).encode("utf-8")
    except OSError as exc:
        raise EntryError("credential_stdin_unavailable", "读取 stdin 项目发布凭据失败") from exc
    return _parse_credential_bytes(raw)


def fetch_export_fixture(fixture_path, origin: str, item_id: str, version: int):
    url = build_export_url(origin, item_id, version)
    path = Path(fixture_path)
    if not path.is_file():
        raise EntryError("fixture_export_missing", "--fixture-export-file 不存在")
    raw = path.read_bytes()
    if len(raw) > MAX_TASK_BYTES:
        raise EntryError("export_too_large", "export 响应超过大小上限")
    return raw, {
        "transport": "fixture-fake-https",
        "origin": origin,
        "url": url,
        "status": 200,
        "response_sha256": sha256_bytes(raw),
        "bytes": len(raw),
    }


def _https_opener():
    context = ssl.create_default_context()
    try:
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except (AttributeError, ValueError):
        pass
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _NoRedirect())


_EXPORT_HTTP_ERROR_CODES = {
    401: "credential_rejected",
    403: "credential_forbidden",
    404: "export_not_found",
    409: "credential_stale",
    429: "rate_limited",
}


def fetch_export_https(origin: str, item_id: str, version: int, credential_token: str):
    url = build_export_url(origin, item_id, version)
    opener = _https_opener()
    request = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {credential_token}",
        "Accept": "application/json",
        "Cache-Control": "no-store",
        "User-Agent": "ctamap-admin-publish/3",
    })
    try:
        with opener.open(request, timeout=EXPORT_FETCH_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None) or response.getcode()
            final_url = response.geturl()
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            raw = response.read(MAX_TASK_BYTES + 1)
    except EntryError:
        raise
    except urllib.error.HTTPError as exc:
        raise EntryError(_EXPORT_HTTP_ERROR_CODES.get(exc.code, "export_http_error"),
                         f"export HTTPS 请求失败：HTTP {exc.code}") from exc
    except (urllib.error.URLError, ssl.SSLError, OSError) as exc:
        raise EntryError("export_transport_failed",
                         f"export HTTPS 请求失败：{type(exc).__name__}") from exc
    if status != 200:
        raise EntryError("export_http_error", f"export 返回非 200：HTTP {status}")
    if len(raw) > MAX_TASK_BYTES:
        raise EntryError("export_too_large", "export 响应超过大小上限")
    if content_type != "application/json":
        raise EntryError("export_content_type_invalid", "export 响应不是 application/json")
    expected = urllib.parse.urlparse(url)
    actual = urllib.parse.urlparse(final_url)
    if (actual.scheme != "https" or actual.netloc != expected.netloc
            or actual.path != expected.path or actual.query != expected.query):
        raise EntryError("export_origin_mismatch", "export 响应 URL 与固定 HTTPS 同源/参数不一致")
    return raw, {
        "transport": "https",
        "origin": origin,
        "url": url,
        "status": status,
        "response_sha256": sha256_bytes(raw),
        "bytes": len(raw),
    }


def fetch_readback_response_fixture(fixture_path):
    path = Path(fixture_path)
    if not path.is_file():
        raise EntryError("fixture_readback_response_missing", "--fixture-readback-response-file 不存在")
    raw = path.read_bytes()
    if len(raw) > MAX_READBACK_BYTES:
        raise EntryError("readback_response_too_large", "readback 响应超过大小上限")
    return raw, {"transport": "fixture-fake-https", "status": 200,
                 "response_sha256": sha256_bytes(raw), "bytes": len(raw)}


def post_readback_https(origin: str, item_id, version: int, credential_token: str):
    url = build_readback_url(origin)
    body = {"id": item_id, "version": int(version), "status": STATUS_PUBLISHED}
    opener = _https_opener()
    request = urllib.request.Request(url, data=canonical_bytes(body), method="POST", headers={
        "Authorization": f"Bearer {credential_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Cache-Control": "no-store",
        "User-Agent": "ctamap-admin-publish/3",
    })
    try:
        with opener.open(request, timeout=EXPORT_FETCH_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None) or response.getcode()
            final_url = response.geturl()
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            raw = response.read(MAX_READBACK_BYTES + 1)
    except EntryError:
        raise
    except urllib.error.HTTPError as exc:
        code_map = {401: "credential_rejected", 403: "credential_forbidden",
                    404: "export_not_found", 409: "readback_conflict", 429: "rate_limited"}
        raise EntryError(code_map.get(exc.code, "readback_http_error"),
                         f"readback HTTPS 请求失败：HTTP {exc.code}") from exc
    except (urllib.error.URLError, ssl.SSLError, OSError) as exc:
        raise EntryError("readback_transport_failed",
                         f"readback HTTPS 请求失败：{type(exc).__name__}") from exc
    if status != 200:
        raise EntryError("readback_http_error", f"readback 返回非 200：HTTP {status}")
    if len(raw) > MAX_READBACK_BYTES:
        raise EntryError("readback_response_too_large", "readback 响应超过大小上限")
    if content_type != "application/json":
        raise EntryError("readback_content_type_invalid", "readback 响应不是 application/json")
    expected = urllib.parse.urlparse(url)
    actual = urllib.parse.urlparse(final_url)
    if (actual.scheme != "https" or actual.netloc != expected.netloc
            or actual.path != expected.path or actual.query != expected.query):
        raise EntryError("readback_origin_mismatch", "readback 响应 URL 与固定 HTTPS 同源不一致")
    return raw, {"transport": "https", "url": url, "status": status,
                 "response_sha256": sha256_bytes(raw), "bytes": len(raw)}


def ordered_js_json(value) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return _js_number(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(ordered_js_json(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            _canonical_string(key) + ":" + ordered_js_json(value[key]) for key in value
        ) + "}"
    raise ValueError(f"unsupported JSON value: {type(value).__name__}")


def server_public_feature(feature: dict) -> dict:
    props = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
    geometry = feature.get("geometry")
    if (not isinstance(geometry, dict)
            or geometry.get("type") not in ("Polygon", "MultiPolygon")
            or not isinstance(geometry.get("coordinates"), list)):
        raise EntryError("readback_feature_invalid", "目标要素几何无效")
    return {
        "type": "Feature",
        "properties": {field: props.get(field) for field in BASELINE_FIELDS},
        "geometry": {"type": geometry["type"], "coordinates": geometry["coordinates"]},
    }


def server_feature_sha256(feature: dict) -> str:
    return sha256_text(ordered_js_json(server_public_feature(feature)))


def server_geometry_sha256(feature: dict) -> str:
    return sha256_text(ordered_js_json(server_public_feature(feature)["geometry"]))


def validate_readback_server_response(raw_obj: dict, *, task: dict, state: dict, normalized: dict) -> dict:
    require_keys(raw_obj, ("item",), "readback_response")
    item = raw_obj["item"]
    if not isinstance(item, dict):
        raise EntryError("readback_server_mismatch", "readback 响应 item 无效")
    expected_kind = "topology_proposal" if task["job"]["job_id"].startswith("publish:topology:") else "web_proposal"
    if (item.get("id") != d1_item_id(task) or item.get("kind") != expected_kind
            or item.get("status") != STATUS_PUBLISHED):
        raise EntryError("readback_server_mismatch", "readback 响应 id/kind/status 与当前任务不一致")
    expected_next_version = task["job"]["version"] + 1
    if isinstance(item.get("version"), bool) or item.get("version") != expected_next_version:
        raise EntryError("readback_server_mismatch", "readback 响应 job version 与一次成功读回递增不一致")
    proof = item.get("verification") if isinstance(item.get("verification"), dict) else item.get("evidence")
    if not isinstance(proof, dict) or proof.get("ok") is not True:
        raise EntryError("readback_server_mismatch", "readback 响应缺少可信 verification")
    generation = proof.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise EntryError("readback_server_mismatch", "readback generation 无效")
    if generation != state.get("publish_result", {}).get("generation"):
        raise EntryError("readback_server_mismatch", "readback generation 与实际写入 generation 不一致")
    for key in ("activeVersion", "rootVersion", "featureHash", "readbackSha256", "searchRowHash",
                "exportDigestSha256", "updateManifestSha256", "expectedBaseRootVersion",
                "expectedBaseActiveVersion"):
        require_sha(proof.get(key), f"readback.verification.{key}")
    binding = task.get("_binding") or {}
    if proof["exportDigestSha256"] != binding.get("export_digest_sha256"):
        raise EntryError("readback_server_mismatch", "readback exportDigestSha256 与当前 job/version export 摘要不一致")
    if proof["expectedBaseRootVersion"] != task["base"]["version"]:
        raise EntryError("readback_server_mismatch", "readback expectedBaseRootVersion 与任务 base root version 不一致")
    if proof["expectedBaseActiveVersion"] != task["base"]["active_version"]:
        raise EntryError("readback_server_mismatch", "readback expectedBaseActiveVersion 与任务 base active version 不一致")
    if proof["activeVersion"] != state.get("version_sha256") or proof["activeVersion"] != normalized["version_sha256"]:
        raise EntryError("readback_server_mismatch", "readback activeVersion 与实际写入固定当前版本不一致")
    if proof["rootVersion"] != normalized["rootVersion"]:
        raise EntryError("readback_server_mismatch", "readback rootVersion 与本地固定版本派生不一致")
    if proof["featureHash"] != normalized["server_feature_hash"]:
        raise EntryError("readback_server_mismatch", "readback featureHash 与目标实际后像不一致")
    feature_ids = task_feature_ids(task)
    targets = task_targets(task)
    multi_target = len(feature_ids) > 1
    if multi_target and any(t.get("field") != "geometry" for t in targets):
        raise EntryError("task_invalid", "多目标批次仅支持 geometry 目标")
    readback_field = targets[0]["field"]
    expected_readback_sha = sha256_text(
        f"{proof['rootVersion']}:{proof['featureHash']}:{task['job']['proposal_id']}:"
        f"{readback_field}:{generation}:{proof['activeVersion']}:{proof['searchRowHash']}"
    )
    if proof["readbackSha256"] != expected_readback_sha:
        raise EntryError("readback_server_mismatch", "readback readbackSha256 与 proof 字段重算不一致")
    revision = proof.get("revision")
    if not isinstance(revision, str) or len(revision) > 80 or not SAFE_TOKEN_RE.fullmatch(revision.replace(":", ".")):
        raise EntryError("readback_server_mismatch", "readback revision 无效")
    if revision != f"g{generation}:{proof['activeVersion'][:16]}":
        raise EntryError("readback_server_mismatch", "readback revision 与 generation/activeVersion 不一致")
    proof_kinds = proof.get("proofKinds")
    if (not isinstance(proof_kinds, list)
            or not any(item_kind in ("multi_point_readback", "local_credential") for item_kind in proof_kinds)):
        raise EntryError("readback_server_mismatch", "readback 缺少多点读回/本机凭据证明")
    features = proof.get("features")
    if not multi_target:
        if not isinstance(features, list) or len(features) != 1 or not isinstance(features[0], dict):
            raise EntryError("readback_server_mismatch", "readback features 未精确匹配单个目标")
        entry = features[0]
        if entry.get("feature_id") != feature_ids[0]:
            raise EntryError("readback_server_mismatch", "readback features feature_id 不一致")
        require_sha(entry.get("geometry_sha256"), "readback.verification.features[0].geometry_sha256")
        require_sha(entry.get("search_row_hash"), "readback.verification.features[0].search_row_hash")
        if entry["geometry_sha256"] != normalized["server_geometry_sha256"]:
            raise EntryError("readback_server_mismatch", "readback geometry_sha256 与目标实际后像几何不一致")
        expected_fields = normalized["after_fields"]
        for label, value in (("fields", entry.get("fields")), ("search_fields", entry.get("search_fields"))):
            if not isinstance(value, dict) or set(value) != set(BASELINE_FIELDS):
                raise EntryError("readback_server_mismatch", f"readback {label} 未包含完整 8 字段")
            for field_name in BASELINE_FIELDS:
                actual = value[field_name]
                expected = expected_fields[field_name]
                if isinstance(actual, (dict, list)) or isinstance(expected, (dict, list)) or str(actual) != str(expected):
                    raise EntryError("readback_server_mismatch", f"readback {label}.{field_name} 与目标实际后像不一致")
        normalized_features = [{
            "feature_id": entry["feature_id"],
            "fields": {k: entry["fields"][k] for k in BASELINE_FIELDS},
            "geometry_sha256": entry["geometry_sha256"],
            "search_fields": {k: entry["search_fields"][k] for k in BASELINE_FIELDS},
            "search_row_hash": entry["search_row_hash"],
        }]
    else:
        if not isinstance(features, list) or len(features) != len(feature_ids) or not all(isinstance(x, dict) for x in features):
            raise EntryError("readback_server_mismatch", "readback features 数量/结构与多目标批次不一致")
        by_id = {}
        for entry in features:
            fid = entry.get("feature_id")
            if not isinstance(fid, str) or not fid or fid in by_id or fid not in feature_ids:
                raise EntryError("readback_server_mismatch", "readback features 目标集合含缺失/重复/额外项")
            by_id[fid] = entry
        if set(by_id) != set(feature_ids):
            raise EntryError("readback_server_mismatch", "readback features 目标集合未精确覆盖可信目标")
        normalized_features = []
        search_hashes_by_id = {}
        for fid in feature_ids:
            entry = by_id[fid]
            require_sha(entry.get("geometry_sha256"), f"readback.verification.features[{fid}].geometry_sha256")
            require_sha(entry.get("search_row_hash"), f"readback.verification.features[{fid}].search_row_hash")
            if entry["geometry_sha256"] != normalized["server_geometry_sha256_by_id"][fid]:
                raise EntryError("readback_server_mismatch", "readback geometry_sha256 与目标实际后像几何不一致")
            expected_fields = normalized["after_fields_by_id"][fid]
            for label, value in (("fields", entry.get("fields")), ("search_fields", entry.get("search_fields"))):
                if not isinstance(value, dict) or set(value) != set(BASELINE_FIELDS):
                    raise EntryError("readback_server_mismatch", f"readback {label} 未包含完整 8 字段")
                for field_name in BASELINE_FIELDS:
                    actual = value[field_name]
                    expected = expected_fields[field_name]
                    if isinstance(actual, (dict, list)) or isinstance(expected, (dict, list)) or str(actual) != str(expected):
                        raise EntryError("readback_server_mismatch", f"readback {label}.{field_name} 与目标实际后像不一致")
            search_hashes_by_id[fid] = entry["search_row_hash"]
            normalized_features.append({
                "feature_id": fid,
                "fields": {k: entry["fields"][k] for k in BASELINE_FIELDS},
                "geometry_sha256": entry["geometry_sha256"],
                "search_fields": {k: entry["search_fields"][k] for k in BASELINE_FIELDS},
                "search_row_hash": entry["search_row_hash"],
            })
        expected_search_row_hash = sorted_id_value_sha(search_hashes_by_id, "search_row_hash")
        if proof["searchRowHash"] != expected_search_row_hash:
            raise EntryError("readback_server_mismatch",
                             "readback searchRowHash 与逐目标 features search_row_hash 聚合不一致")
    return {
        "id": d1_item_id(task),
        "version": task["job"]["version"],
        "status": STATUS_PUBLISHED,
        "readbackSha256": proof["readbackSha256"],
        "rootVersion": proof["rootVersion"],
        "featureHash": proof["featureHash"],
        "revision": revision,
        "generation": generation,
        "activeVersion": proof["activeVersion"],
        "searchRowHash": proof["searchRowHash"],
        "exportDigestSha256": proof["exportDigestSha256"],
        "updateManifestSha256": proof["updateManifestSha256"],
        "expectedBaseRootVersion": proof["expectedBaseRootVersion"],
        "expectedBaseActiveVersion": proof["expectedBaseActiveVersion"],
        "features": normalized_features,
        "jobVersionAfter": expected_next_version,
    }


def compute_next_feature(base_feature: dict, target: dict) -> dict:
    feature = json.loads(json.dumps(base_feature, ensure_ascii=False))
    field = target["field"]
    if field in ("name", "code"):
        feature["properties"][field] = target["new_value"]
    else:
        feature["geometry"] = validate_geometry_value(target["new_value"])
    return feature


def normalize_export_task(export_info: dict, local_cfg: dict, *, work_root: Path,
                          local_config_path: Path, local_config_raw: bytes,
                          fixture: bool, fetch_meta: dict):
    export = export_info["export"]
    if (local_cfg["job_id"] != export["job"]["job_id"]
            or local_cfg["job_version"] != export["job"]["version"]
            or local_cfg["export_digest_sha256"] != export["export_digest_sha256"]):
        raise EntryError("local_config_export_mismatch", "local_config 与已拉取 export 的 job/version/摘要绑定不一致")
    scope = export_info["scope"]
    feature_ids = list(export_info["feature_ids"])
    targets = list(export_info["targets"])
    multi_target = len(feature_ids) > 1
    base_export = export_info["base"]
    base_features_export = list(export_info["base_features"])
    pg_cfg = local_cfg["parent_guard"]
    if pg_cfg["year"] != scope["year"]:
        raise EntryError("local_config_mismatch", "local_config parent_guard.year 必须等于 export scope.year")
    if pg_cfg["expected_base_version"] != base_export["version"]:
        raise EntryError("local_config_mismatch", "local_config expected_base_version 必须等于 export base.version")

    local_base = local_cfg["base"]
    derived_base_version = sha256_text(
        f"manifest:{local_base['manifest_sha256']}:root:{local_base['root_index_sha256']}"
    )
    if derived_base_version != base_export["version"]:
        raise EntryError("base_version_pin_mismatch", "本机 root/manifest pin 推导的 base version 与 export base.version 不一致")

    local_source = local_cfg["source"]
    parent_version_file = local_source["parent_version_file"]
    seal_task = {
        "source": {
            "sealed": True,
            "root": local_source["root"],
            "base_gpkg": local_source["base_gpkg"],
            "catalog": local_source["catalog"],
            "files": local_source["files"],
            "parent_version_file": parent_version_file,
        },
        "parent_version_file": parent_version_file,
    }
    sealed = verify_source_seal(seal_task, work_root)
    ensure_work_root_safe(work_root, sealed["root"])
    ensure_path_outside_trees(local_config_path, [(sealed["root"], "source.root")], "local_config")

    # Preflight every target against the sealed source before deriving anything.
    sealed_base_infos = []
    actual_refs = []
    next_features = []
    geometry_before_actual = {}
    changes = []
    for fid, target in zip(feature_ids, targets):
        info = load_feature(
            Path(sealed["base_gpkg"]), Path(sealed["catalog"]),
            scope["year"], scope["level"], fid,
        )
        base_feature = info["feature"]
        actual_feature_sha = feature_sha256(base_feature)
        actual_ref = baseline_hash(base_feature)
        actual_identity = identity_hash(base_feature)
        if (target["field"] in ("name", "code")
                and base_feature["properties"].get(target["field"]) != target["old_value"]):
            raise EntryError("old_value_mismatch", f"target.old_value 与封存源当前 {target['field']} 不一致")
        if target["field"] == "geometry":
            before_sha = sha256_text(canonical_json(base_feature["geometry"]))
            expected_before = (export_info.get("geometry_before_map") or {}).get(fid)
            if expected_before != before_sha:
                raise EntryError("geometry_before_mismatch",
                                 "export geometry_before 与封存源实际前像几何不一致或前像异位")
            geometry_before_actual[fid] = before_sha
        next_feature = compute_next_feature(base_feature, target)
        if next_feature.get("properties", {}).get("featureId") != fid:
            raise EntryError("edit_failed", "目标要素 featureId 被改变")
        sealed_base_infos.append(info)
        actual_refs.append({
            "feature_id": fid,
            "baseline_ref": actual_ref,
            "identity_ref": actual_identity,
            "feature_sha256": actual_feature_sha,
        })
        next_features.append(next_feature)
        changes.append({"id": fid, "after": next_feature})

    if multi_target:
        local_features = local_base.get("features")
        if local_features is not None:
            if not isinstance(local_features, list) or len(local_features) != len(feature_ids):
                raise EntryError("base_feature_mismatch", "local_config base.features 数量与目标不一致")
            for index, (fid, entry) in enumerate(zip(feature_ids, local_features)):
                require_keys(entry, BASE_FEATURE_PIN_FIELDS, f"local_config.base.features[{index}]")
                if entry["feature_id"] != fid:
                    raise EntryError("base_feature_mismatch",
                                     "local_config base.features 必须按可信 feature_ids 顺序逐目标列出")
                if entry["feature_sha256"] != actual_refs[index]["feature_sha256"]:
                    raise EntryError("base_feature_mismatch",
                                     "本机 base.features 逐目标 feature SHA 与封存源实际 base 要素不一致")
        actual_pin_aggregate = local_feature_pin_sha256(actual_refs)
        if actual_pin_aggregate != local_base["feature_sha256"]:
            if not (local_features is None
                    and local_base["feature_sha256"] == actual_refs[0]["feature_sha256"]):
                raise EntryError("base_feature_mismatch",
                                 "本机 base.feature_sha256（多目标聚合或首目标）与封存源实际 base 要素 SHA 不一致")
        for index, (ref, exported) in enumerate(zip(actual_refs, base_features_export)):
            if exported["baseline_ref"] != ref["baseline_ref"]:
                raise EntryError("server_baseline_ref_mismatch",
                                 f"export base.features[{index}].baseline_ref 与封存源实际 base 要素不一致")
            if exported["identity_ref"] != ref["identity_ref"]:
                raise EntryError("server_identity_ref_mismatch",
                                 f"export base.features[{index}].identity_ref 与封存源实际 base 身份不一致")
        actual_base_ref = aggregate_ref_sha(actual_refs, "baseline_ref")
        actual_identity_ref = aggregate_ref_sha(actual_refs, "identity_ref")
        if actual_base_ref != base_export["baseline_ref"]:
            raise EntryError("server_baseline_ref_mismatch", "export base.baseline_ref 聚合值与封存源实际 base 要素不一致")
        if actual_identity_ref != base_export["identity_ref"]:
            raise EntryError("server_identity_ref_mismatch", "export base.identity_ref 聚合值与封存源实际 base 身份不一致")
        base_feature_sha_for_task = actual_pin_aggregate
        base_baseline_ref_for_task = actual_base_ref
        base_identity_ref_for_task = actual_identity_ref
        geometry_before_sha = None
    else:
        feature_id = feature_ids[0]
        base_feature = sealed_base_infos[0]["feature"]
        if actual_refs[0]["feature_sha256"] != local_base["feature_sha256"]:
            raise EntryError("base_feature_mismatch", "本机 base.feature_sha256 与封存源实际 base 要素 SHA 不一致")
        if baseline_hash(base_feature) != base_export["baseline_ref"]:
            raise EntryError("server_baseline_ref_mismatch", "export base.baseline_ref 与封存源实际 base 要素不一致")
        if identity_hash(base_feature) != base_export["identity_ref"]:
            raise EntryError("server_identity_ref_mismatch", "export base.identity_ref 与封存源实际 base 身份不一致")
        base_feature_sha_for_task = local_base["feature_sha256"]
        base_baseline_ref_for_task = base_export["baseline_ref"]
        base_identity_ref_for_task = base_export["identity_ref"]
        geometry_before_sha = geometry_before_actual.get(feature_id)

    actual_after_sha = parent_guard_after_sha256(changes)
    if (pg_cfg.get("expected_after_sha256") is not None
            and pg_cfg["expected_after_sha256"] != actual_after_sha):
        raise EntryError("guard_after_mismatch", "local_config expected_after_sha256 与实际后像 SHA 不一致")
    provisional = {
        "scope": scope,
        "feature_id": feature_ids[0],
        "feature_ids": feature_ids,
        "base": {"version": base_export["version"]},
        "source": {"base_gpkg": local_source["base_gpkg"], "files": local_source["files"]},
        "parent_guard": {"source_kind": pg_cfg["source_kind"], "parent_index_id": pg_cfg["parent_index_id"]},
    }
    provisional_edit = {
        "targets": [
            {"feature_id": fid, "base_fid": info["fid"]}
            for fid, info in zip(feature_ids, sealed_base_infos)
        ],
    }
    derived_parent = derive_trusted_parent_index(provisional, sealed, provisional_edit)
    actual_parent_pin = derived_parent["pin"]
    if (pg_cfg.get("expected_parent_source_sha256") is not None
            and pg_cfg["expected_parent_source_sha256"] != actual_parent_pin):
        raise EntryError("parent_source_mismatch", "local_config expected_parent_source_sha256 与同进程重算 canonical pin 不一致")

    normalized_targets = [
        {
            "feature_id": target["feature_id"],
            "field": target["field"],
            "old_value": target["old_value"],
            "new_value": target["new_value"],
        }
        for target in targets
    ]
    normalized_base = {
        "version": base_export["version"],
        "root_index_sha256": local_base["root_index_sha256"],
        "manifest_sha256": local_base["manifest_sha256"],
        "parent_version": local_base["parent_version"],
        "root_version": base_export["root_version"],
        "active_version": base_export["active_version"],
        "feature_sha256": base_feature_sha_for_task,
        "baseline_ref": base_baseline_ref_for_task,
        "identity_ref": base_identity_ref_for_task,
    }
    if multi_target:
        normalized_base["features"] = [
            {
                "feature_id": ref["feature_id"],
                "baseline_ref": ref["baseline_ref"],
                "identity_ref": ref["identity_ref"],
            }
            for ref in actual_refs
        ]
    normalized = {
        "schema": TASK_SCHEMA,
        "kind": JOB_SCHEMA,
        "export_digest_sha256": export["export_digest_sha256"],
        "job": {
            "job_id": export["job"]["job_id"],
            "proposal_id": export["job"]["proposal_id"],
            "version": export["job"]["version"],
            "review_id": export["job"]["review_id"],
            "idempotency_key": "0" * 64,
            "command_text": export["job"]["command_text"],
        },
        "review": {
            "proposal_version": export_info["review"]["proposal_version"],
            "decision": export_info["review"]["decision"],
            "approved_by": export_info["review"]["approved_by"],
            "approved_at": export_info["review"]["approved_at"],
        },
        "scope": {key: scope[key] for key in EXPORT_SCOPE_FIELDS},
        "feature_ids": feature_ids,
        "targets": normalized_targets,
        "base": normalized_base,
        "source": {
            "sealed": True,
            "root": sealed["root"],
            "base_gpkg": local_source["base_gpkg"],
            "catalog": local_source["catalog"],
            "parent_version_file": parent_version_file,
            "files": local_source["files"],
        },
        "parent_guard": {
            "required": True,
            "year": pg_cfg["year"],
            "expected_base_version": pg_cfg["expected_base_version"],
            "parent_index_id": pg_cfg["parent_index_id"],
            "source_kind": pg_cfg["source_kind"],
            "expected_parent_source_sha256": actual_parent_pin,
            "expected_after_sha256": actual_after_sha,
        },
        "user_data": {
            "reason": export_info["user_data"]["reason"],
            "source": export_info["user_data"]["source"],
        },
    }
    normalized["job"]["idempotency_key"] = compute_idempotency_key(normalized)
    task = validate_task(normalized)
    normalized_bytes = canonical_bytes(normalized)
    sealed_export = json.loads(json.dumps(export, ensure_ascii=False))
    if isinstance(sealed_export.get("provenance"), dict):
        sealed_export["provenance"] = {
            key: value for key, value in sealed_export["provenance"].items()
            if key not in ("credential_id", "credential_expires_at")
        }
    export_canonical_bytes = canonical_bytes(sealed_export)
    provenance_identity = {
        key: export_info["provenance"][key] for key in EXPORT_PROVENANCE_IDENTITY_FIELDS
    }
    binding = {
        "export_digest_sha256": export["export_digest_sha256"],
        "export_provenance": provenance_identity,
        "credential_id": export_info["credential_id"],
        "credential_expires_at": export_info["credential_expires_at"],
        "export_raw_sha256": sha256_bytes(export_canonical_bytes),
        "sealed_export_bytes": export_canonical_bytes,
        "package_response_sha256": fetch_meta.get("response_sha256"),
        "local_config_sha256": sha256_bytes(local_config_raw),
        "normalized_task": normalized,
        "normalized_task_bytes": normalized_bytes,
        "normalized_task_sha256": sha256_bytes(normalized_bytes),
        "fetch": fetch_meta,
        "fixture": bool(fixture),
        "task_origin": "fixture_job_version_credential_export" if fixture else "job_version_credential_https_export",
        "publication_inputs": {
            "job_id": export["job"]["job_id"],
            "job_version": export["job"]["version"],
            "export_digest_sha256": export["export_digest_sha256"],
            "base_root_version": base_export["root_version"],
            "base_active_version": base_export["active_version"],
        },
        "expected_after_sha256": actual_after_sha,
        "geometry_before_sha256": geometry_before_sha,
        "geometry_before_by_id": geometry_before_actual,
        "parent_source_sha256": actual_parent_pin,
        "derived_base_version": derived_base_version,
    }
    task["_raw_sha256"] = binding["normalized_task_sha256"]
    task["_binding"] = binding
    task["_history"] = local_cfg.get("history")
    return task, sealed, binding


# ---------------------------------------------------------------------------
# Path isolation (real path + junction/symlink; both directions)
# ---------------------------------------------------------------------------


def _norm_abs(path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _real_abs(path) -> str:
    return os.path.normcase(os.path.normpath(os.path.realpath(str(path))))


def _path_within(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def _is_link_or_junction(path) -> bool:
    p = str(path)
    try:
        if os.path.islink(p):
            return True
        st = os.stat(p, follow_symlinks=False)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _component_link(path):
    """Return the existing component of ``path`` that is a symlink/junction."""
    p = Path(os.path.abspath(str(path)))
    parts = p.parts
    if not parts:
        return None
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if _is_link_or_junction(cur):
            return str(cur)
        if not cur.exists():
            break
    return None


def ensure_paths_isolated(source_root, work_root):
    """Fail closed unless source_root and work_root are real, link-free,
    mutually non-overlapping directories (bidirectional containment check)."""
    src_lex = Path(os.path.abspath(str(source_root)))
    work_lex = Path(os.path.abspath(str(work_root)))
    for path, label in ((src_lex, "source.root"), (work_lex, "work-root")):
        link = _component_link(path)
        if link is not None:
            raise EntryError("path_reparse_unsafe", f"{label} 路径包含符号链接/junction，拒绝使用")
        if _norm_abs(path) != _real_abs(path):
            raise EntryError("path_reparse_unsafe", f"{label} 真实路径与词法路径不一致（疑似符号链接/junction）")
    src_real = _real_abs(src_lex)
    work_real = _real_abs(work_lex)
    if src_real == work_real:
        raise EntryError("source_work_overlap", "source.root 与 work-root 不能指向同一真实目录")
    if _path_within(work_real, src_real):
        raise EntryError("source_work_overlap", "work-root 不能位于封存 source.root 内（禁止在封存目录派生）")
    if _path_within(src_real, work_real):
        raise EntryError("source_work_overlap", "封存 source.root 不能位于 work-root 内")
    if src_lex.exists() and work_lex.exists():
        try:
            if os.path.samefile(str(src_lex), str(work_lex)):
                raise EntryError("source_work_overlap", "source.root 与 work-root 指向同一目录")
        except OSError:
            pass
    return {"source_real": src_real, "work_real": work_real}


def ensure_path_outside_trees(path, forbidden_roots, label):
    link = _component_link(Path(os.path.abspath(str(path))))
    if link is not None or _norm_abs(path) != _real_abs(path):
        raise EntryError("path_reparse_unsafe", f"{label} 路径包含符号链接/junction，拒绝使用")
    real = _real_abs(path)
    for root, root_label in forbidden_roots:
        root_real = _real_abs(root)
        if real == root_real or _path_within(real, root_real):
            raise EntryError("path_forbidden", f"{label} 不能位于{root_label}内")


def ensure_work_root_safe(work_root, source_root):
    """Workspace must be isolated from source and contain no pre-existing
    symlink/junction entries (so no derivation can be redirected into source)."""
    ensure_paths_isolated(source_root, work_root)
    work = Path(os.path.abspath(str(work_root)))
    if work.exists():
        if not work.is_dir():
            raise EntryError("work_root_invalid", "work-root 必须是目录")
        for dirpath, dirnames, filenames in os.walk(str(work), followlinks=False):
            d = Path(dirpath)
            for name in list(dirnames) + list(filenames):
                p = d / name
                if _is_link_or_junction(p):
                    raise EntryError("path_reparse_unsafe", f"work-root 内存在符号链接/junction：{p.name}")
            if _norm_abs(dirpath) != _real_abs(dirpath):
                raise EntryError("path_reparse_unsafe", "work-root 真实路径与词法路径不一致")
    return work


def assert_output_path_safe(work_root, source_root, path):
    if _component_link(Path(os.path.abspath(str(path)))) is not None:
        raise EntryError("path_reparse_unsafe", "输出路径包含符号链接/junction")
    if _norm_abs(path) != _real_abs(path):
        raise EntryError("path_reparse_unsafe", "输出路径真实路径与词法路径不一致")
    work_real = _real_abs(work_root)
    path_real = _real_abs(path)
    if not _path_within(path_real, work_real):
        raise EntryError("output_outside_work_root", "派生输出必须位于 work-root 内")
    src_real = _real_abs(source_root)
    if path_real == src_real or _path_within(path_real, src_real):
        raise EntryError("source_write_forbidden", "禁止在封存 source.root 内写入派生输出")
    return Path(path)


# ---------------------------------------------------------------------------
# Sealed source helpers
# ---------------------------------------------------------------------------


def _iter_source_files(root: Path):
    found = {}
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        d = Path(dirpath)
        for name in list(dirnames) + list(filenames):
            p = d / name
            if _is_link_or_junction(p):
                raise EntryError("source_untrusted", f"源封存目录不允许符号链接/junction：{name}")
        for name in filenames:
            p = d / name
            if p.is_file():
                found[p.relative_to(root).as_posix()] = p
    return found


def verify_source_seal(task: dict, work_root: Path):
    raw_root = Path(task["source"]["root"])
    if not raw_root.is_absolute():
        raise EntryError("source_invalid", "source.root 必须为绝对路径")
    if not raw_root.is_dir():
        raise EntryError("source_missing", "source.root 不存在或不是目录")
    ensure_paths_isolated(raw_root, work_root)
    root = Path(os.path.realpath(str(raw_root)))
    actual_files = _iter_source_files(root)
    expected = task["source"]["files"]
    if set(actual_files) != set(expected):
        raise EntryError("source_unsealed", "源封存文件集合与 task.source.files 不一致")
    for rel, digest in expected.items():
        path = actual_files[rel]
        actual = file_sha256(path)
        if actual != digest:
            raise EntryError("source_pin_mismatch", f"源文件 SHA 不匹配：{rel}")
    base_gpkg = root / task["source"]["base_gpkg"]
    catalog = root / task["source"]["catalog"]
    parent_version_path = root / task["parent_version_file"] if task.get("parent_version_file") else None
    return {
        "root": str(root),
        "base_gpkg": str(base_gpkg),
        "catalog": str(catalog),
        "parent_version": str(parent_version_path) if parent_version_path else None,
        "files": dict(expected),
    }


def verify_source_unchanged(task: dict, sealed: dict):
    root = Path(sealed["root"])
    if _component_link(root) is not None or _norm_abs(root) != _real_abs(root):
        raise EntryError("path_reparse_unsafe", "source.root 真实路径与词法路径不一致")
    actual_files = _iter_source_files(root)
    expected = task["source"]["files"]
    if set(actual_files) != set(expected):
        raise EntryError("source_modified", "源封存文件集合发生变化")
    for rel, digest in expected.items():
        if file_sha256(actual_files[rel]) != digest:
            raise EntryError("source_modified", f"源文件被修改：{rel}")


# ---------------------------------------------------------------------------
# GPKG geometry decode/encode + feature loading
# ---------------------------------------------------------------------------


_ENVELOPE_SIZES = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}


def decode_gpkg_geometry(blob):
    if blob is None:
        return None
    if isinstance(blob, memoryview):
        blob = blob.tobytes()
    if not isinstance(blob, (bytes, bytearray)):
        raise EntryError("geometry_invalid", "GPKG 几何不是二进制")
    data = bytes(blob)
    if len(data) < 8 or data[:2] != b"GP" or data[2] != 0:
        raise EntryError("geometry_invalid", "GPKG 几何头无效")
    flags = data[3]
    if flags & 0x20:
        raise EntryError("geometry_invalid", "不支持扩展 GPKG 几何")
    if flags & 0x10:
        return None
    envelope = (flags >> 1) & 7
    if envelope not in _ENVELOPE_SIZES:
        raise EntryError("geometry_invalid", "GPKG 包围盒类型无效")
    endian = "<" if flags & 1 else ">"
    srs_id = struct.unpack_from(endian + "i", data, 4)[0]
    if srs_id != 4326:
        raise EntryError("geometry_invalid", "几何不是 EPSG:4326")
    offset = 8 + _ENVELOPE_SIZES[envelope]

    def parse_polygon(pos, byte_order):
        if pos + 4 > len(data):
            raise EntryError("geometry_invalid", "WKB 环数缺失")
        ring_count = struct.unpack_from(byte_order + "I", data, pos)[0]
        pos += 4
        if ring_count == 0 or ring_count > 100000:
            raise EntryError("geometry_invalid", "WKB 环数无效")
        rings = []
        for _ in range(ring_count):
            if pos + 4 > len(data):
                raise EntryError("geometry_invalid", "WKB 点数缺失")
            point_count = struct.unpack_from(byte_order + "I", data, pos)[0]
            pos += 4
            if point_count < 4 or point_count > 100000000 or pos + point_count * 16 > len(data):
                raise EntryError("geometry_invalid", "WKB 点数无效")
            values = struct.unpack_from(byte_order + str(point_count * 2) + "d", data, pos)
            pos += point_count * 16
            ring = []
            for index in range(0, len(values), 2):
                x, y = float(values[index]), float(values[index + 1])
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise EntryError("geometry_invalid", "坐标非有限值")
                ring.append([x, y])
            if ring[0] != ring[-1]:
                raise EntryError("geometry_invalid", "WKB 环未闭合")
            rings.append(ring)
        return rings, pos

    def parse_wkb(pos):
        if pos + 5 > len(data):
            raise EntryError("geometry_invalid", "WKB 头被截断")
        order = data[pos]
        if order == 1:
            byte_order = "<"
        elif order == 0:
            byte_order = ">"
        else:
            raise EntryError("geometry_invalid", "WKB 字节序无效")
        geom_type = struct.unpack_from(byte_order + "I", data, pos + 1)[0]
        pos += 5
        if geom_type == 3:
            rings, pos = parse_polygon(pos, byte_order)
            return {"type": "Polygon", "coordinates": rings}, pos
        if geom_type == 6:
            if pos + 4 > len(data):
                raise EntryError("geometry_invalid", "MultiPolygon 数量缺失")
            count = struct.unpack_from(byte_order + "I", data, pos)[0]
            pos += 4
            polys = []
            for _ in range(count):
                if pos + 5 > len(data):
                    raise EntryError("geometry_invalid", "MultiPolygon 子头缺失")
                child_order = data[pos]
                child_endian = "<" if child_order == 1 else ">"
                child_type = struct.unpack_from(child_endian + "I", data, pos + 1)[0]
                pos += 5
                if child_type != 3:
                    raise EntryError("geometry_invalid", "MultiPolygon 子类型无效")
                rings, pos = parse_polygon(pos, child_endian)
                polys.append(rings)
            return {"type": "MultiPolygon", "coordinates": polys}, pos
        raise EntryError("geometry_invalid", "仅支持 Polygon/MultiPolygon")

    geometry, _ = parse_wkb(offset)
    return geometry


def encode_gpkg_geometry(geometry: dict) -> bytes:
    if not isinstance(geometry, dict) or geometry.get("type") not in ("Polygon", "MultiPolygon"):
        raise EntryError("geometry_invalid", "仅支持 Polygon/MultiPolygon")
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]

    def encode_rings(rings):
        out = bytearray()
        for ring in rings:
            out += struct.pack("<I", len(ring))
            for point in ring:
                out += struct.pack("<dd", float(point[0]), float(point[1]))
        return bytes(out)

    wkb = bytearray()
    if geometry["type"] == "Polygon":
        rings = geometry["coordinates"]
        wkb += struct.pack("<BII", 1, 3, len(rings))
        wkb += encode_rings(rings)
    else:
        wkb += struct.pack("<BII", 1, 6, len(polygons))
        for rings in polygons:
            wkb += struct.pack("<BII", 1, 3, len(rings))
            wkb += encode_rings(rings)
    return b"GP" + bytes([0, 0x01]) + struct.pack("<i", 4326) + bytes(wkb)

def connect_ro(path: Path):
    uri = Path(path).resolve().as_posix()
    return sqlite3.connect(f"file:{uri}?mode=ro", uri=True)


def table_columns(conn, table):
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def pick_column(columns, candidates, required=True):
    for name in candidates:
        if name in columns:
            return name
    if required:
        raise EntryError("source_invalid", f"图层缺少必需字段：{candidates}")
    return None


def column_info(conn, year, level):
    table = f"T{year}_{level}"
    columns = table_columns(conn, table)
    if not columns:
        raise EntryError("source_invalid", f"GPKG 缺少图层 {table}")
    if level == "province":
        code = pick_column(columns, ("省级码",))
        name = pick_column(columns, ("省",))
        kind = pick_column(columns, ("省类型",), False)
        pcode = code
        pname = pick_column(columns, ("省级", "省"))
    else:
        code = pick_column(columns, ("区划码", "县级码", "地级码"))
        name = pick_column(columns, ("地名", "县级", "地级"))
        kind = pick_column(columns, ("地级类",) if level == "prefecture" else ("县级类",), False)
        pcode = pick_column(columns, ("省级码", "code_1"))
        pname = pick_column(columns, ("省级",), False)
    geom = None
    try:
        row = conn.execute(
            "SELECT column_name FROM gpkg_geometry_columns WHERE table_name=?", (table,)
        ).fetchone()
        if row is not None:
            geom = row[0]
    except sqlite3.Error:
        geom = None
    if geom not in columns:
        geom = "geom" if "geom" in columns else None
    return {"table": table, "columns": columns, "code": code, "name": name,
            "kind": kind, "pcode": pcode, "pname": pname, "geom": geom}


def _plain_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").strip()
    return str(value).strip()


def load_feature(gpkg_path: Path, catalog_path: Path, year: int, level: str, feature_id: str):
    """Load one public 8-field feature using the same catalog/GPKG binding as the loader."""
    with closing(connect_ro(catalog_path)) as cat:
        cat.row_factory = sqlite3.Row
        rows = cat.execute(
            "SELECT fid, feature_id, properties FROM feature WHERE year=? AND level=? AND feature_id=?",
            (year, level, feature_id),
        ).fetchall()
    if len(rows) != 1:
        raise EntryError("base_feature_missing", f"目录中目标要素不唯一或不存在：{feature_id}")
    row_cat = rows[0]
    try:
        fid = int(row_cat["fid"])
        props_raw = json.loads(row_cat["properties"]) if isinstance(row_cat["properties"], str) else row_cat["properties"]
    except (TypeError, ValueError) as exc:
        raise EntryError("source_invalid", f"目录属性无效：{exc}") from exc
    if not isinstance(props_raw, dict):
        raise EntryError("source_invalid", "目录属性必须是对象")
    if props_raw.get("featureId") not in (None, feature_id):
        raise EntryError("source_invalid", "目录 featureId 不匹配")
    if props_raw.get("year") not in (None, year) or props_raw.get("level") not in (None, level):
        raise EntryError("source_invalid", "目录 year/level 不匹配")
    props = {
        "featureId": feature_id,
        "code": props_raw.get("code"),
        "name": props_raw.get("name"),
        "level": level,
        "provinceCode": props_raw.get("provinceCode"),
        "provinceName": props_raw.get("provinceName"),
        "year": year,
        "kind": props_raw.get("kind"),
    }
    with closing(connect_ro(gpkg_path)) as conn:
        conn.row_factory = sqlite3.Row
        info = column_info(conn, year, level)
        sql = (
            f'SELECT fid, "{info["code"]}" AS _code, "{info["name"]}" AS _name, '
            f'"{info["pcode"]}" AS _pcode, "{info["pname"]}" AS _pname'
            + (f', "{info["geom"]}" AS _geom' if info["geom"] else ", NULL AS _geom")
            + f' FROM "{info["table"]}" WHERE fid=?'
        )
        row = conn.execute(sql, (fid,)).fetchone()
    if row is None:
        raise EntryError("base_feature_missing", f"GPKG 中缺少 fid={fid} 行")
    raw_name = _plain_text(row["_name"])
    raw_code = _plain_text(row["_code"])
    cat_name = _plain_text(props.get("name"))
    cat_code = _plain_text(props.get("code"))
    if cat_name and raw_name and cat_name != raw_name:
        raise EntryError("base_identity_mismatch", "GPKG 行名称与目录属性不一致")
    if cat_code and raw_code and cat_code != raw_code:
        raise EntryError("base_identity_mismatch", "GPKG 行区划码与目录属性不一致")
    geometry = decode_gpkg_geometry(row["_geom"])
    feature = {"type": "Feature", "properties": props, "geometry": geometry}
    return {"fid": fid, "feature": feature, "info": info, "raw_name": raw_name, "raw_code": raw_code}


def _preflight_edit_entries(task: dict, sealed: dict, *, publish_mode=False):
    scope = task["scope"]
    year, level = scope["year"], scope["level"]
    feature_ids = task_feature_ids(task)
    targets = task_targets(task)
    multi_target = len(feature_ids) > 1
    if len(targets) != len(feature_ids):
        raise EntryError("target_order_mismatch", "targets 与 feature_ids 数量不一致")
    entries = []
    for index, (feature_id, target) in enumerate(zip(feature_ids, targets)):
        if target.get("feature_id") != feature_id:
            raise EntryError("target_order_mismatch", "targets 顺序与可信 feature_ids 不一致")
        base_feature_info = load_feature(
            Path(sealed["base_gpkg"]), Path(sealed["catalog"]), year, level, feature_id
        )
        base_feature = base_feature_info["feature"]
        base_sha = feature_sha256(base_feature)
        base_ref = baseline_hash(base_feature)
        base_identity = identity_hash(base_feature)
        if multi_target:
            base_features = task["base"].get("features")
            if not isinstance(base_features, list) or len(base_features) != len(feature_ids):
                raise EntryError("base_features_mismatch", "多目标任务缺少逐目标 base.features")
            expected_ref = base_features[index]
            if expected_ref.get("feature_id") != feature_id:
                raise EntryError("base_features_order_mismatch", "task.base.features 与可信 feature_ids 顺序不一致")
            if expected_ref.get("baseline_ref") != base_ref:
                raise EntryError("base_ref_mismatch", "任务 base.features.baseline_ref 与封存源实际 basline 不符")
            if expected_ref.get("identity_ref") != base_identity:
                raise EntryError("base_identity_mismatch", "任务 base.features.identity_ref 与封存源实际 identity 不符")
        else:
            if task["base"]["feature_sha256"] != base_sha:
                raise EntryError("base_feature_mismatch", "任务 base.feature_sha256 与封存源实际 base 要素 SHA 不一致")
            if task["base"]["baseline_ref"] != base_ref:
                code = "server_baseline_ref_mismatch" if publish_mode else "base_ref_mismatch"
                raise EntryError(code, "任务 base.baseline_ref 与封存源实际 basline 不符")
            if task["base"]["identity_ref"] != base_identity:
                code = "server_identity_ref_mismatch" if publish_mode else "base_identity_mismatch"
                raise EntryError(code, "任务 base.identity_ref 与封存源实际 identity 不符")
        field = target["field"]
        if field in ("name", "code") and base_feature["properties"].get(field) != target["old_value"]:
            raise EntryError("old_value_mismatch", f"target.old_value 与封存源当前 {field} 不一致")
        next_feature = compute_next_feature(base_feature, target)
        if next_feature.get("properties", {}).get("featureId") != feature_id:
            raise EntryError("edit_failed", "目标要素 featureId 被改变")
        entries.append({
            "feature_id": feature_id,
            "target": target,
            "base_fid": base_feature_info["fid"],
            "base_feature": base_feature,
            "next_feature": next_feature,
            "old_feature_sha256": base_sha,
            "new_feature_sha256": feature_sha256(next_feature),
        })
    if multi_target:
        actual_pin = local_feature_pin_sha256([
            {"feature_id": e["feature_id"], "feature_sha256": e["old_feature_sha256"]}
            for e in entries
        ])
        if actual_pin != task["base"]["feature_sha256"]:
            raise EntryError("base_feature_mismatch",
                             "任务 base.feature_sha256（多目标聚合）与封存源实际 base 要素 SHA 不一致")
        actual_base_ref = aggregate_ref_sha(
            [{"feature_id": e["feature_id"], "baseline_ref": baseline_hash(e["base_feature"])}
             for e in entries], "baseline_ref")
        if actual_base_ref != task["base"]["baseline_ref"]:
            raise EntryError("base_ref_mismatch", "任务 base.baseline_ref 聚合值与封存源实际 base 要素不一致")
        actual_identity_ref = aggregate_ref_sha(
            [{"feature_id": e["feature_id"], "identity_ref": identity_hash(e["base_feature"])}
             for e in entries], "identity_ref")
        if actual_identity_ref != task["base"]["identity_ref"]:
            raise EntryError("base_identity_mismatch", "任务 base.identity_ref 聚合值与封存源实际 base 身份不一致")
    return entries


def apply_edit(task: dict, sealed: dict, work_root: Path):
    scope = task["scope"]
    year, level = scope["year"], scope["level"]
    feature_ids = task_feature_ids(task)

    # Preflight every target (missing row, duplicate/order, before-image mapping,
    # base pins) BEFORE creating any derived output or copying the sealed source.
    entries = _preflight_edit_entries(task, sealed, publish_mode=False)

    ensure_work_root_safe(work_root, sealed["root"])
    derived = work_root / "derived"
    assert_output_path_safe(work_root, sealed["root"], derived)
    derived.mkdir(parents=True, exist_ok=True)
    assert_output_path_safe(work_root, sealed["root"], derived)
    gpkg_dst = derived / f"T{year}.gpkg"
    cat_dst = derived / "catalog.sqlite"
    shutil.copyfile(sealed["base_gpkg"], gpkg_dst)
    shutil.copyfile(sealed["catalog"], cat_dst)

    # Update derived catalog properties for all targets in trusted order, one transaction.
    with closing(sqlite3.connect(str(cat_dst))) as cat:
        try:
            cat.execute("BEGIN")
            for entry in entries:
                feature_id = entry["feature_id"]
                target = entry["target"]
                props = dict(entry["base_feature"]["properties"])
                if target["field"] in ("name", "code"):
                    props[target["field"]] = target["new_value"]
                row = cat.execute(
                    "SELECT properties FROM feature WHERE year=? AND level=? AND feature_id=?",
                    (year, level, feature_id),
                ).fetchone()
                if row is None:
                    raise EntryError("source_invalid", f"派生目录缺失目标行：{feature_id}")
                stored = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                if not isinstance(stored, dict):
                    raise EntryError("source_invalid", "派生目录属性无效")
                for key in BASELINE_FIELDS:
                    if key in props:
                        stored[key] = props[key]
                cat.execute(
                    "UPDATE feature SET properties=? WHERE year=? AND level=? AND feature_id=?",
                    (json.dumps(stored, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                     year, level, feature_id),
                )
            cat.commit()
        except Exception:
            cat.rollback()
            raise

    # Update derived GPKG target rows only, one transaction over the trusted batch.
    with closing(sqlite3.connect(str(gpkg_dst))) as conn:
        info = column_info(conn, year, level)
        table = info["table"]
        rtree = f"rtree_{table}_{info['geom']}" if info["geom"] else None
        has_rtree = bool(rtree and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (rtree,)
        ).fetchone() is not None)
        if has_rtree:
            triggers = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)
            ).fetchall()]
            if not triggers:
                raise EntryError("rtree_update_unsupported", "存在 GPKG RTree 但无维护触发器，拒绝产生陈旧索引")
        try:
            conn.execute("BEGIN")
            for entry in entries:
                feature_id = entry["feature_id"]
                target = entry["target"]
                field = target["field"]
                old_value = target["old_value"]
                new_value = target["new_value"]
                fid = entry["base_fid"]
                updates = []
                params = []
                if field == "name":
                    primary = info["name"]
                    alias_candidates = ("县级", "地级") if level != "province" else ("省级",)
                    current = conn.execute(f'SELECT "{primary}" FROM "{table}" WHERE fid=?', (fid,)).fetchone()
                    if current is None:
                        raise EntryError("source_invalid", f"派生 GPKG 缺失目标行：{feature_id}")
                    updates.append(f'"{primary}"=?')
                    params.append(new_value)
                    for alias in alias_candidates:
                        if alias in info["columns"]:
                            val = conn.execute(f'SELECT "{alias}" FROM "{table}" WHERE fid=?', (fid,)).fetchone()
                            if val is not None and _plain_text(val[0]) == old_value:
                                updates.append(f'"{alias}"=?')
                                params.append(new_value)
                elif field == "code":
                    primary = info["code"]
                    alias_candidates = ("县级码", "地级码") if level != "province" else ()
                    updates.append(f'"{primary}"=?')
                    params.append(new_value)
                    for alias in alias_candidates:
                        if alias in info["columns"] and alias != primary:
                            val = conn.execute(f'SELECT "{alias}" FROM "{table}" WHERE fid=?', (fid,)).fetchone()
                            if val is not None and _plain_text(val[0]) == old_value:
                                updates.append(f'"{alias}"=?')
                                params.append(new_value)
                else:
                    if not info["geom"]:
                        raise EntryError("geometry_edit_unsupported", "GPKG 无几何列")
                    geometry = validate_geometry_value(new_value)
                    blob = encode_gpkg_geometry(geometry)
                    updates.append(f'"{info["geom"]}"=?')
                    params.append(blob)
                params.append(fid)
                result = conn.execute(f'UPDATE "{table}" SET ' + ", ".join(updates) + " WHERE fid=?", params)
                if result.rowcount != 1:
                    raise EntryError("source_invalid", f"派生 GPKG 目标行更新失败：{feature_id}")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    # Reload actual derived after-images for every target and bind edit context.
    out_targets = []
    for entry in entries:
        feature_id = entry["feature_id"]
        target = entry["target"]
        field = target["field"]
        new_value = target["new_value"]
        next_feature_info = load_feature(gpkg_dst, cat_dst, year, level, feature_id)
        next_feature = next_feature_info["feature"]
        if field in ("name", "code") and next_feature["properties"].get(field) != new_value:
            raise EntryError("edit_failed", "派生要素未反映目标新值")
        if next_feature["properties"].get("featureId") != feature_id:
            raise EntryError("edit_failed", "派生要素 featureId 被改变")
        out_targets.append({
            "feature_id": feature_id,
            "target": target,
            "base_fid": entry["base_fid"],
            "base_feature": entry["base_feature"],
            "next_feature": next_feature,
            "old_feature_sha256": entry["old_feature_sha256"],
            "new_feature_sha256": feature_sha256(next_feature),
        })
    new_by_id = {item["feature_id"]: item["new_feature_sha256"] for item in out_targets}
    old_by_id = {item["feature_id"]: item["old_feature_sha256"] for item in out_targets}
    ctx = {
        "derived_gpkg": str(gpkg_dst),
        "derived_catalog": str(cat_dst),
        "targets": out_targets,
        "new_feature_sha256_by_id": new_by_id,
        "old_feature_sha256_by_id": old_by_id,
    }
    if len(out_targets) == 1:
        first = out_targets[0]
        ctx.update({
            "base_feature": first["base_feature"],
            "next_feature": first["next_feature"],
            "base_fid": first["base_fid"],
            "old_feature_sha256": first["old_feature_sha256"],
            "new_feature_sha256": first["new_feature_sha256"],
        })
    else:
        ctx["new_feature_sha256"] = feature_set_sha256(new_by_id)
        ctx["old_feature_sha256"] = feature_set_sha256(old_by_id)
    return ctx


# ---------------------------------------------------------------------------
# Parent guard (explicit trusted offline mapping, no code-prefix slicing)
# ---------------------------------------------------------------------------


def parent_index_pin(doc: dict) -> str:
    return sha256_text(canonical_json(doc))


def derive_trusted_parent_index(task: dict, sealed: dict, edit_ctx: dict):
    """Derive a same-year trusted parent index in-process from sealed same-year data.

    Explicit exact parent fields only; never code/name slicing or historical
    guesses.  A plain JSON PASS/index from a task or job file is never accepted.
    Supports a trusted-order multi-target batch (one mapping/parent set per job).
    """
    scope = task["scope"]
    year, level = scope["year"], scope["level"]
    feature_ids = task_feature_ids(task)
    base_fids = {}
    if isinstance(edit_ctx, dict) and isinstance(edit_ctx.get("targets"), list):
        for item in edit_ctx["targets"]:
            if (isinstance(item, dict) and isinstance(item.get("feature_id"), str)
                    and item.get("base_fid") is not None):
                base_fids[item["feature_id"]] = item["base_fid"]
    if (len(feature_ids) == 1 and feature_ids[0] not in base_fids
            and isinstance(edit_ctx, dict) and edit_ctx.get("base_fid") is not None):
        base_fids[feature_ids[0]] = edit_ctx["base_fid"]
    if any(fid not in base_fids for fid in feature_ids):
        raise EntryError("parent_affiliation_unverified", "缺少目标 base fid，无法派生同年父属索引")
    if level not in PARENT_LEVEL:
        raise EntryError("parent_guard_unsupported_level", "父属校验仅支持 county/prefecture")
    parent_level = PARENT_LEVEL[level]
    gpkg = Path(sealed["base_gpkg"])
    catalog = Path(sealed["catalog"])
    if file_sha256(gpkg) != task["source"]["files"][task["source"]["base_gpkg"]]:
        raise EntryError("parent_source_mismatch", "封存父源(base GPKG)实际 SHA 与源封存 pin 不一致")
    if level == "county":
        child_code_col, child_name_col = "地级码", "地级"
        parent_table = f"T{year}_prefecture"
        parent_code_cols = ("地级码", "区划码")
        parent_name_cols = ("地名", "地级")
    else:
        child_code_col, child_name_col = "省级码", "省级"
        parent_table = f"T{year}_province"
        parent_code_cols = ("省级码",)
        parent_name_cols = ("省", "省级")
    parents_by_id = {}
    parent_fids_by_child = {}
    mapping = {}
    with closing(connect_ro(gpkg)) as conn:
        conn.row_factory = sqlite3.Row
        child_info = column_info(conn, year, level)
        if child_code_col not in child_info["columns"] or child_name_col not in child_info["columns"]:
            raise EntryError("parent_affiliation_unverified",
                             f"{child_info['table']} 缺少显式父属字段 {child_code_col}/{child_name_col}")
        parent_columns = table_columns(conn, parent_table)
        if not parent_columns:
            raise EntryError("parent_affiliation_unverified", f"封存源缺少父层表 {parent_table}")
        code_cols = [c for c in parent_code_cols if c in parent_columns]
        name_cols = [c for c in parent_name_cols if c in parent_columns]
        if not code_cols or not name_cols:
            raise EntryError("parent_affiliation_unverified", "父层缺少显式父代码/名称字段")
        code_clause = " OR ".join(f'"{c}"=?' for c in code_cols)
        name_clause = " OR ".join(f'"{c}"=?' for c in name_cols)
        for feature_id in feature_ids:
            base_fid = base_fids[feature_id]
            child_row = conn.execute(
                f'SELECT "{child_code_col}" AS pcode, "{child_name_col}" AS pname FROM "{child_info["table"]}" WHERE fid=?',
                (base_fid,),
            ).fetchone()
            if child_row is None:
                raise EntryError("source_invalid", f"封存源缺少目标行：{feature_id}")
            child_parent_code = _plain_text(child_row["pcode"])
            child_parent_name = _plain_text(child_row["pname"])
            if not child_parent_code or not child_parent_name:
                raise EntryError("parent_affiliation_unverified", "目标行显式父属代码/名称为空")
            rows = conn.execute(
                f'SELECT fid FROM "{parent_table}" WHERE ({code_clause}) AND ({name_clause})',
                [*([child_parent_code] * len(code_cols)), *([child_parent_name] * len(name_cols))],
            ).fetchall()
            if len(rows) != 1:
                raise EntryError("parent_affiliation_unverified",
                                 f"显式父层字段命中 {len(rows)} 行（必须唯一，禁止按码前缀猜）")
            parent_fid = int(rows[0]["fid"])
            parent_fids_by_child[feature_id] = parent_fid
            with closing(connect_ro(catalog)) as cat:
                prow = cat.execute(
                    "SELECT feature_id, properties FROM feature WHERE year=? AND level=? AND fid=?",
                    (year, parent_level, parent_fid),
                ).fetchone()
            if prow is None:
                raise EntryError("parent_affiliation_unverified", "父层目录身份缺失")
            parent_feature_id = _plain_text(prow[0])
            if not parent_feature_id:
                raise EntryError("parent_affiliation_unverified", "父层 featureId 为空")
            if parent_feature_id not in parents_by_id:
                parent_loaded = load_feature(gpkg, catalog, year, parent_level, parent_feature_id)
                parent_feature = parent_loaded["feature"]
                parent_props = parent_feature.get("properties") or {}
                if parent_props.get("year") != year or parent_props.get("level") != parent_level:
                    raise EntryError("parent_year_mismatch", "父要素 year/level 与任务同年层级不一致")
                try:
                    pgeom = shapely_shape(parent_feature.get("geometry"))
                    if pgeom.is_empty or not pgeom.is_valid or pgeom.geom_type not in ("Polygon", "MultiPolygon"):
                        raise ValueError("invalid parent geometry")
                except Exception as exc:
                    raise EntryError("parent_geometry_invalid", f"父几何无效：{exc}") from exc
                parents_by_id[parent_feature_id] = parent_feature
            mapping[feature_id] = parent_feature_id
    doc = {
        "schema": TRUSTED_PARENT_INDEX_SCHEMA,
        "year": year,
        "baseVersion": task["base"]["version"],
        "source": {"kind": task["parent_guard"]["source_kind"]},
        "parents": [{"id": fid, "year": year, "feature": parents_by_id[fid]}
                    for fid in sorted(parents_by_id)],
        "mapping": {fid: mapping[fid] for fid in feature_ids},
    }
    pin = parent_index_pin(doc)
    targets = [
        {
            "feature_id": fid,
            "base_fid": base_fids[fid],
            "parent_id": mapping[fid],
            "parent_feature": parents_by_id[mapping[fid]],
            "parent_fid": parent_fids_by_child[fid],
        }
        for fid in feature_ids
    ]
    result = {"doc": doc, "pin": pin, "targets": targets}
    if len(feature_ids) == 1:
        result.update({
            "parent_id": targets[0]["parent_id"],
            "parent_feature": targets[0]["parent_feature"],
            "parent_fid": targets[0]["parent_fid"],
        })
    return result


def run_parent_guard(task: dict, sealed: dict, edit_ctx: dict):
    scope = task["scope"]
    year, level = scope["year"], scope["level"]
    feature_ids = task_feature_ids(task)
    pg = task["parent_guard"]
    if pg["year"] != year or pg["expected_base_version"] != task["base"]["version"]:
        raise EntryError("year_mismatch", "父属 job year/baseVersion 与任务不一致")
    derived = derive_trusted_parent_index(task, sealed, edit_ctx)
    pin = derived["pin"]
    if pin != pg["expected_parent_source_sha256"]:
        raise EntryError("parent_source_mismatch", "同进程从真实同年封存源重算的 canonical parent pin 与任务锁定不一致")
    if isinstance(edit_ctx, dict) and isinstance(edit_ctx.get("targets"), list):
        edit_targets = edit_ctx["targets"]
    else:
        edit_targets = [{
            "feature_id": feature_ids[0],
            "base_feature": edit_ctx["base_feature"],
            "next_feature": edit_ctx["next_feature"],
        }]
    if [entry.get("feature_id") for entry in edit_targets] != feature_ids:
        raise EntryError("parent_guard_required", "派生目标顺序/集合与可信 feature_ids 不一致")
    derived_by_id = {item["feature_id"]: item for item in derived["targets"]}
    changes = []
    for entry in edit_targets:
        fid = entry["feature_id"]
        before_feature = entry["base_feature"]
        after_feature = entry["next_feature"]
        if ((before_feature.get("properties") or {}).get("year") != year
                or (after_feature.get("properties") or {}).get("year") != year):
            raise EntryError("entity_year_mismatch", "目标要素 before/after year 与 job.year 不一致")
        changes.append({"id": fid, "before": before_feature, "after": after_feature})
    actual_after_sha = parent_guard_after_sha256(changes)
    if actual_after_sha != pg["expected_after_sha256"]:
        raise EntryError("guard_after_mismatch", "同进程从真实派生后像计算的 after digest 与任务锁定不一致")
    job_id = task["job"]["job_id"]
    index_binding = {
        "jobId": job_id,
        "parentIndexId": pg["parent_index_id"],
        "year": year,
        "baseVersion": task["base"]["version"],
        "targetIds": feature_ids,
        "afterSha256": actual_after_sha,
        "parentSourceSha256": pin,
    }
    results = []
    errors = []
    allowed_all = True
    for entry in edit_targets:
        fid = entry["feature_id"]
        before_feature = entry["base_feature"]
        after_feature = entry["next_feature"]
        parent_item = derived_by_id[fid]
        parent_feature = parent_item["parent_feature"]
        parent_id = parent_item["parent_id"]
        try:
            parent_geom = shapely_shape(parent_feature.get("geometry"))
            before_geom = shapely_shape(before_feature.get("geometry"))
            after_geom = shapely_shape(after_feature.get("geometry"))
        except Exception as exc:
            raise EntryError("child_geometry_invalid", f"目标几何无效：{exc}") from exc
        if (before_geom.is_empty or after_geom.is_empty
                or not before_geom.is_valid or not after_geom.is_valid
                or before_geom.geom_type not in ("Polygon", "MultiPolygon")
                or after_geom.geom_type not in ("Polygon", "MultiPolygon")):
            raise EntryError("child_geometry_invalid", "目标几何为空或无效")
        parent_area = float(parent_geom.area)
        before_area = float(before_geom.area)
        after_area = float(after_geom.area)
        before_outside = before_geom.difference(parent_geom)
        after_outside = after_geom.difference(parent_geom)
        new_outside = after_outside if before_outside.is_empty else after_outside.difference(before_outside)
        new_outside_area = 0.0 if new_outside.is_empty else float(new_outside.area)
        before_outflow = 0.0 if before_outside.is_empty else float(before_outside.area)
        after_outflow = 0.0 if after_outside.is_empty else float(after_outside.area)
        tolerance = max(
            TOL_OVERLAP_MIN,
            TOL_AREA_REL * max(parent_area, before_area, after_area, TOL_MIN_AREA),
        )
        allowed = new_outside_area <= tolerance
        allowed_all = allowed_all and allowed
        entry_result = {
            "childId": fid,
            "parentId": parent_id,
            "parentAreaDeg2": parent_area,
            "beforeAreaDeg2": before_area,
            "afterAreaDeg2": after_area,
            "beforeOutflowDeg2": before_outflow,
            "afterOutflowDeg2": after_outflow,
            "newOutsideAreaDeg2": new_outside_area,
            "toleranceDeg2": tolerance,
            "allowed": allowed,
        }
        results.append(entry_result)
        if not allowed:
            errors.append({
                "code": "parent_boundary_crossed",
                "message": f"child {fid} adds {new_outside_area} deg2 new area outside trusted parent {parent_id}",
                **entry_result,
            })
    result = {
        "schema": PARENT_GUARD_SCHEMA,
        "ok": allowed_all,
        "status": "passed" if allowed_all else "rejected",
        "trustedSource": True,
        "source": {
            "trusted": True,
            "kind": task["parent_guard"]["source_kind"],
            "sha256": pin,
            "parentIndexSha256": pin,
            "issuedInProcess": True,
            "parentIndexId": pg["parent_index_id"],
        },
        "binding": index_binding,
        "results": results,
        "errors": errors,
        "tolerance": {
            "OVERLAP_MIN_DEG2": TOL_OVERLAP_MIN,
            "AREA_REL_TOL": TOL_AREA_REL,
            "MIN_AREA": TOL_MIN_AREA,
        },
    }
    return result


# ---------------------------------------------------------------------------
# State / receipt helpers
# ---------------------------------------------------------------------------


def write_json_atomic(path: Path, payload, *, canonical=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (canonical_bytes(payload) if canonical else (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return data


def safe_receipt_error_code(code: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._:-]+", "_", str(code or "unknown"))[:64]
    return text if SAFE_CODE_RE.fullmatch(text) else "unknown"


def d1_item_id(task: dict):
    proposal_id = task["job"]["proposal_id"]
    if task["job"]["job_id"].startswith("publish:topology:"):
        return f"topology:{proposal_id}"
    return proposal_id


def base_receipt(task: dict, sealed: dict):
    feature_ids = task_feature_ids(task)
    targets = task_targets(task)
    target_receipts = [{
        "feature_id": target["feature_id"],
        "field": target["field"],
        "old_value_sha256": None if target["old_value"] is None else sha256_text(target["old_value"]),
        "new_value_sha256": sha256_text(target["new_value"]),
    } for target in targets]
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "kind": JOB_SCHEMA,
        "job_id": task["job"]["job_id"],
        "proposal_id": task["job"]["proposal_id"],
        "job_version": task["job"]["version"],
        "review_id": task["job"]["review_id"],
        "idempotency_key": task["idempotency_key"],
        "server_command_text": task["job"]["command_text"],
        "scope": task["scope"],
        "feature_ids": feature_ids,
        "target": target_receipts[0],
        "base": task["base"],
        "source": {
            "root": sealed["root"],
            "files": sealed["files"],
            "sealed_read_only": True,
        },
        "export_binding": {
            "task_origin": (task.get("_binding") or {}).get("task_origin"),
            "export_digest_sha256": (task.get("_binding") or {}).get("export_digest_sha256"),
            "export_provenance": (task.get("_binding") or {}).get("export_provenance"),
            "credential_id": (task.get("_binding") or {}).get("credential_id"),
            "credential_expires_at": (task.get("_binding") or {}).get("credential_expires_at"),
            "export_raw_sha256": (task.get("_binding") or {}).get("export_raw_sha256"),
            "package_response_sha256": (task.get("_binding") or {}).get("package_response_sha256"),
            "local_config_sha256": (task.get("_binding") or {}).get("local_config_sha256"),
            "normalized_task_sha256": (task.get("_binding") or {}).get("normalized_task_sha256"),
            "fixture": (task.get("_binding") or {}).get("fixture"),
            "expected_after_sha256": (task.get("_binding") or {}).get("expected_after_sha256"),
            "geometry_before_sha256": (task.get("_binding") or {}).get("geometry_before_sha256"),
            "geometry_before_by_id": (task.get("_binding") or {}).get("geometry_before_by_id"),
            "export_request": (task.get("_binding") or {}).get("fetch"),
        },
        "status": STATUS_PENDING,
        "stage": None,
        "attempt": 1,
        "published": False,
        "checks": {},
        "error": None,
        "d1_readback_payload": None,
        "boundaries": {
            "source_modified": False,
            "derived_only_under_work_root": True,
            "credentials_read": True,
            "credentials_logged": False,
            "credential_value_stored": False,
            "browser_session_used": False,
            "browser_script_executed": False,
            "user_free_text_in_command": False,
            "arbitrary_text_executed": False,
            "git_written": False,
            "f3_or_z_written": False,
            "real_cloud_write": False,
        },
    }
    if len(feature_ids) > 1:
        receipt["targets"] = target_receipts
    return receipt


def load_state(state_path: Path):
    if not state_path.is_file():
        return None
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EntryError("state_invalid", f"state 文件无效：{exc}") from exc


def save_state(state_path: Path, state: dict):
    write_json_atomic(state_path, state)


class JobLock:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "job.lock"
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self.fd, f"pid={os.getpid()} time={int(time.time())}\n".encode())
        except FileExistsError as exc:
            raise EntryError("job_locked", "同一 job 已有运行中的本地入口（无驻留进程；请确认后清理过期锁）") from exc
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# Mainline fixed CLI wrappers (argv arrays, shell=False)
# ---------------------------------------------------------------------------


def validate_ops_args(args, *, fixture=None):
    if fixture is None:
        fixture = bool(getattr(args, "fixture", False))
    if not isinstance(args.bucket, str) or not BUCKET_RE.fullmatch(args.bucket):
        raise EntryError("ops_config_invalid", "--bucket 格式无效")
    if not isinstance(args.endpoint_url, str) or not ENDPOINT_RE.fullmatch(args.endpoint_url):
        raise EntryError("ops_config_invalid", "--endpoint-url 格式无效")
    try:
        aws_cli = json.loads(args.aws_cli_json)
    except ValueError as exc:
        raise EntryError("ops_config_invalid", "--aws-cli-json 必须是 JSON argv 列表") from exc
    if not isinstance(aws_cli, list) or not aws_cli or not all(isinstance(x, str) and x for x in aws_cli):
        raise EntryError("ops_config_invalid", "--aws-cli-json 必须是非空字符串数组")
    if not fixture:
        exe = aws_cli[0]
        if len(aws_cli) != 1 or os.path.basename(exe).lower() not in ("aws", "aws.exe"):
            raise EntryError("ops_config_invalid", "生产发布仅允许标准 aws CLI 可执行文件（单个 argv，不允许自定义参数）")
    return {
        "bucket": args.bucket,
        "endpoint_url": args.endpoint_url,
        "aws_cli_json": json.dumps(aws_cli, ensure_ascii=False, separators=(",", ":")),
        "command_timeout": str(getattr(args, "command_timeout", 60)),
    }


def run_fixed(argv, *, cwd, env, timeout=180):
    try:
        proc = subprocess.run(
            argv, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise EntryError("mainline_timeout", f"固定 CLI 超时：{Path(argv[2]).name if len(argv) > 2 else argv[0]}") from exc
    except OSError as exc:
        raise EntryError("mainline_exec_failed", f"固定 CLI 无法执行：{exc}") from exc
    out = proc.stdout.decode("utf-8", "replace").strip()
    err = proc.stderr.decode("utf-8", "replace").strip()
    payload = None
    for text in (out, err):
        if not text:
            continue
        try:
            payload = json.loads(text)
            break
        except ValueError:
            continue
    return {"rc": proc.returncode, "stdout": out, "stderr": err, "json": payload, "argv": list(argv)}


def write_config_paths(work_root: Path, sealed: dict, derived: dict):
    ensure_work_root_safe(work_root, sealed["root"])
    cfg_dir = work_root / "config"
    graded = work_root / "empty-graded"
    island = work_root / "empty-island"
    for d in (cfg_dir, graded, island):
        assert_output_path_safe(work_root, sealed["root"], d)
        d.mkdir(parents=True, exist_ok=True)
        assert_output_path_safe(work_root, sealed["root"], d)
    cfg = {
        "CTAMAP_CATALOG": str(Path(derived["derived_catalog"]).resolve()),
        "CTAMAP_R1_GPKG_DIR": str(Path(derived["derived_gpkg"]).resolve().parent),
        "CTAMAP_R2_GPKG_DIR": str(Path(derived["derived_gpkg"]).resolve().parent),
        "CTAMAP_GRADED_DIR": str(graded.resolve()),
        "CTAMAP_ISLAND_DIR": str(island.resolve()),
    }
    path = cfg_dir / "paths.json"
    write_json_atomic(path, cfg)
    return path


def command_string(parts):
    # Every token here is fixed or vetted (safe ids/paths/hashes); no user free text.
    return " ".join(parts)


def quote_arg(value: str) -> str:
    if not isinstance(value, str) or CONTROL_RE.search(value) or "\x00" in value or "\n" in value or "\r" in value:
        raise EntryError("command_token_invalid", "命令参数包含控制字符")
    if "'" in value:
        raise EntryError("command_token_invalid", "命令参数包含不支持的引号")
    if re.fullmatch(r"[A-Za-z0-9_./:\\=:@+-]+", value):
        return value
    return "'" + value + "'"


def history_overlay_cli_args(task: dict, work_root: Path) -> list[str]:
    cfg = task.get("_history") if isinstance(task, dict) else None
    if not cfg:
        return []
    out_dir = Path(os.path.abspath(str(work_root))) / "ops" / "history-overlay"
    args = [
        "--history-source-root", cfg["source_root"],
        "--history-source-manifest", cfg["source_manifest"],
        "--history-source-manifest-sha256", cfg["source_manifest_sha256"],
        "--history-version", cfg["version"],
        "--history-overlay-out", str(out_dir),
    ]
    if cfg.get("parent_meta"):
        args += ["--history-parent-meta", cfg["parent_meta"]]
    return args


def build_commands(task: dict, work_root: Path, sealed: dict, ops: dict, args, *, plan_sha=None):
    repo = Path(args.repo).resolve()
    runner_path = repo / "web-next" / "tools" / "ctamap_admin_publish.py"
    work_abs = Path(os.path.abspath(str(work_root)))
    origin = getattr(args, "export_origin", None) or "https://www.shengshixian.com"
    fixture = bool(getattr(args, "fixture", False))
    transport_flags = [
        "--export-origin", quote_arg(origin),
        "--credential-stdin",
    ]
    if fixture:
        fixture_path = getattr(args, "fixture_export_file", None)
        transport_flags += ["--fixture"]
        if fixture_path:
            transport_flags += ["--fixture-export-file", quote_arg(str(fixture_path))]
    base_flags = [
        quote_arg(runner_path.as_posix()),
        "--schema", JOB_SCHEMA,
        "--job", task["job"]["job_id"],
        "--proposal", str(task["job"]["proposal_id"]),
        "--version", str(task["job"]["version"]),
        *transport_flags,
        "--local-config", quote_arg(str((work_abs / "inputs" / "local-config.json"))),
        "--work-root", quote_arg(str(work_abs)),
        "--repo", quote_arg(repo.as_posix()),
        "--bucket", ops["bucket"],
        "--endpoint-url", ops["endpoint_url"],
        "--aws-cli-json", quote_arg(ops["aws_cli_json"]),
        "--command-timeout", quote_arg(ops["command_timeout"]),
    ]
    prefix = ["python", "-I", "-B"]
    commands = {
        "verify": command_string(prefix + base_flags + ["--stage", STAGE_VERIFY]),
    }
    if plan_sha:
        commands["publish"] = command_string(
            prefix + base_flags + ["--stage", STAGE_PUBLISH, "--cloud-workstation",
                                   "--publish-plan-sha256", plan_sha]
        )
        plan_report = str((work_abs / "plan" / "plan-report.json"))
        package_dir = str((work_abs / "plan" / "package"))
        version_sha = task["_version_sha"] if "_version_sha" in task else None
        rb_args = prefix + [
            quote_arg(str((repo / "web-next" / "tools" / "ctamap_native_publish_ops.py").as_posix())),
            "publish",
            "--bucket", ops["bucket"],
            "--endpoint-url", ops["endpoint_url"],
            "--work-dir", quote_arg(str((work_abs / "ops" / "tmp"))),
            "--package-dir", quote_arg(package_dir),
            "--verified-list", quote_arg(plan_report),
            "--version-sha", quote_arg(str(version_sha or "<VERSION_SHA>")),
            "--require-publication-binding", "--apply", "--plan-sha256", plan_sha,
        ]
        h_args = history_overlay_cli_args(task, work_abs)
        if h_args:
            prefixed = []
            for index, value in enumerate(h_args):
                if index > 0 and h_args[index - 1] in (
                    "--history-source-root", "--history-source-manifest", "--history-parent-meta",
                    "--history-overlay-out",
                ):
                    prefixed.append(quote_arg(value))
                else:
                    prefixed.append(value)
            rb_args.extend(prefixed)
        commands["mainline_publish_preview"] = command_string(rb_args)
        commands["readback_record"] = command_string(
            prefix + base_flags + ["--stage", STAGE_READBACK, "--readback-json", "\"<READBACK_JSON>\""]
        )
    return commands


def build_readback_curl_commands(task: dict):
    scope = task["scope"]
    feature_ids = task_feature_ids(task)
    year, level = scope["year"], scope["level"]
    province = scope["province"] if level != "province" else "all"
    # §5 step 9 existing readback shape; values are vetted ids only.
    result = {
        "meta": [f"curl -fsS https://{h}/api/native-features-meta" for h in ("shengshixian.com", "www.shengshixian.com")],
        "feature": [
            f"curl -fsS 'https://{h}/api/native-features?year={year}&level={level}&province={province}&featureId={feature_ids[0]}'"
            for h in ("shengshixian.com", "www.shengshixian.com")
        ],
    }
    if len(feature_ids) > 1:
        result["features"] = [
            [
                f"curl -fsS 'https://{h}/api/native-features?year={year}&level={level}&province={province}&featureId={fid}'"
                for h in ("shengshixian.com", "www.shengshixian.com")
            ]
            for fid in feature_ids
        ]
    return result


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------


def _fail(task, sealed, receipt, state, state_path, code, message, *, stage, exit_code=2, retryable=False, detail=None):
    safe_code = safe_receipt_error_code(code)
    receipt["status"] = STATUS_FAILED
    receipt["published"] = False
    receipt["stage"] = stage
    receipt["error"] = {
        "code": safe_code,
        "message": message,
        "stage": stage,
        "retryable": bool(retryable),
        "detail": detail or {},
    }
    receipt["d1_readback_payload"] = {
        "id": d1_item_id(task),
        "version": task["job"]["version"],
        "status": "failed",
        "failureCode": safe_code,
    }
    if state is None:
        state = {
            "schema": "ctamap.admin-publish-local-state.v1",
            "job_id": task["job"]["job_id"],
            "proposal_id": task["job"]["proposal_id"],
            "job_version": task["job"]["version"],
            "review_id": task["job"]["review_id"],
            "idempotency_key": task["idempotency_key"],
            "task_sha256": state_task_sha(task),
            "attempt": 1,
            "cloud_write_started": False,
            "ops": None,
        }
    state["status"] = STATUS_FAILED
    state["stage"] = stage
    state["published"] = False
    state["error"] = receipt["error"]
    state["receipt_sha256"] = sha256_bytes(canonical_bytes(receipt))
    save_state(state_path, state)
    write_json_atomic(state_path.parent.parent / "job" / "receipt.json", receipt)
    return {"ok": False, "rc": exit_code, "status": STATUS_FAILED, "error": receipt["error"],
            "receipt": receipt, "receipt_path": str(state_path.parent.parent / "job" / "receipt.json")}


def _finalize_ok(receipt, state, state_path, work_root, *, status, stage):
    receipt["status"] = status
    receipt["stage"] = stage
    receipt["published"] = status == STATUS_PUBLISHED
    receipt["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    receipt["receipt_sha256"] = sha256_bytes(canonical_bytes({k: v for k, v in receipt.items() if k != "receipt_sha256"}))
    if state is not None:
        state["status"] = status
        state["stage"] = stage
        state["published"] = status == STATUS_PUBLISHED
        state["receipt_sha256"] = receipt["receipt_sha256"]
        state["error"] = receipt.get("error")
        save_state(state_path, state)
    write_json_atomic(work_root / "job" / "receipt.json", receipt)
    return receipt


def validate_plan_publication(task: dict, plan_payload: dict, plan_out: Path, binding_info: dict) -> dict:
    producer = plan_payload.get("producer") or {}
    version_ref = producer.get("version") or {}
    version_key = version_ref.get("key")
    version_sha = version_ref.get("sha256")
    if (not isinstance(version_key, str)
            or not re.fullmatch(r"native-features/updates/versions/[0-9a-f]{64}[.]json", version_key)
            or not isinstance(version_sha, str) or not SHA_RE.fullmatch(version_sha)):
        raise EntryError("plan_publication_missing", "producer 未返回绑定目标路径的不可变 version 对象")
    package_root = plan_out.resolve()
    version_path = (package_root / version_key).resolve()
    if package_root not in version_path.parents or not version_path.is_file():
        raise EntryError("plan_publication_missing", "producer version 对象缺失")
    version_bytes = version_path.read_bytes()
    if sha256_bytes(version_bytes) != version_sha:
        raise EntryError("plan_publication_missing", "producer version 对象 SHA 不一致")
    version_doc = json.loads(version_bytes.decode("utf-8"))
    if not isinstance(version_doc, dict) or version_doc.get("schema") != "ctamap-native-feature-updates-v1":
        raise EntryError("plan_publication_mismatch", "producer version schema 无效")
    publication = version_doc.get("publication")
    expected_keys = {
        "schema", "job_id", "job_version", "export_digest_sha256", "base_root_version",
        "base_active_version", "parent_version", "scope_key", "manifest_sha256",
        "patch_collection_sha256",
    }
    if not isinstance(publication, dict) or set(publication) != expected_keys:
        raise EntryError("plan_publication_mismatch", "producer version 缺少/多出 publication 绑定字段")
    inputs = binding_info.get("publication_inputs") or {}
    expected_scope = f"{task['scope']['year']}/{task['scope']['level']}"
    if (publication.get("schema") != "ctamap.native-publication-binding.v1"
            or publication.get("job_id") != inputs.get("job_id")
            or publication.get("job_version") != inputs.get("job_version")
            or publication.get("export_digest_sha256") != inputs.get("export_digest_sha256")
            or publication.get("base_root_version") != inputs.get("base_root_version")
            or publication.get("base_active_version") != inputs.get("base_active_version")
            or publication.get("parent_version") != version_doc.get("parentVersion")
            or publication.get("parent_version") != task["base"].get("parent_version")
            or publication.get("scope_key") != expected_scope):
        raise EntryError("plan_publication_mismatch", "producer version publication 与 job/export/base/父链不一致")
    scopes = version_doc.get("scopes")
    if not isinstance(scopes, dict) or list(scopes) != [expected_scope]:
        raise EntryError("plan_publication_mismatch", "producer version 必须仅包含本 job 单一 scope")
    scope_ref = scopes[expected_scope]
    if not isinstance(scope_ref, dict) or not isinstance(scope_ref.get("key"), str):
        raise EntryError("plan_publication_mismatch", "producer version scope 引用无效")
    manifest_path = (package_root / scope_ref["key"]).resolve()
    if package_root not in manifest_path.parents or not manifest_path.is_file():
        raise EntryError("plan_publication_mismatch", "producer manifest 对象缺失")
    manifest_bytes = manifest_path.read_bytes()
    manifest_sha = sha256_bytes(manifest_bytes)
    if manifest_sha != scope_ref.get("sha256") or manifest_sha != publication.get("manifest_sha256"):
        raise EntryError("plan_publication_mismatch", "producer manifest SHA 与 version/publication 不一致")
    manifest_doc = json.loads(manifest_bytes.decode("utf-8"))
    patches = manifest_doc.get("patches") if isinstance(manifest_doc, dict) else None
    if not isinstance(patches, list) or not patches:
        raise EntryError("plan_publication_mismatch", "producer manifest patches 缺失")
    manifest_feature_ids = [
        item.get("featureId") if isinstance(item, dict) else None for item in patches
    ]
    expected_feature_ids = task_feature_ids(task)
    if (any(not isinstance(fid, str) or not fid for fid in manifest_feature_ids)
            or len(manifest_feature_ids) != len(expected_feature_ids)
            or len(set(manifest_feature_ids)) != len(manifest_feature_ids)
            or set(manifest_feature_ids) != set(expected_feature_ids)):
        raise EntryError("plan_publication_mismatch",
                         "producer manifest patch 集合必须精确等于本 job 可信目标集合（无缺行/重复/额外）")
    items = []
    for item in patches:
        if not isinstance(item, dict):
            raise EntryError("plan_publication_mismatch", "producer manifest patch 项无效")
        items.append({"featureId": item.get("featureId"), "patchId": item.get("patchId"), "sha256": item.get("sha256")})
    items.sort(key=lambda row: (row["featureId"], row["patchId"], row["sha256"]))
    patch_collection_sha = sha256_text(canonical_json(items))
    if patch_collection_sha != publication.get("patch_collection_sha256"):
        raise EntryError("plan_publication_mismatch", "producer patch_collection_sha256 不匹配")
    return {
        "version_key": version_key,
        "version_sha256": version_sha,
        "job_id": publication["job_id"],
        "job_version": publication["job_version"],
        "export_digest_sha256": publication["export_digest_sha256"],
        "base_root_version": publication["base_root_version"],
        "base_active_version": publication["base_active_version"],
        "parent_version": publication["parent_version"],
        "scope_key": publication["scope_key"],
        "manifest_sha256": manifest_sha,
        "patch_collection_sha256": patch_collection_sha,
    }


def stage_verify(task, sealed, work_root, state, state_path, args, ops):
    ensure_work_root_safe(work_root, sealed["root"])
    receipt = base_receipt(task, sealed)
    receipt["stage"] = STAGE_VERIFY
    receipt["checks"] = {"task_valid": True, "source_seal": True}

    # Edit only a new derived copy under work-root.
    try:
        edit_ctx = apply_edit(task, sealed, work_root)
    except EntryError as exc:
        return _fail(task, sealed, receipt, state, state_path, exc.code, exc.message,
                     stage=STAGE_VERIFY, exit_code=2, retryable=False)
    if len(task_feature_ids(task)) == 1:
        receipt["checks"]["derived_edit"] = {
            "ok": True,
            "base_feature_sha256": edit_ctx["old_feature_sha256"],
            "new_feature_sha256": edit_ctx["new_feature_sha256"],
            "base_fid": edit_ctx["base_fid"],
        }
    else:
        receipt["checks"]["derived_edit"] = {
            "ok": True,
            "features": [
                {
                    "feature_id": item["feature_id"],
                    "base_feature_sha256": item["old_feature_sha256"],
                    "new_feature_sha256": item["new_feature_sha256"],
                    "base_fid": item["base_fid"],
                }
                for item in edit_ctx["targets"]
            ],
        }
    receipt["derived"] = {
        "gpkg": edit_ctx["derived_gpkg"],
        "catalog": edit_ctx["derived_catalog"],
    }

    # Parent guard before check/plan/publish; missing/untrusted evidence fails closed.
    try:
        guard = run_parent_guard(task, sealed, edit_ctx)
    except EntryError as exc:
        return _fail(task, sealed, receipt, state, state_path, exc.code, exc.message,
                     stage=STAGE_VERIFY, exit_code=2, retryable=False)
    receipt["checks"]["parent_guard"] = guard
    receipt["parent_guard"] = {
        "source": guard["source"],
        "ok": guard["ok"],
        "status": guard["status"],
        "binding": guard.get("binding"),
    }
    if not guard["ok"]:
        err = guard["errors"][0] if guard["errors"] else {"code": "parent_guard_failed", "message": "parent guard rejected"}
        result = _fail(task, sealed, receipt, state, state_path, err["code"], err["message"],
                       stage=STAGE_VERIFY, exit_code=2, retryable=True, detail=err)
        result["d1_readback_payload"] = receipt["d1_readback_payload"]
        return result

    config_paths = write_config_paths(work_root, sealed, edit_ctx)
    env = dict(os.environ)
    env["CTAMAP_PATHS_FILE"] = str(config_paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    plan_out = work_root / "plan" / "package"
    plan_report_path = work_root / "plan" / "plan-report.json"
    summary_path = work_root / "plan" / "summary.json"
    if plan_out.exists():
        shutil.rmtree(plan_out)
    plan_out.parent.mkdir(parents=True, exist_ok=True)

    repo = Path(args.repo).resolve()
    plan_tool = repo / "web-next" / "tools" / "native_feature_update_plan.py"
    ops_tool = repo / "web-next" / "tools" / "ctamap_native_publish_ops.py"
    parent_root = work_root / "plan" / "parent-root"
    parent_root.mkdir(parents=True, exist_ok=True)
    base = task["base"]
    scope = task["scope"]
    common = [
        "--verified-list", str(work_root / "inputs" / "verified-list.json"),
        "--catalog", str(Path(sealed["catalog"]).resolve()),
        "--next-catalog", edit_ctx["derived_catalog"],
        "--base-gpkg", str(Path(sealed["base_gpkg"]).resolve()),
        "--next-gpkg", str(Path(edit_ctx["derived_gpkg"]).resolve()),
        "--base-version", base["version"],
        "--base-root-index-sha256", base["root_index_sha256"],
        "--base-manifest-sha256", base["manifest_sha256"],
        "--summary-out", str(summary_path),
    ]
    if base.get("parent_version"):
        if not sealed.get("parent_version"):
            raise EntryError("parent_version_missing", "任务声明 parent_version 但缺受控父版本文件")
        common.extend([
            "--parent-version-file", str(Path(sealed["parent_version"]).resolve()),
            "--parent-package-root", str(parent_root.resolve()),
            "--parent-version-sha", base["parent_version"],
        ])
    if task.get("scope_lock"):
        common.extend(["--scope-lock", task["scope_lock"]])
    publication_inputs = (task.get("_binding") or {}).get("publication_inputs") or {}
    common.extend([
        "--publication-job-id", publication_inputs["job_id"],
        "--publication-job-version", str(publication_inputs["job_version"]),
        "--publication-export-digest-sha256", publication_inputs["export_digest_sha256"],
        "--publication-base-root-version", publication_inputs["base_root_version"],
        "--publication-base-active-version", publication_inputs["base_active_version"],
    ])

    verified_targets = []
    for edit_target in edit_ctx["targets"]:
        target = edit_target["target"]
        field = target["field"]
        old_value = target["old_value"]
        new_value = target["new_value"]
        vtarget = {
            "year": scope["year"],
            "level": scope["level"],
            "province": scope["province"],
            "featureId": edit_target["feature_id"],
            "baseFid": edit_target["base_fid"],
            "nextFid": edit_target["base_fid"],
        }
        if field == "name":
            vtarget["fromName"] = old_value
            vtarget["toName"] = new_value
        elif field == "code":
            vtarget["fromCode"] = old_value
            vtarget["toCode"] = new_value
        verified_targets.append(vtarget)
    verified_list = {
        "schema": "ctamap-native-feature-verified-list-v1",
        "fixture": True if args.fixture else False,
        "targets": verified_targets,
    }
    write_json_atomic(work_root / "inputs" / "verified-list.json", verified_list)

    plan_cmd = [sys.executable, "-I", "-B", str(plan_tool), "plan", "--out", str(plan_out), *common]
    plan_run = run_fixed(plan_cmd, cwd=repo, env=env)
    plan_payload = plan_run["json"] or {}
    receipt["checks"]["plan_cli"] = {
        "rc": plan_run["rc"],
        "ok": bool(plan_payload.get("validation", {}).get("ok")),
        "conclusion": plan_payload.get("validation", {}).get("conclusion"),
        "errors": plan_payload.get("validation", {}).get("errors", [])[:20],
    }
    if plan_run["rc"] != 0 or not plan_payload.get("validation", {}).get("ok") or plan_payload.get("validation", {}).get("conclusion") != "accepted":
        errors = plan_payload.get("validation", {}).get("errors", [])
        code = errors[0].get("code") if errors else "mainline_plan_failed"
        message = errors[0].get("message") if errors else "mainline plan rejected"
        return _fail(task, sealed, receipt, state, state_path, code, message,
                     stage=STAGE_VERIFY, exit_code=2, retryable=True, detail={"errors": errors[:10]})

    write_json_atomic(plan_report_path, plan_payload)
    producer = plan_payload.get("producer") or {}
    binding = plan_payload.get("publicationBinding") or {}
    affected = plan_payload.get("affected") or []
    plan_base = plan_payload.get("baselineRoot") or {}
    if (plan_base.get("baseVersion") != base["version"]
            or plan_base.get("rootIndexSha256") != base["root_index_sha256"]
            or plan_base.get("manifestSha256") != base["manifest_sha256"]
            or plan_base.get("parentVersion") != base.get("parent_version")):
        return _fail(task, sealed, receipt, state, state_path, "baseline_root_mismatch",
                     "mainline plan baselineRoot pins 与任务锁定不一致", stage=STAGE_VERIFY,
                     exit_code=2, retryable=True)
    affected_by_id = {}
    for item in affected:
        fid = item.get("featureId") if isinstance(item, dict) else None
        if not isinstance(fid, str) or not fid or fid in affected_by_id:
            return _fail(task, sealed, receipt, state, state_path, "plan_target_missing",
                         "mainline plan affected 含重复/无效目标", stage=STAGE_VERIFY,
                         exit_code=2, retryable=True)
        affected_by_id[fid] = item
    if set(affected_by_id) != set(task_feature_ids(task)):
        return _fail(task, sealed, receipt, state, state_path, "plan_target_missing",
                     "mainline plan affected 必须精确覆盖可信目标集合（无缺行/额外）",
                     stage=STAGE_VERIFY, exit_code=2, retryable=True)
    target_affected = []
    for edit_target in edit_ctx["targets"]:
        fid = edit_target["feature_id"]
        item = affected_by_id.get(fid)
        if item is None:
            return _fail(task, sealed, receipt, state, state_path, "plan_target_missing",
                         f"mainline plan affected 未命中目标要素：{fid}", stage=STAGE_VERIFY,
                         exit_code=2, retryable=True)
        if item.get("oldFeatureSha256") != edit_target["old_feature_sha256"]:
            return _fail(task, sealed, receipt, state, state_path, "active_identity_base_mismatch",
                         "mainline 报告的 base 要素 SHA 与任务锁定旧版本不一致", stage=STAGE_VERIFY,
                         exit_code=2, retryable=True)
        if item.get("newFeatureSha256") != edit_target["new_feature_sha256"]:
            return _fail(task, sealed, receipt, state, state_path, "plan_new_sha_mismatch",
                         "mainline 报告的新要素 SHA 与派生结果不一致", stage=STAGE_VERIFY,
                         exit_code=2, retryable=True)
        target_affected.append(item)
    version_sha = binding.get("versionSha256") or (producer.get("version") or {}).get("sha256")
    if not isinstance(version_sha, str) or not SHA_RE.fullmatch(version_sha):
        return _fail(task, sealed, receipt, state, state_path, "plan_binding_missing",
                     "mainline plan 缺少 versionSha256", stage=STAGE_VERIFY, exit_code=2, retryable=True)
    try:
        publication_check = validate_plan_publication(
            task, plan_payload, plan_out, task.get("_binding") or {},
        )
    except EntryError as exc:
        return _fail(task, sealed, receipt, state, state_path, exc.code, exc.message,
                     stage=STAGE_VERIFY, exit_code=2, retryable=True)
    if publication_check["version_sha256"] != version_sha:
        return _fail(task, sealed, receipt, state, state_path, "plan_publication_mismatch",
                     "producer publication version SHA 与 plan versionSha256 不一致",
                     stage=STAGE_VERIFY, exit_code=2, retryable=True)
    receipt["checks"]["publication_binding"] = {"ok": True, **publication_check}

    # Create a fixed ops/dry-run work dir and run mainline dry-run with strict binding.
    ops_tmp = work_root / "ops" / "tmp"
    ops_tmp.mkdir(parents=True, exist_ok=True)
    dry_receipt_path = work_root / "ops" / "dry-run-receipt.json"
    dry_cmd = [
        sys.executable, "-B", str(ops_tool), "dry-run",
        "--bucket", ops["bucket"],
        "--endpoint-url", ops["endpoint_url"],
        "--aws-cli", ops["aws_cli_json"],
        "--work-dir", str(ops_tmp),
        "--package-dir", str(plan_out),
        "--verified-list", str(plan_report_path),
        "--version-sha", version_sha,
        "--require-publication-binding",
        "--receipt-out", str(dry_receipt_path),
        *history_overlay_cli_args(task, work_root),
    ]
    dry_run = run_fixed(dry_cmd, cwd=repo, env=env)
    dry_payload = dry_run["json"] or {}
    receipt["checks"]["dry_run"] = {
        "rc": dry_run["rc"],
        "ok": bool(dry_payload.get("ok")),
        "input_kind": dry_payload.get("input_kind"),
        "publication_binding_verified": dry_payload.get("publication_binding_verified"),
        "plan_sha256": dry_payload.get("plan_sha256"),
        "error": (dry_payload.get("error") or {}).get("code") if isinstance(dry_payload, dict) else None,
    }
    if dry_run["rc"] != 0 or not dry_payload.get("ok"):
        err = dry_payload.get("error") if isinstance(dry_payload, dict) else None
        code = (err or {}).get("code") or "dry_run_failed"
        message = (err or {}).get("message") or "mainline dry-run rejected"
        return _fail(task, sealed, receipt, state, state_path, code, message,
                     stage=STAGE_VERIFY, exit_code=2, retryable=True)
    if dry_payload.get("input_kind") != "topology_plan_report" or dry_payload.get("publication_binding_verified") is not True:
        return _fail(task, sealed, receipt, state, state_path, "publication_binding_verified_required",
                     "dry-run 未确认 topology plan publicationBinding", stage=STAGE_VERIFY,
                     exit_code=2, retryable=True)
    if task.get("_history"):
        hist = dry_payload.get("history_overlay")
        if (not isinstance(hist, dict)
                or hist.get("activeVersion") != version_sha
                or hist.get("parentVersion") != base.get("parent_version")
                or hist.get("baseVersion") != base["version"]
                or hist.get("rootIndexSha256") != base["root_index_sha256"]):
            return _fail(task, sealed, receipt, state, state_path, "history_overlay_missing",
                         "正常 admin dry-run 未生成与当前版本/基线绑定的累计历史 overlay", stage=STAGE_VERIFY,
                         exit_code=2, retryable=True)
        receipt["checks"]["history_overlay"] = {
            "ok": True, "activeVersion": hist.get("activeVersion"),
            "parentVersion": hist.get("parentVersion"), "baseVersion": hist.get("baseVersion"),
            "rootIndexSha256": hist.get("rootIndexSha256"),
            "overlay": hist.get("overlay"), "meta": hist.get("meta"),
            "overlayContentSha256": hist.get("overlayContentSha256"),
            "changesSha256": hist.get("changesSha256"), "counts": hist.get("counts"),
            "parentMetaMode": hist.get("parentMetaMode"),
        }
    dry_plan_sha = dry_payload["plan_sha256"]
    if not isinstance(dry_plan_sha, str) or not SHA_RE.fullmatch(dry_plan_sha):
        return _fail(task, sealed, receipt, state, state_path, "dry_run_plan_sha_invalid",
                     "dry-run plan_sha256 无效", stage=STAGE_VERIFY, exit_code=2, retryable=True)

    receipt["checks"]["check_plan"] = {
        "ok": True,
        "version_sha256": version_sha,
        "object_count": len(producer.get("objects") or []),
        "objects": [
            {"key": o.get("key"), "kind": o.get("kind"), "bytes": o.get("bytes"),
             "sha256": o.get("sha256"), "reused": bool(o.get("reused"))}
            for o in (producer.get("objects") or [])
        ],
        "affected": target_affected,
        "plan_report_sha256": file_sha256(plan_report_path),
        "validation_report_sha256": binding.get("validationReportSha256"),
    }
    receipt["plan_sha256"] = binding.get("versionSha256")
    receipt["version_sha256"] = version_sha
    receipt["dry_run_plan_sha256"] = dry_plan_sha
    receipt["expected_new_feature_sha256"] = edit_ctx["new_feature_sha256"]
    if len(task_feature_ids(task)) > 1:
        receipt["expected_new_feature_sha256_by_id"] = edit_ctx["new_feature_sha256_by_id"]
    task["_version_sha"] = version_sha
    receipt["commands"] = build_commands(task, work_root, sealed, ops, args, plan_sha=dry_plan_sha)

    binding_info = task.get("_binding") or {}
    state_data = {
        "schema": "ctamap.admin-publish-local-state.v1",
        "job_id": task["job"]["job_id"],
        "proposal_id": task["job"]["proposal_id"],
        "job_version": task["job"]["version"],
        "review_id": task["job"]["review_id"],
        "idempotency_key": task["idempotency_key"],
        "task_sha256": state_task_sha(task),
        "export_digest_sha256": binding_info.get("export_digest_sha256"),
        "export_provenance": binding_info.get("export_provenance"),
        "export_raw_sha256": binding_info.get("export_raw_sha256"),
        "local_config_sha256": binding_info.get("local_config_sha256"),
        "normalized_task_sha256": binding_info.get("normalized_task_sha256"),
        "task_origin": binding_info.get("task_origin"),
        "fixture": bool(binding_info.get("fixture")),
        "export_request": binding_info.get("fetch"),
        "credential_id": binding_info.get("credential_id"),
        "credential_expires_at": binding_info.get("credential_expires_at"),
        "geometry_before_sha256": binding_info.get("geometry_before_sha256"),
        "geometry_before_by_id": binding_info.get("geometry_before_by_id"),
        "status": STATUS_PENDING,
        "stage": "dry_run_verified",
        "attempt": int((state or {}).get("attempt") or 1),
        "version_sha256": version_sha,
        "dry_run_plan_sha256": dry_plan_sha,
        "expected_new_feature_sha256": edit_ctx["new_feature_sha256"],
        "expected_feature_sha256_by_id": edit_ctx.get("new_feature_sha256_by_id"),
        "parent_guard": {
            "ok": guard["ok"],
            "status": guard["status"],
            "source": guard["source"],
            "binding": guard["binding"],
            "results": guard["results"],
        },
        "expected_after_sha256": task["parent_guard"]["expected_after_sha256"],
        "expected_parent_source_sha256": task["parent_guard"]["expected_parent_source_sha256"],
        "ops": ops,
        "commands": receipt["commands"],
        "receipt_sha256": None,
        "cloud_write_started": False,
    }
    _finalize_ok(receipt, state_data, state_path, work_root, status=STATUS_PENDING, stage="dry_run_verified")
    return {"ok": True, "rc": 0, "status": STATUS_PENDING, "stage": "dry_run_verified",
            "dry_run_plan_sha256": dry_plan_sha, "version_sha256": version_sha,
            "receipt": receipt, "receipt_path": str(work_root / "job" / "receipt.json"),
            "commands": receipt["commands"]}


def state_task_sha(task: dict) -> str:
    if isinstance(task.get("_raw_sha256"), str):
        return task["_raw_sha256"]
    raw = task["raw"]
    return sha256_bytes(canonical_bytes(raw))


def recompute_sealed_edit(task, sealed):
    """Recompute actual base/after images from sealed source at publish time."""
    entries = _preflight_edit_entries(task, sealed, publish_mode=True)
    out_targets = []
    for entry in entries:
        out_targets.append({
            "feature_id": entry["feature_id"],
            "target": entry["target"],
            "base_fid": entry["base_fid"],
            "base_feature": entry["base_feature"],
            "next_feature": entry["next_feature"],
            "old_feature_sha256": entry["old_feature_sha256"],
            "new_feature_sha256": entry["new_feature_sha256"],
        })
    new_by_id = {item["feature_id"]: item["new_feature_sha256"] for item in out_targets}
    old_by_id = {item["feature_id"]: item["old_feature_sha256"] for item in out_targets}
    ctx = {
        "targets": out_targets,
        "new_feature_sha256_by_id": new_by_id,
        "old_feature_sha256_by_id": old_by_id,
    }
    if len(out_targets) == 1:
        first = out_targets[0]
        ctx.update({
            "base_feature": first["base_feature"],
            "next_feature": first["next_feature"],
            "base_fid": first["base_fid"],
            "old_feature_sha256": first["old_feature_sha256"],
            "new_feature_sha256": first["new_feature_sha256"],
        })
    else:
        ctx["new_feature_sha256"] = feature_set_sha256(new_by_id)
        ctx["old_feature_sha256"] = feature_set_sha256(old_by_id)
    return ctx


def stage_publish(task, sealed, work_root, state, state_path, args, ops, args_ns):
    ensure_work_root_safe(work_root, sealed["root"])
    receipt = base_receipt(task, sealed)
    receipt["stage"] = STAGE_PUBLISH
    if not args_ns.cloud_workstation:
        return _fail(task, sealed, receipt, state, state_path, "cloud_workstation_required",
                     "publish 只允许唯一云工位（--cloud-workstation）；fixture 仅替换假传输，不替代工位确认",
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True)
    if bool(args_ns.fixture) != bool(state.get("fixture")):
        return _fail(task, sealed, receipt, state, state_path, "fixture_mode_mismatch",
                     "publish 的 --fixture 模式必须与 verify 阶段一致，禁止混用合成/生产通道",
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True)
    binding_info = task.get("_binding") or {}
    if not binding_info or binding_info.get("task_origin") not in ("job_version_credential_https_export", "fixture_job_version_credential_export"):
        return _fail(task, sealed, receipt, state, state_path, "trusted_export_required",
                     "生产 publish 只接受已校验项目服务签名与在线批准的 export，拒绝自填 JSON",
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True)
    if (state.get("task_sha256") != state_task_sha(task)
            or state.get("idempotency_key") != task["idempotency_key"]
            or state.get("export_digest_sha256") != binding_info.get("export_digest_sha256")
            or state.get("local_config_sha256") != binding_info.get("local_config_sha256")
            or state.get("task_origin") != binding_info.get("task_origin")
            or state.get("export_provenance") != binding_info.get("export_provenance")
            or state.get("normalized_task_sha256") != binding_info.get("normalized_task_sha256")):
        return _fail(task, sealed, receipt, state, state_path, "export_binding_mismatch",
                     "publish 重新拉取的 export/local-config 与 verify 封存绑定不一致",
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True)
    if not args_ns.publish_plan_sha256:
        return _fail(task, sealed, receipt, state, state_path, "plan_digest_required",
                     "publish 需要 --publish-plan-sha256（来自 verify 的 dry-run 摘要）",
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True)
    if require_sha_str(args_ns.publish_plan_sha256) != state.get("dry_run_plan_sha256"):
        return _fail(task, sealed, receipt, state, state_path, "plan_digest_mismatch",
                     "publish 摘要与已复核 dry-run 摘要不一致", stage=STAGE_PUBLISH,
                     exit_code=2, retryable=True)
    if state.get("ops") != ops:
        return _fail(task, sealed, receipt, state, state_path, "ops_config_mismatch",
                     "publish bucket/endpoint/aws-cli 与 verify 阶段不一致", stage=STAGE_PUBLISH,
                     exit_code=2, retryable=True)
    # Recompute actual base/after image + parent guard from sealed source before any write.
    verify_source_unchanged(task, sealed)
    try:
        edit_now = recompute_sealed_edit(task, sealed)
        guard_now = run_parent_guard(task, sealed, edit_now)
    except EntryError as exc:
        return _fail(task, sealed, receipt, state, state_path, exc.code, exc.message,
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True)
    if not guard_now.get("ok"):
        err = (guard_now.get("errors") or [{}])[0]
        code = err.get("code") or "parent_guard_failed"
        message = err.get("message") or "发布前同进程重算父属校验未通过"
        return _fail(task, sealed, receipt, state, state_path, code, message,
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True, detail=err)
    expected_parent_sha = task["parent_guard"]["expected_parent_source_sha256"]
    expected_parent_index_id = task["parent_guard"]["parent_index_id"]
    guard_binding = guard_now.get("binding") or {}
    if (guard_now.get("source", {}).get("trusted") is not True
            or guard_now.get("source", {}).get("sha256") != expected_parent_sha
            or guard_binding.get("jobId") != task["job"]["job_id"]
            or guard_binding.get("parentIndexId") != expected_parent_index_id
            or guard_binding.get("year") != task["scope"]["year"]
            or guard_binding.get("baseVersion") != task["base"]["version"]
            or guard_binding.get("targetIds") != task_feature_ids(task)
            or guard_binding.get("afterSha256") != task["parent_guard"]["expected_after_sha256"]
            or guard_binding.get("parentSourceSha256") != expected_parent_sha
            or state.get("expected_after_sha256") != task["parent_guard"]["expected_after_sha256"]
            or state.get("expected_new_feature_sha256") != edit_now["new_feature_sha256"]
            or (len(task_feature_ids(task)) > 1
                and state.get("expected_feature_sha256_by_id") != edit_now.get("new_feature_sha256_by_id"))
            or not isinstance(state.get("version_sha256"), str)
            or not SHA_RE.fullmatch(state.get("version_sha256"))):
        return _fail(task, sealed, receipt, state, state_path, "parent_guard_required",
                     "发布前同进程重算证据与当前 job/index/year/base/target/after/父源 SHA 绑定不一致，拒绝发布",
                     stage=STAGE_PUBLISH, exit_code=2, retryable=True)
    receipt["checks"]["publish_parent_guard_recomputed"] = {
        "ok": True,
        "binding": guard_binding,
        "new_feature_sha256": edit_now["new_feature_sha256"],
        "new_feature_sha256_by_id": edit_now.get("new_feature_sha256_by_id"),
    }
    repo = Path(args_ns.repo).resolve()
    ops_tool = repo / "web-next" / "tools" / "ctamap_native_publish_ops.py"
    ops_tmp = work_root / "ops" / "tmp"
    ops_tmp.mkdir(parents=True, exist_ok=True)
    publish_receipt_path = work_root / "ops" / "publish-receipt.json"
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    publish_cmd = [
        sys.executable, "-B", str(ops_tool), "publish",
        "--bucket", ops["bucket"],
        "--endpoint-url", ops["endpoint_url"],
        "--aws-cli", ops["aws_cli_json"],
        "--work-dir", str(ops_tmp),
        "--package-dir", str((work_root / "plan" / "package").resolve()),
        "--verified-list", str((work_root / "plan" / "plan-report.json").resolve()),
        "--version-sha", state["version_sha256"],
        "--require-publication-binding",
        "--apply", "--plan-sha256", state["dry_run_plan_sha256"],
        "--receipt-out", str(publish_receipt_path),
        *history_overlay_cli_args(task, work_root),
    ]
    state["cloud_write_started"] = True
    save_state(state_path, state)
    run = run_fixed(publish_cmd, cwd=repo, env=env, timeout=300)
    payload = run["json"] or {}
    receipt["checks"]["publish"] = {
        "rc": run["rc"],
        "ok": bool(payload.get("ok")),
        "status": payload.get("status"),
        "generation": payload.get("generation"),
        "readback_count": payload.get("readback_count"),
        "version_sha256": payload.get("version_sha256"),
        "plan_sha256": payload.get("plan_sha256"),
        "current_etag_before": payload.get("current_etag_before"),
        "current_etag_after": payload.get("current_etag_after"),
        "result_sha256": payload.get("result_sha256"),
        "error": (payload.get("error") or {}).get("code") if isinstance(payload, dict) else None,
    }
    if run["rc"] != 0 or payload.get("status") != "published":
        err = payload.get("error") if isinstance(payload, dict) else None
        code = (err or {}).get("code") or "publish_failed"
        message = (err or {}).get("message") or "mainline publish rejected"
        # Ambiguous/remote failures are not blindly retryable.
        retryable = code in ("apply_required", "plan_digest_required", "plan_digest_mismatch",
                             "publication_binding_required", "config_missing_bucket", "config_missing_aws_cli")
        state["cloud_write_started"] = True
        return _fail(task, sealed, receipt, state, state_path, code, message,
                     stage=STAGE_PUBLISH, exit_code=3 if run["rc"] == 3 else 2,
                     retryable=retryable)
    if payload.get("version_sha256") != state["version_sha256"] or payload.get("plan_sha256") != state["dry_run_plan_sha256"]:
        return _fail(task, sealed, receipt, state, state_path, "publish_result_mismatch",
                     "publish 回执 version/plan 摘要与验证阶段不一致", stage=STAGE_PUBLISH,
                     exit_code=3, retryable=False)
    if task.get("_history"):
        hist = payload.get("history_overlay")
        if (not isinstance(hist, dict)
                or hist.get("activeVersion") != state["version_sha256"]
                or not isinstance(hist.get("overlay"), dict)
                or not isinstance(hist.get("meta"), dict)
                or not isinstance(hist.get("readback"), dict)
                or hist["readback"].get("readback_count") != 2):
            return _fail(task, sealed, receipt, state, state_path, "history_overlay_publish_mismatch",
                         "publish 回执未确认真实累计历史 overlay/companion meta 及 exact readback",
                         stage=STAGE_PUBLISH, exit_code=3, retryable=False)
        receipt["checks"]["history_overlay"] = {
            "ok": True, "activeVersion": hist.get("activeVersion"),
            "overlay": hist.get("overlay"), "meta": hist.get("meta"),
            "overlayContentSha256": hist.get("overlayContentSha256"),
            "changesSha256": hist.get("changesSha256"), "counts": hist.get("counts"),
            "parent_binding": hist.get("parent_binding"), "readback": hist.get("readback"),
        }
    receipt["version_sha256"] = state["version_sha256"]
    receipt["plan_sha256"] = state["dry_run_plan_sha256"]
    receipt["dry_run_plan_sha256"] = state["dry_run_plan_sha256"]
    receipt["generation"] = payload.get("generation")
    receipt["readback_count"] = payload.get("readback_count")
    receipt["publish_receipt"] = {
        key: payload.get(key) for key in (
            "status", "generation", "version_sha256", "plan_sha256", "parent_version", "base_version",
            "uploaded_count", "already_present_count", "reused_object_count", "readback_count",
            "current_etag_before", "current_etag_after", "result_sha256", "input_kind",
            "publication_binding_verified", "validation_report_sha256",
        )
    }
    state["stage"] = "publish_pending_readback"
    state["publish_result"] = {
        "generation": payload.get("generation"),
        "current_etag_after": payload.get("current_etag_after"),
        "result_sha256": payload.get("result_sha256"),
        "readback_count": payload.get("readback_count"),
    }
    receipt["commands"] = build_commands(task, work_root, sealed, ops, args_ns, plan_sha=state["dry_run_plan_sha256"])
    receipt["readback_commands"] = build_readback_curl_commands(task)
    # Still pending until real readback verification succeeds.
    _finalize_ok(receipt, state, state_path, work_root, status=STATUS_PENDING, stage="publish_pending_readback")
    return {"ok": True, "rc": 0, "status": STATUS_PENDING, "stage": "publish_pending_readback",
            "receipt": receipt, "receipt_path": str(work_root / "job" / "receipt.json"),
            "commands": receipt["commands"], "readback_commands": receipt["readback_commands"]}


def require_sha_str(value):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise EntryError("plan_digest_invalid", "SHA-256 摘要格式无效")
    return value


def validate_readback_evidence(readback: dict, *, task, state, publish_receipt, expected_new_sha, new_value):
    if not isinstance(readback, dict) or readback.get("schema") != READBACK_SCHEMA:
        raise EntryError("readback_invalid", "readback schema 无效")
    domains = readback.get("domains")
    required_domains = ("shengshixian.com", "www.shengshixian.com")
    if not isinstance(domains, dict) or set(domains) != set(required_domains):
        raise EntryError("readback_domain_mismatch", "readback 必须同时包含 shengshixian.com 与 www.shengshixian.com")
    if not isinstance(state, dict) or state.get("cloud_write_started") is not True:
        raise EntryError("readback_publish_missing", "readback 前缺少已执行主链路发布的本地状态")
    stored_publish = state.get("publish_result")
    if not isinstance(publish_receipt, dict) or not isinstance(stored_publish, dict):
        raise EntryError("readback_publish_receipt_mismatch", "readback 缺少发布回执")
    if publish_receipt != stored_publish:
        raise EntryError("readback_publish_receipt_mismatch", "readback 发布回执与本地状态不一致")
    if isinstance(publish_receipt.get("generation"), bool) or not isinstance(publish_receipt.get("generation"), int):
        raise EntryError("readback_publish_receipt_mismatch", "发布回执 generation 无效")
    for key in ("result_sha256", "current_etag_after"):
        value = publish_receipt.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            raise EntryError("readback_publish_receipt_mismatch", f"发布回执 {key} 无效")
    if not isinstance(publish_receipt.get("result_sha256"), str) or not SHA_RE.fullmatch(publish_receipt["result_sha256"]):
        raise EntryError("readback_publish_receipt_mismatch", "发布回执 result_sha256 无效")
    version_sha = state.get("version_sha256")
    if not isinstance(version_sha, str) or not SHA_RE.fullmatch(version_sha):
        raise EntryError("readback_invalid", "本地状态 version_sha256 无效")
    if not isinstance(expected_new_sha, str) or not SHA_RE.fullmatch(expected_new_sha):
        raise EntryError("readback_invalid", "本地状态 expected_new_feature_sha256 无效")
    if state.get("expected_new_feature_sha256") not in (None, expected_new_sha):
        raise EntryError("readback_invalid", "本地状态 expected_new_feature_sha256 不一致")
    feature_ids = task_feature_ids(task)
    targets = task_targets(task)
    if len(targets) != len(feature_ids) or [t.get("feature_id") for t in targets] != feature_ids:
        raise EntryError("readback_invalid", "任务 targets 与可信 feature_ids 顺序不一致")
    multi_target = len(feature_ids) > 1
    expected_by_id = None
    if multi_target:
        expected_by_id = state.get("expected_feature_sha256_by_id")
        if (not isinstance(expected_by_id, dict) or set(expected_by_id) != set(feature_ids)
                or any(not isinstance(expected_by_id[fid], str) or not SHA_RE.fullmatch(expected_by_id[fid])
                       for fid in feature_ids)):
            raise EntryError("readback_invalid", "本地状态缺少逐目标 expected_feature_sha256_by_id")
    base = task["base"]
    expected_root_version = sha256_text(
        f"updates:{version_sha}:manifest:{base['manifest_sha256']}:root:{base['root_index_sha256']}"
    )
    feature_hashes = {}
    normalized_domains = {}
    multi_per_domain = []
    for domain in required_domains:
        d = domains[domain]
        if not isinstance(d, dict):
            raise EntryError("readback_invalid", f"{domain} 读回不是对象")
        if d.get("ok") is not True:
            raise EntryError("readback_domain_failed", f"{domain} 读回未成功")
        if d.get("fixedCurrentVersion") != version_sha:
            raise EntryError("readback_fixed_version_mismatch", f"{domain} 固定当前版本不一致")
        if d.get("rootVersion") != expected_root_version:
            raise EntryError("readback_root_version_mismatch", f"{domain} rootVersion 与当前版本派生不一致")
        if d.get("rootIndexSha256") != base["root_index_sha256"] or d.get("manifestSha256") != base["manifest_sha256"]:
            raise EntryError("readback_base_pin_mismatch", f"{domain} base 根 pin 不一致")
        features = d.get("features")
        if not isinstance(features, list):
            raise EntryError("readback_invalid", f"{domain} features 必须是数组")
        search = d.get("search")
        if not isinstance(search, dict):
            raise EntryError("readback_search_missing", f"{domain} 缺少同版本搜索读回")
        if (search.get("fixedCurrentVersion") != version_sha
                or search.get("rootVersion") != expected_root_version):
            raise EntryError("readback_search_version_mismatch", f"{domain} 搜索读回版本与固定当前版本不一致")
        search_rows = search.get("rows")
        if not isinstance(search_rows, list):
            raise EntryError("readback_search_invalid", f"{domain} search.rows 必须是数组")
        if multi_target:
            per_feature = {}
            for fid in feature_ids:
                matches = [f for f in features if isinstance(f, dict) and f.get("featureId") == fid]
                if len(matches) != 1:
                    raise EntryError("readback_feature_missing", f"{domain} 读回未唯一包含目标要素：{fid}")
                feature_obj = matches[0].get("feature")
                if not isinstance(feature_obj, dict) or feature_obj.get("type") != "Feature":
                    raise EntryError("readback_feature_invalid", f"{domain} 目标要素后像无效：{fid}")
                actual_sha = feature_sha256(feature_obj)
                if actual_sha != expected_by_id[fid]:
                    raise EntryError("readback_feature_mismatch",
                                     f"{domain} 目标要素后像 SHA 与派生/计划新值不一致：{fid}")
                props = feature_obj.get("properties") if isinstance(feature_obj.get("properties"), dict) else {}
                if props.get("featureId") != fid or not isinstance(feature_obj.get("geometry"), dict):
                    raise EntryError("readback_feature_invalid", f"{domain} 目标要素缺少身份/几何：{fid}")
                s_matches = [r for r in search_rows if isinstance(r, dict) and r.get("featureId") == fid]
                if len(s_matches) != 1:
                    raise EntryError("readback_search_missing", f"{domain} 搜索读回未唯一包含目标要素：{fid}")
                s_row = s_matches[0]
                for baseline_field in BASELINE_FIELDS:
                    if baseline_field not in s_row:
                        raise EntryError("readback_search_invalid",
                                         f"{domain} 搜索读回缺少 8 字段：{baseline_field}")
                    expected_value = props.get(baseline_field)
                    actual_value = s_row[baseline_field]
                    if isinstance(actual_value, (dict, list)) or isinstance(expected_value, (dict, list)) or str(actual_value) != str(expected_value):
                        raise EntryError("readback_search_value_mismatch",
                                         f"{domain} 搜索读回 {baseline_field} 与目标后像不一致：{fid}")
                per_feature[fid] = feature_obj
            local_by_id = {fid: feature_sha256(per_feature[fid]) for fid in feature_ids}
            combined_local = feature_set_sha256(local_by_id)
            feature_hashes[domain] = combined_local
            normalized_domains[domain] = {
                "fixedCurrentVersion": version_sha,
                "rootVersion": expected_root_version,
                "rootIndexSha256": base["root_index_sha256"],
                "manifestSha256": base["manifest_sha256"],
                "featureHash": combined_local,
                "features": [{"feature_id": fid, "feature_sha256": local_by_id[fid]} for fid in feature_ids],
                "search": {
                    "fixedCurrentVersion": version_sha,
                    "rootVersion": expected_root_version,
                    "feature_ids": list(feature_ids),
                },
            }
            multi_per_domain.append((domain, per_feature))
        else:
            fid = feature_ids[0]
            field = targets[0]["field"]
            matches = [f for f in features if isinstance(f, dict) and f.get("featureId") == fid]
            if len(matches) != 1:
                raise EntryError("readback_feature_missing", f"{domain} 读回未唯一包含目标要素")
            feature_obj = matches[0].get("feature")
            if not isinstance(feature_obj, dict) or feature_obj.get("type") != "Feature":
                raise EntryError("readback_feature_invalid", f"{domain} 目标要素后像无效")
            actual_sha = feature_sha256(feature_obj)
            if actual_sha != expected_new_sha:
                raise EntryError("readback_feature_mismatch", f"{domain} 目标要素后像 SHA 与派生/计划新值不一致")
            props = feature_obj.get("properties") if isinstance(feature_obj.get("properties"), dict) else {}
            if field in ("name", "code") and props.get(field) != new_value:
                raise EntryError("readback_value_mismatch", f"{domain} 目标要素新值未生效")
            s_matches = [r for r in search_rows if isinstance(r, dict) and r.get("featureId") == fid]
            if len(s_matches) != 1:
                raise EntryError("readback_search_missing", f"{domain} 搜索读回未唯一包含目标要素")
            s_row = s_matches[0]
            if field in ("name", "code") and s_row.get(field) != new_value:
                raise EntryError("readback_search_value_mismatch", f"{domain} 搜索读回新值未生效")
            feature_hashes[domain] = actual_sha
            normalized_domains[domain] = {
                "fixedCurrentVersion": version_sha,
                "rootVersion": expected_root_version,
                "rootIndexSha256": base["root_index_sha256"],
                "manifestSha256": base["manifest_sha256"],
                "featureHash": actual_sha,
                "search": {
                    "fixedCurrentVersion": version_sha,
                    "rootVersion": expected_root_version,
                    "featureId": fid,
                },
            }
    if len(set(feature_hashes.values())) != 1:
        raise EntryError("readback_domain_mismatch", "两域目标要素后像不一致")
    feature_hash = next(iter(feature_hashes.values()))
    if not multi_target:
        first_domain = domains[required_domains[0]]
        first_match = [f for f in first_domain["features"]
                       if isinstance(f, dict) and f.get("featureId") == feature_ids[0]][0]
        first_feature = first_match["feature"]
        first_props = first_feature.get("properties") if isinstance(first_feature.get("properties"), dict) else {}
        if not isinstance(first_feature.get("geometry"), dict):
            raise EntryError("readback_feature_invalid", "目标要素缺少几何")
        return {
            "ok": True,
            "version_sha256": version_sha,
            "generation": state.get("publish_result", {}).get("generation"),
            "rootVersion": expected_root_version,
            "featureHash": feature_hash,
            "domains": normalized_domains,
            "after_fields": {field: first_props.get(field) for field in BASELINE_FIELDS},
            "geometry_sha256": sha256_text(canonical_json(first_feature["geometry"])),
            "server_feature_hash": server_feature_sha256(first_feature),
            "server_geometry_sha256": server_geometry_sha256(first_feature),
        }
    first_per_feature = multi_per_domain[0][1]
    server_feature_hashes = {fid: server_feature_sha256(first_per_feature[fid]) for fid in feature_ids}
    server_geometry_hashes = {fid: server_geometry_sha256(first_per_feature[fid]) for fid in feature_ids}
    after_fields_by_id = {}
    for fid in feature_ids:
        props = first_per_feature[fid].get("properties") or {}
        after_fields_by_id[fid] = {field: props.get(field) for field in BASELINE_FIELDS}
    return {
        "ok": True,
        "version_sha256": version_sha,
        "generation": state.get("publish_result", {}).get("generation"),
        "rootVersion": expected_root_version,
        "featureHash": feature_hash,
        "feature_ids": feature_ids,
        "domains": normalized_domains,
        "after_fields": after_fields_by_id[feature_ids[0]],
        "after_fields_by_id": after_fields_by_id,
        "geometry_sha256": server_geometry_hashes[feature_ids[0]],
        "server_feature_hash": feature_set_sha256(server_feature_hashes),
        "server_feature_hash_by_id": server_feature_hashes,
        "server_geometry_sha256": server_geometry_hashes[feature_ids[0]],
        "server_geometry_sha256_by_id": server_geometry_hashes,
    }


def stage_readback(task, sealed, work_root, state, state_path, args, credential_token):
    ensure_work_root_safe(work_root, sealed["root"])
    receipt = base_receipt(task, sealed)
    receipt["stage"] = STAGE_READBACK
    binding_info = task.get("_binding") or {}
    if not binding_info or binding_info.get("task_origin") not in ("job_version_credential_https_export", "fixture_job_version_credential_export"):
        return _fail(task, sealed, receipt, state, state_path, "trusted_export_required",
                     "readback 只接受已校验短期 job/version 凭据的在线 export",
                     stage=STAGE_READBACK, exit_code=2, retryable=True)
    if bool(getattr(args, "fixture", False)) != bool(state.get("fixture")):
        return _fail(task, sealed, receipt, state, state_path, "fixture_mode_mismatch",
                     "readback 的 --fixture 模式必须与 verify/publish 阶段一致",
                     stage=STAGE_READBACK, exit_code=2, retryable=True)
    if (state.get("export_digest_sha256") != binding_info.get("export_digest_sha256")
            or state.get("local_config_sha256") != binding_info.get("local_config_sha256")
            or state.get("task_origin") != binding_info.get("task_origin")
            or state.get("export_provenance") != binding_info.get("export_provenance")
            or state.get("task_sha256") != state_task_sha(task)):
        return _fail(task, sealed, receipt, state, state_path, "export_binding_mismatch",
                     "readback 重新拉取的 export/local-config 与封存绑定不一致",
                     stage=STAGE_READBACK, exit_code=2, retryable=True)
    if not args.readback_json:
        return _fail(task, sealed, receipt, state, state_path, "readback_required",
                     "readback 需要显式 --readback-json（双域实际读回证据）",
                     stage=STAGE_READBACK, exit_code=2, retryable=True)
    try:
        readback, _raw = load_json_strict(Path(args.readback_json), max_bytes=MAX_READBACK_BYTES)
    except EntryError as exc:
        return _fail(task, sealed, receipt, state, state_path, exc.code, exc.message,
                     stage=STAGE_READBACK, exit_code=2, retryable=True)
    try:
        normalized = validate_readback_evidence(
            readback, task=task, state=state,
            publish_receipt=state.get("publish_result") or {},
            expected_new_sha=state["expected_new_feature_sha256"],
            new_value=task_targets(task)[0]["new_value"],
        )
    except EntryError as exc:
        return _fail(task, sealed, receipt, state, state_path, exc.code, exc.message,
                     stage=STAGE_READBACK, exit_code=2, retryable=False)
    readback_sha = sha256_text(canonical_json(canonical_readback_core(readback, normalized)))
    try:
        if getattr(args, "fixture", False):
            fixture_response = getattr(args, "fixture_readback_response_file", None)
            if not fixture_response:
                raise EntryError("fixture_readback_response_missing",
                                 "--fixture 合成模式需要 --fixture-readback-response-file（假 HTTPS readback 响应）")
            rb_raw, rb_meta = fetch_readback_response_fixture(fixture_response)
        else:
            rb_raw, rb_meta = post_readback_https(args.export_origin, d1_item_id(task),
                                                  task["job"]["version"], credential_token)
        rb_doc = parse_json_bytes_strict(rb_raw, max_bytes=MAX_READBACK_BYTES)
        proof = validate_readback_server_response(rb_doc, task=task, state=state, normalized=normalized)
    except EntryError as exc:
        return _fail(task, sealed, receipt, state, state_path, exc.code, exc.message,
                     stage=STAGE_READBACK, exit_code=2, retryable=False)
    receipt["readback"] = {
        **normalized,
        "evidence_sha256": file_sha256(Path(args.readback_json)),
        "local_readback_sha256": readback_sha,
        "server_proof": proof,
        "server_response": rb_meta,
    }
    receipt["final_sha256"] = state["version_sha256"]
    receipt["generation"] = proof["generation"]
    receipt["active_version"] = proof["activeVersion"]
    receipt["search_row_hash"] = proof["searchRowHash"]
    receipt["readback_count"] = state.get("publish_result", {}).get("readback_count")
    receipt["d1_readback_payload"] = proof
    receipt["version_sha256"] = state["version_sha256"]
    receipt["plan_sha256"] = state["dry_run_plan_sha256"]
    receipt["dry_run_plan_sha256"] = state["dry_run_plan_sha256"]
    receipt["publish_receipt"] = state.get("publish_result")
    receipt["commands"] = state.get("commands") or {}
    state["published_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state["readback"] = normalized
    state["server_readback_proof"] = proof
    state["d1_readback_payload"] = proof
    _finalize_ok(receipt, state, state_path, work_root, status=STATUS_PUBLISHED, stage="published")
    return {"ok": True, "rc": 0, "status": STATUS_PUBLISHED, "stage": "published",
            "d1_readback_payload": proof, "receipt": receipt,
            "receipt_path": str(work_root / "job" / "receipt.json")}


def canonical_readback_core(readback: dict, normalized: dict) -> dict:
    return {
        "schema": readback["schema"],
        "domains": normalized["domains"],
        "featureHash": normalized["featureHash"],
        "rootVersion": normalized["rootVersion"],
        "version_sha256": normalized["version_sha256"],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser():
    p = argparse.ArgumentParser(description="Fixed local entry for approved CTAmap admin publish jobs.")
    p.add_argument("--schema", required=True, help="must be ctamap.admin-publish-job.v1")
    p.add_argument("--job", required=True, help="517 job id (publish:web:<proposal_id>|publish:topology:<id>)")
    p.add_argument("--proposal", required=True, help="517 proposal id")
    p.add_argument("--version", required=True, help="517 job version")
    p.add_argument("--task", help=argparse.SUPPRESS)
    p.add_argument("--export-origin", required=True,
                   help="fixed production HTTPS origin for credential export/readback")
    p.add_argument("--credential-file",
                   help="protected file containing short-lived job/version project credential (never echoed/logged/stored)")
    p.add_argument("--credential-stdin", action="store_true",
                   help="read short-lived job/version project credential from stdin")
    p.add_argument("--local-config", required=True,
                   help="trusted local config JSON (source/base pins/parent guard), separate from export")
    p.add_argument("--fixture-export-file", help="synthetic fake HTTPS export JSON (only with --fixture)")
    p.add_argument("--fixture-readback-response-file", help="synthetic fake HTTPS readback response JSON (only with --fixture)")
    p.add_argument("--work-root", required=True, help="new/exclusive work root for the job")
    p.add_argument("--repo", required=True, help="mainline checkout root (web-next/...)")
    p.add_argument("--bucket", required=True)
    p.add_argument("--endpoint-url", required=True)
    p.add_argument("--aws-cli-json", required=True, help="trusted aws CLI argv JSON list")
    p.add_argument("--command-timeout", default="60")
    p.add_argument("--stage", choices=(STAGE_VERIFY, STAGE_PUBLISH, STAGE_READBACK), default=STAGE_VERIFY)
    p.add_argument("--cloud-workstation", action="store_true",
                   help="required for real publish; never implied from task text")
    p.add_argument("--fixture", action="store_true", help="synthetic fixture fake transport only; no real cloud")
    p.add_argument("--publish-plan-sha256", help="reviewed dry-run plan digest required by publish")
    p.add_argument("--readback-json", help="explicit dual-domain readback evidence JSON")
    p.add_argument("--retry", action="store_true",
                   help="explicit retry for a failed-before-cloud job; still enforces old-version/source pins")
    return p


def configure_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def emit(payload):
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def _seal_work_input(work_root: Path, source_root: str, name: str, data: bytes, expected_sha: str):
    ensure_work_root_safe(work_root, source_root)
    inputs_dir = work_root / "inputs"
    assert_output_path_safe(work_root, source_root, inputs_dir)
    inputs_dir.mkdir(parents=True, exist_ok=True)
    assert_output_path_safe(work_root, source_root, inputs_dir)
    target = inputs_dir / name
    assert_output_path_safe(work_root, source_root, target)
    if _is_link_or_junction(target):
        raise EntryError("path_reparse_unsafe", f"封存输入不能是链接：{name}")
    if target.exists():
        if file_sha256(target) != expected_sha:
            raise EntryError("sealed_input_conflict", f"已封存输入 {name} 与本次 export/local-config 不一致")
    else:
        tmp = target.with_name(target.name + f".tmp.{os.getpid()}")
        tmp.write_bytes(data)
        os.replace(tmp, target)
    return target


def main(argv=None):
    configure_stdio()
    args = build_parser().parse_args(argv)
    try:
        if args.schema != JOB_SCHEMA:
            raise EntryError("task_invalid", "--schema 必须为 ctamap.admin-publish-job.v1")
        if not SAFE_JOB_RE.fullmatch(args.job):
            raise EntryError("task_invalid", "--job 格式无效")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", args.proposal):
            raise EntryError("task_invalid", "--proposal 格式无效")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", args.version):
            raise EntryError("task_invalid", "--version 格式无效")
        if args.task is not None:
            raise EntryError("export_file_not_trusted",
                             "不接受 --task 本地自填 JSON 作为批准来源；请使用 owner 签发的短期凭据从固定 HTTPS export 拉取")
        if args.fixture:
            if not args.fixture_export_file:
                raise EntryError("fixture_transport_missing", "--fixture 合成模式需要 --fixture-export-file（假 HTTPS 响应）")
        elif args.fixture_export_file or args.fixture_readback_response_file:
            raise EntryError("fixture_flag_required", "--fixture-* 文件仅允许与 --fixture 一起用于合成假传输")
        origin = validate_export_origin(args.export_origin)
        work_root = Path(os.path.abspath(args.work_root))
        local_config_path = Path(os.path.abspath(args.local_config))
        if not local_config_path.is_file():
            raise EntryError("local_config_missing", "--local-config 文件不存在")
        local_raw_obj, local_raw_bytes = load_json_strict(local_config_path, max_bytes=MAX_LOCAL_CONFIG_BYTES)
        local_cfg = validate_local_config_shape(
            local_raw_obj, expected_job_id=args.job,
            expected_proposal_id=int(args.proposal), expected_version=int(args.version),
        )
        source_root = Path(local_cfg["source"]["root"])
        # Isolation is checked BEFORE any directory/file is created (including lock/state).
        ensure_paths_isolated(source_root, work_root)
        ensure_path_outside_trees(local_config_path, [(source_root, "source.root")], "local_config")
        if local_cfg.get("history"):
            for label, key in (("history.source_root", "source_root"),
                               ("history.source_manifest", "source_manifest"),
                               ("history.parent_meta", "parent_meta")):
                value = local_cfg["history"].get(key)
                if value:
                    ensure_path_outside_trees(Path(value), [(source_root, "source.root")], label)
        if args.fixture:
            ensure_path_outside_trees(Path(os.path.abspath(args.fixture_export_file)), [(source_root, "source.root")], "fixture_export")
            if args.fixture_readback_response_file:
                ensure_path_outside_trees(Path(os.path.abspath(args.fixture_readback_response_file)),
                                          [(source_root, "source.root")], "fixture_readback_response")
        credential_token = load_credential_token(args, source_root, work_root)
        ops = validate_ops_args(args, fixture=bool(args.fixture))

        # Trusted fetch: production uses short-lived job/version credential over fixed HTTPS.
        item_id = d1_export_item_id(args.job, int(args.proposal))
        if args.fixture:
            export_raw, fetch_meta = fetch_export_fixture(args.fixture_export_file, origin, item_id, int(args.version))
        else:
            export_raw, fetch_meta = fetch_export_https(origin, item_id, int(args.version), credential_token)
        export_doc = parse_json_bytes_strict(export_raw, max_bytes=MAX_TASK_BYTES)
        export_info = validate_export_document(
            export_doc, expected_origin=origin, expected_job_id=args.job,
            expected_proposal_id=int(args.proposal), expected_version=int(args.version),
            credential_token=credential_token,
        )
        task, sealed, binding = normalize_export_task(
            export_info, local_cfg, work_root=work_root,
            local_config_path=local_config_path, local_config_raw=local_raw_bytes,
            fixture=bool(args.fixture), fetch_meta=fetch_meta,
        )
        task_sha = binding["normalized_task_sha256"]
        ensure_work_root_safe(work_root, sealed["root"])
        state_dir = work_root / "state"
        state_path = state_dir / "job.json"

        def check_identity(st):
            if st is None:
                return
            if (st.get("task_sha256") != task_sha
                    or st.get("idempotency_key") != task["idempotency_key"]
                    or st.get("export_digest_sha256") != binding["export_digest_sha256"]
                    or st.get("local_config_sha256") != binding["local_config_sha256"]
                    or st.get("normalized_task_sha256") != task_sha
                    or st.get("task_origin") != binding["task_origin"]
                    or st.get("export_provenance") != binding["export_provenance"]):
                raise EntryError("job_identity_conflict", "同一 work-root 已绑定不同 export/local-config 任务/幂等身份")
            if st.get("job_id") != task["job"]["job_id"] or st.get("job_version") != task["job"]["version"]:
                raise EntryError("stale_job_version", "本地记录的 job/version 与任务不一致（旧版本守卫）")
            if bool(st.get("fixture")) != bool(args.fixture):
                raise EntryError("fixture_mode_mismatch", "同一 work-root 的合成/生产模式不一致")

        existing = load_state(state_path)
        check_identity(existing)
        if args.stage == STAGE_VERIFY and existing is None and work_root.exists() and any(work_root.iterdir()):
            raise EntryError("work_root_not_empty", "work-root 非空且无既有状态，拒绝覆盖")

        with JobLock(state_dir):
            existing = load_state(state_path)
            check_identity(existing)
            ensure_work_root_safe(work_root, sealed["root"])
            work_root.mkdir(parents=True, exist_ok=True)
            verify_source_unchanged(task, sealed)

            if args.stage == STAGE_VERIFY and existing is not None:
                receipt_path = work_root / "job" / "receipt.json"
                receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else None
                if existing.get("stage") == "dry_run_verified" and receipt is not None:
                    return emit({"ok": receipt.get("status") == STATUS_PENDING, "rc": 0,
                                 "status": receipt.get("status"), "stage": existing["stage"],
                                 "reused_state": True, "receipt": receipt, "receipt_path": str(receipt_path),
                                 "commands": receipt.get("commands")})
                if existing.get("status") == STATUS_FAILED and not getattr(args, "retry", False):
                    return emit({"ok": False, "rc": 2, "status": STATUS_FAILED, "reused_state": True,
                                 "error": existing.get("error"), "receipt": receipt,
                                 "receipt_path": str(receipt_path)})
                if existing.get("stage") in ("publish_pending_readback", "published"):
                    raise EntryError("state_order_invalid", "job 已进入发布/读回阶段，拒绝重新 verify")
            if args.stage == STAGE_PUBLISH:
                if existing is None:
                    raise EntryError("state_missing", "publish 前必须先完成 verify")
                if existing.get("status") == STATUS_PUBLISHED:
                    receipt_path = work_root / "job" / "receipt.json"
                    return emit({"ok": True, "rc": 0, "status": STATUS_PUBLISHED, "reused_state": True,
                                 "receipt": json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else None})
                if existing.get("stage") == "publish_pending_readback":
                    raise EntryError("publish_already_done", "已发布完成，等待 readback 阶段；不要重复 publish")
                if existing.get("stage") != "dry_run_verified":
                    raise EntryError("state_order_invalid", "publish 需要处于 dry_run_verified 阶段")
                if existing.get("status") == STATUS_FAILED:
                    raise EntryError("job_failed", "job 已失败，拒绝 publish")
            if args.stage == STAGE_READBACK:
                if existing is None:
                    raise EntryError("state_missing", "readback 前必须先完成 publish")
                if existing.get("status") == STATUS_PUBLISHED:
                    receipt_path = work_root / "job" / "receipt.json"
                    return emit({"ok": True, "rc": 0, "status": STATUS_PUBLISHED, "reused_state": True,
                                 "d1_readback_payload": existing.get("d1_readback_payload"),
                                 "receipt": json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else None})
                if existing.get("stage") != "publish_pending_readback":
                    raise EntryError("state_order_invalid", "readback 需要处于 publish_pending_readback 阶段")

            _seal_work_input(work_root, sealed["root"], "fetched-export.json",
                             binding["sealed_export_bytes"], binding["export_raw_sha256"])
            _seal_work_input(work_root, sealed["root"], "local-config.json",
                             local_raw_bytes, binding["local_config_sha256"])
            _seal_work_input(work_root, sealed["root"], "normalized-task.json",
                             binding["normalized_task_bytes"], binding["normalized_task_sha256"])

            if args.stage == STAGE_VERIFY:
                state = existing
                if state is not None and state.get("status") == STATUS_FAILED:
                    if not getattr(args, "retry", False):
                        raise EntryError("job_failed", "job 已失败；如需重试请显式 --retry 并通过旧版本守卫")
                    if state.get("cloud_write_started"):
                        raise EntryError("retry_not_allowed", "已发起远端写入/歧义状态，禁止盲重试")
                    verify_source_unchanged(task, sealed)
                    state["status"] = STATUS_PENDING
                    state["stage"] = "verify_retry"
                    state["error"] = None
                    save_state(state_path, state)
                result = stage_verify(task, sealed, work_root, state, state_path, args, ops)
                emit(result)
                return 0 if result["ok"] else int(result["rc"])
            if args.stage == STAGE_PUBLISH:
                result = stage_publish(task, sealed, work_root, existing, state_path, args, ops, args)
                emit(result)
                return 0 if result["ok"] else int(result["rc"])
            if args.stage == STAGE_READBACK:
                result = stage_readback(task, sealed, work_root, existing, state_path, args, credential_token)
                emit(result)
                return 0 if result["ok"] else int(result["rc"])
            raise EntryError("stage_invalid", "未知 stage")
    except EntryError as exc:
        payload = {
            "ok": False,
            "rc": exc.exit_code,
            "status": STATUS_FAILED,
            "error": {"code": safe_receipt_error_code(exc.code), "message": exc.message,
                      "stage": exc.stage or args.stage, "detail": exc.detail},
        }
        emit(payload)
        return exc.exit_code
    except Exception as exc:  # fail closed, never leak secrets
        payload = {
            "ok": False,
            "rc": 1,
            "status": STATUS_FAILED,
            "error": {"code": "internal_error", "message": type(exc).__name__, "stage": args.stage, "detail": {}},
        }
        emit(payload)
        return 1


# Retry flag accepted only for explicit failed-before-cloud stage.
def _add_retry_flag():
    pass


if __name__ == "__main__":
    raise SystemExit(main())
