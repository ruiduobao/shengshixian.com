#!/usr/bin/env python3
"""Small external consumer pin for private catalog + static diff entries (candidate).

External pin/config files are pinned by explicit SHA-256 values supplied by the
caller; catalog SQLite and diff JSON are never modified and carry no implicit
version field. Normal consumers call verify_consumer_entry()/verify_consumer_config()
only when CTAMAP_METADATA_CONSUMER_CONFIG + ..._SHA256 are configured; otherwise
legacy behavior is unchanged. Wrong active/base version, source selection,
source manifest, catalog row, diff bytes or tampered pin/config fail closed.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

SCHEMA_PIN = "ctamap.private.consumer-version-pin.v1"
SCHEMA_CATALOG_ROWS = "ctamap.private.catalog-rows-pin.v1"
SCHEMA_CONFIG = "ctamap.private.metadata-consumer-config.v1"
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
CONFIG_KEYS = frozenset({
    "schema", "expectedActiveVersion", "expectedBaseVersion", "expectedSourceSelection",
    "reportPath", "reportTrustedSha256", "sidecarPath", "packageDir",
    "pinPath", "pinTrustedSha256", "sourceRoot", "sourceManifestPath",
    "sourceManifestTrustedSha256", "privateCatalogPath", "diffRoot", "staticDiffYears",
})
CONFIG_ENV = "CTAMAP_METADATA_CONSUMER_CONFIG"
CONFIG_SHA_ENV = "CTAMAP_METADATA_CONSUMER_CONFIG_SHA256"


def _load_guard():
    path = Path(__file__).with_name("native_metadata_guard.py")
    spec = importlib.util.spec_from_file_location("ctamap_metadata_guard_for_pin", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load metadata guard")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GUARD = _load_guard()


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def parse_json(raw: bytes, label: str):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise GUARD.MetadataPlanError("invalid_json", f"{label} JSON 无效：{exc}") from exc


def read_bytes(path: Path, code: str, label: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise GUARD.MetadataPlanError(code, f"无法读取 {label}：{exc}") from exc


def safe_regular(root: Path, rel: str, code: str, label: str) -> Path:
    try:
        return GUARD._safe_source_file(root, rel, label)
    except GUARD.MetadataPlanError as exc:
        raise GUARD.MetadataPlanError(code, f"{label} 无效：{exc.message}") from exc


def _require_sha(value, code: str, label: str):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise GUARD.MetadataPlanError(code, f"{label} SHA 无效")
    return value


def catalog_row(conn, row: dict, label: str):
    found = conn.execute(
        "SELECT year, level, province, fid, feature_id, geometry_id, properties "
        "FROM feature WHERE year=? AND level=? AND feature_id=?",
        (row["year"], row["level"], row["featureId"]),
    ).fetchall()
    if len(found) != 1:
        raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{label} 目录行数量不是 1：{len(found)}")
    year, level, province, fid, feature_id, geometry_id, raw_props = found[0]
    props_text = raw_props if isinstance(raw_props, str) else json.dumps(raw_props, ensure_ascii=False)
    try:
        props = json.loads(props_text)
    except ValueError as exc:
        raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{label} 目录 properties 无效") from exc
    if not isinstance(props, dict):
        raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{label} 目录 properties 非对象")
    return {
        "year": int(year), "level": str(level), "province": str(province or ""),
        "fid": int(fid), "featureId": str(feature_id), "geometryId": str(geometry_id or ""),
        "propertiesSha256": sha(props_text.encode("utf-8")),
        "properties": props,
    }


def expected_patch_posts(report_doc: dict, package_dir: Path):
    summary = report_doc.get("producer") or {}
    bundle = summary.get("version") or {}
    version_bytes = read_bytes(package_dir / str(bundle.get("key")), "version_missing", "version")
    if sha(version_bytes) != bundle.get("sha256"):
        raise GUARD.MetadataPlanError("version_sha_mismatch", "version SHA 不匹配")
    version = parse_json(version_bytes, "version")
    posts = {}
    for scope_key, ref in (version.get("scopes") or {}).items():
        mbytes = read_bytes(package_dir / ref["key"], "manifest_missing", f"manifest {scope_key}")
        if len(mbytes) != ref["bytes"] or sha(mbytes) != ref["sha256"]:
            raise GUARD.MetadataPlanError("manifest_pin", f"{scope_key} manifest pin 不一致")
        manifest = parse_json(mbytes, f"manifest {scope_key}")
        for item in manifest.get("patches", []):
            if item.get("op") != "update" or not item.get("key"):
                continue
            pbytes = read_bytes(package_dir / item["key"], "patch_missing", f"patch {scope_key}")
            if len(pbytes) != item["bytes"] or sha(pbytes) != item["sha256"]:
                raise GUARD.MetadataPlanError("patch_pin", f"{scope_key}/{item['featureId']} patch pin 不一致")
            patch = parse_json(pbytes, "patch")
            to_feature = ((patch.get("to") or {}).get("feature")) if isinstance(patch.get("to"), dict) else None
            props = to_feature.get("properties") if isinstance(to_feature, dict) else None
            if not isinstance(props, dict) or set(props) != set(GUARD.PUBLIC_FIELDS):
                raise GUARD.MetadataPlanError("patch_public_contract", f"{scope_key}/{item['featureId']} 非 8 字段 patch")
            posts[(int(patch["year"]), str(patch["level"]), str(patch["featureId"]))] = {
                "code": props.get("code"), "name": props.get("name"), "kind": props.get("kind"),
            }
    return posts


def _verify_catalog_rows(pin: dict, sidecar_doc: dict, catalog_path: Path):
    cat_section = pin.get("privateCatalog") or {}
    if cat_section.get("schema") != SCHEMA_CATALOG_ROWS or not isinstance(cat_section.get("rows"), list):
        raise GUARD.MetadataPlanError("pin_invalid", "privateCatalog pin 无效")
    if not catalog_path.is_file():
        raise GUARD.MetadataPlanError("private_catalog_missing", "private catalog 不存在")
    conn = sqlite3.connect("file:" + catalog_path.as_posix() + "?mode=ro", uri=True)
    try:
        pinned_rows = cat_section["rows"]
        if len(pinned_rows) != len(sidecar_doc["rows"]):
            raise GUARD.MetadataPlanError("private_catalog_pin_count", "catalog pin 行数与 sidecar 不一致")
        side_keys = {(r["year"], r["level"], r["featureId"]) for r in sidecar_doc["rows"]}
        pin_keys = {(r.get("year"), r.get("level"), r.get("featureId")) for r in pinned_rows}
        if pin_keys != side_keys:
            raise GUARD.MetadataPlanError("private_catalog_pin_count", "catalog pin 身份集合与 sidecar 不一致")
        for pinned in pinned_rows:
            label = f"{pinned.get('year')}/{pinned.get('level')}/{pinned.get('featureId')}"
            actual = catalog_row(conn, pinned, label)
            if actual["propertiesSha256"] != pinned.get("propertiesSha256") \
                    or actual["fid"] != pinned.get("fid") \
                    or actual["featureId"] != pinned.get("featureId") \
                    or actual["geometryId"] != pinned.get("geometryId") \
                    or actual["province"] != pinned.get("province"):
                raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{label} catalog 行与 pin 不一致")
            props = actual["properties"]
            identity = props.get("identity") if isinstance(props.get("identity"), dict) else {}
            if props.get("code") != pinned.get("code") or props.get("name") != pinned.get("name") \
                    or props.get("kind") != pinned.get("kind") \
                    or identity.get("parentCode") != pinned.get("parentCode"):
                raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{label} catalog 字段与 pin 不一致")
    finally:
        conn.close()


def _verify_static_diffs(pin: dict, diff_root: Path, diff_year=None):
    static_diffs = pin.get("staticDiffs")
    if not isinstance(static_diffs, list) or not static_diffs:
        raise GUARD.MetadataPlanError("pin_invalid", "staticDiffs pin 无效")
    pinned_years = []
    for item in static_diffs:
        if not isinstance(item, dict) or not isinstance(item.get("year"), int):
            raise GUARD.MetadataPlanError("pin_invalid", "staticDiffs 项无效")
        pinned_years.append(item["year"])
    if len(pinned_years) != len(set(pinned_years)):
        raise GUARD.MetadataPlanError("pin_invalid", "staticDiffs 年份重复")
    if diff_year is not None:
        if diff_year not in pinned_years:
            raise GUARD.MetadataPlanError("diff_year_not_pinned", f"请求的 diff 年份未在 pin 中：{diff_year}")
        items = [item for item in static_diffs if item["year"] == diff_year]
    else:
        items = static_diffs
    for item in items:
        rel = item.get("path")
        if not isinstance(rel, str) or rel != f"changes/diffs/{item['year']}.json":
            raise GUARD.MetadataPlanError("diff_pin_mismatch", "diff pin path 非法")
        path = safe_regular(diff_root, rel, "diff_missing", f"diff {item.get('year')}")
        raw = read_bytes(path, "diff_missing", f"diff {item.get('year')}")
        if sha(raw) != item.get("sha256") or len(raw) != item.get("bytes"):
            raise GUARD.MetadataPlanError("diff_pin_mismatch", f"diff {item.get('year')} 原始字节与 pin 不一致")
        doc = parse_json(raw, f"diff {item.get('year')}")
        if not isinstance(doc, list) or len(doc) != item.get("entries"):
            raise GUARD.MetadataPlanError("diff_pin_mismatch", f"diff {item.get('year')} 条目数与 pin 不一致")
    return sorted(pinned_years)


def verify_core(*, pin_path, trusted_pin_sha256, expected_active_version,
                 expected_base_version, expected_source_selection,
                 report_path, sidecar_path, package_dir, source_root,
                 source_manifest, trusted_source_manifest_sha256,
                 private_catalog, diff_root, artifact_mode="both", diff_year=None,
                 expected_diff_years=None, expected_report_trusted_sha256=None):
    try:
        pin_bytes = Path(pin_path).read_bytes()
    except OSError as exc:
        raise GUARD.MetadataPlanError("pin_missing", f"无法读取 pin：{exc}") from exc
    _require_sha(trusted_pin_sha256, "trusted_pin_invalid", "trusted pin")
    if sha(pin_bytes) != trusted_pin_sha256:
        raise GUARD.MetadataPlanError("trusted_pin_mismatch", "pin 原始 SHA 与 trusted pin 不一致")
    pin = parse_json(pin_bytes, "pin")
    if not isinstance(pin, dict) or pin.get("schema") != SCHEMA_PIN:
        raise GUARD.MetadataPlanError("pin_schema", "pin schema 无效")
    if not isinstance(expected_active_version, str) or not SHA_RE.fullmatch(expected_active_version):
        raise GUARD.MetadataPlanError("expected_active_version_invalid", "必须显式提供 expected activeVersion")
    if not isinstance(expected_base_version, str) or not SHA_RE.fullmatch(expected_base_version):
        raise GUARD.MetadataPlanError("expected_base_version_invalid", "必须显式提供 expected baseVersion")
    if not isinstance(expected_source_selection, str) or not expected_source_selection.strip():
        raise GUARD.MetadataPlanError("expected_source_selection_invalid", "必须显式提供 expected source selection")
    if pin.get("activeVersion") != expected_active_version:
        raise GUARD.MetadataPlanError("wrong_active_version", "请求版本与 pin activeVersion 不一致")
    if pin.get("baseVersion") != expected_base_version:
        raise GUARD.MetadataPlanError("wrong_base_version", "请求底本与 pin baseVersion 不一致")
    if pin.get("sourceSelection") != expected_source_selection:
        raise GUARD.MetadataPlanError("wrong_source_selection", "请求数据源选择与 pin 不一致")
    if expected_report_trusted_sha256 is not None:
        _require_sha(expected_report_trusted_sha256, "config_invalid", "config.reportTrustedSha256")
        if expected_report_trusted_sha256 != pin.get("reportSha256"):
            raise GUARD.MetadataPlanError(
                "report_trusted_sha_mismatch",
                "config.reportTrustedSha256 与 trusted pin.reportSha256 不一致",
            )
    report_raw = read_bytes(Path(report_path), "report_missing", "report")
    sidecar_raw = read_bytes(Path(sidecar_path), "sidecar_missing", "sidecar")
    if sha(report_raw) != pin.get("reportSha256"):
        raise GUARD.MetadataPlanError("trusted_report_sha_mismatch", "report raw SHA 与 pin 不一致")
    if sha(sidecar_raw) != pin.get("sidecarSha256"):
        raise GUARD.MetadataPlanError("sidecar_raw_sha_mismatch", "sidecar raw SHA 与 pin 不一致")
    source_bundle = GUARD._verify_source_bundle(
        source_root, source_manifest, trusted_source_manifest_sha256
    )
    if source_bundle["manifestSha256"] != pin.get("sourceManifestSha256"):
        raise GUARD.MetadataPlanError("source_manifest_pin_mismatch", "source manifest SHA 与 pin 不一致")
    if source_bundle["sourceSelection"] != pin.get("sourceSelection"):
        raise GUARD.MetadataPlanError("wrong_source_selection", "source manifest 数据源选择与 pin 不一致")
    report_doc = parse_json(report_raw, "report")
    sidecar_doc = parse_json(sidecar_raw, "sidecar")
    verified = GUARD.verify_sidecar_report(
        sidecar_doc, sidecar_raw, report_doc, report_raw,
        pin["reportSha256"], Path(package_dir).resolve(), source_bundle,
    )
    if verified["activeVersion"] != expected_active_version:
        raise GUARD.MetadataPlanError("wrong_active_version", "verified activeVersion 与请求不一致")
    baseline = report_doc.get("baselineRoot") or {}
    if baseline.get("baseVersion") != expected_base_version:
        raise GUARD.MetadataPlanError("wrong_base_version", "report basline baseVersion 与请求不一致")
    if (report_doc.get("metadataProof") or {}).get("sourceSelection") != expected_source_selection \
            or sidecar_doc.get("sourceSelection") != expected_source_selection:
        raise GUARD.MetadataPlanError("wrong_source_selection", "report/sidecar 授权数据源选择与请求不一致")
    pinned_years = sorted(d["year"] for d in (pin.get("staticDiffs") or []) if isinstance(d, dict))
    if expected_diff_years is not None and sorted(expected_diff_years) != pinned_years:
        raise GUARD.MetadataPlanError("diff_years_pin_mismatch", "配置 diff 年份与 pin 不一致")
    if artifact_mode not in ("both", "catalog", "diffs"):
        raise GUARD.MetadataPlanError("artifact_mode_invalid", "artifact_mode 必须为 both/catalog/diffs")
    result = {
        "ok": True, "activeVersion": expected_active_version, "baseVersion": expected_base_version,
        "sourceSelection": expected_source_selection, "pinSha256": trusted_pin_sha256,
        "trustedReportSha256": pin["reportSha256"], "sidecarSha256": pin["sidecarSha256"],
        "sourceManifestSha256": source_bundle["manifestSha256"],
        "artifactMode": artifact_mode, "catalogUnmodified": True, "diffUnmodified": True,
    }
    if artifact_mode in ("catalog", "both"):
        _verify_catalog_rows(pin, sidecar_doc, Path(private_catalog).resolve())
        result["rows"] = len(sidecar_doc["rows"])
    if artifact_mode in ("diffs", "both"):
        _verify_static_diffs(pin, Path(diff_root).resolve(), diff_year)
        result["diffYears"] = pinned_years
    return result


def build_pin(args) -> int:
    report_raw = read_bytes(Path(args.report).resolve(), "report_missing", "report")
    sidecar_raw = read_bytes(Path(args.sidecar).resolve(), "sidecar_missing", "sidecar")
    report_doc = parse_json(report_raw, "report")
    sidecar_doc = parse_json(sidecar_raw, "sidecar")
    source_bundle = GUARD._verify_source_bundle(
        args.source_root, args.source_manifest, args.trusted_source_manifest_sha256
    )
    verified = GUARD.verify_sidecar_report(
        sidecar_doc, sidecar_raw, report_doc, report_raw,
        args.trusted_report_sha256, Path(args.package_dir).resolve(), source_bundle,
    )
    active_version = verified["activeVersion"]
    posts = expected_patch_posts(report_doc, Path(args.package_dir).resolve())
    catalog_path = Path(args.private_catalog).resolve()
    if not catalog_path.is_file():
        raise GUARD.MetadataPlanError("private_catalog_missing", "private catalog 不存在")
    conn = sqlite3.connect("file:" + catalog_path.as_posix() + "?mode=ro", uri=True)
    rows = []
    try:
        for row in sorted(sidecar_doc["rows"], key=lambda r: (r["year"], r["level"], r["featureId"])):
            key = (row["year"], row["level"], row["featureId"])
            post = posts.get(key)
            if post is None:
                raise GUARD.MetadataPlanError("patch_missing", f"缺少 patch 后像：{key}")
            actual = catalog_row(conn, row, f"{key}")
            props = actual["properties"]
            identity = props.get("identity") if isinstance(props.get("identity"), dict) else {}
            if actual["fid"] != row["fid"] or actual["featureId"] != row["catalogFeatureId"] \
                    or actual["geometryId"] != row["catalogGeometryId"]:
                raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{key} catalog 身份/几何对象不一致")
            if identity.get("parentCode") != row["parentCode"]["post"]:
                raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{key} catalog parentCode 非后像")
            for field in ("code", "name", "kind"):
                if props.get(field) != post[field]:
                    raise GUARD.MetadataPlanError("private_catalog_row_mismatch", f"{key} catalog {field} 与 patch 后像不一致")
            rows.append({
                "year": row["year"], "level": row["level"], "featureId": row["featureId"],
                "fid": row["fid"], "province": actual["province"], "geometryId": actual["geometryId"],
                "propertiesSha256": actual["propertiesSha256"],
                "code": props.get("code"), "name": props.get("name"), "kind": props.get("kind"),
                "parentCode": identity.get("parentCode"),
            })
    finally:
        conn.close()
    diff_root = Path(args.diff_root).resolve()
    if not diff_root.is_dir():
        raise GUARD.MetadataPlanError("diff_root_missing", "diff_root 不存在或不是目录")
    diff_years = sorted({int(x) for x in args.diff_years.split(",") if x.strip()})
    if not diff_years:
        raise GUARD.MetadataPlanError("diff_years_invalid", "--diff-years 不能为空")
    static_diffs = []
    for year in diff_years:
        if year < 1949 or year > 2026:
            raise GUARD.MetadataPlanError("diff_year_invalid", f"diff year 越界：{year}")
        rel = f"changes/diffs/{year}.json"
        path = safe_regular(diff_root, rel, "diff_missing", f"diff {year}")
        raw = read_bytes(path, "diff_missing", f"diff {year}")
        doc = parse_json(raw, f"diff {year}")
        if not isinstance(doc, list):
            raise GUARD.MetadataPlanError("diff_invalid", f"diff {year} 顶层必须为数组")
        static_diffs.append({
            "year": year, "path": rel, "sha256": sha(raw), "bytes": len(raw), "entries": len(doc),
        })
    pin = {
        "schema": SCHEMA_PIN,
        "baseVersion": report_doc["baselineRoot"]["baseVersion"],
        "activeVersion": active_version,
        "sourceSelection": source_bundle["sourceSelection"],
        "parentVersion": report_doc["producer"].get("parentVersion"),
        "reportSha256": args.trusted_report_sha256,
        "sidecarSha256": verified["sidecarSha256"],
        "sourceManifestSha256": source_bundle["manifestSha256"],
        "privateCatalog": {"schema": SCHEMA_CATALOG_ROWS, "rows": rows},
        "staticDiffs": static_diffs,
    }
    out_path = Path(args.out).resolve()
    if out_path.exists() or out_path.is_symlink():
        raise GUARD.MetadataPlanError("pin_exists", "pin 输出已存在")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(pin, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    out_path.write_bytes(raw)
    sys.stdout.write(json.dumps({
        "ok": True, "activeVersion": active_version, "pin": str(out_path),
        "pinSha256": sha(raw), "rows": len(rows), "diffYears": diff_years,
    }, ensure_ascii=False, sort_keys=True) + "\n")
    return 0


def load_consumer_config(config_path, trusted_config_sha256):
    _require_sha(trusted_config_sha256, "trusted_config_invalid", "trusted config")
    config_file = Path(config_path).resolve()
    raw = read_bytes(config_file, "config_missing", "consumer config")
    if sha(raw) != trusted_config_sha256:
        raise GUARD.MetadataPlanError("trusted_config_mismatch", "consumer config 原始 SHA 与 env pin 不一致")
    cfg = parse_json(raw, "consumer config")
    if not isinstance(cfg, dict) or cfg.get("schema") != SCHEMA_CONFIG:
        raise GUARD.MetadataPlanError("config_schema", "consumer config schema 无效")
    if set(cfg) != CONFIG_KEYS:
        raise GUARD.MetadataPlanError("config_invalid", "consumer config 字段集合不一致")
    for field in ("expectedActiveVersion", "expectedBaseVersion"):
        _require_sha(cfg.get(field), "config_invalid", f"config.{field}")
    if not isinstance(cfg.get("expectedSourceSelection"), str) or not cfg["expectedSourceSelection"].strip():
        raise GUARD.MetadataPlanError("config_invalid", "config.expectedSourceSelection 无效")
    for field in ("reportTrustedSha256", "pinTrustedSha256", "sourceManifestTrustedSha256"):
        _require_sha(cfg.get(field), "config_invalid", f"config.{field}")
    base_dir = config_file.parent
    out = dict(cfg)
    for field in ("reportPath", "sidecarPath", "packageDir", "pinPath", "sourceRoot",
                  "sourceManifestPath", "privateCatalogPath", "diffRoot"):
        value = cfg.get(field)
        if not isinstance(value, str) or not value.strip():
            raise GUARD.MetadataPlanError("config_invalid", f"config.{field} 无效")
        p = Path(value)
        out[field] = str((p if p.is_absolute() else base_dir / p).resolve())
    years = cfg.get("staticDiffYears")
    if not isinstance(years, list) or not years or any(isinstance(y, bool) or not isinstance(y, int)
                                                       or y < 1949 or y > 2026 for y in years):
        raise GUARD.MetadataPlanError("config_invalid", "config.staticDiffYears 无效")
    if years != sorted(set(years)):
        raise GUARD.MetadataPlanError("config_invalid", "config.staticDiffYears 必须有序去重")
    out["staticDiffYears"] = years
    return out


def verify_consumer_config(config_path, trusted_config_sha256, artifact="both",
                           catalog_path_override=None, diff_root_override=None, diff_year=None):
    cfg = load_consumer_config(config_path, trusted_config_sha256)
    if artifact not in ("both", "catalog", "diffs"):
        raise GUARD.MetadataPlanError("artifact_mode_invalid", "artifact 必须为 both/catalog/diffs")
    if artifact in ("catalog", "both") and catalog_path_override is not None:
        actual_cat = str(Path(catalog_path_override).resolve())
        if actual_cat != cfg["privateCatalogPath"]:
            raise GUARD.MetadataPlanError("wrong_catalog_source", "served catalog 路径不是授权数据源")
    if artifact in ("diffs", "both") and diff_root_override is not None:
        actual_diff = str(Path(diff_root_override).resolve())
        if actual_diff != cfg["diffRoot"]:
            raise GUARD.MetadataPlanError("wrong_diff_source", "served diff root 不是授权数据源")
    if diff_year is not None and diff_year not in cfg["staticDiffYears"]:
        raise GUARD.MetadataPlanError("diff_year_not_pinned", "请求的 diff 年份未在授权 pin 中")
    return verify_core(
        pin_path=cfg["pinPath"], trusted_pin_sha256=cfg["pinTrustedSha256"],
        expected_active_version=cfg["expectedActiveVersion"],
        expected_base_version=cfg["expectedBaseVersion"],
        expected_source_selection=cfg["expectedSourceSelection"],
        report_path=cfg["reportPath"], sidecar_path=cfg["sidecarPath"],
        package_dir=cfg["packageDir"], source_root=cfg["sourceRoot"],
        source_manifest=cfg["sourceManifestPath"],
        trusted_source_manifest_sha256=cfg["sourceManifestTrustedSha256"],
        private_catalog=cfg["privateCatalogPath"], diff_root=cfg["diffRoot"],
        artifact_mode=artifact, diff_year=diff_year,
        expected_diff_years=cfg["staticDiffYears"],
        expected_report_trusted_sha256=cfg["reportTrustedSha256"],
    )


def verify_consumer_entry(artifact="both", catalog_path_override=None,
                          diff_root_override=None, diff_year=None):
    path_present = CONFIG_ENV in os.environ
    sha_present = CONFIG_SHA_ENV in os.environ
    if not path_present and not sha_present:
        return None
    config_path = os.environ.get(CONFIG_ENV, "")
    config_sha = os.environ.get(CONFIG_SHA_ENV, "")
    if not path_present or not sha_present or not config_path.strip() or not config_sha.strip():
        raise GUARD.MetadataPlanError("metadata_consumer_config_incomplete",
                                      "metadata consumer config path/SHA 必须成对非空配置")
    return verify_consumer_config(
        config_path, config_sha, artifact=artifact,
        catalog_path_override=catalog_path_override,
        diff_root_override=diff_root_override, diff_year=diff_year,
    )


def verify_pin(args) -> int:
    result = verify_core(
        pin_path=args.pin, trusted_pin_sha256=args.trusted_pin_sha256,
        expected_active_version=args.expected_active_version,
        expected_base_version=args.expected_base_version,
        expected_source_selection=args.expected_source_selection,
        report_path=args.report, sidecar_path=args.sidecar, package_dir=args.package_dir,
        source_root=args.source_root, source_manifest=args.source_manifest,
        trusted_source_manifest_sha256=args.trusted_source_manifest_sha256,
        private_catalog=args.private_catalog, diff_root=args.diff_root,
        artifact_mode=args.check,
    )
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Private catalog/static diff consumer pin (candidate).")
    sub = parser.add_subparsers(dest="command", required=True)
    bp = sub.add_parser("build-pin")
    bp.add_argument("--report", required=True)
    bp.add_argument("--trusted-report-sha256", required=True)
    bp.add_argument("--sidecar", required=True)
    bp.add_argument("--package-dir", required=True)
    bp.add_argument("--source-root", required=True)
    bp.add_argument("--source-manifest", required=True)
    bp.add_argument("--trusted-source-manifest-sha256", required=True)
    bp.add_argument("--private-catalog", required=True)
    bp.add_argument("--diff-root", required=True)
    bp.add_argument("--diff-years", required=True)
    bp.add_argument("--out", required=True)
    vp = sub.add_parser("verify")
    vp.add_argument("--pin", required=True)
    vp.add_argument("--trusted-pin-sha256", required=True)
    vp.add_argument("--expected-active-version", required=True)
    vp.add_argument("--expected-base-version", required=True)
    vp.add_argument("--expected-source-selection", required=True)
    vp.add_argument("--report", required=True)
    vp.add_argument("--sidecar", required=True)
    vp.add_argument("--package-dir", required=True)
    vp.add_argument("--source-root", required=True)
    vp.add_argument("--source-manifest", required=True)
    vp.add_argument("--trusted-source-manifest-sha256", required=True)
    vp.add_argument("--private-catalog", required=True)
    vp.add_argument("--diff-root", required=True)
    vp.add_argument("--check", choices=("both", "catalog", "diffs"), default="both")
    args = parser.parse_args(argv)
    try:
        if args.command == "build-pin":
            return build_pin(args)
        if args.command == "verify":
            return verify_pin(args)
        raise GUARD.MetadataPlanError("args_invalid", "未知命令")
    except GUARD.MetadataPlanError as exc:
        sys.stderr.write(json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False) + "\n")
        return 2
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(json.dumps({"ok": False, "error": "internal_error", "message": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False) + "\n")
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
