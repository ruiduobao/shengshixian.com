#!/usr/bin/env python3
"""Build local incremental native-feature patch objects for the Worker contract.

Only single-feature rows are read from the base/next GPKG files.  All GPKG
reading, catalog identity matching, WKB decoding, and 8-field property
whitelisting is delegated to the locked b8f3d992 ``server/native_features.py``
loader; this tool never scans a whole layer/table and never falls through to
the loader's metadata-scan fallback identity branch.

Output layout (all objects are pinned by exact UTF-8 JSON bytes):

  native-features/patches/{year}/{level}/{patchId}.json
  native-features/updates/manifests/{year}/{level}/{manifestSha256}.json
  native-features/updates/versions/{versionSha256}.json

Cross-language feature digests use ``canonical_json(feature)`` with recursively
sorted object keys, compact separators, UTF-8, and ECMAScript-compatible number
formatting (e.g. 1.0 -> "1", 1e-7 -> "1e-7", -0.0 -> "0"), matching JS
``stableStringify`` + ``JSON.stringify`` semantics for finite numbers.  The
patch/manifest/version files themselves are also serialized this way and pinned
by SHA-256 of the actual bytes written.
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
from contextlib import ExitStack, closing
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = PROJECT_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import native_features as nf  # noqa: E402
from native_publication_binding import (  # noqa: E402
    PublicationBindingError,
    build_publication_metadata,
    validate_publication_inputs,
)

SCHEMA_PATCH = "ctamap-native-feature-patch-v1"
SCHEMA_MANIFEST = "ctamap-native-feature-update-manifest-v1"
SCHEMA_VERSION = "ctamap-native-feature-updates-v1"
SCHEMA_VERIFIED_LIST = "ctamap-native-feature-verified-list-v1"
SCHEMA_REVIEW_RECEIPT = "ctamap-native-feature-review-receipt-v1"
SCHEMA_SUMMARY = "ctamap-native-feature-patch-build-summary-v1"

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SCOPE_RE = re.compile(r"^([0-9]{4})/(province|prefecture|county)$")
PATCH_KEY_RE = re.compile(r"^native-features/patches/[0-9]{4}/(province|prefecture|county)/[0-9a-f]{64}\.json$")
MANIFEST_KEY_RE = re.compile(r"^native-features/updates/manifests/[0-9]{4}/(province|prefecture|county)/[0-9a-f]{64}\.json$")
VERSION_KEY_RE = re.compile(r"^native-features/updates/versions/[0-9a-f]{64}\.json$")

_UNSET = object()
_SELF_APPROVAL_KEYS = ("review", "approved", "approval", "selfApproval", "self_approval")


class BuildError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Canonical JSON + bytes pins (ECMAScript-compatible number encoding)
# ---------------------------------------------------------------------------


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _js_number(value: float) -> str:
    """Format a finite float like ECMAScript Number::toString/JSON.stringify."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BuildError("invalid_number", "数值类型无效")
    if isinstance(value, int):
        return str(value)
    if math.isnan(value) or math.isinf(value):
        raise BuildError("non_finite_number", "不允许 NaN/Infinity 数值")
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
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise BuildError("invalid_string", f"字符串无法规范化：{exc}") from exc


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
            raise BuildError("invalid_object_key", "JSON 对象键必须是字符串")
        return "{" + ",".join(
            _canonical_string(key) + ":" + canonical_json(value[key])
            for key in sorted(value)
        ) + "}"
    raise BuildError("invalid_json_value", f"不支持的 JSON 值类型：{type(value).__name__}")


def canonical_bytes(value) -> bytes:
    return (canonical_json(value) + "\n").encode("utf-8")


def feature_sha256(feature: dict) -> str:
    return sha256_hex(canonical_json(feature).encode("utf-8"))


