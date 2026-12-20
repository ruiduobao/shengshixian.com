#!/usr/bin/env python3
"""Build the full-precision public annual release packages from effective vectors.

Each year is resolved through server/catalog.py: ``_resolve_gpkg`` selects the
effective R1/R2 source (1995-1999 prefer R2), and the optional approved island
overlay resolves to the corrected GPKG when present.  Only the public field
whitelist from tools/annual_formats.py is written; the native private source
GPKG is never copied or published.  One sanitized full-precision GPKG and the
three standard annual ZIP formats (SHP, KML, GeoJSON) are produced per year,
then recorded in an isolated release directory with a SHA-256 index.

Example:
  python -B tools/build_native_annual.py --years 2026 --output runtime/native-annual
  python -B tools/build_native_annual.py --years 1949 2026 --verify
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import uuid
import zipfile
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError, OSError):
        pass

# Pin single-threaded execution before importing the converter/geospatial stack.
for _thread_var in ("GDAL_NUM_THREADS", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                    "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[_thread_var] = "1"

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "server"
DEFAULT_OUTPUT = ROOT / "runtime" / "native-annual"
DEFAULT_WORK = ROOT / "runtime" / "native-annual-work"
YEARS = tuple(range(1949, 2027))
LEVELS = ("province", "prefecture", "county")
FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName",
          "year", "kind")
FORMATS = ("shp", "kml", "geojson")
SCHEMA_VERSION = 1
PACKAGE_VERSION = "native-annual"
PRECISION = "native"
PUBLISH_PREFIX = "native-annual/"
HASH = re.compile(r"^[0-9a-f]{64}$")
YEAR_TOKEN = re.compile(r"^(?:19[4-9][0-9]|20[0-2][0-9])$")
SOURCES = frozenset({"R1", "R2", "R1+NLD", "R2+NLD"})
GRADED_FIRST_YEAR = 1949
GRADED_LAST_YEAR = 1979
IDENTITY_VERSION = 2
BUILDER_PATH = Path(__file__).resolve()
_INDEX_KEYS = {"schemaVersion", "version", "precision", "fields", "years"}
_ENTRY_KEYS = {"year", "gpkg", "formats"}
_ENTRY_OPTIONAL = frozenset({"source", "grade"})
_META_KEYS = {"key", "bytes", "sha256"}
_RECEIPT_KEYS = {"schemaVersion", "year", "precision", "source_sha256",
                 "source_version", "converter_sha256", "files"}
_RECEIPT_OPTIONAL = frozenset({"source", "identity_version", "builder_sha256", "grade"})
_FORBIDDEN_OUTPUT_ROOTS = ("server", "tools", "dist", "dist-pending-codex-01",
                           "cloud", "qa", "src", "public", "compat", "legacy",
                           "node_modules", "runtime/cloud-release",
                           "runtime/cloud-public")
_SOURCE_SELECTION_SCHEMA = "ctamap.native-annual.local-source-selection.v1"
_SOURCE_SELECTION_SCOPE = "local_candidate_source_selection_only"
_SOURCE_SELECTION_STATUSES = frozenset({
    "local_candidate_verified_not_nationally_activated",
    "local_candidate_not_production_authorized",
})
_METADATA_ONLY_CHANGE_CLASS = "metadata_only_public_8_fields_unchanged"
_SOURCE_SELECTION_TOP_KEYS = frozenset({
    "schema", "selection_id", "scope", "status", "entries",
})
_SOURCE_SELECTION_TOP_OPTIONAL = frozenset({
    "created_local", "notes", "rule_id", "rule_sha256",
})
_SOURCE_SELECTION_ENTRY_KEYS = frozenset({
    "year", "source_path", "source_bytes", "source_sha256",
    "preimage_path", "preimage_bytes", "preimage_sha256",
    "source_version", "source_label", "change_class",
    "public_8_fields_unchanged", "geometry_blobs_unchanged",
    "changed_fields", "verification_receipt", "independent_acceptance",
})
_SOURCE_SELECTION_ENTRY_OPTIONAL = frozenset({
    "notes", "rule_id", "rule_sha256", "rollback", "admission", "parentChain",
})
_SELECTION_BINDING_SCHEMA = "ctamap.native-annual.selection-binding.v1"
_PUBLIC_MODEL_COLUMNS = frozenset({
    "featureId", "code", "name", "level", "provinceCode", "provinceName",
    "year", "kind", "地名", "区划码", "省级", "省级码", "地级", "地级码",
    "县级码", "县级类", "地级类", "省", "省类型", "县级",
})
_TEAM_REVISED_VERSION = "full-1949-2026-macau-composed-v1"
_TEAM_REVISED_YEARS = frozenset({1999})
_R2_SOURCE_YEARS = frozenset(range(1995, 2000))
_NLD_SOURCE_YEARS = frozenset(range(2011, 2027))
_TRUSTED_SOURCE_LABELS = frozenset({"R1", "R2", "R1+NLD", "R2+NLD"})


def _iter_json_strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_json_strings(item)
    elif isinstance(value, str):
        yield value


def _public_8field_flags(value, path=""):
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}/{key}"
            normalized = child.lower().replace("_", "").replace("-", "")
            if key == "unchanged" and "public" in normalized and (
                    "8field" in normalized or "protectedfield" in normalized):
                yield item
            yield from _public_8field_flags(item, child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _public_8field_flags(item, f"{path}/{index}")


def _selection_path(raw, base_dir, label):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label}路径无效")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(base_dir) / path
    return _regular_file(path, label).resolve(strict=True)


def _read_pinned_json(path, expected_sha256, label):
    if not _sha256_text(expected_sha256):
        raise ValueError(f"{label} SHA-256 无效")
    path = _regular_file(path, label)
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha256:
        raise ValueError(f"{label} SHA-256 不匹配: {path.name}")
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{label} 不是有效 JSON: {path.name}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} 顶层必须是 JSON 对象: {path.name}")
    return value


def _sha256_text(value):
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def _receipt_is_positive(value, label):
    verdict = value.get("verdict")
    if verdict is not None:
        if not isinstance(verdict, str):
            raise ValueError(f"{label} 不是 PASS 结论")
        verdict_upper = verdict.strip().upper()
        positive_verdict = (
            verdict_upper == "PASS" or
            (verdict_upper.startswith("PASS_") and "FAIL" not in verdict_upper
             and "NOT_PASS" not in verdict_upper))
        if not positive_verdict:
            raise ValueError(f"{label} 不是 PASS 结论")
    ok = value.get("ok")
    if ok is not None and ok is not True:
        raise ValueError(f"{label} ok 不为 true")
    status = value.get("status")
    status_value = None
    if status is not None:
        if not isinstance(status, str) or not status.strip():
            raise ValueError(f"{label} status 无效")
        status_value = status.strip().lower().replace("-", "_").replace(" ", "_")
        positive = status_value in {
            "ok", "pass", "passed", "verified", "complete_verified",
        } or status_value.endswith("_pass") or "_pass_" in status_value or (
            "verified" in status_value and not status_value.startswith("not_"))
        if not positive:
            raise ValueError(f"{label} status 不是通过状态: {status!r}")
    if verdict is None and ok is None and status_value is None:
        raise ValueError(f"{label} 缺少通过结论标记")
    for flag in _public_8field_flags(value):
        if flag is not True:
            raise ValueError(f"{label} 记录 public 8-field unchanged 不为 true")


def _validate_selection_evidence(item, manifest_dir, label, required_shas):
    if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
        raise ValueError(f"{label} 必须仅含 path/sha256")
    path = _selection_path(item.get("path"), manifest_dir, label)
    document = _read_pinned_json(path, item.get("sha256"), label)
    strings = set(_iter_json_strings(document))
    for pin in required_shas:
        if pin not in strings:
            raise ValueError(f"{label} 未绑定哈希 {pin}")
    _receipt_is_positive(document, label)
    return {"path": path, "sha256": item["sha256"]}


def _load_source_selection(manifest_path, expected_sha256=None):
    if expected_sha256 is not None and not _sha256_text(expected_sha256):
        raise ValueError("本地源选择清单期望 SHA-256 无效")
    path = Path(manifest_path).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = _regular_file(path, "本地源选择清单").resolve(strict=True)
    data = path.read_bytes()
    manifest_sha = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and manifest_sha != expected_sha256:
        raise ValueError(
            f"本地源选择清单 SHA-256 不匹配: expected={expected_sha256} actual={manifest_sha}")
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("本地源选择清单不是有效 JSON") from exc
    if not isinstance(document, dict):
        raise ValueError("本地源选择清单顶层必须是 JSON 对象")
    keys = set(document)
    allowed = _SOURCE_SELECTION_TOP_KEYS | _SOURCE_SELECTION_TOP_OPTIONAL
    if not (_SOURCE_SELECTION_TOP_KEYS <= keys <= allowed):
        raise ValueError("本地源选择清单顶层字段无效")
    if document.get("schema") != _SOURCE_SELECTION_SCHEMA:
        raise ValueError("本地源选择清单 schema 无效")
    if not isinstance(document.get("selection_id"), str) or not document["selection_id"].strip():
        raise ValueError("本地源选择清单 selection_id 无效")
    if document.get("scope") != _SOURCE_SELECTION_SCOPE:
        raise ValueError("本地源选择仅限 local_candidate_source_selection_only，不授予生产/公开启用")
    if document.get("status") not in _SOURCE_SELECTION_STATUSES:
        raise ValueError("本地源选择状态必须明确为未全国启用/未生产授权")
    entries = document.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("本地源选择清单 entries 必须非空列表")
    normalized = {}
    manifest_dir = path.parent
    for raw in entries:
        if not isinstance(raw, dict):
            raise ValueError("本地源选择条目必须是 JSON 对象")
        entry_keys = set(raw)
        entry_allowed = _SOURCE_SELECTION_ENTRY_KEYS | _SOURCE_SELECTION_ENTRY_OPTIONAL
        if not (_SOURCE_SELECTION_ENTRY_KEYS <= entry_keys <= entry_allowed):
            raise ValueError("本地源选择条目字段无效")
        year = raw.get("year")
        if type(year) is not int or year not in YEARS:
            raise ValueError(f"本地源选择年份无效: {year!r}")
        if year in normalized:
            raise ValueError(f"{year} 年存在多个本地源选择条目；同年必须保持单一明确源")
        if raw.get("change_class") != _METADATA_ONLY_CHANGE_CLASS:
            raise ValueError(
                f"{year} 年本地源选择仅接受 {_METADATA_ONLY_CHANGE_CLASS}；"
                "公开 8 字段/几何/code 变更必须走新 map version 与既有增量发布")
        if raw.get("public_8_fields_unchanged") is not True:
            raise ValueError(f"{year} 年本地源选择必须确认公开 8 字段不变")
        if raw.get("geometry_blobs_unchanged") is not True:
            raise ValueError(f"{year} 年本地源选择必须确认几何 blob 不变")
        changed_fields = raw.get("changed_fields")
        if (not isinstance(changed_fields, list) or not changed_fields or
                any(not isinstance(name, str) or not name.strip() for name in changed_fields)):
            raise ValueError(f"{year} 年本地源选择 changed_fields 必须是非空字段名列表")
        public_hit = sorted(set(changed_fields) & _PUBLIC_MODEL_COLUMNS)
        if public_hit:
            raise ValueError(
                f"{year} 年本地源选择 changed_fields 含公开模型/身份来源列 {public_hit}；"
                "code 或公开字段变更必须走新 map version 与既有增量发布")
        source_version = raw.get("source_version")
        source_label = raw.get("source_label")
        if source_version not in {"R1", "R2"}:
            raise ValueError(f"{year} 年本地源选择 source_version 必须是 R1 或 R2")
        if source_label != source_version:
            raise ValueError(f"{year} 年本地源选择 source_label 必须与 source_version 一致")
        for key in ("source_sha256", "preimage_sha256"):
            if not _sha256_text(raw.get(key)):
                raise ValueError(f"{year} 年本地源选择 {key} 无效")
        for key in ("source_bytes", "preimage_bytes"):
            if type(raw.get(key)) is not int or raw[key] <= 0:
                raise ValueError(f"{year} 年本地源选择 {key} 无效")
        source_path = _selection_path(raw.get("source_path"), manifest_dir, "年度派生候选源")
        preimage_path = _selection_path(raw.get("preimage_path"), manifest_dir, "年度原始前像源")
        if source_path == preimage_path:
            raise ValueError(f"{year} 年派生候选源不能与前像源同一路径")
        # Optional parentChain for same-year cumulative parent replacement:
        # trusted raw preimage -> verified parent step(s) -> final source.
        # Each step is an intermediate derived GPKG whose receipts bind the
        # previous state and that step; final receipts bind the immediate parent
        # plus final source. No step may be reused as the final source.
        parent_chain = None
        final_parent_sha = raw["preimage_sha256"]
        if raw.get("parentChain") is not None:
            steps = raw.get("parentChain")
            if not isinstance(steps, list) or not steps or len(steps) > 8:
                raise ValueError(f"{year} 年 parentChain 必须是非空步骤列表（最多 8 步）")
            parent_chain = []
            seen_paths = {source_path, preimage_path}
            seen_shas = {raw["source_sha256"], raw["preimage_sha256"]}
            prev_sha = raw["preimage_sha256"]
            for index, step in enumerate(steps):
                label = f"{year} 年 parentChain[{index}]"
                if (not isinstance(step, dict)
                        or set(step) != {"path", "bytes", "sha256",
                                         "verification_receipt", "independent_acceptance"}):
                    raise ValueError(f"{label} 必须仅含 path/bytes/sha256/verification_receipt/independent_acceptance")
                if not _sha256_text(step.get("sha256")):
                    raise ValueError(f"{label} sha256 无效")
                if type(step.get("bytes")) is not int or step["bytes"] <= 0:
                    raise ValueError(f"{label} bytes 无效")
                step_path = _selection_path(step.get("path"), manifest_dir, label)
                if step_path in seen_paths:
                    raise ValueError(f"{label} 路径重复或不能等于前像/最终派生源（禁止将 former parent 直接作为公开最终源）")
                if step["sha256"] in seen_shas:
                    raise ValueError(f"{label} SHA 重复或不能等于前像/最终派生源（禁止将 former parent 直接作为公开最终源）")
                if step_path.stat().st_size != step["bytes"]:
                    raise ValueError(f"{label} 文件 bytes 不匹配")
                step_verification = _validate_selection_evidence(
                    step.get("verification_receipt"), manifest_dir,
                    f"{label} 核验回执", [prev_sha, step["sha256"]])
                step_acceptance = _validate_selection_evidence(
                    step.get("independent_acceptance"), manifest_dir,
                    f"{label} 独立验收回执", [prev_sha, step["sha256"]])
                parent_chain.append({
                    "path": str(step_path),
                    "bytes": step["bytes"],
                    "sha256": step["sha256"],
                    "verification_receipt": {
                        "path": str(step_verification["path"]),
                        "sha256": step_verification["sha256"],
                    },
                    "independent_acceptance": {
                        "path": str(step_acceptance["path"]),
                        "sha256": step_acceptance["sha256"],
                    },
                })
                seen_paths.add(step_path)
                seen_shas.add(step["sha256"])
                prev_sha = step["sha256"]
            final_parent_sha = prev_sha
        verification = _validate_selection_evidence(
            raw.get("verification_receipt"), manifest_dir,
            f"{year} 年派生核验回执", [raw["source_sha256"], final_parent_sha])
        acceptance = _validate_selection_evidence(
            raw.get("independent_acceptance"), manifest_dir,
            f"{year} 年独立验收回执", [raw["source_sha256"], final_parent_sha])
        admission = None
        if raw.get("admission") is not None:
            raw_admission = raw.get("admission")
            if not isinstance(raw_admission, dict) or set(raw_admission) != {"path", "sha256"}:
                raise ValueError(f"{year} 年 admission 必须仅含 path/sha256")
            admission_path = _selection_path(
                raw_admission.get("path"), manifest_dir, f"{year} 年 admission")
            _read_pinned_json(admission_path, raw_admission.get("sha256"),
                              f"{year} 年 admission")
            admission = {"path": str(admission_path), "sha256": raw_admission["sha256"]}
        normalized[year] = {
            **raw,
            "source_path": source_path,
            "preimage_path": preimage_path,
            "verification_receipt": verification,
            "independent_acceptance": acceptance,
            "admission": admission,
        }
        if parent_chain is not None:
            normalized[year]["parentChain"] = parent_chain
    return {
        "manifest_path": path,
        "manifest_sha256": manifest_sha,
        "selection_id": document["selection_id"],
        "entries": normalized,
    }


def _hash_with_token(path, label):
    token = _stat_token(path)
    digest = sha256_file(path)
    if _stat_token(path) != token:
        raise ValueError(f"{label}在读取期间发生变化")
    return digest, token


def _resolve_selected_entry(year, entry, base_path, base_version):
    if base_path is None:
        raise FileNotFoundError(f"{year} 年缺少当前基准原始源，拒绝本地候选源选择")
    base_path = _regular_file(base_path, "年度基准原始源").resolve(strict=True)
    if base_version != entry["source_version"]:
        raise ValueError(
            f"{year} 年本地源选择版本 {entry['source_version']} 与当前基准 {base_version} 不一致")
    if entry["preimage_path"] != base_path:
        raise ValueError(
            f"{year} 年记录的前像路径必须等于当前基准 {base_version} 源文件；"
            "禁止以另一路径副本替代前像")
    base_stat = base_path.stat()
    if base_stat.st_size != entry["preimage_bytes"]:
        raise ValueError(f"{year} 年原始前像字节数不匹配")
    base_sha, _base_token = _hash_with_token(base_path, f"{year} 年基准原始源")
    if base_sha != entry["preimage_sha256"]:
        raise ValueError(f"{year} 年当前基准原始源 SHA-256 与前像 pin 不匹配")
    source_path = entry["source_path"]
    if source_path == base_path:
        raise ValueError(f"{year} 年派生候选源不能等于原始前像")
    source_stat = source_path.stat()
    if source_stat.st_size != entry["source_bytes"]:
        raise ValueError(f"{year} 年派生候选源字节数不匹配")
    source_sha, source_token = _hash_with_token(source_path, f"{year} 年派生候选源")
    if source_sha != entry["source_sha256"]:
        raise ValueError(f"{year} 年派生候选源 SHA-256 不匹配")
    return source_path, {"sha256": source_sha, "token": source_token}


def _island_overlay_manifest_present(year, catalog):
    island_dir = getattr(catalog, "ISLAND_DIR", None)
    if island_dir is None:
        local_paths = getattr(catalog, "local_paths", None)
        getter = getattr(local_paths, "get_path", None)
        if callable(getter):
            try:
                island_dir = getter("CTAMAP_ISLAND_DIR")
            except (RuntimeError, OSError, ValueError):
                island_dir = None
    if island_dir is None:
        return False
    return (Path(island_dir) / f"{year}.json").is_file()


def _normalize_trusted_source_record(year, raw):
    """Normalize one year record using the same vocabulary as r11 clean-source manifest."""
    if type(year) is not int or year not in YEARS:
        raise ValueError(f"可信年度源记录年份无效: {year!r}")
    if not isinstance(raw, dict):
        raise ValueError(f"{year} 年可信年度源记录必须是对象")
    path = raw.get("path") if isinstance(raw.get("path"), str) else raw.get("file")
    size = raw.get("bytes")
    sha = raw.get("sha256")
    base = raw.get("baseVersion") if raw.get("baseVersion") is not None else raw.get("base_version")
    label = raw.get("sourceLabel") if raw.get("sourceLabel") is not None else raw.get("source_label")
    if label is None:
        label = base
    license_text = raw.get("license")
    public_eligible = raw.get("publicEligible", raw.get("public_eligible"))
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"{year} 年可信年度源缺少路径")
    if not Path(path).expanduser().is_absolute():
        raise ValueError(f"{year} 年可信年度源路径必须为绝对路径")
    if type(size) is not int or size <= 0:
        raise ValueError(f"{year} 年可信年度源 bytes 无效")
    if not _sha256_text(sha):
        raise ValueError(f"{year} 年可信年度源 sha256 无效")
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"{year} 年可信年度源版本标记无效")
    if base is None:
        base = label.split("+")[0]
    if label == _TEAM_REVISED_VERSION:
        if year not in _TEAM_REVISED_YEARS:
            raise ValueError(f"{year} 年不允许绑定团队修订 clean source（仅 1999）")
        if base != label:
            raise ValueError(f"{year} 年团队修订 clean source 版本标记与 baseVersion 不一致")
    else:
        if base not in {"R1", "R2"}:
            raise ValueError(f"{year} 年可信年度源 baseVersion 无效: {base!r}")
        if label != base and label != f"{base}+NLD":
            raise ValueError(f"{year} 年可信年度源版本标记与 baseVersion 不一致")
        if base == "R2" and year not in _R2_SOURCE_YEARS:
            raise ValueError(f"{year} 年不允许绑定 R2 源（仅 1995-1999）")
        if label.endswith("+NLD") and year not in _NLD_SOURCE_YEARS:
            raise ValueError(f"{year} 年不允许绑定 NLD 源（仅 2011-2026）")
        if label not in _TRUSTED_SOURCE_LABELS:
            raise ValueError(f"{year} 年可信年度源版本标记无效: {label!r}")
    if not isinstance(license_text, str) or not license_text.strip():
        raise ValueError(f"{year} 年可信年度源必须显式提供 license 文本")
    if type(public_eligible) is not bool:
        raise ValueError(f"{year} 年可信年度源必须显式提供 publicEligible 布尔值")
    return {
        "year": year,
        "path": path,
        "bytes": size,
        "sha256": sha,
        "baseVersion": base,
        "sourceLabel": label,
        "license": license_text.strip(),
        "publicEligible": public_eligible,
    }


def _load_trusted_source_manifest(manifest_path, expected_sha256=None):
    if expected_sha256 is not None and not _sha256_text(expected_sha256):
        raise ValueError("可信年度源清单期望 SHA-256 无效")
    path = Path(manifest_path).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = _regular_file(path, "可信年度源清单").resolve(strict=True)
    data = path.read_bytes()
    manifest_sha = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and manifest_sha != expected_sha256:
        raise ValueError(
            f"可信年度源清单 SHA-256 不匹配: expected={expected_sha256} actual={manifest_sha}")
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("可信年度源清单不是有效 JSON") from exc
    if not isinstance(document, dict):
        raise ValueError("可信年度源清单顶层必须是 JSON 对象")
    table = document.get("years") if isinstance(document.get("years"), dict) else document.get("sources")
    if not isinstance(table, dict) or not table:
        raise ValueError("可信年度源清单缺少 years/sources 映射")
    entries = {}
    for raw_year, raw in table.items():
        try:
            year = int(raw_year)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"可信年度源清单年份键无效: {raw_year!r}") from exc
        if str(year) != str(raw_year).strip():
            raise ValueError(f"可信年度源清单年份键无效: {raw_year!r}")
        if year in entries:
            raise ValueError(f"可信年度源清单年份重复: {year}")
        entries[year] = _normalize_trusted_source_record(year, raw)
    return {
        "manifest_path": path,
        "manifest_sha256": manifest_sha,
        "document": document,
        "entries": entries,
    }


def _verify_trusted_source_record(year, record, verify_hash=True):
    path = Path(record["path"]).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{year} 年可信年度源路径必须为绝对路径")
    path = _regular_file(path, f"{year} 年可信年度源").resolve(strict=True)
    info = path.stat()
    if info.st_size != record["bytes"]:
        raise ValueError(f"{year} 年可信年度源字节数不匹配: {record['sha256']}")
    if verify_hash:
        digest, token = _hash_with_token(path, f"{year} 年可信年度源")
        if digest != record["sha256"]:
            raise ValueError(f"{year} 年可信年度源 SHA-256 不匹配: {record['sha256']}")
        return path, digest, token
    return path, record["sha256"], (info.st_size, info.st_mtime_ns)


def _resolve_trusted_source(year, trusted_sources, verified_sources=None):
    entry = trusted_sources["entries"].get(year)
    if entry is None:
        raise ValueError(
            f"{year} 年可信年度源清单缺少逐年 source pin；拒绝回退到目录存在优先解析")
    path, digest, token = _verify_trusted_source_record(year, entry, verify_hash=True)
    if entry["sourceLabel"] not in SOURCES:
        raise ValueError(
            f"{year} 年可信年度源标记 {entry['sourceLabel']!r} 不适用于 legacy 年度 builder"
            "（仅 R1/R2/+NLD）；团队修订版由 r11 公共入口处理")
    if verified_sources is not None:
        verified_sources[year] = {"path": path, "sha256": digest, "token": token}
    return path, entry["baseVersion"], entry["sourceLabel"], entry


def _selection_entry_mode(source_manifest, source_manifest_sha256,
                          source_selection_manifest,
                          source_selection_manifest_sha256):
    return any(value is not None for value in (
        source_manifest, source_manifest_sha256,
        source_selection_manifest, source_selection_manifest_sha256))


def _require_selection_entry_pins(source_manifest, source_manifest_sha256,
                                  source_selection_manifest,
                                  source_selection_manifest_sha256):
    """Return True for new selection entry mode; require both manifests and both raw SHAs."""
    if not _selection_entry_mode(source_manifest, source_manifest_sha256,
                                 source_selection_manifest,
                                 source_selection_manifest_sha256):
        return False
    missing = []
    if source_manifest is None:
        missing.append("source_manifest")
    if source_manifest_sha256 is None:
        missing.append("source_manifest_sha256")
    if source_selection_manifest is None:
        missing.append("source_selection_manifest")
    if source_selection_manifest_sha256 is None:
        missing.append("source_selection_manifest_sha256")
    if missing:
        raise ValueError(
            "新源选择入口必须同时提供 source/selection manifest 及两者 raw SHA-256；缺少: "
            + ", ".join(missing))
    if not _sha256_text(source_manifest_sha256):
        raise ValueError("source manifest raw SHA-256 无效")
    if not _sha256_text(source_selection_manifest_sha256):
        raise ValueError("selection manifest raw SHA-256 无效")
    return True


def _effective_clean_source_record(year, trusted_entry, selection_entry,
                                   trusted_manifest_sha256, selection_id,
                                   selection_manifest_sha256):
    raw_preimage = {
        "path": str(selection_entry["preimage_path"]),
        "bytes": selection_entry["preimage_bytes"],
        "sha256": selection_entry["preimage_sha256"],
        "baseVersion": trusted_entry["baseVersion"],
        "sourceLabel": trusted_entry["sourceLabel"],
    }
    effective = {
        "path": str(selection_entry["source_path"]),
        "bytes": selection_entry["source_bytes"],
        "sha256": selection_entry["source_sha256"],
        "baseVersion": selection_entry["source_version"],
        "sourceLabel": selection_entry["source_label"],
    }
    binding = {
        "schema": _SELECTION_BINDING_SCHEMA,
        "year": year,
        "rawPreimage": raw_preimage,
        "effectiveSource": effective,
        "derived": {"path": effective["path"], "bytes": effective["bytes"],
                    "sha256": effective["sha256"]},
        "selection": {
            "manifestSha256": selection_manifest_sha256,
            "selectionId": selection_id,
            "year": year,
            "sourceManifestSha256": trusted_manifest_sha256,
        },
        "approval": {
            "verificationReceipt": {
                "path": str(selection_entry["verification_receipt"]["path"]),
                "sha256": selection_entry["verification_receipt"]["sha256"],
            },
            "independentAcceptance": {
                "path": str(selection_entry["independent_acceptance"]["path"]),
                "sha256": selection_entry["independent_acceptance"]["sha256"],
            },
        },
        "admission": selection_entry.get("admission"),
    }
    if selection_entry.get("parentChain") is not None:
        binding["parentChain"] = selection_entry["parentChain"]
    return {
        "path": effective["path"],
        "bytes": effective["bytes"],
        "sha256": effective["sha256"],
        "baseVersion": effective["baseVersion"],
        "sourceLabel": effective["sourceLabel"],
        "license": trusted_entry["license"],
        "publicEligible": trusted_entry["publicEligible"],
        "bindingRequired": True,
        "selectionSha256": selection_manifest_sha256,
        "selectionBinding": binding,
    }


def _resolve_selection_target(year, catalog, trusted_sources, selection,
                              verify_files=True):
    """Shared target resolution for preflight and build (all target years validated)."""
    trusted_entry = trusted_sources["entries"].get(year)
    if trusted_entry is None:
        raise ValueError(f"{year} 年可信年度源清单缺少逐年 source pin；拒绝回退到目录存在优先解析")
    selected_entry = selection["entries"].get(year)
    if selected_entry is None:
        raise ValueError(f"{year} 年 selection manifest 缺少逐年绑定；新选源入口必须逐年显式绑定")
    tpath, tsha, ttoken = _verify_trusted_source_record(
        year, trusted_entry, verify_hash=bool(verify_files))
    version_match = (
        selected_entry["source_version"] == trusted_entry["baseVersion"] and
        selected_entry["source_label"] == trusted_entry["sourceLabel"])
    preimage_match = (
        selected_entry["preimage_path"] == tpath and
        selected_entry["preimage_sha256"] == trusted_entry["sha256"] and
        selected_entry["preimage_bytes"] == trusted_entry["bytes"])
    if not version_match or not preimage_match:
        raise ValueError(
            f"{year} 年本地派生与可信逐年源选择不一致: "
            f"derived_preimage={selected_entry['source_version']}/"
            f"{selected_entry['source_label']} "
            f"trusted={trusted_entry['baseVersion']}/{trusted_entry['sourceLabel']}；"
            "不得覆盖真实选源，请新建基于真实选源的派生窄任务")
    spath = selected_entry["source_path"]
    sinfo = spath.stat()
    if sinfo.st_size != selected_entry["source_bytes"]:
        raise ValueError(f"{year} 年派生候选源字节数不匹配")
    if verify_files:
        ssha, stoken = _hash_with_token(spath, f"{year} 年派生候选源")
        if ssha != selected_entry["source_sha256"]:
            raise ValueError(f"{year} 年派生候选源 SHA-256 不匹配")
    else:
        ssha, stoken = selected_entry["source_sha256"], (sinfo.st_size, sinfo.st_mtime_ns)
    record = _effective_clean_source_record(
        year, trusted_entry, selected_entry,
        trusted_sources["manifest_sha256"], selection["selection_id"],
        selection["manifest_sha256"])
    return {
        "year": year,
        "path": spath,
        "version": selected_entry["source_version"],
        "label": selected_entry["source_label"],
        "sha256": ssha,
        "token": stoken,
        "trusted_entry": trusted_entry,
        "trusted_path": tpath,
        "trusted_sha256": tsha,
        "trusted_token": ttoken,
        "selection_entry": selected_entry,
        "effective_record": record,
    }


def preflight_source_selection(years, *, catalog_module=None, source_manifest=None,
                               source_manifest_sha256=None,
                               source_selection_manifest=None,
                               source_selection_manifest_sha256=None,
                               verify_files=True):
    """Explicit strong-pin source preflight without building or mutating outputs."""
    if not isinstance(years, (tuple, list)) or not years:
        raise ValueError("years 必须是非空年份列表")
    selected = sorted({year for year in years if type(year) is int and year in YEARS})
    if len(selected) != len(set(years)):
        raise ValueError("years 含无效年份或重复项")
    if not _require_selection_entry_pins(
            source_manifest, source_manifest_sha256,
            source_selection_manifest, source_selection_manifest_sha256):
        raise ValueError(
            "source preflight 属于新选源入口，必须同时提供 source/selection manifest 及两者 raw SHA-256")
    trusted = _load_trusted_source_manifest(source_manifest, source_manifest_sha256)
    selection = _load_source_selection(
        source_selection_manifest, expected_sha256=source_selection_manifest_sha256)
    catalog = catalog_module if catalog_module is not None else _load_catalog()
    resolver = getattr(catalog, "_resolve_gpkg", None)
    if not callable(resolver):
        raise RuntimeError("catalog._resolve_gpkg 不可用")
    reports = []
    for year in selected:
        item = {"year": year, "status": "blocked", "ok": False}
        try:
            auto_path, auto_version = resolver(year)
            island_present = _island_overlay_manifest_present(year, catalog)
            expected_auto_label = (f"{auto_version}+NLD"
                                   if auto_version and island_present else auto_version)
            item["catalog_path_priority"] = {
                "path": str(Path(auto_path)) if auto_path is not None else None,
                "version": auto_version,
                "island_manifest_present": bool(island_present),
                "expected_label_if_overlay_loaded": expected_auto_label,
            }
            trusted_entry = trusted["entries"].get(year)
            selected_entry = selection["entries"].get(year)
            if isinstance(trusted_entry, dict):
                trusted_cmp = str(Path(trusted_entry["path"]).resolve(strict=False))
                auto_cmp_pre = (str(Path(auto_path).resolve(strict=False))
                                if auto_path is not None else None)
                if trusted_entry["sourceLabel"].endswith("+NLD"):
                    differs_pre = (auto_version != trusted_entry["baseVersion"] or
                                   expected_auto_label != trusted_entry["sourceLabel"])
                else:
                    differs_pre = (auto_version != trusted_entry["baseVersion"] or
                                   expected_auto_label != trusted_entry["sourceLabel"] or
                                   auto_cmp_pre != trusted_cmp)
                item["path_priority_differs_from_trusted"] = bool(differs_pre)
            if isinstance(trusted_entry, dict) and isinstance(selected_entry, dict):
                item["selection"] = {
                    "source_version": selected_entry["source_version"],
                    "source_label": selected_entry["source_label"],
                    "source_sha256": selected_entry["source_sha256"],
                    "matches_trusted_version": (
                        selected_entry["source_version"] == trusted_entry["baseVersion"] and
                        selected_entry["source_label"] == trusted_entry["sourceLabel"]),
                    "matches_trusted_preimage": (
                        Path(selected_entry["preimage_path"]).resolve(strict=False) ==
                        Path(trusted_entry["path"]).resolve(strict=False) and
                        selected_entry["preimage_sha256"] == trusted_entry["sha256"] and
                        selected_entry["preimage_bytes"] == trusted_entry["bytes"]),
                }
            target = _resolve_selection_target(
                year, catalog, trusted, selection, verify_files=verify_files)
            trusted_entry = target["trusted_entry"]
            selected_entry = target["selection_entry"]
            item["trusted_source"] = {
                "path": str(target["trusted_path"]),
                "bytes": trusted_entry["bytes"],
                "sha256": trusted_entry["sha256"],
                "baseVersion": trusted_entry["baseVersion"],
                "sourceLabel": trusted_entry["sourceLabel"],
                "verified_with_hash": bool(verify_files),
            }
            auto_cmp = (str(Path(auto_path).resolve(strict=False))
                        if auto_path is not None else None)
            if trusted_entry["sourceLabel"].endswith("+NLD"):
                differs = (auto_version != trusted_entry["baseVersion"] or
                           expected_auto_label != trusted_entry["sourceLabel"])
            else:
                differs = (auto_version != trusted_entry["baseVersion"] or
                           expected_auto_label != trusted_entry["sourceLabel"] or
                           auto_cmp != str(target["trusted_path"]))
            item["path_priority_differs_from_trusted"] = bool(differs)
            item["selection"] = {
                "source_version": selected_entry["source_version"],
                "source_label": selected_entry["source_label"],
                "source_sha256": selected_entry["source_sha256"],
                "matches_trusted_version": True,
                "matches_trusted_preimage": True,
                "derived_verified_with_hash": bool(verify_files),
                "derived_sha256_matches": True,
            }
            item["effective_source"] = {
                "origin": "trusted-source-manifest+metadata-selection",
                "path": str(target["path"]),
                "baseVersion": selected_entry["source_version"],
                "sourceLabel": selected_entry["source_label"],
                "sha256": selected_entry["source_sha256"],
            }
            item["effective_clean_source_binding"] = target["effective_record"]
            item["status"] = "ok"
            item["ok"] = True
        except Exception as exc:  # noqa: BLE001
            item["error"] = f"{type(exc).__name__}: {exc}"
        reports.append(item)
    return {
        "schema": "ctamap.native-annual.source-preflight.v1",
        "ok": all(item["ok"] for item in reports),
        "verify_files_with_hash": bool(verify_files),
        "source_manifest_sha256": trusted["manifest_sha256"],
        "source_selection_manifest_sha256": selection["manifest_sha256"],
        "years": reports,
    }


def _write_selection_sidecar(receipts_root, year, selection, entry):
    document = {
        "schema": "ctamap.native-annual.source-selection-used.v1",
        "year": year,
        "selection_id": selection["selection_id"],
        "manifest_sha256": selection["manifest_sha256"],
        "scope": _SOURCE_SELECTION_SCOPE,
        "status": "local_candidate_verified_not_nationally_activated",
        "source_version": entry["source_version"],
        "source_label": entry["source_label"],
        "source_sha256": entry["source_sha256"],
        "source_bytes": entry["source_bytes"],
        "preimage_sha256": entry["preimage_sha256"],
        "preimage_bytes": entry["preimage_bytes"],
        "change_class": entry["change_class"],
        "public_8_fields_unchanged": True,
        "geometry_blobs_unchanged": True,
        "public_download_visible_fields": list(FIELDS),
        "public_download_visible_change": False,
        "visible_semantics": "metadata_only_internal_fields_not_exported_by_annual_download",
        "verification_receipt_sha256": entry["verification_receipt"]["sha256"],
        "independent_acceptance_sha256": entry["independent_acceptance"]["sha256"],
        "rolled_back_to_preimage": False,
    }
    _atomic_write_bytes(
        Path(receipts_root) / f"{year}.source-selection.json", _encoded(document))


def _clear_selection_sidecar(receipts_root, year):
    path = Path(receipts_root) / f"{year}.source-selection.json"
    if path.exists() and not _is_link(path) and path.is_file():
        path.unlink()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _encoded(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("utf-8")


def _is_link(path):
    path = Path(path)
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    return bool(hasattr(os.path, "isjunction") and os.path.isjunction(path))


def _regular_file(path, label):
    path = Path(path)
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"{label}不可读: {path.name}") from exc
    if _is_link(path) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label}必须是普通文件: {path.name}")
    return path


def _stat_token(path):
    info = _regular_file(path, "年度源文件").stat()
    return (info.st_size, info.st_mtime_ns)


def _atomic_write_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(path):
        raise ValueError(f"拒绝写入链接路径: {path.name}")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


def _safe_output_path(root, key):
    root = Path(root).resolve()
    if not isinstance(key, str) or "\\" in key:
        raise ValueError("输出键无效")
    parts = key.split("/")
    if not parts or any(not part or part in (".", "..") for part in parts):
        raise ValueError("输出键无效")
    current = root
    for part in parts:
        current = current / part
        if _is_link(current):
            raise ValueError("输出路径不得为链接")
    resolved = current.resolve(strict=False)
    if resolved != current or root not in resolved.parents:
        raise ValueError("输出路径越界")
    return current


def _prepare_dirs(output, work_dir):
    out = Path(output).expanduser()
    work = Path(work_dir).expanduser()
    out = out.resolve(strict=False)
    work = work.resolve(strict=False)
    if out == work or out in work.parents or work in out.parents:
        raise ValueError("输出目录与工作目录必须彼此分离")
    for path, label in ((out, "输出目录"), (work, "工作目录")):
        if path == ROOT.resolve():
            raise ValueError(f"{label}不能直接使用项目根目录")
        if path.exists() or _is_link(path):
            if _is_link(path) or not path.is_dir():
                raise ValueError(f"{label}必须是普通目录")
        for relative in _FORBIDDEN_OUTPUT_ROOTS:
            forbidden = (ROOT / relative).resolve()
            if path == forbidden or forbidden in path.parents:
                raise ValueError(f"{label}必须与源码、服务、构建与既有发布目录隔离: {relative}")
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    out = out.resolve(strict=True)
    work = work.resolve(strict=True)
    if out == work or out in work.parents or work in out.parents:
        raise ValueError("输出目录与工作目录必须彼此分离")
    return out, work


def _check_source_safe(source, output, work):
    source = source.resolve()
    for root in (output.resolve(), work.resolve()):
        if source == root or root in source.parents:
            raise ValueError("年度源文件不得位于隔离输出或工作目录内")
    for relative in ("runtime/cloud-release/downloads",
                     "runtime/cloud-release/annual-formats",
                     "runtime/cloud-public/downloads", "dist"):
        forbidden = (ROOT / relative).resolve()
        if source == forbidden or forbidden in source.parents:
            raise ValueError("必须使用生效的原生年度矢量，不能读取公开简化下载或地图分片")


def _load_catalog():
    for entry in (str(SERVER_DIR), str(ROOT)):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    import catalog as catalog_module  # noqa: PLC0415
    return catalog_module


def _load_server_module(name):
    if str(SERVER_DIR) not in sys.path:
        sys.path.insert(0, str(SERVER_DIR))
    return importlib.import_module(name)


def _load_catalog_identity():
    """Load shared identity fixes when present; mirror mainline server fallback."""
    try:
        return _load_server_module("catalog_identity")
    except ImportError:
        class _Fallback:
            @staticmethod
            def fix_scope_keys(year=None, level=None):
                return []

            @staticmethod
            def apply_catalog_province_fix(year, level, fid, props):
                return props

        return _Fallback()


def _identity_enabled(catalog_module):
    return catalog_module is not None and (
        getattr(catalog_module, "CATALOG_PATH", None) is not None or
        getattr(catalog_module, "GRADED_DIR", None) is not None)


def _catalog_property_map(catalog_module, year, level):
    """Catalog feature properties keyed by source fid, using the shared identity rules."""
    raw_path = getattr(catalog_module, "CATALOG_PATH", None)
    if raw_path is None or not str(raw_path).strip():
        raise ValueError(f"{year} 年身份目录未配置，拒绝无目录自造标识")
    path = Path(raw_path)
    if not path.is_file():
        raise ValueError(f"{year} 年身份目录不可用，拒绝无目录自造标识")
    native = _load_server_module("native_features")
    identity = _load_catalog_identity()
    fix_keys = set(identity.fix_scope_keys(year=year, level=level))
    uri = path.resolve().as_uri() + "?mode=ro"
    result = {}
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute(
                "SELECT fid, feature_id, properties FROM feature "
                "WHERE year=? AND level=? ORDER BY fid", (year, level)).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"{year} 年 {level} 身份目录读取失败: {exc}") from exc
    for fid_value, feature_id, raw_props in rows:
        props = native._parse_catalog_props(feature_id, year, level, raw_props)
        if props is None:
            continue
        try:
            fid = int(fid_value)
        except (TypeError, ValueError):
            continue
        if (year, level, fid) in fix_keys:
            props = identity.apply_catalog_province_fix(year, level, fid, props)
        if fid in result:
            raise ValueError(f"{year} 年 {level} 身份目录 fid 重复: {fid}")
        result[fid] = props
    return result


def _graded_reference_map(catalog_module, year, level):
    """1949–1979 county catalog_only.source_fid -> reference feature_id map."""
    if level != "county" or not (GRADED_FIRST_YEAR <= year <= GRADED_LAST_YEAR):
        return {}
    base = getattr(catalog_module, "GRADED_DIR", None)
    if base is None or not str(base).strip():
        raise ValueError(f"{year} 年分级参考未配置，拒绝无参考自造标识")
    path = Path(base) / str(year) / f"T{year}_reference.gpkg"
    if not path.is_file():
        raise ValueError(f"{year} 年分级参考不可用，拒绝无参考自造标识")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=10)) as connection:
            connection.execute("PRAGMA query_only=ON")
            columns = {row[1] for row in connection.execute(
                'PRAGMA table_info("catalog_only")')}
            if not {"source_fid", "feature_id"} <= columns:
                raise ValueError(f"{year} 年分级参考缺少 catalog_only 身份映射")
            select = ["source_fid", "feature_id"]
            for name in ("code", "name"):
                select.append(name if name in columns else f"NULL AS {name}")
            where, params = [], []
            if "level" in columns:
                where.append("level = ?")
                params.append("county")
            if "year" in columns:
                where.append("year = ?")
                params.append(year)
            sql = "SELECT " + ", ".join(select) + ' FROM "catalog_only"'
            if where:
                sql += " WHERE " + " AND ".join(where)
            rows = connection.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"{year} 年分级参考读取失败: {exc}") from exc
    result = {}
    for source_fid, feature_id, code, name in rows:
        try:
            fid = int(source_fid)
        except (TypeError, ValueError):
            continue
        if not isinstance(feature_id, str) or not feature_id:
            continue
        entry = {"featureId": feature_id, "code": code, "name": name}
        if fid in result:
            result[fid] = None
        else:
            result[fid] = entry
    return result


def _resolve_effective_detail(year, catalog_module=None, source_selection=None,
                              verified_sources=None, trusted_sources=None):
    """Resolve (path, base version, source label) for a year."""
    catalog = catalog_module or _load_catalog()
    if trusted_sources is not None:
        path, base_version, base_label, trusted_entry = _resolve_trusted_source(
            year, trusted_sources, verified_sources)
        if source_selection is not None:
            entry = source_selection["entries"].get(year)
            if entry is not None:
                if (entry["source_version"] != trusted_entry["baseVersion"] or
                        entry["source_label"] != trusted_entry["sourceLabel"]):
                    raise ValueError(
                        f"{year} 年本地派生来源 {entry['source_version']}/{entry['source_label']} "
                        f"与可信逐年源选择 {trusted_entry['baseVersion']}/"
                        f"{trusted_entry['sourceLabel']} 不一致；不得覆盖真实选源，"
                        "请新建基于真实选源的派生窄任务")
                if (entry["preimage_path"] != path or
                        entry["preimage_sha256"] != trusted_entry["sha256"] or
                        entry["preimage_bytes"] != trusted_entry["bytes"]):
                    raise ValueError(
                        f"{year} 年本地源选择前像与可信逐年源选择不一致（路径/字节/SHA）")
                selected_path = entry["source_path"]
                if selected_path == path:
                    raise ValueError(f"{year} 年派生候选源不能等于可信年度源")
                info = selected_path.stat()
                if info.st_size != entry["source_bytes"]:
                    raise ValueError(f"{year} 年派生候选源字节数不匹配")
                selected_sha, selected_token = _hash_with_token(
                    selected_path, f"{year} 年派生候选源")
                if selected_sha != entry["source_sha256"]:
                    raise ValueError(f"{year} 年派生候选源 SHA-256 不匹配")
                if verified_sources is not None:
                    verified_sources[year] = {
                        "path": selected_path,
                        "sha256": selected_sha,
                        "token": selected_token,
                    }
                return selected_path, entry["source_version"], entry["source_label"]
        if base_label not in SOURCES:
            raise ValueError(
                f"{year} 年可信年度源标记 {base_label!r} 不适用于 legacy 年度 builder"
                "（仅 R1/R2/+NLD）；团队修订版由 r11 公共入口处理")
        return path, base_version, base_label
    resolver = getattr(catalog, "_resolve_gpkg", None)
    if not callable(resolver):
        raise RuntimeError("catalog._resolve_gpkg 不可用")
    path, version = resolver(year)
    if path is None:
        raise FileNotFoundError(f"未找到 {year} 年生效的年度矢量")
    path = _regular_file(path, "年度源文件").resolve(strict=True)
    if not isinstance(version, str) or not version:
        raise ValueError(f"{year} 年年度源版本无效")
    if source_selection is not None:
        entry = source_selection["entries"].get(year)
        if entry is not None:
            if _island_overlay_manifest_present(year, catalog):
                raise ValueError(
                    f"{year} 年检测到同年岛屿修正清单；本地源选择与 NLD 修正不得混用，"
                    "请基于生效 corrected 源另立派生或先更新修正审批；同年必须保持单一明确源")
            selected, verified = _resolve_selected_entry(year, entry, path, version)
            if verified_sources is not None:
                verified_sources[year] = {
                    "path": selected,
                    "sha256": verified["sha256"],
                    "token": verified["token"],
                }
            return selected, entry["source_version"], entry["source_label"]
    overlay_applied = False
    loader = getattr(catalog, "_load_island_overlay", None)
    if callable(loader):
        overlay = loader(year, path, version)
        if overlay is not None:
            if str(SERVER_DIR) not in sys.path:
                sys.path.insert(0, str(SERVER_DIR))
            import island_overlay  # noqa: PLC0415
            path, version = island_overlay.resolve_download(overlay, year, path, version)
            path = _regular_file(path, "年度修正源文件").resolve(strict=True)
            overlay_applied = True
    source_label = f"{version}+NLD" if overlay_applied else version
    if source_label not in SOURCES:
        raise ValueError(f"{year} 年年度源版本标记无效: {source_label}")
    return path, version, source_label


def resolve_effective(year, catalog_module=None, source_selection=None,
                      trusted_sources=None):
    """Resolve the effective delivered vector using trusted pins or catalog._resolve_gpkg."""
    path, version, _source = _resolve_effective_detail(
        year, catalog_module, source_selection, trusted_sources=trusted_sources)
    return path, version


def _snapshot_module(source_path, directory, name):
    source_path = _regular_file(source_path, "工具文件")
    original_hash = sha256_file(source_path)
    data = source_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != original_hash:
        raise ValueError("工具文件在读取期间发生变化")
    target_dir = Path(tempfile.mkdtemp(prefix="snapshot-", dir=directory))
    module_path = target_dir / source_path.name
    module_path.write_bytes(data)
    if sha256_file(module_path) != original_hash or sha256_file(source_path) != original_hash:
        raise ValueError("工具文件快照校验失败")
    spec = importlib.util.spec_from_file_location(name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError("无法加载年度转换模块快照")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, original_hash, module_path


def _validate_converter_contract(converter):
    if tuple(getattr(converter, "FIELDS", ())) != FIELDS:
        raise ValueError("年度转换器公开字段白名单与预期不一致")
    if tuple(getattr(converter, "LEVELS", ())) != LEVELS:
        raise ValueError("年度转换器层级与预期不一致")
    if set(getattr(converter, "FORMATS", ())) != set(FORMATS):
        raise ValueError("年度转换器格式与预期不一致")
    for name in ("build_archive", "_resolve_layer_column", "_field_text", "_text",
                 "LOCAL_FIELDS", "WGS84"):
        if not hasattr(converter, name):
            raise ValueError(f"年度转换器缺少接口: {name}")


def _load_converter(work_dir, expected_sha256=None):
    original = ROOT / "tools" / "annual_formats.py"
    original_hash = sha256_file(original)
    if expected_sha256 is not None and original_hash != expected_sha256:
        raise ValueError(f"年度转换器 SHA-256 不匹配: {original_hash}")
    snapshots = Path(work_dir) / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    converter, snapshot_hash, module_path = _snapshot_module(
        original, snapshots, "tools._native_annual_converter")
    if snapshot_hash != original_hash:
        raise ValueError("年度转换器在快照期间发生变化")
    _validate_converter_contract(converter)
    return converter, original_hash, module_path


def _load_checker(work_dir):
    snapshots = Path(work_dir) / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    checker, _digest, _path = _snapshot_module(
        ROOT / "qa" / "check_annual_formats.py", snapshots,
        "qa._native_annual_checker")
    return checker


def _source_counts(source, year):
    expected = {f"T{year}_{level}" for level in LEVELS}
    uri = Path(source).resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
            connection.execute("PRAGMA query_only=ON")
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("年度源库 quick_check 失败")
            tables = {row[0] for row in connection.execute(
                "SELECT table_name FROM gpkg_contents WHERE data_type='features'")}
            if tables != expected:
                raise ValueError("年度源图层与目标年份不匹配")
            counts = {}
            for level in LEVELS:
                count = connection.execute(
                    f'SELECT count(*) FROM "T{year}_{level}"').fetchone()[0]
                if not isinstance(count, int) or count <= 0:
                    raise ValueError(f"年度源图层为空: {level}")
                counts[level] = count
            return counts
    except sqlite3.Error as exc:
        raise ValueError(f"年度源库无效: {Path(source).name}: {exc}") from exc


def _nullable_text(converter, value):
    if value is None:
        return None
    try:
        if bool(converter.pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    return converter._text(value)


def _clean_geometry(converter, geometry):
    if geometry is None:
        return None
    try:
        if bool(converter.pd.isna(geometry)):
            return None
    except (TypeError, ValueError):
        pass
    if not hasattr(geometry, "geom_type"):
        raise ValueError("几何对象无效")
    if geometry.is_empty:
        if geometry.geom_type == "Polygon":
            return converter.shapely.MultiPolygon()
        if geometry.geom_type == "MultiPolygon":
            return geometry
        raise ValueError(f"几何类型不受支持: {geometry.geom_type}")
    if geometry.has_z:
        geometry = converter.shapely.force_2d(geometry)
    if geometry.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError(f"几何类型不受支持: {geometry.geom_type}")
    coordinates = converter.shapely.get_coordinates(geometry)
    if (coordinates.size == 0 or
            not bool(converter.np.isfinite(coordinates).all()) or
            not bool(converter.np.all((coordinates[:, 0] >= -180) &
                                      (coordinates[:, 0] <= 180) &
                                      (coordinates[:, 1] >= -90) &
                                      (coordinates[:, 1] <= 90)))):
        raise ValueError("几何坐标无效")
    if not bool(converter.shapely.is_valid_input(geometry)):
        raise ValueError("几何不可读取")
    return geometry


def _read_layer(converter, source, year, level, catalog_module=None):
    """Read one source layer with converter mapping and public identity resolution."""
    pyogrio = converter.pyogrio
    pd = converter.pd
    gpd = converter.gpd
    layer = next((name for name in (f"T{year}_{level}", level)
                  if name in {str(row[0]) for row in pyogrio.list_layers(source)}), None)
    if layer is None:
        raise ValueError(f"年度源缺少图层: T{year}_{level}")
    frame = pyogrio.read_dataframe(
        source, layer=layer, on_invalid="raise", fid_as_index=True)
    frame = frame.sort_index(kind="stable")
    columns = list(frame.columns)
    geometry_column = frame.geometry.name
    mode = "public" if "featureId" in columns else "local"
    mapping = converter.LOCAL_FIELDS[level]
    picks = {}
    for field in ("name", "code", "kind", "provinceName", "provinceCode"):
        if mode == "public":
            picks[field] = field if field in columns else None
        else:
            picks[field] = converter._resolve_layer_column(
                columns, mapping[field], required=(field == "name"),
                label=layer)

    crs = frame.crs
    if crs is None:
        raise ValueError(f"{layer} 未声明坐标系")
    if not converter.pyproj.CRS.from_user_input(crs).equals(
            converter.pyproj.CRS.from_epsg(4326), ignore_axis_order=True):
        frame = frame.to_crs(converter.WGS84)

    if mode == "public" and "level" in columns:
        levels = frame["level"].astype(object).where(frame["level"].notna(), None)
        if bool((levels != level).any()):
            raise ValueError(f"{layer} 中存在 level 与图层不一致的要素")

    raw_year = (frame["year"] if "year" in columns else
                pd.Series([year] * len(frame), index=frame.index))
    years = pd.to_numeric(raw_year, errors="coerce")
    if bool(years.isna().any()) or not bool((years.astype("int64") == year).all()):
        raise ValueError(f"{layer} 的 year 字段与目标年份 {year} 不一致")

    geometries = frame[geometry_column]
    null_geometry = geometries.isna()
    if bool(geometries.has_z.fillna(False).any()):
        geometries = gpd.GeoSeries(
            converter.shapely.force_2d(geometries.to_numpy()),
            index=geometries.index)

    use_identity = mode == "local" and _identity_enabled(catalog_module)
    native = _load_server_module("native_features") if use_identity else None
    catalog_map = (_catalog_property_map(catalog_module, year, level)
                   if use_identity else {})
    reference_map = (_graded_reference_map(catalog_module, year, level)
                     if use_identity else {})

    seen = {}
    records = []
    clean_geometries = []
    for position, (fid_value, row) in enumerate(frame.iterrows()):
        try:
            fid = int(fid_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{layer} 要素 fid 无效: {fid_value!r}") from exc
        raw_cells = {}
        values = {}
        for field in ("name", "code", "kind", "provinceName", "provinceCode"):
            column = picks[field]
            cell = row[column] if column is not None else None
            raw_cells[field] = cell
            values[field] = (_nullable_text(converter, cell)
                             if column is not None else None)
        if mode == "public":
            identity = _nullable_text(converter, row["featureId"])
            if not identity:
                raise ValueError(f"{layer} 第 {position + 1} 个要素缺少 featureId")
        elif use_identity:
            raw_row = {
                "_code": raw_cells["code"],
                "_name": raw_cells["name"],
                "_kind": raw_cells["kind"],
                "_pcode": raw_cells["provinceCode"],
                "_pname": raw_cells["provinceName"],
            }
            props = catalog_map.get(fid)
            if props is not None and not native._catalog_identity_matches(props, raw_row):
                props = None
            if props is not None:
                identity = props.get("featureId")
                if not isinstance(identity, str) or not identity:
                    raise ValueError(f"{layer} 目录要素缺少 featureId: fid={fid}")
                chosen = props
            else:
                entry = reference_map.get(fid) if reference_map else None
                ref_id = native._reference_feature_id(
                    entry,
                    native._plain_text(raw_row["_code"]),
                    native._plain_text(raw_row["_name"]))
                if ref_id is not None:
                    identity = ref_id
                    chosen = native._make_raw_props(raw_row, year, level, identity)
                else:
                    raw_code_text = native._plain_text(raw_row["_code"])
                    raw_name_text = native._plain_text(raw_row["_name"])
                    base = f"ctamap|{year}|{level}|{raw_code_text}|{raw_name_text}"
                    ordinal = seen.get(base, 0)
                    seen[base] = ordinal + 1
                    identity = hashlib.sha256(
                        (base if ordinal == 0 else f"{base}|{ordinal}").encode("utf-8")
                    ).hexdigest()
                    chosen = native._make_raw_props(raw_row, year, level, identity)
            for field in ("name", "code", "kind", "provinceName", "provinceCode"):
                values[field] = _nullable_text(converter, chosen.get(field))
        else:
            base = (f"ctamap|{year}|{level}|"
                    f"{converter._field_text(values['code'])}|{values['name']}")
            ordinal = seen.get(base, 0)
            seen[base] = ordinal + 1
            identity = hashlib.sha256(
                (base if ordinal == 0 else f"{base}|{ordinal}").encode("utf-8")
            ).hexdigest()
        if values["name"] is None or values["name"] == "":
            raise ValueError(f"{layer} 第 {position + 1} 个要素缺少名称，拒绝导出")
        values["level"] = level
        values["year"] = year
        values["featureId"] = identity
        geometry = (None if bool(null_geometry.iloc[position]) else
                    _clean_geometry(converter, geometries.iloc[position]))
        records.append({field: values[field] for field in FIELDS})
        clean_geometries.append(geometry)
    return records, clean_geometries


def _normalize_text(value):
    if value is None:
        return None
    if isinstance(value, float):
        if math.isnan(value):
            return None
        if math.isinf(value):
            raise ValueError("回读出现非有限数字")
        if value.is_integer():
            return str(int(value))
        return repr(value)
    if isinstance(value, bool):
        raise ValueError("回读出现布尔值")
    return str(value)


def _normalize_geometry(converter, geometry):
    if geometry is None:
        return None
    try:
        if bool(converter.pd.isna(geometry)):
            return None
    except (TypeError, ValueError):
        pass
    if geometry.is_empty:
        return converter.shapely.MultiPolygon()
    geometry = converter.shapely.force_2d(geometry)
    if geometry.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError(f"回读几何类型不受支持: {geometry.geom_type}")
    geometry = converter.shapely.normalize(geometry)
    if geometry.geom_type == "MultiPolygon" and len(geometry.geoms) == 1:
        geometry = geometry.geoms[0]
    return geometry


def _verify_written_layer(converter, path, year, level, records, geometries):
    frame = converter.pyogrio.read_dataframe(
        path, layer=f"T{year}_{level}", on_invalid="raise")
    if frame.crs is None or not converter.pyproj.CRS.from_user_input(
            frame.crs).equals(converter.pyproj.CRS.from_epsg(4326),
                              ignore_axis_order=True):
        raise ValueError(f"回读坐标系不是 WGS84: {level}")
    if len(frame) != len(records):
        raise ValueError(f"回读要素数量不一致: {level}")
    geometry_name = frame.geometry.name
    for index, (_, row) in enumerate(frame.iterrows()):
        record = records[index]
        for field in FIELDS:
            actual = row[field]
            if field == "year":
                actual = _normalize_text(actual)
                if actual != str(year):
                    raise ValueError(f"回读 year 不一致: {level}/{record['featureId']}")
                continue
            expected = record[field]
            if _normalize_text(actual) != _normalize_text(expected):
                raise ValueError(f"回读属性不一致: {level}/{record['featureId']}/{field}")
        expected_geometry = _normalize_geometry(converter, geometries[index])
        actual_geometry = _normalize_geometry(converter, row[geometry_name])
        if expected_geometry is None or actual_geometry is None:
            if expected_geometry is not None or actual_geometry is not None:
                raise ValueError(f"回读几何空值不一致: {level}/{record['featureId']}")
        elif (expected_geometry.geom_type != actual_geometry.geom_type or
              not bool(converter.shapely.equals_exact(
                  expected_geometry, actual_geometry, 0.0))):
            raise ValueError(f"回读几何精度或形状不一致: {level}/{record['featureId']}")


def _validate_gpkg(path, year, counts):
    expected_tables = {f"T{year}_{level}" for level in LEVELS}
    try:
        with closing(sqlite3.connect(path)) as connection:
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("GPKG quick_check 失败")
            tables = {row[0] for row in connection.execute(
                "SELECT table_name FROM gpkg_contents WHERE data_type='features'")}
            if tables != expected_tables:
                raise ValueError(f"GPKG 图层集合不符合公开年度包要求: {sorted(tables)}")
            for level in LEVELS:
                table = f"T{year}_{level}"
                geometry = connection.execute(
                    "SELECT column_name, geometry_type_name, srs_id, z, m "
                    "FROM gpkg_geometry_columns WHERE table_name=?", (table,)).fetchall()
                if geometry != [("geom", "MULTIPOLYGON", 4326, 0, 0)]:
                    raise ValueError(f"{table} 几何列定义无效")
                columns = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
                names = [row[1] for row in columns]
                if names != ["fid", "geom", *FIELDS]:
                    raise ValueError(f"{table} 公开字段集合不匹配: {names}")
                types = {row[1]: row[2] for row in columns}
                if types.get("year", "").upper() != "INTEGER":
                    raise ValueError(f"{table} year 字段必须为 INTEGER")
                for field in FIELDS:
                    if field != "year" and types.get(field, "").upper() != "TEXT":
                        raise ValueError(f"{table} {field} 字段必须为 TEXT")
                actual = connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                if actual != counts[level]:
                    raise ValueError(f"{table} 要素数量不匹配")
    except sqlite3.Error as exc:
        raise ValueError(f"GPKG 校验失败: {exc}") from exc


def _write_sanitized_gpkg(converter, source, year, target, counts,
                          catalog_module=None, source_label=None, grade=None):
    target = Path(target)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp.gpkg")
    missing_counts = {}
    seen_ids = set()
    try:
        for index, level in enumerate(LEVELS):
            records, geometries = _read_layer(
                converter, source, year, level, catalog_module=catalog_module)
            if len(records) != counts[level]:
                raise ValueError(f"{level} 读取数量与源库不一致")
            for record in records:
                identity = record["featureId"]
                if identity in seen_ids:
                    raise ValueError(f"年度源存在重复 featureId: {identity}")
                seen_ids.add(identity)
            data = {}
            for field in FIELDS:
                if field == "year":
                    data[field] = [int(record[field]) for record in records]
                else:
                    data[field] = [record[field] for record in records]
            clean_geometries = []
            missing = 0
            for geometry in geometries:
                if geometry is None:
                    clean_geometries.append(None)
                    missing += 1
                elif geometry.is_empty:
                    clean_geometries.append(converter.shapely.MultiPolygon())
                elif geometry.geom_type == "Polygon":
                    clean_geometries.append(converter.shapely.MultiPolygon([geometry]))
                else:
                    clean_geometries.append(geometry)
            missing_counts[level] = missing
            frame = converter.gpd.GeoDataFrame(
                data, geometry=clean_geometries, crs=converter.WGS84)
            converter.pyogrio.write_dataframe(
                frame, temporary, layer=f"T{year}_{level}", driver="GPKG",
                geometry_type="MultiPolygon", append=index > 0, encoding="UTF-8")
            del frame, clean_geometries, data
            _verify_written_layer(converter, temporary, year, level, records, geometries)
            del records, geometries
            gc.collect()
        with closing(sqlite3.connect(temporary)) as connection:
            connection.execute(
                "UPDATE gpkg_contents SET last_change=?",
                (f"{year}-01-01T00:00:00.000Z",))
            if source_label is not None:
                description = f"source={source_label}"
                if grade is not None:
                    description += (
                        f";grading={'1949-1979-reference' if grade['applicable'] else 'none'}"
                        f";catalogOnly={grade['catalogOnly']}")
                connection.execute(
                    "UPDATE gpkg_contents SET description=? WHERE data_type='features'",
                    (description,))
            connection.commit()
        _validate_gpkg(temporary, year, counts)
        os.replace(temporary, target)
        return missing_counts
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


def _disclosure_name(year):
    return f"CTAmap_{year}_分级与来源说明.txt"


def _disclosure_bytes(year, source_label, grade, fmt):
    lines = [
        f"CTAmap {year} 年度原生精度数据（{fmt.upper()} 格式）分级与来源说明",
        "",
        f"数据源标记：{source_label}",
        "导出层级：原始精度（native）；保留原始坐标与 NULL 几何，不做简化或补空。",
        f"分级参考适用：{'是（1949–1979 R1 分级参考）' if grade['applicable'] else '否'}",
        f"县级仅名录数量：{grade['catalogOnly']}",
        grade["disclosure"],
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _append_zip_text(path, name, data):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    with zipfile.ZipFile(path, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(info, data)


def _verify_archive_light(path, year, fmt, missing_counts):
    if not path.is_file() or not zipfile.is_zipfile(path):
        raise ValueError(f"年度格式 ZIP 无效: {path.name}")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if not names or len(names) != len(set(names)) or archive.testzip() is not None:
            raise ValueError(f"年度格式 ZIP CRC 或条目异常: {path.name}")
        expected = {"README.txt", _disclosure_name(year)}
        suffix = {"shp": ".shp", "kml": ".kml", "geojson": ".geojson"}[fmt]
        for level in LEVELS:
            base = f"CTAmap_{year}_{level}"
            expected.add(base + suffix)
            if fmt == "shp":
                for extension in (".shx", ".dbf", ".prj", ".cpg"):
                    expected.add(base + extension)
            if missing_counts.get(level, 0):
                expected.add(base + "_缺失几何清单.txt")
        actual = set(names)
        if not expected.issubset(actual):
            raise ValueError(f"年度格式 ZIP 缺少约定条目: {path.name}")
        allowed = set(expected)
        allowed.update(f"CTAmap_{year}_{level}_small_parts.json" for level in LEVELS)
        if not actual.issubset(allowed):
            raise ValueError(f"年度格式 ZIP 含未约定条目: {sorted(actual - allowed)}")


def _meta_for_file(root, key, local_path=None):
    local_path = Path(local_path)
    _regular_file(local_path, "输出文件")
    return {"key": key, "bytes": local_path.stat().st_size,
            "sha256": sha256_file(local_path)}


def _year_keys(year):
    return {
        "gpkg": f"downloads/T{year}.gpkg",
        "formats": {fmt: f"annual-formats/{year}/{fmt}.zip" for fmt in FORMATS},
    }


def _validate_meta(meta, expected_key):
    if (not isinstance(meta, dict) or set(meta) != _META_KEYS or
            meta.get("key") != expected_key or
            type(meta.get("bytes")) is not int or meta["bytes"] <= 0 or
            not isinstance(meta.get("sha256"), str) or
            not HASH.fullmatch(meta["sha256"])):
        raise ValueError(f"索引文件元数据无效: {expected_key}")
    return {"key": meta["key"], "bytes": meta["bytes"], "sha256": meta["sha256"]}


def _validate_files_meta(year, files):
    keys = _year_keys(year)
    if (not isinstance(files, dict) or set(files) != {"gpkg", "formats"} or
            not isinstance(files.get("formats"), dict) or
            set(files["formats"]) != set(FORMATS)):
        raise ValueError(f"{year} 年文件索引结构无效")
    gpkg = _validate_meta(files["gpkg"], keys["gpkg"])
    formats = {fmt: _validate_meta(files["formats"][fmt], keys["formats"][fmt])
               for fmt in FORMATS}
    return {"gpkg": gpkg, "formats": formats}


def _validate_source_label(value):
    if not isinstance(value, str) or value not in SOURCES:
        raise ValueError(f"年度源标记无效: {value!r}")
    return value


def _validate_grade(grade):
    if not isinstance(grade, dict) or set(grade) != {
            "applicable", "catalogOnly", "disclosure"}:
        raise ValueError("年度分级说明结构无效")
    if type(grade["applicable"]) is not bool:
        raise ValueError("年度分级标记无效")
    if type(grade["catalogOnly"]) is not int or grade["catalogOnly"] < 0:
        raise ValueError("年度仅名录数量无效")
    if not isinstance(grade["disclosure"], str) or not grade["disclosure"]:
        raise ValueError("年度分级说明无效")
    return {
        "applicable": grade["applicable"],
        "catalogOnly": grade["catalogOnly"],
        "disclosure": grade["disclosure"],
    }


def _validate_entry(entry):
    if not isinstance(entry, dict):
        raise ValueError("年度索引条目结构无效")
    keys = set(entry)
    if not (_ENTRY_KEYS <= keys <= (_ENTRY_KEYS | _ENTRY_OPTIONAL)):
        raise ValueError("年度索引条目结构无效")
    year = entry.get("year")
    if type(year) is not int or year not in YEARS:
        raise ValueError("年度索引年份无效")
    files = _validate_files_meta(year, {
        "gpkg": entry.get("gpkg"), "formats": entry.get("formats")})
    result = {"year": year, "gpkg": files["gpkg"], "formats": files["formats"]}
    if "source" in entry:
        result["source"] = _validate_source_label(entry["source"])
    if "grade" in entry:
        result["grade"] = _validate_grade(entry["grade"])
    return result


def _entry_from_files(year, files, source=None, grade=None):
    files = _validate_files_meta(year, files)
    entry = {"year": year, "gpkg": files["gpkg"], "formats": files["formats"]}
    if source is not None:
        entry["source"] = _validate_source_label(source)
    if grade is not None:
        entry["grade"] = _validate_grade(grade)
    return entry


def _index_document(entries):
    return {
        "schemaVersion": SCHEMA_VERSION,
        "version": PACKAGE_VERSION,
        "precision": PRECISION,
        "fields": list(FIELDS),
        "years": [entries[year] for year in sorted(entries)],
    }


def _matches_files(output, files):
    output = Path(output)
    pairs = [files["gpkg"]] + [files["formats"][fmt] for fmt in FORMATS]
    for meta in pairs:
        path = _safe_output_path(output, meta["key"])
        if not path.exists():
            return False
        if _is_link(path) or not path.is_file():
            return False
        if path.stat().st_size != meta["bytes"]:
            return False
        if sha256_file(path) != meta["sha256"]:
            return False
    return True


def _normalize_publish_prefix(prefix):
    if not isinstance(prefix, str):
        raise ValueError("发布前缀必须是字符串")
    if "\\" in prefix or "\x00" in prefix:
        raise ValueError("发布前缀包含非法字符")
    normalized = prefix
    if normalized and not normalized.endswith("/"):
        normalized += "/"
    if normalized.startswith("/") or ":" in normalized:
        raise ValueError("发布前缀必须是相对对象键前缀")
    parts = normalized[:-1].split("/") if normalized else []
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("发布前缀包含非法路径段")
    return normalized


def _release_tree_files(output):
    root = Path(output)
    if _is_link(root) or not root.is_dir():
        raise ValueError("发布输出目录必须是普通目录")
    files = set()
    for current, directories, names in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        for name in directories:
            path = base / name
            if _is_link(path) or not path.is_dir():
                raise ValueError("发布输出目录树不得包含链接或非目录项")
        for name in names:
            path = base / name
            if _is_link(path) or not path.is_file():
                raise ValueError("发布输出目录树不得包含链接或非普通文件")
            files.add(path.relative_to(root).as_posix())
    return files


def publishable_objects(output, prefix=PUBLISH_PREFIX):
    """Return the exact cloud-upload whitelist derived from index.json and the tree.

    Whitelisted objects are index.json plus, for every indexed year, exactly one
    GPKG and the SHP/KML/GeoJSON ZIPs, all prefixed by ``prefix``.  Receipts,
    staging files, retained old versions and any unindexed file are rejected.
    """
    prefix = _normalize_publish_prefix(prefix)
    output = Path(output)
    if _is_link(output) or not output.is_dir():
        raise ValueError("发布输出目录必须是普通目录")
    output = output.resolve(strict=True)
    index_path = _safe_output_path(output, "index.json")
    if _is_link(index_path) or not index_path.is_file():
        raise ValueError("发布输出缺少普通索引文件 index.json")
    try:
        document = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"发布索引不可读: {exc}") from exc
    if (not isinstance(document, dict) or set(document) != _INDEX_KEYS or
            document.get("schemaVersion") != SCHEMA_VERSION or
            document.get("version") != PACKAGE_VERSION or
            document.get("precision") != PRECISION or
            document.get("fields") != list(FIELDS) or
            not isinstance(document.get("years"), list)):
        raise ValueError("发布索引结构无效")
    entries = []
    seen_years = set()
    for raw in document["years"]:
        entry = _validate_entry(raw)
        year = entry["year"]
        if year in seen_years:
            raise ValueError(f"发布索引年份重复: {year}")
        seen_years.add(year)
        entries.append(entry)
    if [entry["year"] for entry in entries] != sorted(seen_years):
        raise ValueError("发布索引年份未排序")

    expected_files = {"index.json"}
    descriptors = [{
        "key": prefix + "index.json",
        "bytes": index_path.stat().st_size,
        "sha256": sha256_file(index_path),
    }]
    for entry in entries:
        year = entry["year"]
        meta_by_role = [("gpkg", entry["gpkg"])] + [
            (fmt, entry["formats"][fmt]) for fmt in FORMATS]
        for _role, meta in meta_by_role:
            path = _safe_output_path(output, meta["key"])
            if _is_link(path) or not path.is_file():
                raise ValueError(f"发布输出缺少文件: {meta['key']}")
            if path.stat().st_size != meta["bytes"] or sha256_file(path) != meta["sha256"]:
                raise ValueError(f"发布输出与索引哈希或大小不一致: {meta['key']}")
            expected_files.add(meta["key"])
            descriptors.append({
                "key": prefix + meta["key"],
                "bytes": meta["bytes"],
                "sha256": meta["sha256"],
            })
    actual_files = _release_tree_files(output)
    extra = sorted(actual_files - expected_files)
    missing = sorted(expected_files - actual_files)
    if missing:
        raise ValueError(f"发布输出缺少索引文件: {', '.join(missing[:5])}")
    if extra:
        raise ValueError(
            f"发布输出含未白名单文件（不得包含回执、暂存或未索引文件）: "
            f"{', '.join(extra[:5])}")
    descriptors.sort(key=lambda item: item["key"])
    return descriptors


def check_publishable_objects(output, keys, prefix=PUBLISH_PREFIX):
    """Fail closed unless ``keys`` exactly equal the publishable object whitelist."""
    allowed = publishable_objects(output, prefix)
    if not isinstance(keys, (list, tuple, set, frozenset)):
        raise ValueError("待上传对象键必须是字符串集合或列表")
    candidate = list(keys)
    if any(not isinstance(key, str) for key in candidate):
        raise ValueError("待上传对象键必须是字符串")
    if len(candidate) != len(set(candidate)):
        raise ValueError("待上传对象键存在重复")
    allowed_keys = {item["key"] for item in allowed}
    if set(candidate) != allowed_keys:
        extra = sorted(set(candidate) - allowed_keys)
        missing = sorted(allowed_keys - set(candidate))
        detail = []
        if extra:
            detail.append("越权对象=" + ", ".join(extra[:5]))
        if missing:
            detail.append("缺失对象=" + ", ".join(missing[:5]))
        raise ValueError("待上传对象与发布白名单不一致: " + "；".join(detail))
    return allowed


def _try_read_receipt(path, year):
    path = Path(path)
    try:
        if not path.is_file() or _is_link(path):
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        allowed = _RECEIPT_KEYS | _RECEIPT_OPTIONAL
        if (not isinstance(record, dict) or
                not (_RECEIPT_KEYS <= set(record) <= allowed) or
                record.get("schemaVersion") != SCHEMA_VERSION or
                record.get("year") != year or record.get("precision") != PRECISION or
                not isinstance(record.get("source_sha256"), str) or
                not HASH.fullmatch(record["source_sha256"]) or
                not isinstance(record.get("source_version"), str) or
                not record["source_version"] or
                not isinstance(record.get("converter_sha256"), str) or
                not HASH.fullmatch(record["converter_sha256"])):
            return None
        source = record.get("source")
        if source is not None and (not isinstance(source, str) or source not in SOURCES):
            return None
        identity_version = record.get("identity_version")
        if identity_version is not None and (
                type(identity_version) is not int or identity_version <= 0):
            return None
        builder_sha256 = record.get("builder_sha256")
        if builder_sha256 is not None and (
                not isinstance(builder_sha256, str) or
                not HASH.fullmatch(builder_sha256)):
            return None
        grade = record.get("grade")
        if grade is not None:
            try:
                grade = _validate_grade(grade)
            except ValueError:
                return None
        files = _validate_files_meta(year, record.get("files"))
        return {
            "schemaVersion": SCHEMA_VERSION,
            "year": year,
            "precision": PRECISION,
            "source": source,
            "source_sha256": record["source_sha256"],
            "source_version": record["source_version"],
            "converter_sha256": record["converter_sha256"],
            "identity_version": identity_version,
            "builder_sha256": builder_sha256,
            "grade": grade,
            "files": files,
        }
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _read_receipt_strict(path, year):
    path = Path(path)
    if not path.exists() and not _is_link(path):
        return None
    if _is_link(path) or not path.is_file():
        raise ValueError(f"{year} 年回执不是普通文件")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{year} 年回执不可读: {exc}") from exc
    parsed = _try_read_receipt(path, year)
    if parsed is None:
        raise ValueError(f"{year} 年回执结构无效")
    return parsed


def _receipt_matches(record, year, source_sha256, source_version, source_label,
                     converter_sha256, builder_sha256, grade):
    return (record["year"] == year and
            record.get("source") == source_label and
            record["source_sha256"] == source_sha256 and
            record["source_version"] == source_version and
            record["converter_sha256"] == converter_sha256 and
            record.get("identity_version") == IDENTITY_VERSION and
            record.get("builder_sha256") == builder_sha256 and
            record.get("grade") == grade)


def _grading_info(catalog_module, year):
    """Return grading applicability and catalog-only county count for a year."""
    if not (GRADED_FIRST_YEAR <= year <= GRADED_LAST_YEAR):
        return {"applicable": False, "catalogOnly": 0}
    if not _identity_enabled(catalog_module):
        return {"applicable": True, "catalogOnly": 0}
    base = getattr(catalog_module, "GRADED_DIR", None)
    if base is None or not str(base).strip():
        raise ValueError(f"{year} 年分级参考未配置，拒绝无参考自造标识")
    path = Path(base) / str(year) / f"T{year}_reference.gpkg"
    if not path.is_file():
        raise ValueError(f"{year} 年分级参考不可用，拒绝无参考自造标识")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=10)) as connection:
            connection.execute("PRAGMA query_only=ON")
            columns = {row[1] for row in connection.execute(
                'PRAGMA table_info("catalog_only")')}
            if "record_kind" not in columns:
                raise ValueError(f"{year} 年分级参考缺少 record_kind")
            where = ["record_kind = ?"]
            params = ["native_catalogue_only"]
            if "level" in columns:
                where.append("level = ?")
                params.append("county")
            if "year" in columns:
                where.append("year = ?")
                params.append(year)
            count = connection.execute(
                'SELECT count(*) FROM "catalog_only" WHERE ' + " AND ".join(where),
                params).fetchone()[0]
    except sqlite3.Error as exc:
        raise ValueError(f"{year} 年分级参考读取失败: {exc}") from exc
    return {"applicable": True, "catalogOnly": int(count)}


def _grade_metadata(catalog_module, year):
    info = _grading_info(catalog_module, year)
    if info["applicable"]:
        disclosure = (
            f"本年度适用 1949–1979 R1 分级参考；县级仅名录（catalog_only）"
            f"{info['catalogOnly']} 条。年度原生包按原始精度导出，保留原始坐标与 "
            "NULL 几何；仅名录成员不代表可信定位。"
        )
    else:
        disclosure = "本年度不适用 1949–1979 分级参考；县级仅名录 0 条。"
    return {
        "applicable": bool(info["applicable"]),
        "catalogOnly": int(info["catalogOnly"]),
        "disclosure": disclosure,
    }


def _load_existing(output, work_dir):
    output = Path(output)
    work = Path(work_dir)
    pending_dir = work / "pending"
    receipts_dir = work / "receipts"
    index_path = output / "index.json"
    entries = {}
    if index_path.exists() or _is_link(index_path):
        index_path = _safe_output_path(output, "index.json")
        if not index_path.is_file():
            raise ValueError("索引不是普通文件")
        try:
            document = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"现有索引不可读: {exc}") from exc
        if (not isinstance(document, dict) or set(document) != _INDEX_KEYS or
                document.get("schemaVersion") != SCHEMA_VERSION or
                document.get("version") != PACKAGE_VERSION or
                document.get("precision") != PRECISION or
                document.get("fields") != list(FIELDS) or
                not isinstance(document.get("years"), list)):
            raise ValueError("现有索引结构无效")
        seen_years = set()
        ordered = []
        for raw in document["years"]:
            entry = _validate_entry(raw)
            year = entry["year"]
            if year in seen_years:
                raise ValueError(f"现有索引年份重复: {year}")
            seen_years.add(year)
            ordered.append(year)
            if not _matches_files(output, {
                    "gpkg": entry["gpkg"], "formats": entry["formats"]}):
                pending_path = pending_dir / f"{year}.json"
                receipt = _try_read_receipt(receipts_dir / f"{year}.receipt.json", year)
                if pending_path.is_file() and receipt is not None and _matches_files(
                        output, receipt["files"]):
                    entries[year] = _entry_from_files(
                        year, receipt["files"], receipt.get("source"))
                elif pending_path.is_file():
                    # An interrupted publish for this year will be recovered on demand.
                    continue
                else:
                    raise ValueError(f"现有索引与输出文件不一致: {year}")
            else:
                entries[year] = entry
        if ordered != sorted(ordered):
            raise ValueError("现有索引年份未排序")
    if receipts_dir.is_dir():
        for path in sorted(receipts_dir.glob("*.receipt.json")):
            stem = path.name[:-len(".receipt.json")]
            if not YEAR_TOKEN.fullmatch(stem):
                continue
            year = int(stem)
            if year in entries:
                continue
            receipt = _try_read_receipt(path, year)
            if receipt is not None and _matches_files(output, receipt["files"]):
                entries[year] = _entry_from_files(
                    year, receipt["files"], receipt.get("source"))
    return entries


def _write_index(output, entries):
    path = Path(output) / "index.json"
    path = _safe_output_path(output, "index.json")
    data = _encoded(_index_document(entries))
    if path.is_file():
        if _is_link(path):
            raise ValueError("索引不得为链接")
        if path.read_bytes() == data:
            return False
    _atomic_write_bytes(path, data)
    return True


def _pending_path(work_dir, year):
    return Path(work_dir) / "pending" / f"{year}.json"


def _write_pending(work_dir, year):
    path = _pending_path(work_dir, year)
    _atomic_write_bytes(path, _encoded(
        {"schemaVersion": SCHEMA_VERSION, "year": year, "state": "publishing"}))


def _clear_pending(work_dir, year):
    path = _pending_path(work_dir, year)
    if path.exists() or _is_link(path):
        if _is_link(path) or not path.is_file():
            raise ValueError(f"{year} 年发布标记不是普通文件")
        path.unlink()


def _target_exists(output, year):
    keys = _year_keys(year)
    all_keys = [keys["gpkg"]] + [keys["formats"][fmt] for fmt in FORMATS]
    for key in all_keys:
        path = _safe_output_path(output, key)
        if path.exists() or _is_link(path):
            return True
    return False


def _plan_year(output, work_dir, year, source_sha256, source_version, source_label,
               converter_sha256, builder_sha256, grade):
    receipt_path = Path(work_dir) / "receipts" / f"{year}.receipt.json"
    pending_path = _pending_path(work_dir, year)
    if pending_path.exists() or _is_link(pending_path):
        receipt = _try_read_receipt(receipt_path, year)
        if (receipt is not None and
                _receipt_matches(receipt, year, source_sha256, source_version,
                                 source_label, converter_sha256, builder_sha256,
                                 grade) and
                _matches_files(output, receipt["files"])):
            return "complete", receipt
        return "rebuild", None
    receipt = _read_receipt_strict(receipt_path, year)
    if receipt is not None:
        files_match = _matches_files(output, receipt["files"])
        if _receipt_matches(receipt, year, source_sha256, source_version,
                            source_label, converter_sha256, builder_sha256, grade):
            if files_match:
                return "skip", receipt
            raise ValueError(f"{year} 年输出与回执哈希不一致，拒绝覆盖")
        if not files_match:
            raise ValueError(f"{year} 年旧回执与现有输出不一致，拒绝覆盖")
        return "rebuild", receipt
    if _target_exists(output, year):
        return "rebuild", None
    return "build", None


def _backup_existing(output, retained_root, year):
    keys = _year_keys(year)
    all_keys = [keys["gpkg"]] + [keys["formats"][fmt] for fmt in FORMATS]
    backup_id = uuid.uuid4().hex
    moved = []
    for key in all_keys:
        path = _safe_output_path(output, key)
        if not path.exists() and not _is_link(path):
            continue
        if _is_link(path) or not path.is_file():
            raise ValueError(f"已有输出不是普通文件，拒绝替换: {key}")
        destination = Path(retained_root) / str(year) / backup_id / key
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(destination))
        moved.append(key)
    return moved


def _publish_stage_file(source, target):
    source = Path(source)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(target):
        raise ValueError("目标输出路径不得为链接")
    try:
        os.replace(source, target)
        return
    except OSError:
        pass
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, target)
        try:
            source.unlink()
        except OSError:
            pass
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


def _build_package(source, converter, year, stage, counts, verify_archives, checker,
                   catalog_module=None, source_label=None, grade=None):
    gpkg_path = Path(stage) / f"T{year}.gpkg"
    missing_counts = _write_sanitized_gpkg(
        converter, source, year, gpkg_path, counts,
        catalog_module=catalog_module, source_label=source_label, grade=grade)
    files = {"gpkg": _meta_for_file(None, f"downloads/T{year}.gpkg", gpkg_path),
             "formats": {}}
    expected = counts_check = None
    if verify_archives:
        if checker is None:
            raise RuntimeError("年度格式复核器不可用")
        counts_check = checker.source_counts(gpkg_path, year)
        expected = {level: checker.baseline(gpkg_path, year, level)
                    for level in LEVELS}
    for fmt in FORMATS:
        zip_path = Path(stage) / f"{fmt}.zip"
        converter.build_archive(gpkg_path, year, fmt, zip_path)
        if grade is not None:
            _append_zip_text(
                zip_path, _disclosure_name(year),
                _disclosure_bytes(year, source_label, grade, fmt))
        _verify_archive_light(zip_path, year, fmt, missing_counts)
        if verify_archives:
            checker.check_zip(zip_path, fmt, expected, counts_check, year)
        files["formats"][fmt] = _meta_for_file(
            None, f"annual-formats/{year}/{fmt}.zip", zip_path)
    return files


def _publish_files(output, stage, year, files):
    stage = Path(stage)
    keys = _year_keys(year)
    sources = {"gpkg": stage / f"T{year}.gpkg"}
    for fmt in FORMATS:
        sources[fmt] = stage / f"{fmt}.zip"
    for role in ("gpkg", *FORMATS):
        key = keys["gpkg"] if role == "gpkg" else keys["formats"][role]
        _publish_stage_file(sources[role], _safe_output_path(output, key))


def _receipt_document(year, source_sha256, source_version, source_label,
                      converter_sha256, builder_sha256, grade, files):
    return {
        "schemaVersion": SCHEMA_VERSION,
        "year": year,
        "precision": PRECISION,
        "source": source_label,
        "source_sha256": source_sha256,
        "source_version": source_version,
        "identity_version": IDENTITY_VERSION,
        "converter_sha256": converter_sha256,
        "builder_sha256": builder_sha256,
        "grade": grade,
        "files": files,
    }


def build(output, work_dir, years, *, catalog_module=None, verify=False,
          converter_sha256=None, source_selection_manifest=None,
          source_selection_manifest_sha256=None, source_manifest=None,
          source_manifest_sha256=None):
    if not isinstance(years, (tuple, list)) or not years:
        raise ValueError("years 必须是非空年份列表")
    selected = []
    for year in years:
        if type(year) is not int or year not in YEARS:
            raise ValueError(f"year 必须是 1949–2026 的整数: {year!r}")
        if year not in selected:
            selected.append(year)
    selected = tuple(sorted(selected))
    selection_mode = _require_selection_entry_pins(
        source_manifest, source_manifest_sha256,
        source_selection_manifest, source_selection_manifest_sha256)
    trusted = None
    selection = None
    catalog = catalog_module
    resolved_targets = {}
    if selection_mode:
        trusted = _load_trusted_source_manifest(source_manifest, source_manifest_sha256)
        selection = _load_source_selection(
            source_selection_manifest, expected_sha256=source_selection_manifest_sha256)
        catalog = catalog if catalog is not None else _load_catalog()
        # Validate/resolve ALL target years before creating any output/work dirs or files.
        for year in selected:
            target = _resolve_selection_target(
                year, catalog, trusted, selection, verify_files=True)
            _check_source_safe(target["path"], Path(output), Path(work_dir))
            resolved_targets[year] = target

    output, work_dir = _prepare_dirs(output, work_dir)
    staging_root = work_dir / "staging"
    receipts_root = work_dir / "receipts"
    pending_root = work_dir / "pending"
    retained_root = work_dir / "retained"
    for directory in (staging_root, receipts_root, pending_root, retained_root):
        directory.mkdir(parents=True, exist_ok=True)

    entries = _load_existing(output, work_dir)
    converter, converter_hash, _module_path = _load_converter(
        work_dir, converter_sha256)
    checker = _load_checker(work_dir) if verify else None
    catalog = catalog if catalog is not None else _load_catalog()
    builder_hash = sha256_file(BUILDER_PATH)

    old_env = {name: os.environ.get(name) for name in ("TEMP", "TMP", "TMPDIR")}
    old_tempdir = tempfile.tempdir
    temp_root = staging_root / f"tmp-{uuid.uuid4().hex}"
    temp_root.mkdir(parents=True, exist_ok=True)
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(temp_root)
    tempfile.tempdir = str(temp_root)
    built = []
    skipped = []
    try:
        for year in selected:
            if selection_mode:
                target = resolved_targets[year]
                selection_entry = target["selection_entry"]
                source = target["path"]
                source_version = target["version"]
                source_label = target["label"]
                source_sha256 = target["sha256"]
                source_token = _stat_token(source)
                if source_token != target["token"]:
                    raise ValueError(f"{year} 年年度源在预检后发生变化")
            else:
                selection_entry = None
                source, source_version, source_label = _resolve_effective_detail(
                    year, catalog)
                _check_source_safe(source, output, work_dir)
                source_token = _stat_token(source)
                source_sha256 = sha256_file(source)
            grade = _grade_metadata(catalog, year)
            plan, receipt = _plan_year(
                output, work_dir, year, source_sha256, source_version, source_label,
                converter_hash, builder_hash, grade)
            if plan in ("skip", "complete"):
                files = _validate_files_meta(year, receipt["files"])
                if plan == "complete":
                    _clear_pending(work_dir, year)
                entries[year] = _entry_from_files(year, files, source_label, grade)
                _write_index(output, entries)
                if selection_entry is not None:
                    _write_selection_sidecar(
                        receipts_root, year, selection, selection_entry)
                else:
                    _clear_selection_sidecar(receipts_root, year)
                skipped.append(year)
                continue

            counts = _source_counts(source, year)
            stage = Path(tempfile.mkdtemp(prefix=f"{year}-", dir=staging_root))
            committed = False
            try:
                files = _build_package(
                    source, converter, year, stage, counts, verify, checker,
                    catalog_module=catalog, source_label=source_label, grade=grade)
                if _stat_token(source) != source_token or sha256_file(source) != source_sha256:
                    raise ValueError(f"{year} 年年度源在构建期间发生变化")
                if sha256_file(ROOT / "tools" / "annual_formats.py") != converter_hash:
                    raise ValueError("年度转换器在构建期间发生变化")
                if sha256_file(BUILDER_PATH) != builder_hash:
                    raise ValueError("年度构建逻辑在构建期间发生变化")
                _write_pending(work_dir, year)
                _backup_existing(output, retained_root, year)
                _publish_files(output, stage, year, files)
                if _stat_token(source) != source_token:
                    raise ValueError(f"{year} 年年度源在发布期间发生变化")
                receipt_document = _receipt_document(
                    year, source_sha256, source_version, source_label,
                    converter_hash, builder_hash, grade, files)
                _atomic_write_bytes(
                    receipts_root / f"{year}.receipt.json",
                    _encoded(receipt_document))
                entries[year] = _entry_from_files(year, files, source_label, grade)
                _write_index(output, entries)
                _clear_pending(work_dir, year)
                if selection_entry is not None:
                    _write_selection_sidecar(
                        receipts_root, year, selection, selection_entry)
                else:
                    _clear_selection_sidecar(receipts_root, year)
                committed = True
                built.append(year)
            finally:
                if committed:
                    shutil.rmtree(stage, ignore_errors=True)
        if selection_mode:
            effective_path = work_dir / "effective-clean-source-manifest.json"
            merged_years = {}
            if effective_path.is_file() and not _is_link(effective_path):
                try:
                    existing_doc = json.loads(effective_path.read_text("utf-8"))
                    if (isinstance(existing_doc, dict) and
                            existing_doc.get("manifestKind") == "ctamap-effective-clean-source-manifest.v1" and
                            existing_doc.get("selectionManifestSha256") == selection["manifest_sha256"] and
                            existing_doc.get("sourceManifestSha256") == trusted["manifest_sha256"] and
                            isinstance(existing_doc.get("years"), dict)):
                        merged_years.update(existing_doc["years"])
                except (OSError, ValueError):
                    merged_years = {}
            merged_years.update({
                str(year): resolved_targets[year]["effective_record"]
                for year in selected
            })
            effective_document = {
                "schemaVersion": 1,
                "manifestKind": "ctamap-effective-clean-source-manifest.v1",
                "selectionManifestSha256": selection["manifest_sha256"],
                "sourceManifestSha256": trusted["manifest_sha256"],
                "years": merged_years,
            }
            _atomic_write_bytes(effective_path, _encoded(effective_document))
    finally:
        for name, value in old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        tempfile.tempdir = old_tempdir
        shutil.rmtree(temp_root, ignore_errors=True)

    result = {
        "built": built,
        "skipped": skipped,
        "years": sorted(entries),
        "output": str(output),
        "work_dir": str(work_dir),
        "index_sha256": sha256_file(output / "index.json"),
    }
    if selection_mode:
        effective_path = work_dir / "effective-clean-source-manifest.json"
        result["effective_clean_source_manifest"] = str(effective_path)
        result["effective_clean_source_manifest_sha256"] = sha256_file(effective_path)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years", nargs="+", type=int, choices=YEARS,
                        help="要构建或更新的年份（默认 1949–2026）")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT),
                        help="隔离的公开发布输出目录")
    parser.add_argument("--work-dir", default=str(DEFAULT_WORK),
                        help="独立工作目录（回执、暂存与保留旧版）")
    parser.add_argument("--verify", action="store_true",
                        help="用 qa/check_annual_formats.py 复核三种格式 ZIP")
    parser.add_argument("--converter-sha256",
                        help="要求 tools/annual_formats.py 具有指定 SHA-256")
    parser.add_argument("--source-selection-manifest",
                        help="显式本地候选年度源选择清单（仅 metadata-only/公开 8 字段与几何不变；"
                             "不改变默认源解析与发布合同）")
    parser.add_argument("--source-selection-manifest-sha256",
                        help="要求 source-selection-manifest 具有指定 SHA-256，防止意外替换清单")
    parser.add_argument("--source-manifest",
                        help="可信逐年 clean-source manifest（与 r11 公共入口同格式；显式强 pin，"
                             "不再依赖 catalog 目录存在优先解析）")
    parser.add_argument("--source-manifest-sha256",
                        help="要求 source-manifest 具有指定 SHA-256")
    parser.add_argument("--source-preflight-only", action="store_true",
                        help="只做可信逐年源选择/派生匹配预检并输出 JSON，不构建不写输出")
    args = parser.parse_args(argv)
    years = YEARS if not args.years else tuple(sorted(set(args.years)))
    try:
        if args.source_preflight_only:
            if args.source_manifest is None:
                raise ValueError("--source-preflight-only 必须同时提供 --source-manifest 强 pin 清单")
            if not args.years:
                raise ValueError("--source-preflight-only 必须显式指定 --years，避免默认读取全部年份")
            report = preflight_source_selection(
                years, source_manifest=args.source_manifest,
                source_manifest_sha256=args.source_manifest_sha256,
                source_selection_manifest=args.source_selection_manifest,
                source_selection_manifest_sha256=args.source_selection_manifest_sha256)
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True,
                             allow_nan=False), flush=True)
            return 0 if report["ok"] else 1
        result = build(Path(args.output), Path(args.work_dir), years,
                       verify=args.verify,
                       converter_sha256=args.converter_sha256,
                       source_selection_manifest=args.source_selection_manifest,
                       source_selection_manifest_sha256=args.source_selection_manifest_sha256,
                       source_manifest=args.source_manifest,
                       source_manifest_sha256=args.source_manifest_sha256)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1
    print(f"Complete: {len(result['built'])} built, {len(result['skipped'])} "
          f"verified and skipped, {len(result['years'])} indexed years.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
