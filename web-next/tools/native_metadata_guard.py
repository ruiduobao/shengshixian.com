#!/usr/bin/env python3
"""Shared pure-metadata guard: source bundle, same-year parent entity, sidecar verify."""
from __future__ import annotations
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SCHEMA_SOURCE_MANIFEST = "ctamap.native-metadata-source-manifest.v1"
SCHEMA_PARENT_LINK = "ctamap.private.parent-link-overlay.v1"
SCHEMA_REPORT = "ctamap-native-feature-update-plan-v1"
SCHEMA_VERSION = "ctamap-native-feature-updates-v1"
SCHEMA_PATCH = "ctamap-native-feature-patch-v1"
PUBLIC_FIELDS = (
  "featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind",
)
class MetadataPlanError(Exception):
  def __init__(self, code: str, message: str):
    super().__init__(message)
    self.code = code
    self.message = message
def sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()
def _validate_sources(sources, label: str):
  if not isinstance(sources, list) or not sources:
    raise MetadataPlanError("parent_sources_missing", f"{label} 缺少结构化 sources 来源 SHA")
  seen = set()
  has_protected = False
  has_official = False
  for src in sources:
    if not isinstance(src, dict):
      raise MetadataPlanError("parent_sources_invalid", f"{label} sources 项不是对象")
    kind = src.get("kind")
    ref = src.get("ref")
    digest = src.get("sha256")
    if kind not in ("protected_local_file", "official_document"):
      raise MetadataPlanError("parent_sources_invalid", f"{label} source kind 无效")
    if not isinstance(ref, str) or not ref.strip():
      raise MetadataPlanError("parent_sources_invalid", f"{label} source ref 不能为空")
    if not isinstance(digest, str) or not SHA_RE.fullmatch(digest):
      raise MetadataPlanError("parent_sources_invalid", f"{label} source sha256 无效")
    if kind == "official_document":
      doc_no = src.get("docNo")
      if not isinstance(doc_no, str) or not doc_no.strip():
        raise MetadataPlanError("parent_sources_invalid", f"{label} 官方来源缺少 docNo")
      has_official = True
    else:
      has_protected = True
    dedupe = (kind, ref, digest)
    if dedupe in seen:
      raise MetadataPlanError("parent_sources_invalid", f"{label} sources 重复")
    seen.add(dedupe)
  if not has_protected or not has_official:
    raise MetadataPlanError(
      "parent_sources_missing",
      f"{label} sources 必须含受保护本地文件及官方文号来源",
    )
def _safe_source_file(source_root: Path, ref: str, label: str) -> Path:
  if not isinstance(ref, str) or not ref.strip() or "\\" in ref or ":" in ref or ref.startswith("/"):
    raise MetadataPlanError("source_ref_invalid", f"{label} source ref 非法路径")
  parts = ref.split("/")
  if any(part in ("", ".", "..") for part in parts):
    raise MetadataPlanError("source_ref_invalid", f"{label} source ref 含非法段")
  candidate = source_root / ref
  if candidate.is_symlink():
    raise MetadataPlanError("source_not_regular", f"{label} source 不允许符号链接")
  try:
    resolved = candidate.resolve()
    resolved.relative_to(source_root)
  except (OSError, ValueError) as exc:
    raise MetadataPlanError("source_ref_invalid", f"{label} source 越出 sourceRoot") from exc
  try:
    st = os.stat(resolved)
  except OSError as exc:
    raise MetadataPlanError("source_missing", f"{label} source 文件不存在：{ref}") from exc
  if not stat.S_ISREG(st.st_mode):
    raise MetadataPlanError("source_not_regular", f"{label} source 不是普通文件：{ref}")
  if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
    raise MetadataPlanError("source_not_regular", f"{label} source 不允许重解析点：{ref}")
  return resolved


