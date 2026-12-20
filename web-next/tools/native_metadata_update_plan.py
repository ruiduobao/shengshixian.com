#!/usr/bin/env python3
"""Isolated pure metadata update entry (candidate; additive only).
Public updates change 8 fields via legal producer ops. Strict recompute layer
geometry + named parent/catalog/same-year entity checks replace neighbour scan;
metadata-only targets are rejected. Private parent evidence is a version-bound
sidecar checked only against an explicit trusted report SHA; 8 fields/APIs
unchanged.
"""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import ExitStack, closing
from pathlib import Path
SCHEMA_REPORT = "ctamap-native-feature-update-plan-v1"
SCHEMA_PROOF = "ctamap.native-metadata-geometry-proof.v1"
SCHEMA_PARENT_IMAGES = "ctamap.native-metadata-parent-images.v1"
SCHEMA_SOURCE_MANIFEST = "ctamap.native-metadata-source-manifest.v1"
SCHEMA_PARENT_LINK = "ctamap.private.parent-link-overlay.v1"
SCHEMA_METADATA_PROOF = "ctamap-native-metadata-update-proof-v1"
PUBLICATION_BINDING_SCHEMA = "ctamap-native-feature-plan-publication-binding-v1"
SCHEMA_PATCH = "ctamap-native-feature-patch-v1"
SCHEMA_MANIFEST = "ctamap-native-feature-update-manifest-v1"
SCHEMA_VERSION = "ctamap-native-feature-updates-v1"
SCHEMA_SUMMARY = "ctamap-native-feature-patch-build-summary-v1"
PUBLIC_FIELDS = (
  "featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind",
)
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
CODE_RE = re.compile(r"^[0-9]{6}$")
LAYER_DIGEST_ALGO = "sha256(canonical-json sorted [[fid,geomBlobSha256]])"
_GUARD_PATH = Path(__file__).resolve().with_name("native_metadata_guard.py")
_g_spec = importlib.util.spec_from_file_location("ctamap_metadata_guard", str(_GUARD_PATH))
_guard = importlib.util.module_from_spec(_g_spec)
_g_spec.loader.exec_module(_guard)
MetadataPlanError = _guard.MetadataPlanError
sha256_bytes = _guard.sha256_bytes
_validate_sources = _guard._validate_sources
_verify_source_bundle = _guard._verify_source_bundle
_verify_row_sources = _guard._verify_row_sources
_same_year_parent_entity = _guard._same_year_parent_entity
def canonical_bytes(value) -> bytes:
  return json.dumps(
    value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
  ).encode("utf-8")
def read_json_strict(path: Path, label: str):
  try:
    raw = path.read_bytes()
  except OSError as exc:
    raise MetadataPlanError("read_failed", f"无法读取 {label}：{exc}") from exc
  try:
    data = json.loads(raw.decode("utf-8"))
  except (UnicodeDecodeError, ValueError) as exc:
    raise MetadataPlanError("invalid_json", f"{label} 不是有效 UTF-8 JSON：{exc}") from exc
  if not isinstance(data, dict):
    raise MetadataPlanError("invalid_json", f"{label} 顶层必须是 JSON 对象")
  return data, raw, sha256_bytes(raw)
def file_sha256(path: Path, label: str) -> str:
  try:
    h = hashlib.sha256()
    with path.open("rb") as stream:
      for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()
  except OSError as exc:
    raise MetadataPlanError("read_failed", f"无法读取 {label}：{exc}") from exc
def load_producer(repo_root: Path):
  producer_path = (repo_root / "tools" / "build_native_feature_patch.py").resolve()
  if not producer_path.is_file():
    raise MetadataPlanError(
      "repo_invalid",
      f"未找到 producer：{producer_path}；请提供 --repo-root 或 CTAMAP_REPO_ROOT",
    )
  server_dir = (repo_root / "server").resolve()
  for entry in (str(server_dir), str(producer_path.parent)):
    if entry not in sys.path:
      sys.path.insert(0, entry)
  spec = importlib.util.spec_from_file_location(
    "ctamap_build_native_feature_patch_metadata_entry", str(producer_path)
  )
  if spec is None or spec.loader is None:
    raise MetadataPlanError("repo_invalid", "无法加载 producer 模块")
  module = importlib.util.module_from_spec(spec)
  try:
    spec.loader.exec_module(module)
  except Exception as exc:  # noqa: BLE001
    raise MetadataPlanError("repo_invalid", f"加载 producer 失败：{exc}") from exc
  return module, producer_path
def _ident(name: str) -> str:
  return '"' + str(name).replace('"', '""') + '"'
def _plain(value):
  if isinstance(value, memoryview):
    value = value.tobytes()
  if isinstance(value, (bytes, bytearray)):
    return bytes(value)
  return value
def _text(value) -> str:
  return "" if value is None else str(value)
def _table_columns(conn, table: str):
  return [row[1] for row in conn.execute(f"PRAGMA table_info({_ident(table)})")]
def _pick_col(columns, candidates):
  for name in candidates:
    if name in columns:
      return name
  return None
def _parent_columns(conn, info: dict, level: str):
  columns = _table_columns(conn, info["table"])
  if level == "county":
    code_col = _pick_col(columns, ("地级码", "code_2"))
    name_col = _pick_col(columns, ("地级", "NAME_2"))
  elif level == "prefecture":
    code_col = _pick_col(columns, ("省级码", "code_1"))
    name_col = _pick_col(columns, ("省级", "NAME_1"))
  else:
    code_col = _pick_col(columns, ("省级码", "code_1"))
    name_col = _pick_col(columns, ("省级", "省", "NAME_1"))
  if not code_col or not name_col:
    raise MetadataPlanError(
      "parent_columns_missing",
      f"{info['table']} 缺少可验证的父属列（需要地级码/地级 或等价列）",
    )
  return code_col, name_col
def _row_parent_values(conn, info: dict, level: str, fid: int):
  code_col, name_col = _parent_columns(conn, info, level)
  row = conn.execute(
    f"SELECT {_ident(code_col)} AS pc, {_ident(name_col)} AS pn "
    f"FROM {_ident(info['table'])} WHERE fid=?",
    (int(fid),),
  ).fetchone()
  if row is None:
    return None
  return _text(row["pc"]), _text(row["pn"])
def _geometry_blob(conn, info: dict, fid: int):
  geom_col = info.get("geom") or "geom"
  if geom_col not in _table_columns(conn, info["table"]):
    raise MetadataPlanError("geometry_column_missing", f"{info['table']} 缺少几何列")
  row = conn.execute(
    f"SELECT {_ident(geom_col)} AS g FROM {_ident(info['table'])} WHERE fid=?",
    (int(fid),),
  ).fetchone()
  if row is None:
    raise MetadataPlanError("row_missing", f"{info['table']} 缺少 fid={fid}")
  blob = _plain(row["g"])
  if blob is None:
    raise MetadataPlanError("geometry_missing", f"{info['table']} fid={fid} 几何为空")
  if not isinstance(blob, bytes) or not blob:
    raise MetadataPlanError("geometry_invalid", f"{info['table']} fid={fid} 几何 blob 无效")
  return blob