def geometry_bbox(geometry):
    if geometry is None:
        return None
    if not isinstance(geometry, dict):
        raise BuildError("invalid_geometry", "要素几何必须是 GeoJSON 对象或 null")
    points = []

    def walk(value):
        if not isinstance(value, (list, tuple)):
            raise BuildError("invalid_geometry", "GeoJSON 坐标结构无效")
        if value and isinstance(value[0], (int, float)) and not isinstance(value[0], bool):
            if len(value) < 2 or isinstance(value[1], bool):
                raise BuildError("invalid_geometry", "GeoJSON 坐标点无效")
            x, y = float(value[0]), float(value[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                raise BuildError("non_finite_number", "几何坐标非有限值")
            if not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
                raise BuildError("invalid_geometry", "几何坐标超出经纬度范围")
            points.append((x, y))
            return
        for item in value:
            walk(item)

    coords = geometry.get("coordinates")
    if coords is None:
        return None
    walk(coords)
    if not points:
        return None
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return [min(xs), min(ys), max(xs), max(ys)]


# ---------------------------------------------------------------------------
# Inputs: verified list, review receipt
# ---------------------------------------------------------------------------


def _require_sha(value, label):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise BuildError("invalid_sha", f"{label} 必须是 64 位小写十六进制 SHA-256")
    return value


def _normalize_fid(value, label):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BuildError("invalid_fid", f"{label} 必须是非负整数或 null")
    return value


def _parse_fid_hints(target: dict):
    base_hint = _UNSET
    next_hint = _UNSET
    for field, attr in (("baseFid", "base_hint"), ("nextFid", "next_hint")):
        if field in target:
            value = _normalize_fid(target[field], field)
            if attr == "base_hint":
                base_hint = value
            else:
                next_hint = value
    source_fid = target.get("sourceFid")
    if source_fid is not None:
        if not isinstance(source_fid, dict):
            raise BuildError("invalid_source_fid", "sourceFid 必须是对象")
        if set(source_fid) - {"base", "next"}:
            raise BuildError("invalid_source_fid", "sourceFid 仅允许 base/next")
        if "base" in source_fid:
            value = _normalize_fid(source_fid["base"], "sourceFid.base")
            if base_hint is not _UNSET and base_hint != value:
                raise BuildError("conflicting_source_fid", "baseFid 与 sourceFid.base 不一致")
            base_hint = value
        if "next" in source_fid:
            value = _normalize_fid(source_fid["next"], "sourceFid.next")
            if next_hint is not _UNSET and next_hint != value:
                raise BuildError("conflicting_source_fid", "nextFid 与 sourceFid.next 不一致")
            next_hint = value
    return base_hint, next_hint


def _optional_text(value, label):
    if value is None:
        return None
    if not isinstance(value, str):
        raise BuildError("invalid_identity_hint", f"{label} 必须是字符串")
    return value


def load_targets(path: Path):
    try:
        raw_bytes = path.read_bytes()
        data = json.loads(raw_bytes.decode("utf-8"))
    except OSError as exc:
        raise BuildError("targets_unreadable", f"无法读取目标清单：{exc}") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise BuildError("targets_invalid", f"目标清单不是有效 UTF-8 JSON：{exc}") from exc

    if isinstance(data, list):
        targets = data
        fixture = False
    elif isinstance(data, dict):
        if "schema" in data and data["schema"] != SCHEMA_VERIFIED_LIST:
            raise BuildError("targets_schema", "目标清单 schema 不受支持")
        targets = data.get("targets")
        fixture = data.get("fixture") is True
    else:
        raise BuildError("targets_invalid", "目标清单顶层必须是对象或数组")
    if not isinstance(targets, list):
        raise BuildError("targets_invalid", "目标清单 targets 必须是数组")
    if not targets:
        raise BuildError("empty_batch", "目标清单为空，拒绝产生更新")

    normalized = []
    warnings = []
    for index, item in enumerate(targets):
        if not isinstance(item, dict):
            raise BuildError("target_invalid", f"第 {index} 个目标不是对象")
        try:
            year = nf._normalize_year(item.get("year"))
            level = nf._normalize_level(item.get("level"))
            province = nf._normalize_province(item.get("province", "all"))
            feature_id = nf._normalize_feature_id(item.get("featureId"))
        except ValueError as exc:
            raise BuildError("target_invalid", f"第 {index} 个目标参数无效：{exc}") from exc
        if feature_id is None:
            raise BuildError("target_invalid", f"第 {index} 个目标缺少 featureId")
        base_hint, next_hint = _parse_fid_hints(item)
        if any(key in item for key in _SELF_APPROVAL_KEYS):
            warnings.append(
                {"code": "ignored_target_self_approval", "featureId": feature_id}
            )
        sequence = item.get("sequence", index)
        if isinstance(sequence, bool) or not isinstance(sequence, int):
            raise BuildError("target_invalid", f"第 {index} 个目标 sequence 必须是整数")
        normalized.append(
            {
                "index": index,
                "sequence": sequence,
                "year": year,
                "level": level,
                "province": province,
                "featureId": feature_id,
                "baseFid": base_hint,
                "nextFid": next_hint,
                "fromCode": _optional_text(item.get("fromCode", item.get("baseCode")), "fromCode"),
                "fromName": _optional_text(item.get("fromName", item.get("baseName")), "fromName"),
                "toCode": _optional_text(item.get("toCode", item.get("nextCode")), "toCode"),
                "toName": _optional_text(item.get("toName", item.get("nextName")), "toName"),
            }
        )

    normalized.sort(key=lambda item: (item["sequence"], item["index"]))
    collapsed = {}
    order = []
    for item in normalized:
        identity = (item["year"], item["level"], item["featureId"])
        if identity in collapsed:
            warnings.append(
                {"code": "duplicate_identity_latest_only", "featureId": item["featureId"]}
            )
            order.remove(identity)
        collapsed[identity] = item
        order.append(identity)
    targets_out = [collapsed[identity] for identity in order]
    if not targets_out:
        raise BuildError("empty_batch", "目标清单去重后为空，拒绝产生更新")
    return targets_out, fixture, warnings


def load_review_receipt(path, fixture_mode: bool):
    """Load an external local review receipt; target self-approval is never used."""
    if fixture_mode or path is None:
        return None, None
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except OSError as exc:
        raise BuildError("review_receipt_unreadable", f"无法读取审核回执：{exc}") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise BuildError("review_receipt_invalid", f"审核回执不是有效 UTF-8 JSON：{exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_REVIEW_RECEIPT:
        raise BuildError("review_receipt_schema", "审核回执 schema 不受支持")
    if data.get("fixture") is True:
        raise BuildError("review_receipt_fixture", "fixture 回执不能批准非 fixture 更新")
    entries = data.get("reviews")
    if not isinstance(entries, list):
        raise BuildError("review_receipt_invalid", "审核回执 reviews 必须是数组")
    receipt_sha = sha256_hex(raw)
    result = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise BuildError("review_receipt_invalid", f"回执第 {index} 项不是对象")
        try:
            year = nf._normalize_year(entry.get("year"))
            level = nf._normalize_level(entry.get("level"))
            feature_id = nf._normalize_feature_id(entry.get("featureId"))
        except ValueError as exc:
            raise BuildError("review_receipt_invalid", f"回执第 {index} 项参数无效：{exc}") from exc
        if feature_id is None:
            raise BuildError("review_receipt_invalid", f"回执第 {index} 项缺少 featureId")
        if entry.get("decision") != "accepted":
            continue
        key = (year, level, feature_id)
        if key in result:
            raise BuildError("review_receipt_duplicate", f"回执存在重复 identity：{feature_id}")
        base_sha = entry.get("baseFeatureSha256")
        next_sha = entry.get("nextFeatureSha256")
        if base_sha is not None:
            _require_sha(base_sha, "review.baseFeatureSha256")
        if next_sha is not None:
            _require_sha(next_sha, "review.nextFeatureSha256")
        review = {
            "fixture": False,
            "decision": "accepted",
            "receiptSha256": receipt_sha,
        }
        if isinstance(entry.get("receiptId"), str) and entry["receiptId"]:
            review["receiptId"] = entry["receiptId"]
        if isinstance(entry.get("reviewedAt"), str) and entry["reviewedAt"]:
            review["reviewedAt"] = entry["reviewedAt"]
        result[key] = {
            "baseFeatureSha256": base_sha,
            "nextFeatureSha256": next_sha,
            "review": review,
        }
    return result, receipt_sha


# ---------------------------------------------------------------------------
# Single-row reading via locked loader primitives (no whole-table scan)
# ---------------------------------------------------------------------------


def _resolve_gpkg_in_dir(directory: Path, year: int) -> Path:
    if year in getattr(nf.catalog, "R2_YEARS", frozenset(range(1995, 2000))):
        candidate = directory / f"T{year}_R2.gpkg"
        if candidate.is_file():
            return candidate
    candidate = directory / f"T{year}.gpkg"
    if candidate.is_file():
        return candidate
    raise BuildError("gpkg_missing", f"目录 {directory} 中未找到 {year} 年 GPKG")


def _resolve_gpkg_paths(args, year: int):
    if args.base_gpkg or args.next_gpkg:
        if not (args.base_gpkg and args.next_gpkg):
            raise BuildError("args_invalid", "--base-gpkg 与 --next-gpkg 必须同时提供")
        base_path = Path(args.base_gpkg).resolve()
        next_path = Path(args.next_gpkg).resolve()
        if not base_path.is_file():
            raise BuildError("gpkg_missing", f"base GPKG 不存在：{base_path}")
        if not next_path.is_file():
            raise BuildError("gpkg_missing", f"next GPKG 不存在：{next_path}")
        return base_path, next_path
    if not (args.base_dir and args.next_dir):
        raise BuildError("args_invalid", "必须提供 --base-dir/--next-dir 或 --base-gpkg/--next-gpkg")
    return (
        _resolve_gpkg_in_dir(Path(args.base_dir).resolve(), year),
        _resolve_gpkg_in_dir(Path(args.next_dir).resolve(), year),
    )


def _new_info(table_info):
    info = nf._ledger("local-patch")
    info.update(table_info)
    return info


def _side(feature, fid, kind, row):
    return {
        "feature": feature,
        "fid": int(fid),
        "kind": kind,
        "row": row,
        "raw_code": nf._plain_text(row["_code"]),
        "raw_name": nf._plain_text(row["_name"]),
        "raw_province": nf._plain_text(row["_pcode"]),
    }


def _resolve_side(
    conn,
    cat_conn,
    info,
    year: int,
    level: str,
    feature_id: str,
    role: str,
    expected_fid,
    expected_code=None,
    expected_name=None,
):
    """Read one feature row from one GPKG using loader single-row functions.

    Returns None only when the identity is legitimately absent on this side.
    Never calls the loader's whole-table fallback identity branch.
    """
    found = nf._catalog_lookup(cat_conn, year, level, feature_id)
    if found is not None:
        fid, props = found
        if expected_fid is not _UNSET:
            if expected_fid is None:
                raise BuildError(
                    "sourceFid_conflict",
                    f"{role} 侧目录绑定 fid={fid}，但清单声明该侧不存在",
                )
            if int(expected_fid) != int(fid):
                raise BuildError(
                    "sourceFid_mismatch",
                    f"{role} 侧目录绑定 fid={fid} 与清单 fid={expected_fid} 不一致",
                )
        row = nf._fetch_raw_one(conn, info, fid)
        if row is None:
            if role == "next":
                return None
            raise BuildError("row_missing", f"{role} 侧目录行 fid={fid} 在 GPKG 中缺失")
        if not nf._catalog_identity_matches(props, row):
            raise BuildError(
                "identity_mismatch_or_fid_reuse",
                f"{role} 侧 fid={fid} 的原始行名称/区划码与目录身份不一致（疑似 FID 复用或目录过期）",
            )
        raw_code = nf._plain_text(row["_code"])
        raw_name = nf._plain_text(row["_name"])
        if expected_code is not None and raw_code != expected_code:
            raise BuildError("identity_mismatch", f"{role} 侧区划码与清单期望不一致")
        if expected_name is not None and raw_name != expected_name:
            raise BuildError("identity_mismatch", f"{role} 侧名称与清单期望不一致")
        features = nf._load_single(conn, cat_conn, info, year, level, "all", feature_id)
        if len(features) != 1:
            raise BuildError("single_lookup_failed", f"{role} 侧单要素读取未返回唯一要素")
        return _side(features[0], fid, "catalog", row)

    ref_candidates = []
    if nf._is_graded_county(year, level):
        entries = nf._load_reference_entries(year, feature_id)
        ref_candidates = [
            (int(fid), entry)
            for fid, entry in entries.items()
            if isinstance(entry, dict) and entry.get("featureId") == feature_id
        ]
    if ref_candidates:
        if expected_fid is not _UNSET:
            if expected_fid is None:
                raise BuildError(
                    "sourceFid_conflict",
                    f"{role} 侧分级参考存在绑定，但清单声明该侧不存在",
                )
            filtered = [
                (fid, entry) for fid, entry in ref_candidates if fid == int(expected_fid)
            ]
            if not filtered:
                raise BuildError(
                    "sourceFid_mismatch",
                    f"{role} 侧分级参考 fid 与清单 fid={expected_fid} 不一致",
                )
            ref_candidates = filtered
        if len(ref_candidates) != 1:
            raise BuildError("ambiguous_reference_fid", f"{role} 侧分级参考映射不唯一")
        fid, entry = ref_candidates[0]
        row = nf._fetch_raw_one(conn, info, fid)
        if row is None:
            if role == "next":
                return None
            raise BuildError("row_missing", f"{role} 侧分级参考行 fid={fid} 在 GPKG 中缺失")
        raw_code = nf._plain_text(row["_code"])
        raw_name = nf._plain_text(row["_name"])
        if nf._reference_feature_id(entry, raw_code, raw_name) != feature_id:
            raise BuildError(
                "reference_identity_mismatch",
                f"{role} 侧 fid={fid} 原始行与分级参考身份不一致",
            )
        if expected_code is not None and raw_code != expected_code:
            raise BuildError("identity_mismatch", f"{role} 侧区划码与清单期望不一致")
        if expected_name is not None and raw_name != expected_name:
            raise BuildError("identity_mismatch", f"{role} 侧名称与清单期望不一致")
        features = nf._load_single(conn, cat_conn, info, year, level, "all", feature_id)
        if len(features) != 1:
            raise BuildError("single_lookup_failed", f"{role} 侧分级参考单要素读取失败")
        return _side(features[0], fid, "reference", row)

    # Catalog/reference did not resolve this identity.
    if SHA_RE.fullmatch(feature_id):
        raise BuildError(
            "fallback_identity_requires_full_scan",
            "featureId 形似确定性回退 SHA 且未命中目录/分级参考；"
            "确认回退身份需要全表计数，按约束拒绝且不做全表扫描",
        )
    if expected_fid is _UNSET or expected_fid is None:
        return None
    if not expected_code or not expected_name:
        raise BuildError(
            "verified_fid_requires_identity",
            f"{role} 侧未命中目录/参考但清单给出 fid={expected_fid}；需同时提供该侧区划码与名称以防 FID 复用",
        )
    fid = int(expected_fid)
    row = nf._fetch_raw_one(conn, info, fid)
    if row is None:
        raise BuildError("expected_row_missing", f"{role} 侧清单 fid={fid} 在 GPKG 中缺失")
    raw_code = nf._plain_text(row["_code"])
    raw_name = nf._plain_text(row["_name"])
    if raw_code != expected_code or raw_name != expected_name:
        raise BuildError(
            "identity_mismatch_or_fid_reuse",
            f"{role} 侧 fid={fid} 原始身份与清单/另一侧身份不一致（疑似 FID 复用）",
        )
    props = nf._make_raw_props(row, year, level, feature_id)
    feature = nf._build_feature(row, props, info)
    info["verified_fid"] = info.get("verified_fid", 0) + 1
    return _side(feature, fid, "verified_fid", row)


def _detect_fid_reuse(next_conn, next_info, base_side, next_side):
    if base_side is None:
        return False
    base_fid = base_side["fid"]
    if next_side is not None and next_side["fid"] == base_fid:
        return False
    row = nf._fetch_raw_one(next_conn, next_info, base_fid)
    if row is None:
        return False
    raw_code = nf._plain_text(row["_code"])
    raw_name = nf._plain_text(row["_name"])
    return raw_code != base_side["raw_code"] or raw_name != base_side["raw_name"]


def _validate_feature(feature):
    if not isinstance(feature, dict) or feature.get("type") != "Feature":
        raise BuildError("invalid_feature", "要素必须是 GeoJSON Feature")
    props = feature.get("properties")
    if not isinstance(props, dict) or set(props) != set(nf.PROPERTY_FIELDS):
        raise BuildError("invalid_feature", "要素属性必须且仅包含 8 个白名单字段")
    if not isinstance(props.get("featureId"), str) or not props["featureId"]:
        raise BuildError("invalid_feature", "要素缺少 featureId")
    if feature.get("geometry") is not None:
        geom = feature["geometry"]
        if not isinstance(geom, dict) or geom.get("type") not in ("Polygon", "MultiPolygon"):
            raise BuildError("invalid_feature", "要素几何类型无效")
        if not isinstance(geom.get("coordinates"), list):
            raise BuildError("invalid_feature", "要素几何坐标无效")


def _build_patch_for_target(target, base_ctx, next_ctx, fixture_mode, warnings):
    year, level, feature_id = target["year"], target["level"], target["featureId"]
    base_info = _new_info(base_ctx["table_info"])
    next_info = _new_info(next_ctx["table_info"])
    if base_info["table"] != next_info["table"]:
        raise BuildError("source_table_mismatch", "base/next GPKG 图层名不一致")
    if base_info["table"] != f"T{year}_{level}":
        raise BuildError("source_table_mismatch", "GPKG 图层名与 year/level 不一致")

    base_hint = target["baseFid"]
    next_hint = target["nextFid"]
    base_side = _resolve_side(
        base_ctx["conn"], base_ctx["cat"], base_info, year, level, feature_id,
        "base", base_hint, target["fromCode"], target["fromName"],
    )
    next_expected_code = target["toCode"]
    next_expected_name = target["toName"]
    if (next_expected_code is None or next_expected_name is None) and base_side is not None:
        if next_expected_code is None:
            next_expected_code = base_side["raw_code"]
        if next_expected_name is None:
            next_expected_name = base_side["raw_name"]
    next_side = _resolve_side(
        next_ctx["conn"], next_ctx["cat"], next_info, year, level, feature_id,
        "next", next_hint, next_expected_code, next_expected_name,
    )

    if base_side is None and next_side is None:
        raise BuildError("target_not_found", f"目标 {feature_id} 在 base/next 均未命中")
    if base_side is not None and next_side is not None:
        base_feature = base_side["feature"]
        next_feature = next_side["feature"]
        _validate_feature(base_feature)
        _validate_feature(next_feature)
        base_sha = feature_sha256(base_feature)
        next_sha = feature_sha256(next_feature)
        if base_sha == next_sha:
            raise BuildError(
                "unchanged_feature",
                f"要素 {feature_id} 8 字段与几何均未变化；拒绝生成空/假几何 patch",
            )
    elif base_side is not None:
        _validate_feature(base_side["feature"])
        base_sha = feature_sha256(base_side["feature"])
        next_sha = None
    else:
        _validate_feature(next_side["feature"])
        base_sha = None
        next_sha = feature_sha256(next_side["feature"])

    if base_side is not None:
        from_feature = base_side["feature"]
        from_obj = {
            "provinceCode": from_feature["properties"].get("provinceCode"),
            "bbox": geometry_bbox(from_feature.get("geometry")),
            "featureSha256": base_sha,
        }
    else:
        from_obj = None
    if next_side is not None:
        to_feature = next_side["feature"]
        to_obj = {
            "provinceCode": to_feature["properties"].get("provinceCode"),
            "bbox": geometry_bbox(to_feature.get("geometry")),
            "featureSha256": next_sha,
            "feature": to_feature,
        }
    else:
        to_obj = None

    op = "add" if base_side is None else ("delete" if next_side is None else "update")
    source_table = next_info["table"] if next_side is not None else base_info["table"]
    patch = {
        "schema": SCHEMA_PATCH,
        "sourceTable": source_table,
        "year": year,
        "level": level,
        "featureId": feature_id,
        "sourceFid": {
            "base": base_side["fid"] if base_side is not None else None,
            "next": next_side["fid"] if next_side is not None else None,
        },
        "baseFeatureSha256": base_sha,
        "from": from_obj,
        "to": to_obj,
    }
    patch_data = canonical_bytes(patch)
    patch_id = sha256_hex(patch_data)
    if b'"patchId"' in patch_data:
        raise BuildError("internal_error", "patch JSON 不应包含自身 patchId")

    reuse = _detect_fid_reuse(next_ctx["conn"], next_info, base_side, next_side)
    if reuse:
        warnings.append(
            {
                "code": "fid_reuse_detected",
                "featureId": feature_id,
                "baseFid": base_side["fid"] if base_side is not None else None,
                "nextFid": next_side["fid"] if next_side is not None else None,
            }
        )
    return {
        "scope": (year, level),
        "featureId": feature_id,
        "sourceTable": source_table,
        "patchId": patch_id,
        "patchKey": f"native-features/patches/{year}/{level}/{patch_id}.json",
        "patchBytes": patch_data,
        "patch": patch,
        "op": op,
        "fromProvince": from_obj["provinceCode"] if from_obj else None,
        "toProvince": to_obj["provinceCode"] if to_obj else None,
        "oldBBox": from_obj["bbox"] if from_obj else None,
        "newBBox": to_obj["bbox"] if to_obj else None,
        "baseFeatureSha256": base_sha,
        "nextFeatureSha256": next_sha,
    }


# ---------------------------------------------------------------------------
# Parent version / manifest merging
# ---------------------------------------------------------------------------


def _safe_key(key, label):
    if not isinstance(key, str) or not key or key.startswith("/") or "\\" in key:
        raise BuildError("invalid_key", f"{label} 路径无效")
    parts = Path(key).parts
    if any(part in ("", ".", "..") for part in parts):
        raise BuildError("invalid_key", f"{label} 路径包含非法段")
    return key


def _parse_scope_key(scope_key):
    match = SCOPE_RE.fullmatch(scope_key) if isinstance(scope_key, str) else None
    if not match:
        raise BuildError("invalid_scope", f"scope 键无效：{scope_key!r}")
    return int(match.group(1)), match.group(2)


def _validate_manifest_patch_item(item, year, level, label="parent patch"):
    if not isinstance(item, dict):
        raise BuildError("invalid_manifest", f"{label} 不是对象")
    required = {
        "patchId", "key", "bytes", "sha256", "featureId", "sourceTable",
        "sourceFid", "fromProvince", "toProvince", "oldBBox", "newBBox",
        "op", "baseFeatureSha256", "review",
    }
    if set(item) != required:
        raise BuildError("invalid_manifest", f"{label} 字段不完整或存在未知字段")
    _require_sha(item["patchId"], "patch.patchId")
    _require_sha(item["sha256"], "patch.sha256")
    if item["patchId"] != item["sha256"]:
        raise BuildError("invalid_manifest", f"{label} patchId 与 sha256 不一致")
    _safe_key(item["key"], "patch.key")
    if not PATCH_KEY_RE.fullmatch(item["key"]):
        raise BuildError("invalid_manifest", f"{label} patch key 路径不合约定")
    if not isinstance(item["bytes"], int) or item["bytes"] < 0:
        raise BuildError("invalid_manifest", f"{label} bytes 无效")
    if not isinstance(item["featureId"], str) or not item["featureId"]:
        raise BuildError("invalid_manifest", f"{label} featureId 无效")
    if item["sourceTable"] != f"T{year}_{level}":
        raise BuildError("invalid_manifest", f"{label} sourceTable 与 scope 不一致")
    if not isinstance(item["sourceFid"], dict) or set(item["sourceFid"]) != {"base", "next"}:
        raise BuildError("invalid_manifest", f"{label} sourceFid 无效")
    for side in ("base", "next"):
        value = item["sourceFid"][side]
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise BuildError("invalid_manifest", f"{label} sourceFid.{side} 无效")
    if item["op"] not in ("add", "update", "delete"):
        raise BuildError("invalid_manifest", f"{label} op 无效")
    if item["baseFeatureSha256"] is not None:
        _require_sha(item["baseFeatureSha256"], "patch.baseFeatureSha256")
    return item


def _check_source_fid_identity_claims(patches, label, code):
    """Reject one source-table row fid being bound to multiple identities.

    Base and next snapshots are checked separately because a single fid may be
    legitimately reused by a different identity on the next side (delete/add).
    """
    claims = {}
    for item in patches:
        feature_id = item.get("featureId")
        source_fid = item.get("sourceFid")
        if not isinstance(feature_id, str) or not isinstance(source_fid, dict):
            continue
        for side in ("base", "next"):
            fid = source_fid.get(side)
            if fid is None:
                continue
            key = (side, fid)
            existing = claims.get(key)
            if existing is not None and existing != feature_id:
                raise BuildError(
                    code,
                    f"{label} 同一源表 FID {side}={fid} 被多个 identity 引用：{existing} / {feature_id}",
                )
            claims[key] = feature_id
    return claims


def _load_parent_version(parent_file: Path, parent_package_root, base_triple, parent_sha_expected):
    raw = parent_file.read_bytes()
    parent_sha = sha256_hex(raw)
    if parent_sha_expected is not None and parent_sha_expected != parent_sha:
        raise BuildError("parent_version_sha_mismatch", "父版本文件 SHA 与指定值不一致")
    if SHA_RE.fullmatch(parent_file.stem) and parent_file.stem != parent_sha:
        raise BuildError("parent_version_sha_mismatch", "父版本文件名 SHA 与内容不一致")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BuildError("parent_version_invalid", f"父版本文件不是有效 JSON：{exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
        raise BuildError("parent_version_schema", "父版本 schema 不受支持")
    parent_base_version = data.get("baseVersion")
    if not isinstance(parent_base_version, str) or not SHA_RE.fullmatch(parent_base_version):
        raise BuildError("parent_version_invalid", "父版本缺少有效 baseVersion")
    parent_of_parent = data.get("parentVersion")
    if parent_of_parent is not None and (not isinstance(parent_of_parent, str) or not SHA_RE.fullmatch(parent_of_parent)):
        raise BuildError("parent_version_invalid", "父版本 parentVersion 无效")
    scopes = data.get("scopes")
    if not isinstance(scopes, dict):
        raise BuildError("parent_version_invalid", "父版本 scopes 必须是对象")
    if parent_base_version != base_triple["baseVersion"]:
        raise BuildError("parent_base_mismatch", "父版本 baseVersion 与本次 base 不一致")

    if parent_package_root is None:
        if len(parent_file.parents) >= 4 and parent_file.parent.name == "versions":
            parent_package_root = parent_file.parents[3]
    if parent_package_root is None:
        raise BuildError("parent_package_root_missing", "无法推断父版本包根目录，请提供 --parent-package-root")
    parent_package_root = Path(parent_package_root).resolve()

    parent_manifests = {}
    validated_scopes = {}
    parent_patches_by_scope = {}
    parent_patch_data_by_scope = {}
    for scope_key, ref in scopes.items():
        year, level = _parse_scope_key(scope_key)
        if not isinstance(ref, dict) or set(ref) != {"key", "bytes", "sha256"}:
            raise BuildError("parent_version_invalid", f"父版本 scope {scope_key} 引用字段无效")
        key = _safe_key(ref["key"], "scope.key")
        if not MANIFEST_KEY_RE.fullmatch(key):
            raise BuildError("parent_version_invalid", f"父版本 scope {scope_key} manifest key 无效")
        expected_key = f"native-features/updates/manifests/{year}/{level}/{ref['sha256']}.json"
        if key != expected_key:
            raise BuildError("parent_version_invalid", f"父版本 scope {scope_key} manifest key 与 SHA 不符")
        if not isinstance(ref["bytes"], int) or ref["bytes"] < 0:
            raise BuildError("parent_version_invalid", f"父版本 scope {scope_key} bytes 无效")
        _require_sha(ref["sha256"], "scope.sha256")
        manifest_path = parent_package_root / key
        try:
            mbytes = manifest_path.read_bytes()
        except OSError as exc:
            raise BuildError("parent_manifest_missing", f"父版本 manifest 不存在：{key}") from exc
        if len(mbytes) != ref["bytes"] or sha256_hex(mbytes) != ref["sha256"]:
            raise BuildError("parent_manifest_pin_mismatch", f"父版本 manifest 字节/SHA 不匹配：{key}")
        try:
            manifest = json.loads(mbytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BuildError("parent_manifest_invalid", f"父版本 manifest 不是有效 JSON：{exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA_MANIFEST:
            raise BuildError("parent_manifest_invalid", "父版本 manifest schema 不受支持")
        if manifest.get("year") != year or manifest.get("level") != level:
            raise BuildError("parent_manifest_invalid", "父版本 manifest 的 year/level 与 scope 不一致")
        base = manifest.get("base")
        if not isinstance(base, dict) or base != {
            "baseVersion": base_triple["baseVersion"],
            "rootIndexSha256": base_triple["rootIndexSha256"],
            "manifestSha256": base_triple["manifestSha256"],
        }:
            raise BuildError("parent_base_mismatch", f"父版本 manifest {scope_key} 的 base 与本次 base 不一致")
        patches = manifest.get("patches")
        if not isinstance(patches, list):
            raise BuildError("parent_manifest_invalid", "父版本 manifest patches 必须是数组")
        items = {}
        patch_data_by_id = {}
        for item in patches:
            _validate_manifest_patch_item(item, year, level)
            if item["featureId"] in items:
                raise BuildError("parent_manifest_invalid", "父版本 manifest 同一 identity 重复")
            patch_path = parent_package_root / item["key"]
            try:
                pbytes = patch_path.read_bytes()
            except OSError as exc:
                raise BuildError("parent_patch_missing", f"父版本 patch 对象不存在：{item['key']}") from exc
            if len(pbytes) != item["bytes"] or sha256_hex(pbytes) != item["sha256"]:
                raise BuildError("parent_patch_pin_mismatch", f"父版本 patch 对象 pin 不匹配：{item['key']}")
            try:
                pdata = json.loads(pbytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise BuildError("parent_patch_invalid", f"父版本 patch 不是有效 JSON：{exc}") from exc
            if (
                not isinstance(pdata, dict)
                or pdata.get("schema") != SCHEMA_PATCH
                or pdata.get("featureId") != item["featureId"]
                or pdata.get("sourceTable") != item["sourceTable"]
                or pdata.get("year") != year
                or pdata.get("level") != level
            ):
                raise BuildError("parent_patch_invalid", "父版本 patch 内容与 manifest 引用不一致")
            to_obj = pdata.get("to")
            if to_obj is not None:
                if not isinstance(to_obj, dict) or not isinstance(to_obj.get("featureSha256"), str):
                    raise BuildError("parent_patch_invalid", "父版本 patch.to.featureSha256 无效")
                _require_sha(to_obj["featureSha256"], "parent patch to.featureSha256")
            items[item["featureId"]] = item
            patch_data_by_id[item["featureId"]] = pdata
        _check_source_fid_identity_claims(
            list(items.values()),
            f"父版本 manifest {scope_key}",
            "parent_manifest_invalid",
        )
        parent_manifests[scope_key] = manifest
        validated_scopes[scope_key] = dict(ref)
        parent_patches_by_scope[scope_key] = items
        parent_patch_data_by_scope[scope_key] = patch_data_by_id

    return {
        "sha": parent_sha,
        "data": data,
        "root": parent_package_root,
        "scopes": validated_scopes,
        "manifests": parent_manifests,
        "patches_by_scope": parent_patches_by_scope,
        "patch_data_by_scope": parent_patch_data_by_scope,
    }


# ---------------------------------------------------------------------------
# Package build
# ---------------------------------------------------------------------------


def _build_manifest_item(result, review):
    patch = result["patch"]
    return {
        "patchId": result["patchId"],
        "key": result["patchKey"],
        "bytes": len(result["patchBytes"]),
        "sha256": result["patchId"],
        "featureId": result["featureId"],
        "sourceTable": result["sourceTable"],
        "sourceFid": patch["sourceFid"],
        "fromProvince": result["fromProvince"],
        "toProvince": result["toProvince"],
        "oldBBox": result["oldBBox"],
        "newBBox": result["newBBox"],
        "op": result["op"],
        "baseFeatureSha256": result["baseFeatureSha256"],
        "review": review,
    }


def _build_manifest_item_from_patch(patch, patch_bytes, review):
    patch_id = sha256_hex(patch_bytes)
    patch_key = f"native-features/patches/{patch['year']}/{patch['level']}/{patch_id}.json"
    from_obj = patch.get("from")
    to_obj = patch.get("to")
    op = "add" if from_obj is None else ("delete" if to_obj is None else "update")
    return {
        "patchId": patch_id,
        "key": patch_key,
        "bytes": len(patch_bytes),
        "sha256": patch_id,
        "featureId": patch["featureId"],
        "sourceTable": patch["sourceTable"],
        "sourceFid": patch["sourceFid"],
        "fromProvince": from_obj.get("provinceCode") if from_obj else None,
        "toProvince": to_obj.get("provinceCode") if to_obj else None,
        "oldBBox": from_obj.get("bbox") if from_obj else None,
        "newBBox": to_obj.get("bbox") if to_obj else None,
        "op": op,
        "baseFeatureSha256": patch.get("baseFeatureSha256"),
        "review": review,
    }


def _cumulative_patch(parent_patch, result, year, level):
    """Rewrite a same-identity follow-up patch relative to the immutable root base.

    The incoming edit is validated against the parent active SHA separately; the
    cumulative manifest patch must start from the parent patch's original
    ``from``/``baseFeatureSha256``/``sourceFid.base`` so the Worker can apply the
    single manifest entry to the unchanged root baseline.
    """
    parent_from = parent_patch.get("from")
    parent_base_sha = parent_patch.get("baseFeatureSha256")
    parent_source = parent_patch.get("sourceFid") or {}
    if parent_from is not None:
        if not isinstance(parent_from, dict) or parent_from.get("featureSha256") != parent_base_sha:
            raise BuildError("parent_patch_invalid", "父版本 patch from.featureSha256 与 baseFeatureSha256 不一致")
        if parent_source.get("base") is None:
            raise BuildError("parent_patch_invalid", "父版本更新 patch 缺少 sourceFid.base")
    else:
        if parent_base_sha is not None or parent_source.get("base") is not None:
            raise BuildError("parent_patch_invalid", "父版本新增 patch 的 base 字段不一致")
    new_patch = result["patch"]
    if parent_patch.get("sourceTable") != new_patch.get("sourceTable"):
        raise BuildError("source_table_mismatch", "父版本与本次 patch 源表不一致")
    cumulative = {
        "schema": SCHEMA_PATCH,
        "sourceTable": new_patch["sourceTable"],
        "year": year,
        "level": level,
        "featureId": result["featureId"],
        "sourceFid": {
            "base": parent_source.get("base"),
            "next": new_patch["sourceFid"]["next"],
        },
        "baseFeatureSha256": parent_base_sha,
        "from": parent_from,
        "to": new_patch["to"],
    }
    return cumulative, canonical_bytes(cumulative)


def _verify_review_entry(entry, result):
    if entry is None:
        return None
    if entry["baseFeatureSha256"] != result["baseFeatureSha256"]:
        return None
    if entry["nextFeatureSha256"] != result["nextFeatureSha256"]:
        return None
    return entry["review"]


def build_package(args):
    targets, list_fixture, warnings = load_targets(Path(args.verified_list).resolve())
    fixture_mode = bool(args.fixture or list_fixture)

    base_version = args.base_version
    if not base_version:
        raise BuildError("args_invalid", "必须提供 --base-version（或由父版本提供）")
    base_version = _require_sha(base_version, "--base-version")
    base_triple = {
        "baseVersion": base_version,
        "rootIndexSha256": _require_sha(args.base_root_index_sha256, "--base-root-index-sha256"),
        "manifestSha256": _require_sha(args.base_manifest_sha256, "--base-manifest-sha256"),
    }

    receipt_entries, _receipt_sha = load_review_receipt(
        Path(args.review_receipt).resolve() if args.review_receipt else None,
        fixture_mode,
    )

    parent = None
    if args.parent_version_file:
        parent = _load_parent_version(
            Path(args.parent_version_file).resolve(),
            Path(args.parent_package_root).resolve() if args.parent_package_root else None,
            base_triple,
            args.parent_version_sha,
        )
        # Parent baseVersion must match; validated inside.
    parent_sha = parent["sha"] if parent else None

    publication_inputs = None
    # Tolerate legacy/direct callers whose argparse Namespace predates the five
    # publication flags: missing attributes mean the legacy no-publication path.
    publication_job_id = getattr(args, "publication_job_id", None)
    publication_job_version_arg = getattr(args, "publication_job_version", None)
    publication_export_digest_sha256 = getattr(args, "publication_export_digest_sha256", None)
    publication_base_root_version = getattr(args, "publication_base_root_version", None)
    publication_base_active_version = getattr(args, "publication_base_active_version", None)
    publication_values = (
        publication_job_id,
        publication_job_version_arg,
        publication_export_digest_sha256,
        publication_base_root_version,
        publication_base_active_version,
    )
    if any(value is not None for value in publication_values):
        if any(value is None for value in publication_values):
            raise BuildError(
                "publication_args_incomplete",
                "所有 --publication-* 参数必须同时提供或全部省略",
            )
        try:
            publication_job_version = int(publication_job_version_arg)
        except (TypeError, ValueError) as exc:
            raise BuildError("publication_invalid", "--publication-job-version 必须是正整数") from exc
        try:
            publication_inputs = validate_publication_inputs(
                publication_job_id,
                publication_job_version,
                publication_export_digest_sha256,
                publication_base_root_version,
                publication_base_active_version,
            )
        except PublicationBindingError as exc:
            raise BuildError(exc.code, exc.message) from exc
    parent_scopes = parent["scopes"] if parent else {}
    parent_patches = parent["patches_by_scope"] if parent else {}

    if args.base_gpkg or args.next_gpkg:
        years = {target["year"] for target in targets}
        if len(years) != 1:
            raise BuildError("args_invalid", "使用 --base-gpkg/--next-gpkg 时目标只能属于同一年")
    base_catalog_path = Path(args.catalog).resolve()
    next_catalog_path = Path(args.next_catalog).resolve() if args.next_catalog else base_catalog_path
    for label, path in (("base catalog", base_catalog_path), ("next catalog", next_catalog_path)):
        if not path.is_file():
            raise BuildError("catalog_missing", f"{label} 不存在：{path}")

    results = []
    with ExitStack() as stack:
        catalogs = {}
        base_conns = {}
        next_conns = {}
        base_infos = {}
        next_infos = {}

        def get_catalog(path):
            if path not in catalogs:
                catalogs[path] = stack.enter_context(closing(nf._connect_ro(path)))
            return catalogs[path]

        def get_conn(cache, path):
            if path not in cache:
                cache[path] = stack.enter_context(closing(nf._connect_ro(path)))
            return cache[path]

        def get_info(cache, conn, year, level):
            key = (id(conn), year, level)
            if key not in cache:
                cache[key] = nf._column_info(conn, year, level)
            return cache[key]

        for target in targets:
            year, level = target["year"], target["level"]
            base_path, next_path = _resolve_gpkg_paths(args, year)
            base_conn = get_conn(base_conns, base_path)
            next_conn = get_conn(next_conns, next_path)
            base_ctx = {
                "conn": base_conn,
                "cat": get_catalog(base_catalog_path),
                "table_info": get_info(base_infos, base_conn, year, level),
            }
            next_ctx = {
                "conn": next_conn,
                "cat": get_catalog(next_catalog_path),
                "table_info": get_info(next_infos, next_conn, year, level),
            }
            result = _build_patch_for_target(
                target, base_ctx, next_ctx, fixture_mode, warnings
            )
            if fixture_mode:
                review = {"fixture": True}
            else:
                entry = receipt_entries.get((year, level, target["featureId"])) if receipt_entries else None
                review = _verify_review_entry(entry, result)
            result["review"] = review
            results.append(result)

    # Group targeted patches by scope; merge with parent manifests.
    grouped = {}
    for result in results:
        grouped.setdefault(result["scope"], []).append(result)

    manifest_objects = {}
    patch_objects = {}
    generated_patch_bytes = {}
    reused_keys = set()
    new_scopes = {scope_key: dict(ref) for scope_key, ref in parent_scopes.items()}

    for scope, scope_results in grouped.items():
        year, level = scope
        scope_key = f"{year}/{level}"
        merged = {}
        if parent and scope_key in parent_patches:
            merged = dict(parent_patches[scope_key])
        elif parent:
            # Validate no parent scope for this exact scope; start empty.
            merged = {}

        for result in scope_results:
            existing = merged.get(result["featureId"])
            if existing is not None:
                parent_pdata = parent["patch_data_by_scope"][scope_key].get(result["featureId"])
                if parent_pdata is None:
                    raise BuildError("parent_manifest_invalid", "父版本 manifest 缺少对应 patch 对象")
                parent_to = parent_pdata.get("to")
                active_feature_sha = None if parent_to is None else parent_to.get("featureSha256")
                if result["baseFeatureSha256"] != active_feature_sha:
                    raise BuildError(
                        "active_identity_base_mismatch",
                        "该 identity 已有激活最新项，第二批必须基于当前最新 featureSha；"
                        "从旧基线修改同条须人工协调，拒绝覆盖",
                    )
                cumulative_patch, cumulative_bytes = _cumulative_patch(
                    parent_pdata, result, year, level
                )
                if b'"patchId"' in cumulative_bytes:
                    raise BuildError("internal_error", "patch JSON 不应包含自身 patchId")
                cumulative_key = (
                    f"native-features/patches/{year}/{level}/"
                    f"{sha256_hex(cumulative_bytes)}.json"
                )
                generated_patch_bytes[cumulative_key] = cumulative_bytes
                item = _build_manifest_item_from_patch(
                    cumulative_patch, cumulative_bytes, result["review"]
                )
            else:
                item = _build_manifest_item(result, result["review"])
            merged[result["featureId"]] = item

        patches_list = [merged[feature_id] for feature_id in sorted(merged)]
        _check_source_fid_identity_claims(
            patches_list,
            f"清单 {scope_key}",
            "sourceFid_identity_conflict",
        )
        manifest = {
            "schema": SCHEMA_MANIFEST,
            "year": year,
            "level": level,
            "base": base_triple,
            "patches": patches_list,
        }
        manifest_bytes = canonical_bytes(manifest)
        manifest_sha = sha256_hex(manifest_bytes)
        manifest_key = f"native-features/updates/manifests/{year}/{level}/{manifest_sha}.json"

        parent_manifest = parent["manifests"].get(scope_key) if parent else None
        parent_ref = parent_scopes.get(scope_key) if parent else None
        if (
            parent_manifest is not None
            and parent_ref is not None
            and canonical_bytes(parent_manifest) == manifest_bytes
            and parent_ref["sha256"] == manifest_sha
        ):
            new_scopes[scope_key] = dict(parent_ref)
            reused_keys.add(parent_ref["key"])
        else:
            new_scopes[scope_key] = {
                "key": manifest_key,
                "bytes": len(manifest_bytes),
                "sha256": manifest_sha,
            }
            manifest_objects[manifest_key] = manifest_bytes

        for item in patches_list:
            patch_key = item["key"]
            # Find generated bytes if built in this run (normal or cumulative patch).
            generated = next(
                (r for r in results if r["patchKey"] == patch_key), None
            )
            generated_bytes = (
                generated["patchBytes"] if generated is not None
                else generated_patch_bytes.get(patch_key)
            )
            if generated_bytes is not None:
                patch_objects[patch_key] = generated_bytes
            if parent and (parent["root"] / patch_key).is_file():
                try:
                    pbytes = (parent["root"] / patch_key).read_bytes()
                except OSError:
                    pbytes = None
                if pbytes is not None and len(pbytes) == item["bytes"] and sha256_hex(pbytes) == item["sha256"]:
                    reused_keys.add(patch_key)
                    patch_objects.pop(patch_key, None)
                elif generated_bytes is None:
                    raise BuildError("parent_patch_missing", f"父版本引用 patch 对象不可复用：{patch_key}")
            elif generated_bytes is None:
                raise BuildError("parent_patch_missing", f"缺失被引用的 patch 对象：{patch_key}")

    version_scopes = {
        key: new_scopes[key] for key in sorted(new_scopes, key=lambda k: _parse_scope_key(k))
    }
    if parent is not None and version_scopes == parent_scopes:
        raise BuildError("empty_update", "本次目标相对父版本无任何变化，拒绝产生空更新")
    if not version_scopes:
        raise BuildError("empty_batch", "没有任何 scope 可发布，拒绝产生空更新")

    publication_metadata = None
    if publication_inputs is not None:
        if len(version_scopes) != 1:
            raise BuildError(
                "publication_scope_unsupported",
                "绑定 publication 元数据的任务只支持单一 scope/patch collection；多 scope 请拆分交付",
            )
        scope_key = next(iter(version_scopes))
        scope_ref = version_scopes[scope_key]
        if scope_ref["key"] in manifest_objects:
            manifest_obj = json.loads(manifest_objects[scope_ref["key"]].decode("utf-8"))
        elif parent is not None and scope_key in parent["manifests"]:
            manifest_obj = parent["manifests"][scope_key]
        else:
            raise BuildError("publication_manifest_missing", "无法解析用于 publication 元数据的 scope manifest")
        try:
            publication_metadata = build_publication_metadata(
                publication_inputs,
                parent_version=parent_sha,
                scope_key=scope_key,
                manifest_sha256=scope_ref["sha256"],
                manifest_patches=manifest_obj.get("patches") if isinstance(manifest_obj, dict) else None,
            )
        except PublicationBindingError as exc:
            raise BuildError(exc.code, exc.message) from exc

    version = {
        "schema": SCHEMA_VERSION,
        "baseVersion": base_version,
        "parentVersion": parent_sha,
        "scopes": version_scopes,
    }
    if publication_metadata is not None:
        version["publication"] = publication_metadata
    version_bytes = canonical_bytes(version)
    version_sha = sha256_hex(version_bytes)
    version_key = f"native-features/updates/versions/{version_sha}.json"

    # Collect all referenced objects from the version's manifests (and version file).
    # Each entry: {kind, data: bytes|None, bytes: int, sha256: str, reused: bool}
    objects = {}
    for scope_key, ref in version_scopes.items():
        key = ref["key"]
        if key in manifest_objects:
            data = manifest_objects[key]
            objects[key] = {
                "kind": "manifest",
                "data": data,
                "bytes": len(data),
                "sha256": sha256_hex(data),
                "reused": False,
            }
            manifest = json.loads(data.decode("utf-8"))
        else:
            if (
                parent is None
                or scope_key not in parent["manifests"]
                or parent_scopes.get(scope_key, {}).get("key") != key
            ):
                raise BuildError("internal_error", f"无法解析父版本 manifest 引用：{key}")
            manifest = parent["manifests"][scope_key]
            objects[key] = {
                "kind": "manifest",
                "data": None,
                "bytes": ref["bytes"],
                "sha256": ref["sha256"],
                "reused": True,
            }
        for item in manifest.get("patches", []):
            pkey = item["key"]
            if pkey in patch_objects:
                pdata = patch_objects[pkey]
                objects[pkey] = {
                    "kind": "patch",
                    "data": pdata,
                    "bytes": len(pdata),
                    "sha256": sha256_hex(pdata),
                    "reused": False,
                }
            else:
                objects[pkey] = {
                    "kind": "patch",
                    "data": None,
                    "bytes": item["bytes"],
                    "sha256": item["sha256"],
                    "reused": True,
                }
    objects[version_key] = {
        "kind": "version",
        "data": version_bytes,
        "bytes": len(version_bytes),
        "sha256": version_sha,
        "reused": False,
    }

    # Verify reused objects actually exist byte-identically in parent package root.
    if parent is not None:
        for key, meta in objects.items():
            if not meta["reused"]:
                continue
            path = parent["root"] / key
            if not path.is_file():
                raise BuildError("parent_object_missing", f"父版本对象不存在：{key}")
            raw = path.read_bytes()
            if len(raw) != meta["bytes"] or sha256_hex(raw) != meta["sha256"]:
                raise BuildError("parent_object_pin_mismatch", f"父版本对象 pin 不匹配：{key}")

    # Preflight every destination before writing any object.  Existing files
    # are never overwritten; the summary path belongs to the same payload
    # group, so a pre-existing or failed summary must not leave new objects.
    out_root = Path(args.out).resolve()
    if out_root.exists() and not out_root.is_dir():
        raise BuildError("output_not_empty", f"输出路径不是目录，拒绝覆盖：{out_root}")
    if out_root.exists() and any(out_root.iterdir()):
        raise BuildError("output_not_empty", f"输出目录非空，拒绝覆盖：{out_root}")

    summary_path = Path(args.summary_out).resolve() if args.summary_out else None
    if summary_path is not None:
        if summary_path == out_root:
            raise BuildError("summary_invalid", f"summary 路径不能与输出根目录相同：{summary_path}")
        if summary_path.exists() or summary_path.is_symlink():
            raise BuildError("summary_exists", f"summary 文件已存在：{summary_path}")
        probe = summary_path.parent
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        if probe.exists() and not probe.is_dir():
            raise BuildError("summary_invalid", f"summary 父路径不是目录：{probe}")

    object_list = [
        {
            "key": key,
            "kind": objects[key]["kind"],
            "bytes": objects[key]["bytes"],
            "sha256": objects[key]["sha256"],
            "reused": bool(objects[key]["reused"]),
        }
        for key in sorted(objects)
    ]

    summary = {
        "schema": SCHEMA_SUMMARY,
        "fixture": fixture_mode,
        "baseVersion": base_version,
        "parentVersion": parent_sha,
        "version": {"key": version_key, "bytes": len(version_bytes), "sha256": version_sha},
        "scopes": version_scopes,
        "objects": object_list,
        "rollback": {
            "toParentVersion": parent_sha,
            "toBaseVersion": base_version,
        },
        "warnings": warnings,
    }
    summary_bytes = canonical_bytes(summary)
    if summary_path is not None:
        planned_paths = {
            out_root / key for key in objects if not objects[key]["reused"]
        }
        if summary_path in planned_paths:
            raise BuildError("summary_invalid", f"summary 路径与输出对象冲突：{summary_path}")

    created_files = []
    created_dirs = []

    def ensure_dir(path: Path):
        missing = []
        current = path
        while not current.exists():
            missing.append(current)
            if current.parent == current:
                break
            current = current.parent
        for directory in reversed(missing):
            try:
                directory.mkdir()
            except FileExistsError:
                if not directory.is_dir():
                    raise
            else:
                created_dirs.append(directory)

    try:
        ensure_dir(out_root)
        targets = []
        for key in sorted(objects):
            meta = objects[key]
            if meta["reused"]:
                continue
            target_path = out_root / key
            if target_path.exists() or target_path.is_symlink():
                raise BuildError("output_exists", f"输出对象已存在：{key}")
            targets.append((key, meta, target_path))
        for key, meta, target_path in targets:
            ensure_dir(target_path.parent)
            try:
                stream = target_path.open("xb")
            except FileExistsError as exc:
                raise BuildError("output_exists", f"输出对象已存在：{key}") from exc
            except OSError as exc:
                raise BuildError("output_write_failed", f"无法写入输出对象：{key}：{exc}") from exc
            created_files.append(target_path)
            try:
                with stream:
                    stream.write(meta["data"])
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError as exc:
                raise BuildError("output_write_failed", f"无法写入输出对象：{key}：{exc}") from exc
        if summary_path is not None:
            try:
                ensure_dir(summary_path.parent)
            except OSError as exc:
                raise BuildError(
                    "summary_write_failed", f"无法创建 summary 目录：{exc}"
                ) from exc
            try:
                stream = summary_path.open("xb")
            except FileExistsError as exc:
                raise BuildError("summary_exists", f"summary 文件已存在：{summary_path}") from exc
            except OSError as exc:
                raise BuildError(
                    "summary_write_failed", f"无法写入 summary：{exc}"
                ) from exc
            created_files.append(summary_path)
            try:
                with stream:
                    stream.write(summary_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError as exc:
                raise BuildError(
                    "summary_write_failed", f"无法写入 summary：{exc}"
                ) from exc
    except BaseException:
        for path in reversed(created_files):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        description="Build local incremental native-feature patch/manifest/version objects."
    )
    parser.add_argument("--verified-list", required=True, help="verified/revision targets JSON")
    parser.add_argument("--out", required=True, help="new/empty output root directory")
    parser.add_argument("--catalog", required=True, help="base catalog SQLite (read-only)")
    parser.add_argument("--next-catalog", help="next catalog SQLite (defaults to --catalog)")
    parser.add_argument("--base-dir", help="directory with base T{year}.gpkg / T{year}_R2.gpkg")
    parser.add_argument("--next-dir", help="directory with next T{year}.gpkg / T{year}_R2.gpkg")
    parser.add_argument("--base-gpkg", help="explicit base GPKG (single-year input only)")
    parser.add_argument("--next-gpkg", help="explicit next GPKG (single-year input only)")
    parser.add_argument("--base-version", required=True, help="base version id")
    parser.add_argument("--base-root-index-sha256", required=True, help="base root index sha256")
    parser.add_argument("--base-manifest-sha256", required=True, help="base manifest sha256")
    parser.add_argument("--parent-version-file", help="parent updates version JSON for delta reuse")
    parser.add_argument("--parent-package-root", help="root containing parent native-features/ objects")
    parser.add_argument("--parent-version-sha", help="expected parent version file sha256")
    parser.add_argument("--review-receipt", help="external local review receipt JSON")
    parser.add_argument("--fixture", action="store_true", help="mark synthetic test output as fixture")
    parser.add_argument("--summary-out", help="optional path to write build summary JSON")
    parser.add_argument("--publication-job-id", help="owner-approved publish job id for immutable version publication metadata")
    parser.add_argument("--publication-job-version", help="owner-approved publish job version (positive integer)")
    parser.add_argument("--publication-export-digest-sha256", help="server export_digest_sha256 binding this job/version")
    parser.add_argument("--publication-base-root-version", help="approved export base.root_version expected root")
    parser.add_argument("--publication-base-active-version", help="approved export base.active_version expected base")
    return parser


def _write_utf8(stream, text):
    data = text.encode("utf-8")
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        buffer.write(data)
        buffer.flush()
    else:
        stream.write(text)
        stream.flush()


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        summary = build_package(args)
    except BuildError as exc:
        _write_utf8(
            sys.stderr,
            json.dumps({"error": exc.code, "message": exc.message}, ensure_ascii=False) + "\n",
        )
        return 2
    _write_utf8(sys.stdout, json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