def _verify_source_bundle(source_root_raw, manifest_path_raw, trusted_sha_raw):
  if not isinstance(trusted_sha_raw, str) or not SHA_RE.fullmatch(trusted_sha_raw):
    raise MetadataPlanError("source_manifest_pin_invalid", "必须提供显式 64 位 trusted source manifest SHA-256 pin")
  if not source_root_raw:
    raise MetadataPlanError("source_root_missing", "必须提供 --source-root")
  root = Path(source_root_raw).resolve()
  if not root.is_dir():
    raise MetadataPlanError("source_root_missing", "sourceRoot 不存在或不是目录")
  manifest_path = Path(manifest_path_raw).resolve()
  try:
    manifest_raw = manifest_path.read_bytes()
  except OSError as exc:
    raise MetadataPlanError("source_manifest_missing", f"无法读取 source manifest：{exc}") from exc
  actual_sha = sha256_bytes(manifest_raw)
  if actual_sha != trusted_sha_raw:
    raise MetadataPlanError("source_manifest_pin_mismatch", "source manifest 原始 SHA 与 trusted pin 不一致")
  try:
    doc = json.loads(manifest_raw.decode("utf-8"))
  except (UnicodeDecodeError, ValueError) as exc:
    raise MetadataPlanError("source_manifest_invalid", f"source manifest JSON 无效：{exc}") from exc
  if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_SOURCE_MANIFEST:
    raise MetadataPlanError("source_manifest_invalid", "source manifest schema 无效")
  source_selection = doc.get("sourceSelection")
  if not isinstance(source_selection, str) or not source_selection.strip():
    raise MetadataPlanError("source_manifest_invalid", "source manifest 缺少授权 sourceSelection")
  files = doc.get("files")
  if not isinstance(files, list) or not files:
    raise MetadataPlanError("source_manifest_invalid", "source manifest files 必须非空")
  entries = {}
  has_protected = False
  has_official = False
  for idx, item in enumerate(files):
    label = f"source manifest[{idx}]"
    if not isinstance(item, dict):
      raise MetadataPlanError("source_manifest_invalid", f"{label} 不是对象")
    ref = item.get("ref")
    kind = item.get("kind")
    digest = item.get("sha256")
    if kind not in ("protected_local_file", "official_document"):
      raise MetadataPlanError("source_manifest_invalid", f"{label} kind 无效")
    if not isinstance(digest, str) or not SHA_RE.fullmatch(digest):
      raise MetadataPlanError("source_manifest_invalid", f"{label} sha256 无效")
    doc_no = item.get("docNo")
    if kind == "official_document":
      if not isinstance(doc_no, str) or not doc_no.strip():
        raise MetadataPlanError("source_manifest_invalid", f"{label} 官方来源缺少 docNo")
      has_official = True
    else:
      if doc_no is not None:
        raise MetadataPlanError("source_manifest_invalid", f"{label} protected source 不应带 docNo")
      has_protected = True
    declared_bytes = item.get("bytes")
    if declared_bytes is not None and (isinstance(declared_bytes, bool) or not isinstance(declared_bytes, int) or declared_bytes < 0):
      raise MetadataPlanError("source_manifest_invalid", f"{label} bytes 无效")
    if ref in entries:
      raise MetadataPlanError("source_manifest_invalid", f"{label} ref 重复：{ref}")
    resolved = _safe_source_file(root, ref, label)
    try:
      raw = resolved.read_bytes()
    except OSError as exc:
      raise MetadataPlanError("source_missing", f"{label} 无法读取 source：{exc}") from exc
    if actual_sha is None or sha256_bytes(raw) != digest:
      raise MetadataPlanError("source_file_sha_mismatch", f"{label} 文件原始 SHA 与 manifest 声明不一致：{ref}")
    if declared_bytes is not None and declared_bytes != len(raw):
      raise MetadataPlanError("source_file_sha_mismatch", f"{label} 文件大小与 manifest 声明不一致：{ref}")
    entry = {"ref": ref, "kind": kind, "sha256": digest, "bytes": len(raw)}
    if kind == "official_document":
      entry["docNo"] = doc_no
    entries[ref] = entry
  if not has_protected or not has_official:
    raise MetadataPlanError("source_manifest_invalid", "source manifest 必须同时包含受保护本地文件与官方文号来源")
  return {"sourceRoot": str(root), "manifestSha256": actual_sha,
          "sourceSelection": source_selection, "entries": entries}