def _layer_geometry_digest(conn, info: dict):
  geom_col = info.get("geom") or "geom"
  if geom_col not in _table_columns(conn, info["table"]):
    raise MetadataPlanError("geometry_column_missing", f"{info['table']} 缺少几何列")
  rows = conn.execute(
    f"SELECT fid, {_ident(geom_col)} AS g FROM {_ident(info['table'])} ORDER BY fid"
  ).fetchall()
  pairs = []
  seen = set()
  for row in rows:
    fid = int(row["fid"])
    if fid in seen:
      raise MetadataPlanError("duplicate_fid", f"{info['table']} fid 重复：{fid}")
    seen.add(fid)
    blob = _plain(row["g"])
    if blob is None:
      blob_sha = "NULL"
    else:
      if not isinstance(blob, bytes):
        raise MetadataPlanError("geometry_invalid", f"{info['table']} fid={fid} 几何 blob 无效")
      blob_sha = sha256_bytes(blob)
    pairs.append([fid, blob_sha])
  digest = sha256_bytes(
    json.dumps(pairs, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
  )
  return {"rowCount": len(pairs), "digest": digest, "algorithm": LAYER_DIGEST_ALGO}
def _load_catalog_row(cat_conn, year: int, level: str, feature_id: str, label: str):
  row = cat_conn.execute(
    "SELECT fid, feature_id, geometry_id, properties FROM feature "
    "WHERE year=? AND level=? AND feature_id=?",
    (year, level, feature_id),
  ).fetchone()
  if row is None:
    raise MetadataPlanError("catalog_row_missing", f"{label} 目录缺少 {year}/{level}/{feature_id}")
  props = row["properties"]
  try:
    props = json.loads(props) if isinstance(props, str) else props
  except ValueError as exc:
    raise MetadataPlanError("catalog_props_invalid", f"{label} 目录 properties 无效：{exc}") from exc
  if not isinstance(props, dict):
    raise MetadataPlanError("catalog_props_invalid", f"{label} 目录 properties 不是对象")
  identity = props.get("identity")
  if not isinstance(identity, dict):
    raise MetadataPlanError("catalog_identity_missing", f"{label} 目录缺少 identity 对象")
  if not isinstance(row["geometry_id"], str) or not SHA_RE.fullmatch(row["geometry_id"]):
    raise MetadataPlanError("catalog_geometry_id_invalid", f"{label} 目录 geometry_id 无效")
  if not isinstance(identity.get("parentCode"), str) or not CODE_RE.fullmatch(identity["parentCode"]):
    raise MetadataPlanError("catalog_parent_missing", f"{label} 目录 identity.parentCode 缺失/无效")
  return {
    "fid": int(row["fid"]),
    "feature_id": row["feature_id"],
    "geometry_id": row["geometry_id"],
    "properties": props,
    "identity": identity,
  }
def _resolve_target_sides(producer, target, base_ctx, next_ctx):
  year, level = target["year"], target["level"]
  feature_id = target["featureId"]
  try:
    base_side = producer._resolve_side(
      base_ctx["conn"], base_ctx["cat"], base_ctx["table_info"], year, level,
      feature_id, "base", target["baseFid"], target["fromCode"], target["fromName"],
    )
    next_expected_code = target["toCode"]
    next_expected_name = target["toName"]
    if (next_expected_code is None or next_expected_name is None) and base_side is not None:
      if next_expected_code is None:
        next_expected_code = base_side["raw_code"]
      if next_expected_name is None:
        next_expected_name = base_side["raw_name"]
    next_side = producer._resolve_side(
      next_ctx["conn"], next_ctx["cat"], next_ctx["table_info"], year, level,
      feature_id, "next", target["nextFid"], next_expected_code, next_expected_name,
    )
  except producer.BuildError:
    raise
  except ValueError as exc:
    raise MetadataPlanError("invalid_geometry", f"目标 {feature_id} 几何解析失败：{exc}") from exc
  return base_side, next_side
def _verify_geometry_proof(
  proof, proof_raw, proof_sha, targets_by_scope, scope_ctx, base_paths, next_paths,
):
  if proof.get("schema") != SCHEMA_PROOF:
    raise MetadataPlanError("geometry_proof_schema", "geometry proof schema 无效")
  mode = proof.get("mode")
  if mode != "recompute":
    raise MetadataPlanError("geometry_proof_mode", "geometry proof mode 仅支持 recompute")
  p_scopes = proof.get("scopes")
  if not isinstance(p_scopes, dict) or not p_scopes:
    raise MetadataPlanError("geometry_proof_scopes", "geometry proof scopes 无效")
  if set(p_scopes) != set(targets_by_scope):
    raise MetadataPlanError(
      "geometry_proof_scope_mismatch",
      "geometry proof scopes 必须与 verified-list 目标 scope 完全一致",
    )
  output = {}
  for scope_key in sorted(targets_by_scope):
    year_text, level = scope_key.split("/")
    year = int(year_text)
    entry = p_scopes[scope_key]
    if not isinstance(entry, dict):
      raise MetadataPlanError("geometry_proof_scope_invalid", f"proof scope {scope_key} 无效")
    ctx = scope_ctx[scope_key]
    base_conn, next_conn = ctx["base_conn"], ctx["next_conn"]
    base_info, next_info = ctx["base_info"], ctx["next_info"]
    if entry.get("table") != base_info["table"] or entry.get("table") != next_info["table"]:
      raise MetadataPlanError("geometry_proof_table", f"{scope_key} proof table 与 GPKG 不一致")
    geom_col = base_info.get("geom") or "geom"
    if entry.get("geometryColumn") != geom_col:
      raise MetadataPlanError("geometry_proof_column", f"{scope_key} geometryColumn 不一致")
    if not isinstance(entry.get("rowCount"), int) or entry["rowCount"] < 0:
      raise MetadataPlanError("geometry_proof_rowcount", f"{scope_key} rowCount 无效")
    for side_label, pin_key in (("base", "baseGpkgSha256"), ("next", "nextGpkgSha256")):
      pin = entry.get(pin_key)
      if not isinstance(pin, str) or not SHA_RE.fullmatch(pin):
        raise MetadataPlanError("geometry_proof_gpkg_pin", f"{scope_key} {pin_key} 无效")
      actual = file_sha256(base_paths[scope_key] if side_label == "base" else next_paths[scope_key], f"{scope_key} {side_label} GPKG")
      if actual != pin:
        raise MetadataPlanError("geometry_proof_gpkg_pin", f"{scope_key} {side_label} GPKG SHA 不匹配")
    actual_base_count = int(base_conn.execute(
      f"SELECT COUNT(*) FROM {_ident(base_info['table'])}"
    ).fetchone()[0])
    actual_next_count = int(next_conn.execute(
      f"SELECT COUNT(*) FROM {_ident(next_info['table'])}"
    ).fetchone()[0])
    if actual_base_count != actual_next_count or actual_base_count != entry["rowCount"]:
      raise MetadataPlanError("layer_rowcount_changed", f"{scope_key} 行数前后不一致或与 proof 不符")
    p_targets = entry.get("targets")
    if not isinstance(p_targets, dict) or not p_targets:
      raise MetadataPlanError("geometry_proof_targets", f"{scope_key} proof targets 无效")
    expected_fids = {str(t["resolved"]["base_fid"]) for t in targets_by_scope[scope_key]}
    if set(p_targets) != expected_fids:
      raise MetadataPlanError("geometry_proof_target_set", f"{scope_key} proof targets 与目标 fid 集合不一致")
    target_results = {}
    for target in targets_by_scope[scope_key]:
      fid = target["resolved"]["base_fid"]
      fid_key = str(fid)
      ptarget = p_targets[fid_key]
      if not isinstance(ptarget, dict) or ptarget.get("featureId") != target["featureId"]:
        raise MetadataPlanError("geometry_proof_target_invalid", f"{scope_key} fid={fid} proof 目标无效")
      if ptarget.get("baseFid") != fid or ptarget.get("nextFid") != target["resolved"]["next_fid"]:
        raise MetadataPlanError("geometry_proof_fid", f"{scope_key} fid={fid} base/next fid 不一致")
      base_blob = _geometry_blob(base_conn, base_info, fid)
      next_blob = _geometry_blob(next_conn, next_info, target["resolved"]["next_fid"])
      base_sha, next_sha = sha256_bytes(base_blob), sha256_bytes(next_blob)
      if base_blob != next_blob or base_sha != next_sha:
        raise MetadataPlanError(
          "target_geometry_changed",
          f"{scope_key} fid={fid} 几何 blob 前后不一致；纯属性入口拒绝几何变化",
        )
      if ptarget.get("baseGeomBlobSha256") != base_sha or ptarget.get("nextGeomBlobSha256") != next_sha:
        raise MetadataPlanError("geometry_proof_target_sha", f"{scope_key} fid={fid} 几何摘要与 proof 不符")
      target_results[fid_key] = {
        "featureId": target["featureId"],
        "baseFid": fid,
        "nextFid": target["resolved"]["next_fid"],
        "baseGeomBlobSha256": base_sha,
        "nextGeomBlobSha256": next_sha,
      }
    layer = entry.get("layerGeometryDigest")
    if not isinstance(layer, dict):
      raise MetadataPlanError("geometry_proof_layer", f"{scope_key} layerGeometryDigest 缺失")
    if not isinstance(layer.get("base"), str) or not SHA_RE.fullmatch(layer["base"]) \
        or not isinstance(layer.get("next"), str) or not SHA_RE.fullmatch(layer["next"]):
      raise MetadataPlanError("geometry_proof_layer", f"{scope_key} layerGeometryDigest 无效")
    actual_base = _layer_geometry_digest(base_conn, base_info)
    actual_next = _layer_geometry_digest(next_conn, next_info)
    if actual_base["rowCount"] != entry["rowCount"] or actual_next["rowCount"] != entry["rowCount"]:
      raise MetadataPlanError("layer_rowcount_changed", f"{scope_key} 完整几何扫描行数不一致")
    if actual_base["digest"] != actual_next["digest"]:
      raise MetadataPlanError(
        "layer_geometry_changed",
        f"{scope_key} 同年图层几何摘要前后不一致；拒绝跳过邻面扫描",
      )
    if layer["base"] != actual_base["digest"] or layer["next"] != actual_next["digest"]:
      raise MetadataPlanError("geometry_proof_layer", f"{scope_key} layerGeometryDigest 与实测不符")
    output[scope_key] = {
      "table": base_info["table"],
      "geometryColumn": geom_col,
      "rowCount": entry["rowCount"],
      "baseGpkgSha256": entry["baseGpkgSha256"],
      "nextGpkgSha256": entry["nextGpkgSha256"],
      "layerGeometryDigest": {"base": layer["base"], "next": layer["next"], "algorithm": LAYER_DIGEST_ALGO},
      "targets": target_results,
      "mode": mode,
    }
  return output, proof_sha
def _load_parent_images(path: Path):
  doc, raw, digest = read_json_strict(path, "parent images")
  if doc.get("schema") != SCHEMA_PARENT_IMAGES:
    raise MetadataPlanError("parent_images_schema", "parent images schema 无效")
  rows = doc.get("rows")
  if not isinstance(rows, list) or not rows:
    raise MetadataPlanError("parent_images_rows", "parent images rows 必须是非空数组")
  by_key = {}
  for idx, row in enumerate(rows):
    if not isinstance(row, dict):
      raise MetadataPlanError("parent_images_row_invalid", f"parent images 第 {idx} 行不是对象")
    year = row.get("year")
    level = row.get("level")
    feature_id = row.get("featureId")
    fid = row.get("fid")
    if not isinstance(year, int) or not isinstance(level, str) or not isinstance(feature_id, str) \
        or not isinstance(fid, int):
      raise MetadataPlanError("parent_images_row_invalid", f"parent images 第 {idx} 行身份字段无效")
    key = (year, level, feature_id)
    if key in by_key:
      raise MetadataPlanError("parent_images_duplicate", f"parent images 重复目标：{key}")
    for field in ("parentCode", "parentName"):
      image = row.get(field)
      if not isinstance(image, dict) or not isinstance(image.get("pre"), str) \
          or not isinstance(image.get("post"), str):
        raise MetadataPlanError("parent_images_row_invalid", f"{key} {field} 必须含 pre/post 字符串")
    if not CODE_RE.fullmatch(row["parentCode"]["pre"]) or not CODE_RE.fullmatch(row["parentCode"]["post"]):
      raise MetadataPlanError("parent_code_invalid", f"{key} parentCode 必须是 6 位码")
    if not row["parentName"]["pre"] or not row["parentName"]["post"]:
      raise MetadataPlanError("parent_name_invalid", f"{key} parentName 不能为空")
    catalog = row.get("catalog")
    if not isinstance(catalog, dict):
      raise MetadataPlanError("catalog_identity_invalid", f"{key} 缺少 catalog 身份对象")
    if catalog.get("featureId") != feature_id:
      raise MetadataPlanError("catalog_identity_invalid", f"{key} catalog.featureId 不一致")
    if not isinstance(catalog.get("geometryId"), str) or not SHA_RE.fullmatch(catalog["geometryId"]):
      raise MetadataPlanError("catalog_identity_invalid", f"{key} catalog.geometryId 无效")
    sources = row.get("sources")
    _validate_sources(sources, str(key))
    parent_group = row.get("parentGroup")
    if parent_group is not None:
      if not isinstance(parent_group, dict) or not set(parent_group).issubset({"base", "next"}) \
          or any(not isinstance(v, dict) for v in parent_group.values()):
        raise MetadataPlanError("parent_group_invalid", f"{key} parentGroup 无效")
    parent_fid = row.get("parentFid")
    if parent_fid is not None:
      if not isinstance(parent_fid, dict) or set(parent_fid) != {"pre", "post"}:
        raise MetadataPlanError("parent_images_row_invalid", f"{key} parentFid 无效")
      for value in (parent_fid["pre"], parent_fid["post"]):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
          raise MetadataPlanError("parent_images_row_invalid", f"{key} parentFid 值无效")
    by_key[key] = row
  return by_key, raw, digest
def _verify_parent_row(
  producer, row_meta, target, base_conn, next_conn, base_info, next_info,
  base_cat, next_cat, base_cat_path, next_cat_path,
):
  year, level, feature_id = target["year"], target["level"], target["featureId"]
  key = (year, level, feature_id)
  if row_meta.get("sourceTable") != f"T{year}_{level}":
    raise MetadataPlanError("parent_source_table", f"{key} sourceTable 不一致")
  if row_meta["fid"] != target["resolved"]["base_fid"]:
    raise MetadataPlanError("parent_fid_mismatch", f"{key} metadata fid 与 base fid 不一致")
  if target["resolved"]["base_fid"] != target["resolved"]["next_fid"]:
    raise MetadataPlanError("fid_changed_not_supported", f"{key} 纯属性入口要求 base/next fid 相同")
  base_parent = _row_parent_values(base_conn, base_info, level, target["resolved"]["base_fid"])
  next_parent = _row_parent_values(next_conn, next_info, level, target["resolved"]["next_fid"])
  if base_parent is None or next_parent is None:
    raise MetadataPlanError("parent_row_missing", f"{key} GPKG 父属行缺失")
  if base_parent != (row_meta["parentCode"]["pre"], row_meta["parentName"]["pre"]):
    raise MetadataPlanError("parent_image_mismatch", f"{key} base 父属前像与 GPKG 不一致")
  if next_parent != (row_meta["parentCode"]["post"], row_meta["parentName"]["post"]):
    raise MetadataPlanError("parent_image_mismatch", f"{key} next 父属后像与 GPKG 不一致")
  geom_base_sha = target["resolved"]["base_geom_sha256"]
  geom_next_sha = target["resolved"]["next_geom_sha256"]
  if row_meta["catalog"]["geometryId"] != geom_base_sha or row_meta["catalog"]["geometryId"] != geom_next_sha:
    raise MetadataPlanError("catalog_geometry_mismatch", f"{key} catalog.geometryId 与几何 blob SHA 不一致")
  base_row = _load_catalog_row(base_cat, year, level, feature_id, f"{key} base")
  next_row = _load_catalog_row(next_cat, year, level, feature_id, f"{key} next")
  for label, cat_row in (("base", base_row), ("next", next_row)):
    if cat_row["fid"] != target["resolved"]["base_fid"]:
      raise MetadataPlanError("catalog_fid_mismatch", f"{key} {label} catalog fid 不一致")
    if cat_row["feature_id"] != feature_id:
      raise MetadataPlanError("catalog_feature_id_mismatch", f"{key} {label} catalog feature_id 不一致")
    if cat_row["geometry_id"] != row_meta["catalog"]["geometryId"]:
      raise MetadataPlanError("catalog_geometry_mismatch", f"{key} {label} catalog geometry_id 不一致")
  if base_row["geometry_id"] != next_row["geometry_id"]:
    raise MetadataPlanError("catalog_geometry_mismatch", f"{key} catalog geometry_id 前后变化")
  if base_row["identity"]["parentCode"] != row_meta["parentCode"]["pre"]:
    raise MetadataPlanError("catalog_parent_mismatch", f"{key} base catalog parentCode 不一致")
  if next_row["identity"]["parentCode"] != row_meta["parentCode"]["post"]:
    raise MetadataPlanError("catalog_parent_mismatch", f"{key} next catalog parentCode 不一致")
  pg = row_meta.get("parentGroup") if isinstance(row_meta.get("parentGroup"), dict) else {}
  parent_entity = {
    "base": _same_year_parent_entity(
      base_cat, year, level, row_meta["parentCode"]["pre"], row_meta["parentName"]["pre"], f"{key} base",
      pg.get("base"),
    ),
    "next": _same_year_parent_entity(
      next_cat, year, level, row_meta["parentCode"]["post"], row_meta["parentName"]["post"], f"{key} next",
      pg.get("next"),
    ),
  }
  for label, cat_row, props_side in (
    ("base", base_row, target["base_side"]),
    ("next", next_row, target["next_side"]),
  ):
    cat_props = cat_row["properties"]
    if cat_props.get("code") != props_side["feature"]["properties"].get("code") \
        or cat_props.get("name") != props_side["feature"]["properties"].get("name"):
      raise MetadataPlanError("catalog_public_mismatch", f"{key} {label} catalog code/name 与 GPKG 不一致")
  return {
    "parentCode": row_meta["parentCode"],
    "parentName": row_meta["parentName"],
    "parentFid": row_meta.get("parentFid"),
    "sources": row_meta["sources"],
    "parentEntity": parent_entity,
    "catalogFeatureId": row_meta["catalog"]["featureId"],
    "catalogGeometryId": row_meta["catalog"]["geometryId"],
    "catalogBaseFid": base_row["fid"],
    "catalogNextFid": next_row["fid"],
    "catalogBaseParentCode": base_row["identity"]["parentCode"],
    "catalogNextParentCode": next_row["identity"]["parentCode"],
  }
def _build_parser():
  parser = argparse.ArgumentParser(description="Pure identity/metadata native update entry (candidate).")
  sub = parser.add_subparsers(dest="command", required=True)
  def add_common(p):
    p.add_argument("--verified-list", required=True)
    p.add_argument("--catalog", required=True)
    p.add_argument("--next-catalog")
    p.add_argument("--base-dir")
    p.add_argument("--next-dir")
    p.add_argument("--base-gpkg")
    p.add_argument("--next-gpkg")
    p.add_argument("--base-version", required=True)
    p.add_argument("--base-root-index-sha256", required=True)
    p.add_argument("--base-manifest-sha256", required=True)
    p.add_argument("--parent-version-file")
    p.add_argument("--parent-package-root")
    p.add_argument("--parent-version-sha")
    p.add_argument("--review-receipt")
    p.add_argument("--fixture", action="store_true")
    p.add_argument("--summary-out")
    p.add_argument("--repo-root", default=None)
  plan = sub.add_parser("plan", help="verify strict pure-metadata proof and build one immutable version")
  add_common(plan)
  plan.add_argument("--out", required=True)
  plan.add_argument("--geometry-proof", required=True)
  plan.add_argument("--parent-images", required=True)
  plan.add_argument("--source-root", required=True,
            help="protected local sourceRoot containing normal evidence files")
  plan.add_argument("--source-manifest", required=True)
  plan.add_argument("--trusted-source-manifest-sha256", required=True)
  plan.add_argument("--sidecar-out", required=True)
  plan.add_argument("--report-out", required=True)
  verify = sub.add_parser("verify-sidecar", help="local private read-only sidecar validation")
  verify.add_argument("--sidecar", required=True)
  verify.add_argument("--report", required=True)
  verify.add_argument("--trusted-report-sha256", required=True,
            help="explicit independent/operator trusted pin of report raw JSON SHA-256")
  verify.add_argument("--source-root", required=True)
  verify.add_argument("--source-manifest", required=True)
  verify.add_argument("--trusted-source-manifest-sha256", required=True)
  verify.add_argument("--package-dir", required=True)
  return parser
def _resolve_repo_root(raw) -> Path:
  if raw:
    return Path(raw).resolve()
  env = os.environ.get("CTAMAP_REPO_ROOT")
  if env:
    return Path(env).resolve()
  return Path(__file__).resolve().parents[1]
def run_plan(args) -> int:
  producer, producer_path = load_producer(_resolve_repo_root(args.repo_root))
  targets, list_fixture, warnings = producer.load_targets(Path(args.verified_list).resolve())
  fixture_mode = bool(args.fixture or list_fixture)
  base_version = producer._require_sha(args.base_version, "--base-version")
  base_triple = {
    "baseVersion": base_version,
    "rootIndexSha256": producer._require_sha(args.base_root_index_sha256, "--base-root-index-sha256"),
    "manifestSha256": producer._require_sha(args.base_manifest_sha256, "--base-manifest-sha256"),
  }
  receipt_entries, _receipt_sha = producer.load_review_receipt(
    Path(args.review_receipt).resolve() if args.review_receipt else None, fixture_mode
  )
  parent = None
  if args.parent_version_file:
    parent = producer._load_parent_version(
      Path(args.parent_version_file).resolve(),
      Path(args.parent_package_root).resolve() if args.parent_package_root else None,
      base_triple,
      args.parent_version_sha,
    )
  parent_sha = parent["sha"] if parent else None
  parent_scopes = parent["scopes"] if parent else {}
  parent_patches = parent["patches_by_scope"] if parent else {}
  if args.base_gpkg or args.next_gpkg:
    if len({t["year"] for t in targets}) != 1:
      raise MetadataPlanError("args_invalid", "使用 --base-gpkg/--next-gpkg 时目标只能属于同一年")
  proof_path = Path(args.geometry_proof).resolve()
  proof, proof_raw, proof_sha = read_json_strict(proof_path, "geometry proof")
  parent_images_path = Path(args.parent_images).resolve()
  parent_images, parent_images_raw, parent_images_sha = _load_parent_images(parent_images_path)
  source_bundle = _verify_source_bundle(
    args.source_root, args.source_manifest, args.trusted_source_manifest_sha256
  )
  for source_key, source_row in parent_images.items():
    _verify_row_sources(source_row["sources"], source_bundle, str(source_key))
  targets_by_scope = {}
  for target in targets:
    scope_key = f"{target['year']}/{target['level']}"
    targets_by_scope.setdefault(scope_key, []).append(target)
  parent_keys = {(t["year"], t["level"], t["featureId"]) for t in targets}
  if set(parent_images) != parent_keys:
    raise MetadataPlanError(
      "parent_images_scope_mismatch",
      "parent images 行集合必须与 verified-list 目标完全一致",
    )
  base_catalog_path = Path(args.catalog).resolve()
  next_catalog_path = Path(args.next_catalog).resolve() if args.next_catalog else base_catalog_path
  for label, path in (("base catalog", base_catalog_path), ("next catalog", next_catalog_path)):
    if not path.is_file():
      raise MetadataPlanError("catalog_missing", f"{label} 不存在：{path}")
  scope_ctx = {}
  base_paths = {}
  next_paths = {}
  results = []
  with ExitStack() as stack:
    catalogs = {}
    def get_catalog(path):
      if path not in catalogs:
        catalogs[path] = stack.enter_context(closing(producer.nf._connect_ro(path)))
      return catalogs[path]
    base_cat = get_catalog(base_catalog_path)
    next_cat = get_catalog(next_catalog_path)
    conns = {}
    def get_conn(path):
      if path not in conns:
        conns[path] = stack.enter_context(closing(producer.nf._connect_ro(path)))
      return conns[path]
    for scope_key, scope_targets in targets_by_scope.items():
      year_text, level = scope_key.split("/")
      year = int(year_text)
      base_path, next_path = producer._resolve_gpkg_paths(args, year)
      base_paths[scope_key] = base_path
      next_paths[scope_key] = next_path
      base_conn, next_conn = get_conn(base_path), get_conn(next_path)
      base_info = producer._new_info(producer.nf._column_info(base_conn, year, level))
      next_info = producer._new_info(producer.nf._column_info(next_conn, year, level))
      if base_info["table"] != next_info["table"] or base_info["table"] != f"T{year}_{level}":
        raise MetadataPlanError("source_table_mismatch", f"{scope_key} GPKG 图层名不一致")
      scope_ctx[scope_key] = {
        "year": year,
        "level": level,
        "base_conn": base_conn,
        "next_conn": next_conn,
        "base_info": base_info,
        "next_info": next_info,
      }
      base_ctx = {"conn": base_conn, "cat": base_cat, "table_info": base_info}
      next_ctx = {"conn": next_conn, "cat": next_cat, "table_info": next_info}
      for target in scope_targets:
        base_side, next_side = _resolve_target_sides(producer, target, base_ctx, next_ctx)
        if base_side is None or next_side is None:
          raise MetadataPlanError(
            "add_delete_not_supported",
            f"纯属性入口仅支持 update/metadata，拒绝新增/消失目标：{target['featureId']}",
          )
        producer._validate_feature(base_side["feature"])
        producer._validate_feature(next_side["feature"])
        base_sha = producer.feature_sha256(base_side["feature"])
        next_sha = producer.feature_sha256(next_side["feature"])
        if base_sha == next_sha:
          raise MetadataPlanError(
            "no_public_change",
            f"目标 {target['featureId']} 公共 8 字段未变化；本入口不创建 from==to 公共空 patch，"
            "私有父属/研究字段变化请走本地受版本 pin 证据",
          )
        base_fid, next_fid = int(base_side["fid"]), int(next_side["fid"])
        if base_fid != next_fid:
          raise MetadataPlanError(
            "fid_changed_not_supported",
            f"纯属性入口要求 base/next fid 相同：{target['featureId']} ({base_fid}!={next_fid})",
          )
        base_blob = _geometry_blob(base_conn, base_info, base_fid)
        next_blob = _geometry_blob(next_conn, next_info, next_fid)
        if base_blob != next_blob:
          raise MetadataPlanError(
            "target_geometry_changed",
            f"目标 {target['featureId']} 几何 blob 前后不一致",
          )
        target["resolved"] = {
          "base_fid": base_fid,
          "next_fid": next_fid,
          "base_feature_sha256": base_sha,
          "next_feature_sha256": next_sha,
          "base_geom_sha256": sha256_bytes(base_blob),
          "next_geom_sha256": sha256_bytes(next_blob),
        }
        target["base_side"] = base_side
        target["next_side"] = next_side
        target["base_ctx"] = base_ctx
        target["next_ctx"] = next_ctx
    geometry_proof_summary, _ = _verify_geometry_proof(
      proof, proof_raw, proof_sha, targets_by_scope, scope_ctx,
      base_paths, next_paths,
    )
    for target in targets:
      key = (target["year"], target["level"], target["featureId"])
      row_meta = parent_images[key]
      parent_proof = _verify_parent_row(
        producer, row_meta, target,
        scope_ctx[f"{target['year']}/{target['level']}"]["base_conn"],
        scope_ctx[f"{target['year']}/{target['level']}"]["next_conn"],
        scope_ctx[f"{target['year']}/{target['level']}"]["base_info"],
        scope_ctx[f"{target['year']}/{target['level']}"]["next_info"],
        base_cat, next_cat, base_catalog_path, next_catalog_path,
      )
      result = producer._build_patch_for_target(
        target, target["base_ctx"], target["next_ctx"], fixture_mode, warnings
      )
      if fixture_mode:
        review = {"fixture": True}
      else:
        entry = receipt_entries.get(key) if receipt_entries else None
        review = producer._verify_review_entry(entry, result) if entry else None
      result["review"] = review
      result["metadata_proof"] = parent_proof
      result["geometry_proof"] = geometry_proof_summary[f"{target['year']}/{target['level']}"]["targets"][str(target["resolved"]["base_fid"])]
      results.append(result)
  grouped = {}
  for result in results:
    grouped.setdefault(result["scope"], []).append(result)
  manifest_objects = {}
  patch_objects = {}
  generated_patch_bytes = {}
  reused_keys = set()
  new_scopes = {scope_key: dict(ref) for scope_key, ref in parent_scopes.items()}
  results_by_patch_key = {result["patchKey"]: result for result in results}
  for scope, scope_results in grouped.items():
    year, level = scope
    scope_key = f"{year}/{level}"
    merged = dict(parent_patches[scope_key]) if parent and scope_key in parent_patches else {}
    for result in scope_results:
      existing = merged.get(result["featureId"])
      if existing is not None:
        parent_pdata = parent["patch_data_by_scope"][scope_key].get(result["featureId"])
        if parent_pdata is None:
          raise MetadataPlanError("parent_manifest_invalid", "父版本 manifest 缺少对应 patch 对象")
        parent_to = parent_pdata.get("to")
        active_feature_sha = None if parent_to is None else parent_to.get("featureSha256")
        if result["baseFeatureSha256"] != active_feature_sha:
          raise MetadataPlanError(
            "active_identity_base_mismatch",
            "该 identity 已有激活最新项，本批必须基于当前最新 featureSha",
          )
        cumulative_patch, cumulative_bytes = producer._cumulative_patch(
          parent_pdata, result, year, level
        )
        cumulative_key = (
          f"native-features/patches/{year}/{level}/"
          f"{producer.sha256_hex(cumulative_bytes)}.json"
        )
        generated_patch_bytes[cumulative_key] = cumulative_bytes
        item = producer._build_manifest_item_from_patch(
          cumulative_patch, cumulative_bytes, result["review"]
        )
      else:
        item = producer._build_manifest_item(result, result["review"])
      merged[result["featureId"]] = item
    patches_list = [merged[feature_id] for feature_id in sorted(merged)]
    producer._check_source_fid_identity_claims(
      patches_list, f"清单 {scope_key}", "sourceFid_identity_conflict"
    )
    manifest = {
      "schema": SCHEMA_MANIFEST,
      "year": year,
      "level": level,
      "base": base_triple,
      "patches": patches_list,
    }
    manifest_bytes = producer.canonical_bytes(manifest)
    manifest_sha = producer.sha256_hex(manifest_bytes)
    manifest_key = f"native-features/updates/manifests/{year}/{level}/{manifest_sha}.json"
    parent_manifest = parent["manifests"].get(scope_key) if parent else None
    parent_ref = parent_scopes.get(scope_key) if parent else None
    if (
      parent_manifest is not None
      and parent_ref is not None
      and producer.canonical_bytes(parent_manifest) == manifest_bytes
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
      generated = results_by_patch_key.get(patch_key)
      generated_bytes = (
        generated["patchBytes"] if generated is not None
        else generated_patch_bytes.get(patch_key)
      )
      if generated_bytes is not None:
        patch_objects[patch_key] = generated_bytes
      if parent and (parent["root"] / patch_key).is_file():
        pbytes = (parent["root"] / patch_key).read_bytes()
        if len(pbytes) == item["bytes"] and producer.sha256_hex(pbytes) == item["sha256"]:
          reused_keys.add(patch_key)
          patch_objects.pop(patch_key, None)
        elif generated_bytes is None:
          raise MetadataPlanError("parent_patch_missing", f"父版本引用 patch 对象不可复用：{patch_key}")
      elif generated_bytes is None:
        raise MetadataPlanError("parent_patch_missing", f"缺失被引用的 patch 对象：{patch_key}")
  version_scopes = {
    key: new_scopes[key] for key in sorted(new_scopes, key=lambda k: producer._parse_scope_key(k))
  }
  if parent is not None and version_scopes == parent_scopes:
    raise MetadataPlanError("empty_update", "本次目标相对父版本无任何变化，拒绝产生空更新")
  if not version_scopes:
    raise MetadataPlanError("empty_batch", "没有任何 scope 可发布")
  version = {
    "schema": SCHEMA_VERSION,
    "baseVersion": base_version,
    "parentVersion": parent_sha,
    "scopes": version_scopes,
  }
  version_bytes = producer.canonical_bytes(version)
  version_sha = producer.sha256_hex(version_bytes)
  version_key = f"native-features/updates/versions/{version_sha}.json"
  objects = {}
  scopes_manifests = {}
  for scope_key, ref in version_scopes.items():
    key = ref["key"]
    if key in manifest_objects:
      data = manifest_objects[key]
      objects[key] = {
        "kind": "manifest", "data": data, "bytes": len(data),
        "sha256": producer.sha256_hex(data), "reused": False,
      }
      manifest = json.loads(data.decode("utf-8"))
    else:
      if (
        parent is None
        or scope_key not in parent["manifests"]
        or parent_scopes.get(scope_key, {}).get("key") != key
      ):
        raise MetadataPlanError("internal_error", f"无法解析父版本 manifest 引用：{key}")
      manifest = parent["manifests"][scope_key]
      objects[key] = {
        "kind": "manifest", "data": None, "bytes": ref["bytes"],
        "sha256": ref["sha256"], "reused": True,
      }
    scopes_manifests[scope_key] = manifest
    for item in manifest.get("patches", []):
      pkey = item["key"]
      if pkey in patch_objects:
        pdata = patch_objects[pkey]
        objects[pkey] = {
          "kind": "patch", "data": pdata, "bytes": len(pdata),
          "sha256": producer.sha256_hex(pdata), "reused": False,
        }
      else:
        objects[pkey] = {
          "kind": "patch", "data": None, "bytes": item["bytes"],
          "sha256": item["sha256"], "reused": True,
        }
  objects[version_key] = {
    "kind": "version", "data": version_bytes, "bytes": len(version_bytes),
    "sha256": version_sha, "reused": False,
  }
  if parent is not None:
    for key, meta in objects.items():
      if not meta["reused"]:
        continue
      path = parent["root"] / key
      if not path.is_file():
        raise MetadataPlanError("parent_object_missing", f"父版本对象不存在：{key}")
      raw = path.read_bytes()
      if len(raw) != meta["bytes"] or producer.sha256_hex(raw) != meta["sha256"]:
        raise MetadataPlanError("parent_object_pin_mismatch", f"父版本对象 pin 不匹配：{key}")
  out_root = Path(args.out).resolve()
  if out_root.exists() and (not out_root.is_dir() or any(out_root.iterdir())):
    raise MetadataPlanError("output_not_empty", f"输出目录非空，拒绝覆盖：{out_root}")
  sidecar_path = Path(args.sidecar_out).resolve()
  if sidecar_path.exists() or sidecar_path.is_symlink():
    raise MetadataPlanError("sidecar_exists", f"sidecar 已存在：{sidecar_path}")
  report_path = Path(args.report_out).resolve()
  if report_path.exists() or report_path.is_symlink():
    raise MetadataPlanError("report_exists", f"report 已存在：{report_path}")
  summary_path = Path(args.summary_out).resolve() if args.summary_out else None
  if summary_path is not None and (summary_path.exists() or summary_path.is_symlink()):
    raise MetadataPlanError("summary_exists", f"summary 已存在：{summary_path}")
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
    "rollback": {"toParentVersion": parent_sha, "toBaseVersion": base_version},
    "warnings": warnings,
  }
  summary_bytes = producer.canonical_bytes(summary)
  patch_by_feature = {}
  for scope_key, manifest in scopes_manifests.items():
    for item in manifest.get("patches", []):
      patch_by_feature[(scope_key, item["featureId"])] = item
  sidecar_rows = []
  for result in sorted(results, key=lambda r: (r["scope"][0], r["scope"][1], r["featureId"])):
    year, level = result["scope"]
    scope_key = f"{year}/{level}"
    meta = result["metadata_proof"]
    gp = result["geometry_proof"]
    item = patch_by_feature[(scope_key, result["featureId"])]
    sidecar_rows.append({
      "year": year,
      "level": level,
      "featureId": result["featureId"],
      "fid": result["patch"]["sourceFid"]["base"],
      "sourceTable": result["sourceTable"],
      "op": result["op"],
      "public8Changed": result["baseFeatureSha256"] != result["nextFeatureSha256"],
      "public8PreSha256": result["baseFeatureSha256"],
      "public8PostSha256": result["nextFeatureSha256"],
      "geometryBlobSha256": gp["baseGeomBlobSha256"],
      "patchSha256": item["sha256"],
      "manifestSha256": version_scopes[scope_key]["sha256"],
      "parentCode": meta["parentCode"],
      "parentName": meta["parentName"],
      "parentFid": meta["parentFid"],
      "sources": meta["sources"],
      "parentEntity": meta["parentEntity"],
      "catalogFeatureId": meta["catalogFeatureId"],
      "catalogGeometryId": meta["catalogGeometryId"],
      "catalogBaseParentCode": meta["catalogBaseParentCode"],
      "catalogNextParentCode": meta["catalogNextParentCode"],
    })
  sidecar = {
    "schema": SCHEMA_PARENT_LINK,
    "baseVersion": base_version,
    "activeVersion": version_sha,
    "parentVersion": parent_sha,
    "publicContract": {
      "fields": list(PUBLIC_FIELDS),
      "unchanged": True,
      "note": "Parent/identity metadata is private version-bound evidence; public feature/search payload stays 8 fields.",
    },
    "geometryProof": {
      "schema": SCHEMA_PROOF,
      "sha256": proof_sha,
      "mode": proof.get("mode"),
    },
    "parentImagesSha256": parent_images_sha,
    "sourceManifestSha256": source_bundle["manifestSha256"],
    "sourceSelection": source_bundle["sourceSelection"],
    "manifestSha256ByScope": {
      scope_key: ref["sha256"] for scope_key, ref in version_scopes.items()
    },
    "rows": sidecar_rows,
  }
  sidecar_bytes = producer.canonical_bytes(sidecar) + b"\n"
  sidecar_sha = producer.sha256_hex(sidecar_bytes)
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
      directory.mkdir(exist_ok=True)
      created_dirs.append(directory)
  try:
    ensure_dir(out_root)
    for key in sorted(objects):
      meta = objects[key]
      if meta["reused"]:
        continue
      target_path = out_root / key
      if target_path.exists() or target_path.is_symlink():
        raise MetadataPlanError("output_exists", f"输出对象已存在：{key}")
      ensure_dir(target_path.parent)
      stream = target_path.open("xb")
      created_files.append(target_path)
      with stream:
        stream.write(meta["data"])
        stream.flush()
        os.fsync(stream.fileno())
    ensure_dir(sidecar_path.parent)
    if sidecar_path.exists():
      raise MetadataPlanError("sidecar_exists", "sidecar 出现并发文件冲突")
    sidecar_path.write_bytes(sidecar_bytes)
    created_files.append(sidecar_path)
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
  scope_keys_sorted = sorted(version_scopes, key=lambda k: producer._parse_scope_key(k))
  affected = []
  for result in sorted(results, key=lambda r: (r["scope"][0], r["scope"][1], r["featureId"])):
    year, level = result["scope"]
    affected.append({
      "featureId": result["featureId"],
      "year": year,
      "level": level,
      "op": result["op"],
      "oldFid": result["patch"]["sourceFid"]["base"],
      "newFid": result["patch"]["sourceFid"]["next"],
      "oldFeatureSha256": result["baseFeatureSha256"],
      "newFeatureSha256": result["nextFeatureSha256"],
      "oldGeometrySha256": result["geometry_proof"]["baseGeomBlobSha256"],
      "newGeometrySha256": result["geometry_proof"]["nextGeomBlobSha256"],
      "provinceCode": result["patch"]["to"]["provinceCode"],
    })
  code_version = {
    "schema": "ctamap-native-feature-plan-code-version-v1",
    "producer": {"path": str(producer_path), "sha256": file_sha256(producer_path, "producer")},
    "validator": {"path": str(Path(__file__).resolve()), "sha256": file_sha256(Path(__file__).resolve(), "entry")},
    "nativeFeatures": {
      "path": str((_resolve_repo_root(args.repo_root) / "server" / "native_features.py").resolve()),
      "sha256": file_sha256((_resolve_repo_root(args.repo_root) / "server" / "native_features.py").resolve(), "native_features"),
    },
    "shapely": {"version": None},
    "metadataEntry": {
      "schema": SCHEMA_METADATA_PROOF,
      "geometryProofSha256": proof_sha,
      "parentImagesSha256": parent_images_sha,
      "sidecarSha256": sidecar_sha,
    },
  }
  baseline_root = {
    "baseVersion": base_version,
    "rootIndexSha256": base_triple["rootIndexSha256"],
    "manifestSha256": base_triple["manifestSha256"],
    "parentVersion": parent_sha,
    "parentEvidence": parent is not None,
  }
  checks = {
    "geometryBlobIdenticalPerTarget": True,
    "sameYearLayerGeometryInvariant": True,
    "geometryProofMode": "recompute",
    "parentCodeNameImagesVerified": True,
    "sameYearParentEntityVerified": True,
    "structuredSourceShaVerified": True,
    "catalogIdentityVerified": True,
    "publicContract": "exactly_8_fields_preserved",
    "neighborScanUsed": False,
    "rtreeRequired": False,
    "multiTargetDisconnectedScope": any(len(v) > 1 for v in grouped.values()),
    "multiScopeSingleVersion": len(version_scopes) > 1,
    "targetCount": len(results),
    "scopeCount": len(version_scopes),
  }
  validation = {
    "ok": True,
    "conclusion": "accepted",
    "errors": [],
    "warnings": warnings,
    "checks": checks,
    "metrics": {
      "geometryValid": True,
      "geometryBlobsUnchanged": len(results),
      "layerScopesVerified": len(geometry_proof_summary),
      "targetCount": len(results),
      "scopeCount": len(version_scopes),
    },
  }
  transaction = {
    "selectedIds": [r["featureId"] for r in results],
    "neighborIds": [],
    "neighbors": [],
    "neighborSetComplete": None,
    "spatialIndex": {},
    "crossProvinceNeighbors": [],
    "crossProvincePairs": [],
    "mode": "geometry-blob-invariant-no-neighbor-scan",
    "note": "Strict per-target blob equality + same-year layer geometry invariance proof; neighbour scan intentionally not used.",
  }
  validation_canonical = json.dumps(
    {
      "codeVersion": code_version,
      "baselineRoot": baseline_root,
      "affected": affected,
      "transaction": transaction,
      "validation": validation,
    },
    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
  ).encode("utf-8")
  validation_sha = sha256_bytes(validation_canonical)
  metadata_by_key = {
    (r["scope"][0], r["scope"][1], r["featureId"]): r["metadata_proof"]
    for r in results
  }
  report = {
    "schema": SCHEMA_REPORT,
    "command": "plan",
    "codeVersion": code_version,
    "baselineRoot": baseline_root,
    "scope": (
      {"year": results[0]["scope"][0], "level": results[0]["scope"][1], "province": sorted({a["provinceCode"] for a in affected})}
      if len(version_scopes) == 1 else
      {"multiScope": True, "scopes": scope_keys_sorted}
    ),
    "scopes": scope_keys_sorted,
    "affected": affected,
    "transaction": transaction,
    "validation": validation,
    "metadataProof": {
      "schema": SCHEMA_METADATA_PROOF,
      "geometryProofSha256": proof_sha,
      "parentImagesSha256": parent_images_sha,
      "sourceManifestSha256": source_bundle["manifestSha256"],
      "sourceSelection": source_bundle["sourceSelection"],
      "geometryProofMode": proof.get("mode"),
      "scopes": geometry_proof_summary,
      "parentImages": {
        "sha256": parent_images_sha,
        "rowCount": len(parent_images),
        "namedParentImages": [
          {
            "year": row["year"], "level": row["level"], "featureId": row["featureId"],
            "fid": row["fid"],
            "parentCode": row["parentCode"], "parentName": row["parentName"],
            "parentFid": row.get("parentFid"),
            "sources": row["sources"],
            "parentEntity": metadata_by_key[(row["year"], row["level"], row["featureId"])]["parentEntity"],
            "catalogFeatureId": metadata_by_key[(row["year"], row["level"], row["featureId"])]["catalogFeatureId"],
            "catalogGeometryId": metadata_by_key[(row["year"], row["level"], row["featureId"])]["catalogGeometryId"],
            "catalogBaseParentCode": metadata_by_key[(row["year"], row["level"], row["featureId"])]["catalogBaseParentCode"],
            "catalogNextParentCode": metadata_by_key[(row["year"], row["level"], row["featureId"])]["catalogNextParentCode"],
          }
          for row in sorted(parent_images.values(), key=lambda r: (r["year"], r["level"], r["featureId"]))
        ],
      },
      "privateParentLink": {
        "schema": SCHEMA_PARENT_LINK,
        "path": str(sidecar_path),
        "sha256": sidecar_sha,
        "bytes": len(sidecar_bytes),
        "activeVersion": version_sha,
        "note": "Version-bound private evidence; local private catalog/review consumers can verify same-version pin; public 8-field payload unchanged.",
      },
    },
    "producer": summary,
    "publicationBinding": {
      "schema": PUBLICATION_BINDING_SCHEMA,
      "baseVersion": summary.get("baseVersion"),
      "parentVersion": summary.get("parentVersion"),
      "version": summary.get("version"),
      "versionSha256": (summary.get("version") or {}).get("sha256"),
      "manifestSha256ByScope": {
        scope_key: ref.get("sha256") for scope_key, ref in (summary.get("scopes") or {}).items()
      },
      "objects": summary.get("objects"),
      "validationReportSha256": validation_sha,
    },
  }
  report_bytes = (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
  try:
    ensure_dir(report_path.parent)
    if report_path.exists():
      raise MetadataPlanError("report_exists", "report 出现并发文件冲突")
    report_path.write_bytes(report_bytes)
  except BaseException:
    for path in reversed(created_files):
      try:
        path.unlink(missing_ok=True)
      except OSError:
        pass
    raise
  if summary_path is not None:
    ensure_dir(summary_path.parent)
    summary_path.write_bytes(summary_bytes)
  sys.stdout.write(json.dumps({
    "ok": True,
    "schema": SCHEMA_REPORT,
    "versionSha256": version_sha,
    "scopes": scope_keys_sorted,
    "targetCount": len(results),
    "report": str(report_path),
    "sidecar": str(sidecar_path),
    "sidecarSha256": sidecar_sha,
    "reportSha256": sha256_bytes(report_bytes),
  }, ensure_ascii=False, sort_keys=True) + "\n")
  return 0
def main(argv=None):
  parser = _build_parser()
  args = parser.parse_args(argv)
  try:
    if args.command == "plan":
      return run_plan(args)
    if args.command == "verify-sidecar":
      return _guard.run_verify_sidecar(args)
    raise MetadataPlanError("args_invalid", "未知命令")
  except MetadataPlanError as exc:
    sys.stderr.write(json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False) + "\n")
    return 2
  except Exception as exc:  # fail closed with stable code
    sys.stderr.write(json.dumps({"ok": False, "error": "internal_error", "message": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False) + "\n")
    return 3
if __name__ == "__main__":
  raise SystemExit(main())