def _verify_row_sources(sources, source_bundle, label: str):
  _validate_sources(sources, label)
  entries = source_bundle["entries"]
  for src in sources:
    entry = entries.get(src.get("ref"))
    if entry is None:
      raise MetadataPlanError("parent_source_not_in_manifest", f"{label} source 未在受保护 source manifest 中：{src.get('ref')}")
    if entry["kind"] != src.get("kind") or entry["sha256"] != src.get("sha256"):
      raise MetadataPlanError("parent_source_mismatch", f"{label} source 与受保护 manifest 不一致：{src.get('ref')}")
    if entry["kind"] == "official_document" and entry.get("docNo") != src.get("docNo"):
      raise MetadataPlanError("parent_source_mismatch", f"{label} 官方文号与 manifest 不一致：{src.get('ref')}")
  return [entries[src["ref"]] for src in sources]


def _validate_parent_entity_struct(pe, year, pre_code, pre_name, post_code, post_name, label):
  if not isinstance(pe, dict) or not isinstance(pe.get("base"), dict) or not isinstance(pe.get("next"), dict):
    raise MetadataPlanError("report_invalid", f"{label} parentEntity 无效")
  for side, code, name in (("base", pre_code, pre_name), ("next", post_code, post_name)):
    item = pe[side]
    mode = item.get("mode")
    if mode not in ("entity_row", "parent_group_proof"):
      raise MetadataPlanError("report_invalid", f"{label} parentEntity.{side}.mode 无效")
    if item.get("code") != code or item.get("name") != name:
      raise MetadataPlanError("parent_entity_mismatch", f"{label} parentEntity.{side} 名码不一致")
    if item.get("year") is not None and item.get("year") != year:
      raise MetadataPlanError("parent_group_cross_year", f"{label} parentEntity.{side} 跨年")
    if mode == "entity_row":
      if not isinstance(item.get("fid"), int) or not isinstance(item.get("featureId"), str) or not item["featureId"]:
        raise MetadataPlanError("report_invalid", f"{label} parentEntity.{side} 实体行无效")
    else:
      if item.get("year") != year:
        raise MetadataPlanError("parent_group_cross_year", f"{label} parentEntity.{side} 父组缺同年证明")
      if not isinstance(item.get("memberCount"), int) or item["memberCount"] < 1:
        raise MetadataPlanError("report_invalid", f"{label} parentEntity.{side} 成员计数无效")
      fids = item.get("memberFids")
      if not isinstance(fids, list) or not fids or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in fids):
        raise MetadataPlanError("report_invalid", f"{label} parentEntity.{side} 成员清单无效")
      if fids != sorted(set(fids)) or len(fids) != item["memberCount"]:
        raise MetadataPlanError("report_invalid", f"{label} parentEntity.{side} 成员计数/排序不一致")


def _catalog_row_props(raw):
  try:
    props = json.loads(raw) if isinstance(raw, str) else raw
  except ValueError:
    return None
  return props if isinstance(props, dict) else None
def _same_year_parent_entity(cat_conn, year, target_level, parent_code, parent_name, label, group_decl=None):
  parent_level = "prefecture" if target_level == "county" else "province"
  matches = []
  for fid, feature_id, raw in cat_conn.execute(
    "SELECT fid, feature_id, properties FROM feature WHERE year=? AND level=?",
    (year, parent_level),
  ):
    props = _catalog_row_props(raw)
    if isinstance(props, dict) and props.get("code") == parent_code:
      matches.append((int(fid), feature_id, props))
  if matches:
    if len(matches) != 1:
      raise MetadataPlanError(
        "parent_entity_mismatch", f"{label} {year}/{target_level} 父实体 {parent_code} 不唯一（{len(matches)}）"
      )
    fid, feature_id, props = matches[0]
    if props.get("name") != parent_name:
      raise MetadataPlanError("parent_entity_mismatch", f"{label} 同年目录父实体 {parent_code} 名称与具名父属不一致")
    return {
      "mode": "entity_row", "parentLevel": parent_level, "year": year,
      "code": parent_code, "name": parent_name, "fid": fid, "featureId": feature_id,
    }
  if not isinstance(group_decl, dict):
    raise MetadataPlanError(
      "parent_entity_missing",
      f"{label} 无独立同年父行且未提供可核同年父组名码/成员清单；拒绝推断",
    )
  allowed = {"year", "code", "name", "memberCount", "memberFids"}
  if set(group_decl) != allowed:
    raise MetadataPlanError("parent_group_invalid", f"{label} parentGroup 字段必须为 {sorted(allowed)}")
  if isinstance(group_decl.get("year"), bool) or not isinstance(group_decl.get("year"), int):
    raise MetadataPlanError("parent_group_invalid", f"{label} parentGroup.year 无效")
  if group_decl["year"] != year:
    raise MetadataPlanError("parent_group_cross_year", f"{label} parentGroup.year 与目标年份不一致")
  if group_decl.get("code") != parent_code:
    raise MetadataPlanError("parent_group_code_mismatch", f"{label} parentGroup.code 与具名父码不一致")
  if group_decl.get("name") != parent_name:
    raise MetadataPlanError("parent_group_name_mismatch", f"{label} parentGroup.name 与具名父名不一致")
  declared_fids = group_decl.get("memberFids")
  if not isinstance(declared_fids, list) or any(
    isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in declared_fids
  ):
    raise MetadataPlanError("parent_group_invalid", f"{label} parentGroup.memberFids 无效")
  if declared_fids != sorted(set(declared_fids)):
    raise MetadataPlanError("parent_group_invalid", f"{label} parentGroup.memberFids 必须有序去重")
  if not isinstance(group_decl.get("memberCount"), int) or group_decl["memberCount"] != len(declared_fids):
    raise MetadataPlanError("parent_group_mismatch", f"{label} parentGroup.memberCount 与清单长度不一致")
  actual_fids = []
  for fid, _feature_id, raw in cat_conn.execute(
    "SELECT fid, feature_id, properties FROM feature WHERE year=? AND level=?",
    (year, target_level),
  ):
    props = _catalog_row_props(raw)
    if not isinstance(props, dict):
      continue
    identity = props.get("identity")
    if isinstance(identity, dict) and identity.get("parentCode") == parent_code:
      actual_fids.append(int(fid))
  actual_fids = sorted(set(actual_fids))
  if not actual_fids:
    raise MetadataPlanError("parent_entity_missing", f"{label} 同年目录无父组实体成员：{parent_code}")
  if actual_fids != declared_fids:
    raise MetadataPlanError("parent_group_mismatch", f"{label} parentGroup 成员清单与同年目录不一致")
  return {
    "mode": "parent_group_proof", "parentLevel": parent_level, "year": year,
    "code": parent_code, "name": parent_name,
    "memberCount": len(actual_fids), "memberFids": actual_fids,
  }


def verify_sidecar_report(sidecar_doc: dict, sidecar_raw: bytes, report_doc: dict, report_raw: bytes,
                         trusted_report_sha: str, package_dir: Path, source_bundle):
  if not isinstance(trusted_report_sha, str) or not SHA_RE.fullmatch(trusted_report_sha):
    raise MetadataPlanError("trusted_report_pin_invalid", "必须提供显式 64 位 trusted report SHA-256 pin")
  actual_report_sha = sha256_bytes(report_raw)
  if actual_report_sha != trusted_report_sha:
    raise MetadataPlanError(
      "trusted_report_sha_mismatch",
      "report 原始 SHA 与 trusted pin 不一致；不可用未受信 report 校验 sidecar",
    )
  if not isinstance(sidecar_doc, dict) or sidecar_doc.get("schema") != SCHEMA_PARENT_LINK:
    raise MetadataPlanError("sidecar_schema", "private parent sidecar schema 无效")
  if not isinstance(report_doc, dict) or report_doc.get("schema") != SCHEMA_REPORT:
    raise MetadataPlanError("report_schema", "report schema 无效")
  mproof = report_doc.get("metadataProof") or {}
  link_pin = mproof.get("privateParentLink") or {}
  sidecar_sha = sha256_bytes(sidecar_raw)
  if link_pin.get("sha256") != sidecar_sha or link_pin.get("bytes") != len(sidecar_raw):
    raise MetadataPlanError(
      "sidecar_raw_sha_mismatch",
      "sidecar 原始字节 SHA/大小与受信 report 的 privateParentLink pin 不一致",
    )
  producer_summary = report_doc.get("producer")
  if not isinstance(producer_summary, dict):
    raise MetadataPlanError("report_invalid", "report 缺少 producer summary")
  bundle = producer_summary.get("version")
  if not isinstance(bundle, dict) or not SHA_RE.fullmatch(str(bundle.get("sha256") or "")):
    raise MetadataPlanError("report_invalid", "report version 无效")
  version_sha = bundle["sha256"]
  version_bytes = (package_dir / bundle["key"]).read_bytes()
  if sha256_bytes(version_bytes) != version_sha:
    raise MetadataPlanError("version_sha_mismatch", "version 文件 SHA 不匹配")
  version = json.loads(version_bytes.decode("utf-8"))
  if version.get("schema") != SCHEMA_VERSION:
    raise MetadataPlanError("version_schema", "version schema 无效")
  if sidecar_doc.get("activeVersion") != version_sha:
    raise MetadataPlanError("sidecar_active_version", "sidecar activeVersion 与 version 不一致")
  if sidecar_doc.get("baseVersion") != version.get("baseVersion"):
    raise MetadataPlanError("sidecar_base_version", "sidecar baseVersion 与 version 不一致")
  if sidecar_doc.get("parentVersion") != version.get("parentVersion"):
    raise MetadataPlanError("sidecar_parent_version", "sidecar parentVersion 与 version 不一致")
  public_contract = sidecar_doc.get("publicContract") or {}
  if public_contract.get("fields") != list(PUBLIC_FIELDS) or public_contract.get("unchanged") is not True:
    raise MetadataPlanError("sidecar_public_contract", "sidecar publicContract 必须保持 8 字段不变")
  if (sidecar_doc.get("geometryProof") or {}).get("sha256") != mproof.get("geometryProofSha256"):
    raise MetadataPlanError("sidecar_proof_pin", "sidecar geometryProof pin 与 report 不一致")
  if sidecar_doc.get("parentImagesSha256") != mproof.get("parentImagesSha256"):
    raise MetadataPlanError("sidecar_parent_pin", "sidecar parentImages pin 与 report 不一致")
  if mproof.get("sourceManifestSha256") != source_bundle["manifestSha256"] \
      or sidecar_doc.get("sourceManifestSha256") != source_bundle["manifestSha256"]:
    raise MetadataPlanError("source_manifest_pin_mismatch", "report/sidecar source manifest pin 不一致")
  if mproof.get("sourceSelection") != source_bundle["sourceSelection"] \
      or sidecar_doc.get("sourceSelection") != source_bundle["sourceSelection"]:
    raise MetadataPlanError("wrong_source_selection", "report/sidecar 授权数据源选择与 source manifest 不一致")
  baseline_root = report_doc.get("baselineRoot")
  if not isinstance(baseline_root, dict) or baseline_root.get("baseVersion") != version.get("baseVersion") \
      or sidecar_doc.get("baseVersion") != version.get("baseVersion"):
    raise MetadataPlanError("wrong_base_version", "report/sidecar/version baseVersion 不一致")
  if sidecar_doc.get("manifestSha256ByScope") != {
    k: v.get("sha256") for k, v in (version.get("scopes") or {}).items()
  }:
    raise MetadataPlanError("sidecar_manifest_pin", "sidecar manifest pins 与 version 不一致")
  named_rows = (mproof.get("parentImages") or {}).get("namedParentImages")
  if not isinstance(named_rows, list) or not named_rows:
    raise MetadataPlanError("report_invalid", "report 缺少 namedParentImages")
  named_by_key = {}
  for item in named_rows:
    if not isinstance(item, dict):
      raise MetadataPlanError("report_invalid", "namedParentImages 项无效")
    key = (item.get("year"), item.get("level"), item.get("featureId"))
    if key in named_by_key:
      raise MetadataPlanError("report_invalid", f"namedParentImages 重复：{key}")
    _verify_row_sources(item.get("sources"), source_bundle, f"{key} named sources")
    pcode, pname = item.get("parentCode") or {}, item.get("parentName") or {}
    _validate_parent_entity_struct(
      item.get("parentEntity"), item.get("year") or 0,
      pcode.get("pre"), pname.get("pre"), pcode.get("post"), pname.get("post"), f"{key} named",
    )
    named_by_key[key] = item
  affected_by_key = {}
  for item in report_doc.get("affected") or []:
    if not isinstance(item, dict):
      raise MetadataPlanError("report_invalid", "affected 项无效")
    key = (item.get("year"), item.get("level"), item.get("featureId"))
    if key in affected_by_key:
      raise MetadataPlanError("report_invalid", f"affected 重复：{key}")
    affected_by_key[key] = item
  manifest_patches = {}
  patch_bytes_by_key = {}
  for scope_key, ref in (version.get("scopes") or {}).items():
    manifest_bytes = (package_dir / ref["key"]).read_bytes()
    if len(manifest_bytes) != ref["bytes"] or sha256_bytes(manifest_bytes) != ref["sha256"]:
      raise MetadataPlanError("manifest_pin", f"{scope_key} manifest pin 不一致")
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    patches_list = manifest.get("patches", [])
    for item in patches_list:
      if item.get("op") not in ("add", "delete", "update"):
        raise MetadataPlanError("patch_op_invalid", f"{scope_key}/{item.get('featureId')} manifest op 非法")
      if item.get("op") == "metadata":
        raise MetadataPlanError("patch_op_metadata_forbidden", "禁止 metadata 公共空 patch")
      manifest_patches[(scope_key, item["featureId"])] = item
      patch_path = package_dir / item["key"]
      pbytes = patch_path.read_bytes()
      if len(pbytes) != item["bytes"] or sha256_bytes(pbytes) != item["sha256"]:
        raise MetadataPlanError("patch_pin", f"{scope_key}/{item['featureId']} patch pin 不一致")
      patch_bytes_by_key[item["key"]] = pbytes
  rows = sidecar_doc.get("rows")
  if not isinstance(rows, list) or not rows:
    raise MetadataPlanError("sidecar_rows", "sidecar rows 无效")
  if len(rows) != len(named_by_key) or len(rows) != len(affected_by_key):
    raise MetadataPlanError("sidecar_row_count", "sidecar 行数与 report named/affected 不一致")
  seen = set()
  gp_scopes = mproof.get("scopes") or {}
  for row in rows:
    if not isinstance(row, dict):
      raise MetadataPlanError("sidecar_row_invalid", "sidecar row 无效")
    key = (row.get("year"), row.get("level"), row.get("featureId"))
    if key in seen:
      raise MetadataPlanError("sidecar_row_duplicate", f"sidecar 重复行：{key}")
    seen.add(key)
    named = named_by_key.get(key)
    if named is None:
      raise MetadataPlanError("sidecar_named_mismatch", f"sidecar 行不在受信 report namedParentImages：{key}")
    for field in (
      "fid", "parentCode", "parentName", "parentFid", "sources", "parentEntity",
      "catalogFeatureId", "catalogGeometryId", "catalogBaseParentCode", "catalogNextParentCode",
    ):
      if row.get(field) != named.get(field):
        raise MetadataPlanError(
          "sidecar_named_mismatch", f"sidecar 行 {key} 字段 {field} 与受信 report 不一致"
        )
    _verify_row_sources(row.get("sources"), source_bundle, f"{key} sidecar sources")
    scope_key = f"{row['year']}/{row['level']}"
    gp_scope = gp_scopes.get(scope_key)
    if not isinstance(gp_scope, dict):
      raise MetadataPlanError("sidecar_geometry_mismatch", f"sidecar 行缺少 geometryProof scope：{scope_key}")
    gp_target = (gp_scope.get("targets") or {}).get(str(row["fid"]))
    if not isinstance(gp_target, dict):
      raise MetadataPlanError("sidecar_geometry_mismatch", f"sidecar 行缺少 geometryProof target：{key}")
    if gp_target.get("featureId") != row["featureId"] \
        or gp_target.get("baseGeomBlobSha256") != row.get("geometryBlobSha256") \
        or gp_target.get("nextGeomBlobSha256") != row.get("geometryBlobSha256"):
      raise MetadataPlanError("sidecar_geometry_mismatch", f"sidecar 行 geometry proof 不一致：{key}")
    item = manifest_patches.get((scope_key, row["featureId"]))
    if item is None:
      raise MetadataPlanError("sidecar_patch_missing", f"sidecar 行无对应 manifest 条目：{key}")
    if item["sha256"] != row.get("patchSha256"):
      raise MetadataPlanError("sidecar_patch_sha", f"sidecar patchSha256 不一致：{key}")
    if row.get("manifestSha256") != (version["scopes"].get(scope_key) or {}).get("sha256"):
      raise MetadataPlanError("sidecar_manifest_row_sha", f"sidecar manifestSha256 不一致：{key}")
    if item.get("op") != "update" or row.get("op") != "update":
      raise MetadataPlanError("sidecar_patch_op", f"pure public update 必须使用合法 update op：{key}")
    patch_doc = json.loads(patch_bytes_by_key[item["key"]].decode("utf-8"))
    if patch_doc.get("schema") != SCHEMA_PATCH or patch_doc.get("featureId") != row["featureId"] \
        or patch_doc.get("year") != row["year"] or patch_doc.get("level") != row["level"] \
        or patch_doc.get("sourceTable") != row.get("sourceTable"):
      raise MetadataPlanError("sidecar_patch_invalid", f"patch 标识不一致：{key}")
    from_obj = patch_doc.get("from")
    to_obj = patch_doc.get("to")
    if not isinstance(from_obj, dict) or not isinstance(to_obj, dict):
      raise MetadataPlanError("sidecar_patch_op", f"patch 必须为真实 update（from/to 非空）：{key}")
    if from_obj.get("featureSha256") == to_obj.get("featureSha256"):
      raise MetadataPlanError("sidecar_patch_empty", f"禁止 from==to 公共空 patch：{key}")
    if from_obj.get("featureSha256") != row.get("public8PreSha256") \
        or to_obj.get("featureSha256") != row.get("public8PostSha256"):
      raise MetadataPlanError("sidecar_patch_sha", f"sidecar 8 字段前后摘要与 patch 不一致：{key}")
    if (patch_doc.get("sourceFid") or {}).get("base") != row.get("fid") \
        or (patch_doc.get("sourceFid") or {}).get("next") != row.get("fid"):
      raise MetadataPlanError("sidecar_patch_fid", f"patch sourceFid 与 sidecar fid 不一致：{key}")
    to_feature = to_obj.get("feature")
    to_props = to_feature.get("properties") if isinstance(to_feature, dict) else None
    if not isinstance(to_props, dict) or set(to_props) != set(PUBLIC_FIELDS):
      raise MetadataPlanError("sidecar_public_contract", f"patch 必须且仅含公开 8 字段：{key}")
    affected = affected_by_key.get(key)
    if affected is None:
      raise MetadataPlanError("sidecar_affected_mismatch", f"sidecar 行不在受信 report affected：{key}")
    if affected.get("oldFeatureSha256") != row["public8PreSha256"] \
        or affected.get("newFeatureSha256") != row["public8PostSha256"] \
        or affected.get("oldFid") != row["fid"] or affected.get("newFid") != row["fid"] \
        or affected.get("oldGeometrySha256") != row["geometryBlobSha256"] \
        or affected.get("newGeometrySha256") != row["geometryBlobSha256"]:
      raise MetadataPlanError("sidecar_affected_mismatch", f"sidecar 行与受信 report affected 不一致：{key}")
  return {
    "ok": True,
    "activeVersion": version_sha,
    "rows": len(rows),
    "trustedReportSha256": trusted_report_sha,
    "sidecarSha256": sidecar_sha,
  }
def run_verify_sidecar(args) -> int:
  report_path = Path(args.report).resolve()
  sidecar_path = Path(args.sidecar).resolve()
  try:
    report_raw = report_path.read_bytes()
    sidecar_raw = sidecar_path.read_bytes()
  except OSError as exc:
    raise MetadataPlanError("read_failed", f"无法读取 report/sidecar：{exc}") from exc
  try:
    report_doc = json.loads(report_raw.decode("utf-8"))
    sidecar_doc = json.loads(sidecar_raw.decode("utf-8"))
  except (UnicodeDecodeError, ValueError) as exc:
    raise MetadataPlanError("invalid_json", f"report/sidecar 不是有效 UTF-8 JSON：{exc}") from exc
  source_bundle = _verify_source_bundle(
    args.source_root, args.source_manifest, args.trusted_source_manifest_sha256
  )
  result = verify_sidecar_report(
    sidecar_doc, sidecar_raw, report_doc, report_raw,
    args.trusted_report_sha256, Path(args.package_dir).resolve(), source_bundle,
  )
  sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
  return 0
