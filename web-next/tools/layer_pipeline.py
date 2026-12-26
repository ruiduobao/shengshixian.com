#!/usr/bin/env python3
"""Corrected layer-pipeline candidate: locked legacy index, layer splits, four-layer composition."""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True

BASE = Path(__file__).resolve().parent
_CODE_ROOT = os.environ.get("CTAMAP_ANNUAL_CODE_ROOT")
# Standard repo layout: .../web-next/tools/layer_pipeline.py -> .../web-next.
# CTAMAP_ANNUAL_CODE_ROOT remains an explicit override for non-standard layouts.
FROZEN_REPO = Path(_CODE_ROOT).resolve() if _CODE_ROOT else BASE.parent
_MARITIME_ROOT_ENV = "CTAMAP_MARITIME_FIXTURE_ROOT"
_MARITIME_ROOT_RAW = os.environ.get(_MARITIME_ROOT_ENV)
MARITIME_R2 = Path(_MARITIME_ROOT_RAW).resolve() if _MARITIME_ROOT_RAW else None
ADMIN_LEVELS = ("province", "prefecture", "county")
FORMATS = ("gpkg", "shp", "kml", "geojson")
FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
# No external comparison proof has been provisioned for non-synthetic ambiguous duplicates.
# Operators must pin an independently verified comparison file SHA before real use.
TRUSTED_BUILDER_COMPARISON_SHA256S = frozenset()
FORMAT_CAPABILITIES = {
    "gpkg": {"emptyStatePreserved": True, "nullStatePreserved": True,
             "lossless": True, "sidecarRequired": False},
    "geojson": {"emptyStatePreserved": True, "nullStatePreserved": True,
                "lossless": True, "sidecarRequired": False},
    "shp": {"emptyStatePreserved": False, "nullStatePreserved": True,
            "lossless": "withSameZipFeatureIdSidecar", "sidecarRequired": True,
            "nativeReaderMergesEmptyAndNull": True},
    "kml": {"emptyStatePreserved": False, "nullStatePreserved": False,
            "lossless": "xmlAndSameZipFeatureIdSidecarOnly", "sidecarRequired": True,
            "losslessInMainstreamReader": False,
            "note": "GDAL KML reader may drop or merge geometryless placemarks; XML plus same-ZIP sidecar restores rows"},
}
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
SYNTHETIC_YEAR = 1955
HASH = re.compile(r"^[0-9a-f]{64}$")
KML_NS = {"k": "http://www.opengis.net/kml/2.2"}
MARITIME_VERSION = "maritime-v1-df79084baadc"
MARITIME_OBJECT_MANIFEST_SHA256 = "aeb9ea568b9ae01334598d875775c9d31a3d559a72f972714a7b8f41be40fa95"
TRUSTED_APPROVAL_MANIFEST = BASE / "trusted" / "approval-manifest.json"
TRUSTED_APPROVAL_MANIFEST_SHA256 = "3199cdc9fb77880d840304aa14faffac9a5b355ddd8bc4fb2c8ea9b8ea2522fc"
MARITIME_ADDENDUM = (
    "CTAmap 十段线公开来源说明（补充 v3）：\n"
    "1. 技术物料保留锁定 r2：materialVersion=maritime-v1-df79084baadc，"
    "源 SHP SHA-256=df79084baadcca17b61d5424b3b69f0d98c7182b2f3976f90b264fdcb20ab084，"
    "10 段/199 点，CC BY 4.0（CTAmap v2.0 数据集发布许可）；本地 v2.0 路径可描述本地构建输入，"
    "独立公共文件出处使用旧 Zenodo DOI 10.5281/zenodo.20234673。\n"
    "2. 官方线上实发成员校验：旧记录 20234673（2026-05-16，CC BY 4.0，open）的 shp.zip "
    "经官方链接 HTTP 206 有界范围读取，成员 shp/2000/Nine-Dash_Line/Nine-Dash_Line.shp "
    "解压 3844 B、CRC32 714eae97、SHA-256 与源一致；27 个年度 Nine-Dash_Line.shp 成员 CRC/大小一致，"
    "属旧同源线索；未重算 1.6GB 整包 MD5，不能据此升级审图或推定逐件授权。\n"
    "3. 当前 Zenodo 记录 22179207（2000–2026，87 文件）独立档不含该同 SHA 成员"
    "（两 SHP 混合档与 27 个年度 shp zip 无命中）；作品引用可并列，但不得写成同一物料授权来源或旧件覆盖。\n"
    "4. 官方审查仍缺自然资源部标准地图审图号或独立官方元数据；不借用任何其他审图号"
    "（包括县级精度比较参考号）；公开地图发布前须复核标准地图与审图信息。\n"
)


def admin_layer_key(year, layer, fmt):
    ext = "gpkg" if fmt == "gpkg" else f"{fmt}.zip"
    return f"layers/{layer}/{year}/{fmt}/T{year}.{ext}"


def maritime_shared_key(fmt):
    ext = "gpkg" if fmt == "gpkg" else f"{fmt}.zip"
    return f"layers/maritime/{MARITIME_VERSION}/{fmt}/maritime.{ext}"


def whole_package_key(year, fmt):
    ext = "gpkg" if fmt == "gpkg" else f"{fmt}.zip"
    return f"whole/{year}/{fmt}/T{year}.{ext}"


def maritime_object_manifest_sha(formats):
    payload = {
        "materialVersion": MARITIME_VERSION,
        "sourceSha256": "df79084baadcca17b61d5424b3b69f0d98c7182b2f3976f90b264fdcb20ab084",
        "objects": [{"format": fmt, "key": maritime_shared_key(fmt),
                     "bytes": formats[fmt]["bytes"], "sha256": formats[fmt]["sha256"]}
                    for fmt in FORMATS],
    }
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def meta_file(path, key):
    path = Path(path)
    return {"key": key, "bytes": path.stat().st_size, "sha256": sha256(path)}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_frozen_builder():
    return load_module("ctamap_frozen_builder_r2", FROZEN_REPO / "tools" / "build_native_annual.py")


_STATE_READ_ORIG = None


def _geom_state(geometry):
    if geometry is None:
        return "NULL"
    if isinstance(geometry, float) and math.isnan(geometry):
        return "NULL"
    return "EMPTY" if bool(geometry.is_empty) else "GEOMETRY"


def _stateful_read_layer(source, year, level):
    """Read public records via frozen converter, keeping SQL NULL vs EMPTY distinct."""
    import pyogrio
    records, _ = _STATE_READ_ORIG(source, year, level)
    path = Path(source)
    available = {str(row[0]) for row in pyogrio.list_layers(path)}
    layer = f"T{year}_{level}" if f"T{year}_{level}" in available else level
    frame = pyogrio.read_dataframe(path, layer=layer, on_invalid="raise")
    if len(frame) != len(records):
        raise ValueError(f"{layer} stateful read count mismatch")
    if "featureId" in frame.columns:
        for index, row in frame.reset_index(drop=True).iterrows():
            if _text_value(row["featureId"]) != _text_value(records[index]["featureId"]):
                raise ValueError(f"{layer} stateful read featureId order mismatch at {index}")
    geoms = []
    for geometry in frame.geometry:
        if geometry is None or (isinstance(geometry, float) and math.isnan(geometry)):
            geoms.append(None)
        elif bool(geometry.is_empty):
            geoms.append(geometry)
        else:
            geoms.append(geometry)
    return records, geoms


def _decode_gpkg_geom(blob):
    import shapely
    from shapely.geometry import MultiPolygon
    if blob is None:
        return None
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < 8 or bytes(blob[:2]) != b"GP":
        raise ValueError("invalid GeoPackage geometry header")
    flags = blob[3]
    envelope_type = (flags >> 1) & 7
    envelope_sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    if envelope_type not in envelope_sizes or len(blob) <= 8 + envelope_sizes[envelope_type]:
        raise ValueError("invalid GeoPackage geometry envelope")
    geometry = shapely.from_wkb(bytes(blob[8 + envelope_sizes[envelope_type]:]),
                               on_invalid="raise")
    if geometry is None:
        return None
    if bool(flags & 0x10) or bool(geometry.is_empty):
        return MultiPolygon()
    return geometry


def _sql_layer_rows(path, year, layer):
    table = f"T{year}_{layer}"
    with sqlite_ro(path) as connection:
        connection.execute("PRAGMA query_only=ON")
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if table not in names:
            raise ValueError(f"raw/legacy table missing exact {table}: {Path(path).name}")
        columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]
        has_feature_id = "featureId" in columns
        if has_feature_id:
            raw = connection.execute(
                f'SELECT fid, featureId, geom FROM "{table}" ORDER BY fid').fetchall()
        else:
            raw = connection.execute(
                f'SELECT fid, NULL, geom FROM "{table}" ORDER BY fid').fetchall()
    rows = []
    for fid, feature_id, blob in raw:
        rows.append({"fid": fid, "featureId": feature_id,
                     "geometry": _decode_gpkg_geom(blob)})
    return rows, has_feature_id


def _builder_nullable_text(converter, value):
    if value is None:
        return None
    try:
        if bool(converter.pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    return converter._text(value)


def _raw_standard_rows(converter, raw_source, year, layer):
    """Extract raw rows sorted by effective fid with standard public attributes."""
    table = f"T{year}_{layer}"
    sql_rows, raw_has_sql_fid = _sql_layer_rows(raw_source, year, layer)
    frame = converter.pyogrio.read_dataframe(
        raw_source, layer=table, on_invalid="raise", fid_as_index=True)
    frame = frame.sort_index(kind="stable")
    columns = list(frame.columns)
    fids = [int(value) for value in frame.index]
    sql_fids = [row["fid"] for row in sql_rows]
    if fids != sql_fids:
        raise ValueError(f"raw effective fid order mismatch: {layer}")
    if "name" in columns and "code" in columns:
        picks = {field: (field if field in columns else None)
                 for field in ("name", "code", "kind", "provinceName", "provinceCode")}
        attribute_schema = "standard"
    else:
        mapping = converter.LOCAL_FIELDS[layer]
        picks = {}
        for field in ("name", "code", "kind", "provinceName", "provinceCode"):
            picks[field] = converter._resolve_layer_column(
                columns, mapping[field], required=(field == "name"),
                label=f"{layer} raw standard attributes")
        attribute_schema = "local-mapping"
    raw_has_feature_id = "featureId" in columns
    raw_ids = []
    rows = []
    geometry_by_fid = {row["fid"]: row["geometry"] for row in sql_rows}
    for position, (_, row) in enumerate(frame.iterrows()):
        fid = fids[position]
        values = {}
        for field in ("name", "code", "kind", "provinceName", "provinceCode"):
            column = picks.get(field)
            cell = row[column] if column is not None else None
            values[field] = _builder_nullable_text(converter, cell)
        raw_feature_id = None
        if raw_has_feature_id:
            raw_feature_id = _builder_nullable_text(converter, row["featureId"])
            if not isinstance(raw_feature_id, str) or not raw_feature_id.strip():
                raise ValueError(f"raw row missing featureId: {layer} fid={fid}")
            raw_ids.append(raw_feature_id)
        raw_year = None
        if "year" in columns:
            raw_year = _builder_nullable_text(converter, row["year"])
            if raw_year is None:
                raise ValueError(f"raw row missing year attribute: {layer} fid={fid}")
            try:
                year_int = int(float(raw_year))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"raw row invalid year attribute: {layer} fid={fid}") from exc
            if year_int != year:
                raise ValueError(f"raw year mismatch: {layer} fid={fid}: {raw_year!r} != {year}")
        raw_level = None
        if "level" in columns:
            raw_level = _builder_nullable_text(converter, row["level"])
            if raw_level is not None and raw_level != layer:
                raise ValueError(f"raw layer/year role mismatch: {layer} fid={fid}: level={raw_level!r}")
        rows.append({"fid": fid, "rawFeatureId": raw_feature_id,
                     "attributes": values, "geometry": geometry_by_fid[fid],
                     "rawYear": raw_year, "rawLevel": raw_level})
    if raw_has_feature_id:
        if len(set(raw_ids)) != len(raw_ids):
            raise ValueError(f"duplicate raw featureId: {layer}")
    version_columns = [name for name in ("source_version", "sourceVersion", "source_label", "sourceLabel")
                       if name in columns]
    return rows, raw_has_feature_id, {
        "attributeSchema": attribute_schema, "columns": columns,
        "pickedColumns": picks, "versionColumns": version_columns,
        "versionValues": {name: sorted({str(v) for v in (
            _builder_nullable_text(converter, value) for value in frame[name]) if v is not None})
            for name in version_columns},
        "sqlFidSequences": [row["fid"] for row in sql_rows],
    }


def _identity_proof_for_layer(builder, year, layer, raw_rows, raw_has_feature_id,
                              synthetic_fixture, catalog_module):
    """Use actual sealed builder catalog/graded mapping proof; reject missing proof for real local raw."""
    if raw_has_feature_id:
        return None, {
            "mode": "raw-featureId-direct", "catalogBacked": False,
            "productionUsable": True, "catalogRequired": False,
            "note": "raw featureId used directly; standard attrs/year/level checked against legacy",
            "perFid": [{"rawFid": row["fid"], "catalogEntry": None,
                        "gradedReference": None, "basis": "raw-featureId-direct"}
                       for row in raw_rows],
        }
    if synthetic_fixture:
        return FakeCatalog(), {
            "mode": "synthetic-only-sealed-builder-fallback",
            "catalogBacked": False, "productionUsable": False,
            "requiresActualCatalogForRealData": True,
            "note": "synthetic D fixture; no real catalog consulted; not a real-year identity proof",
            "perFid": [{"rawFid": row["fid"], "catalogEntry": None,
                        "gradedReference": None, "basis": "synthetic-sealed-builder-local-fallback"}
                       for row in raw_rows],
        }
    if catalog_module is None:
        try:
            catalog_module = builder._load_catalog()
        except Exception as exc:
            raise ValueError("identity proof unavailable: frozen catalog cannot load for "
                             "local raw without featureId; refusing fallback for non-synthetic source") from exc
    if not builder._identity_enabled(catalog_module):
        raise ValueError("identity proof unavailable: frozen catalog/graded mapping not configured "
                         "for local raw without featureId; refusing fallback for non-synthetic source")
    try:
        catalog_map = builder._catalog_property_map(catalog_module, year, layer)
        reference_map = builder._graded_reference_map(catalog_module, year, layer) or {}
    except Exception as exc:
        raise ValueError(f"identity proof unavailable: catalog/graded selection failed for "
                         f"{year}/{layer}: {type(exc).__name__}") from exc
    per_fid = []
    for row in raw_rows:
        fid = row["fid"]
        entry = catalog_map.get(fid)
        reference = reference_map.get(fid) if reference_map else None
        basis = ("catalog-map-entry" if entry is not None else
                 ("graded-reference-entry" if reference is not None else
                  "frozen-builder-fallback-local"))
        per_fid.append({"rawFid": fid, "catalogEntry": entry,
                        "gradedReference": reference, "basis": basis})
    return catalog_module, {
        "mode": "catalog-backed" if any(
            item["catalogEntry"] is not None or item["gradedReference"] is not None
            for item in per_fid) else "catalog-configured-fallback",
        "catalogBacked": True, "productionUsable": True, "catalogRequired": True,
        "catalogPathConfigured": bool(getattr(catalog_module, "CATALOG_PATH", None)),
        "gradedConfigured": bool(getattr(catalog_module, "GRADED_DIR", None)),
        "perFid": per_fid,
    }


def _builder_identity_records(converter, builder, raw_path, year, layer, raw_rows,
                              raw_has_feature_id, raw_meta, temp_root,
                              synthetic_fixture=False, catalog_module=None):
    """Run sealed frozen builder actual identity resolution, preserving raw fids where possible."""
    import geopandas as gpd
    import pyogrio
    catalog_for_builder, identity_proof = _identity_proof_for_layer(
        builder, year, layer, raw_rows, raw_has_feature_id,
        synthetic_fixture, catalog_module)
    if not raw_has_feature_id and raw_meta.get("attributeSchema") == "local-mapping":
        records, _ = builder._read_layer(
            converter, raw_path, year, layer, catalog_module=catalog_for_builder)
        if len(records) != len(raw_rows):
            raise ValueError(f"builder identity row count mismatch: {layer}: "
                             f"{len(records)} != {len(raw_rows)}")
        return records, "sealed-builder-direct-local-preserving-raw-fids", identity_proof
    if not raw_has_feature_id and not synthetic_fixture:
        raise ValueError("identity proof unavailable: local raw schema unsupported without "
                         "a proven sealed-builder mapping path")
    if temp_root is None:
        raise ValueError("isolated temp_root required for builder identity comparison; "
                         "refusing fallback to raw source directory")
    temp_root = Path(temp_root)
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="r8-builder-identity-", dir=str(temp_root)) as temp_dir:
        temp_path = Path(temp_dir) / "builder-identity-input.gpkg"
        geometries = [row["geometry"] for row in raw_rows]
        if raw_has_feature_id:
            data = {field: [row["attributes"][field]
                            for row in raw_rows]
                    for field in ("name", "code", "kind", "provinceName", "provinceCode")}
            data["featureId"] = [row["rawFeatureId"] for row in raw_rows]
            data["level"] = [layer] * len(raw_rows)
            data["year"] = [year] * len(raw_rows)
            builder_input = "normalized-public-with-raw-featureId"
        else:
            mapping = converter.LOCAL_FIELDS[layer]
            canonical = {field: mapping[field][0]
                         for field in ("name", "code", "kind", "provinceName", "provinceCode")}
            data = {canonical[field]: [row["attributes"][field] for row in raw_rows]
                    for field in canonical}
            data["year"] = [year] * len(raw_rows)
            builder_input = "synthetic-normalized-local-without-featureId"
        frame = gpd.GeoDataFrame(data, geometry=geometries, crs="EPSG:4326")
        pyogrio.write_dataframe(frame, temp_path, layer=f"T{year}_{layer}",
                                driver="GPKG", geometry_type="MultiPolygon", encoding="UTF-8")
        records, _ = builder._read_layer(
            converter, temp_path, year, layer,
            catalog_module=catalog_for_builder if raw_has_feature_id else FakeCatalog())
        if len(records) != len(raw_rows):
            raise ValueError(f"builder identity row count mismatch: {layer}: "
                             f"{len(records)} != {len(raw_rows)}")
        return records, builder_input, identity_proof


def _validate_trusted_builder_comparison(doc, file_sha, raw_source, year, layer,
                                         raw_rows, builder_records, legacy_records_by_id,
                                         synthetic_fixture):
    raw_path = Path(raw_source)
    raw_sha = sha256(raw_path)
    raw_bytes = raw_path.stat().st_size
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1 or doc.get(
            "kind") != "ctamap-trusted-builder-identity-comparison":
        raise ValueError("trusted builder comparison schema/kind invalid")
    if doc.get("year") != year:
        raise ValueError("trusted builder comparison year mismatch")
    if doc.get("rawSourceSha256") != raw_sha or doc.get("rawSourceBytes") != raw_bytes:
        raise ValueError("trusted builder comparison raw SHA/bytes mismatch")
    builder_sha = sha256(FROZEN_REPO / "tools" / "build_native_annual.py")
    if doc.get("builderSha256") != builder_sha:
        raise ValueError("trusted builder comparison builder SHA mismatch")
    if synthetic_fixture:
        if doc.get("syntheticTestOnly") is not True:
            raise ValueError("synthetic mode requires explicitly marked syntheticTestOnly comparison proof")
        proof_scope = "synthetic-test-only-sealed-builder-comparison"
    else:
        if doc.get("syntheticTestOnly") is True:
            raise ValueError("synthetic-only comparison proof cannot authorize non-synthetic data")
        # No annual human approval gate: accept an independently derived comparison
        # only when raw SHA/bytes, builder SHA, stable IDs and standard attributes
        # all bind to the real source and legacy records (checked below).
        proof_scope = "independent-builder-identity-comparison"
    layers = doc.get("layers") if isinstance(doc.get("layers"), dict) else {}
    layer_entry = layers.get(f"T{year}_{layer}") or layers.get(layer)
    if not isinstance(layer_entry, dict) or not isinstance(layer_entry.get("rows"), list):
        raise ValueError(f"trusted builder comparison missing layer proof: {layer}")
    proof_rows = {}
    for item in layer_entry["rows"]:
        if not isinstance(item, dict) or type(item.get("rawFid")) is not int:
            raise ValueError("trusted builder comparison row invalid")
        fid = item["rawFid"]
        if fid in proof_rows:
            raise ValueError("trusted builder comparison duplicate rawFid")
        proof_rows[fid] = item
    if set(proof_rows) != {row["fid"] for row in raw_rows}:
        raise ValueError("trusted builder comparison rawFid set incomplete")
    builder_by_rawfid = {row["fid"]: rec for row, rec in zip(raw_rows, builder_records)}
    for raw_row in raw_rows:
        proof_row = proof_rows[raw_row["fid"]]
        bfid = builder_by_rawfid[raw_row["fid"]].get("featureId")
        if proof_row.get("builderFeatureId") != bfid or proof_row.get("legacyFeatureId") != bfid:
            raise ValueError("trusted builder comparison stable ID mismatch")
        if bfid not in legacy_records_by_id:
            raise ValueError("trusted builder comparison stable ID absent from legacy")
        proof_attrs = proof_row.get("standardAttributes")
        if not isinstance(proof_attrs, dict):
            raise ValueError("trusted builder comparison standardAttributes missing")
        for field in ("name", "code", "kind", "provinceName", "provinceCode", "year", "level"):
            if _text_value(proof_attrs.get(field)) != _text_value(legacy_records_by_id[bfid].get(field)):
                raise ValueError("trusted builder comparison standardAttributes mismatch")
    return {"proofScope": proof_scope, "comparisonFileSha256": file_sha,
            "rawSourceSha256": raw_sha, "layer": layer,
            "stableIdRows": len(proof_rows)}


def _raw_bound_layer(converter, legacy_gpkg, raw_source, year, layer,
                     source_versions=None, temp_root=None, synthetic_fixture=False,
                     catalog_module=None, trusted_builder_comparison=None,
                     trusted_builder_comparison_sha256=None):
    """Bind raw states through sealed builder row/fid identity + standard attribute checks."""
    legacy_rows, legacy_has_fid = _sql_layer_rows(legacy_gpkg, year, layer)
    if not legacy_has_fid:
        raise ValueError(f"legacy layer lacks featureId: {layer}")
    raw_rows, raw_has_fid, raw_meta = _raw_standard_rows(converter, raw_source, year, layer)
    if len(legacy_rows) != len(raw_rows):
        raise ValueError(f"raw/legacy row count mismatch {layer}: {len(raw_rows)} != {len(legacy_rows)}")
    base_records, _ = load_frozen_converter()._read_layer(legacy_gpkg, year, layer)
    records_by_id = {record["featureId"]: record for record in base_records}
    legacy_ids = [row["featureId"] for row in legacy_rows]
    if len(records_by_id) != len(legacy_ids) or set(records_by_id) != set(legacy_ids):
        raise ValueError(f"legacy record featureIds differ from SQL table: {layer}")
    if len(set(legacy_ids)) != len(legacy_ids):
        raise ValueError(f"legacy duplicate featureId: {layer}")
    records = [records_by_id[fid] for fid in legacy_ids]
    expected_versions = {str(v) for v in (source_versions or []) if v is not None}
    if raw_meta["versionValues"]:
        if not expected_versions:
            raise ValueError(f"raw source version columns present without expected source version: {layer}")
        for column, values in raw_meta["versionValues"].items():
            if any(value not in expected_versions for value in values):
                raise ValueError(f"raw source version mismatch: {layer} column={column} values={values} "
                                 f"expected={sorted(expected_versions)}")
    builder = load_frozen_builder()
    builder_records, builder_input, identity_proof = _builder_identity_records(
        converter, builder, raw_source, year, layer, raw_rows, raw_has_fid,
        raw_meta, temp_root, synthetic_fixture=synthetic_fixture,
        catalog_module=catalog_module)
    # Collect identical public-attribute groups; without featureId these are ordinal-ambiguous.
    attribute_groups = {}
    for raw_row, builder_record in zip(raw_rows, builder_records):
        key = tuple(_text_value(builder_record.get(field)) for field in
                    ("name", "code", "kind", "provinceName", "provinceCode", "year", "level"))
        attribute_groups.setdefault(key, []).append(raw_row["fid"])
    ambiguous_groups = [sorted(fids) for fids in attribute_groups.values() if len(fids) > 1]
    trusted_proof_used = None
    if raw_has_fid:
        ambiguity = {"detected": False, "resolution": "not-needed-featureId-direct"}
    elif ambiguous_groups:
        proof_by_fid = {item["rawFid"]: item for item in (identity_proof.get("perFid") or [])}
        resolver_bases = {"catalog-map-entry", "graded-reference-entry"}
        resolver_resolved = all(
            all((proof_by_fid.get(fid) or {}).get("basis") in resolver_bases
                for fid in group)
            for group in ambiguous_groups)
        if resolver_resolved:
            ambiguity = {"detected": True, "groups": ambiguous_groups,
                         "resolution": "resolved-by-real-catalog-graded-identity-proof",
                         "proofMode": identity_proof.get("mode")}
        elif trusted_builder_comparison is not None:
            if trusted_builder_comparison_sha256 is None:
                raise ValueError("trusted builder comparison file SHA missing")
            trusted_proof_used = _validate_trusted_builder_comparison(
                trusted_builder_comparison, trusted_builder_comparison_sha256,
                raw_source, year, layer, raw_rows, builder_records, records_by_id,
                synthetic_fixture)
            ambiguity = {"detected": True, "groups": ambiguous_groups,
                         "resolution": ("synthetic-test-only-not-real-ambiguity-proof"
                                        if synthetic_fixture else "independent-builder-comparison"),
                         "proofScope": trusted_proof_used["proofScope"]}
        else:
            pending = {
                "schemaVersion": 1, "kind": "ctamap-identity-proof-pending-r10",
                "year": year, "layer": layer, "rawSourceSha256": sha256(Path(raw_source)),
                "ambiguousGroups": ambiguous_groups,
                "identityBases": {str(fid): (proof_by_fid.get(fid) or {}).get("basis")
                                  for group in ambiguous_groups for fid in group},
                "reason": "identical public attributes without featureId require real same-year "
                          "catalog/graded/native-fid identity proof or independently bound builder comparison",
            }
            pending_path = None
            if temp_root is not None:
                pending_path = Path(temp_root) / "identity-proof-pending.json"
                pending_path.write_text(json.dumps(pending, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf8")
            raise ValueError(f"ambiguous identical raw rows lack real catalog/graded/native identity "
                             f"proof: {layer} groups={ambiguous_groups}; pendingProof="
                             f"{str(pending_path) if pending_path else pending}; collision-safe rejection")
    else:
        ambiguity = {"detected": False, "resolution": "not-needed-distinct-attributes"}
        # External comparison proof is only required/validated for ambiguous layers.
    builder_ids = []
    comparison_rows = []
    builder_by_id = {}
    for raw_row, builder_record in zip(raw_rows, builder_records):
        bfid = builder_record.get("featureId")
        if not isinstance(bfid, str) or not bfid.strip():
            raise ValueError(f"builder identity missing featureId: {layer} raw fid={raw_row['fid']}")
        if bfid in builder_by_id:
            raise ValueError(f"duplicate builder identity: {layer} featureId={bfid}; collision-safe reject")
        if raw_has_fid and bfid != raw_row["rawFeatureId"]:
            raise ValueError(f"builder featureId differs from raw featureId: {layer} fid={raw_row['fid']}")
        if bfid not in records_by_id:
            raise ValueError(f"raw identity not present in legacy package: {layer} featureId={bfid}")
        legacy_record = records_by_id[bfid]
        for field in ("name", "code", "kind", "provinceName", "provinceCode", "year", "level"):
            builder_value = _text_value(builder_record.get(field))
            legacy_value = _text_value(legacy_record.get(field))
            if builder_value != legacy_value:
                raise ValueError(f"raw/builder standard attribute mismatch vs legacy: "
                                 f"{layer} featureId={bfid} field={field}: "
                                 f"{builder_value!r} != {legacy_value!r}")
        builder_ids.append(bfid)
        builder_by_id[bfid] = builder_record
        comparison_rows.append({
            "rawFid": raw_row["fid"], "rawFeatureId": raw_row["rawFeatureId"],
            "builderFeatureId": bfid, "legacyFeatureId": bfid,
            "rawExtractedAttributes": raw_row["attributes"],
            "builderProperties": {field: builder_record.get(field) for field in FIELDS},
            "legacyProperties": {field: legacy_record.get(field) for field in FIELDS},
            "geometryState": _geom_state(raw_row["geometry"]),
            "standardAttributesMatchedLegacy": True,
        })
    if set(builder_ids) != set(legacy_ids):
        raise ValueError(f"raw/builder identity set differs from legacy: {layer}")
    if raw_has_fid:
        binding_mode = "featureId"
    else:
        legacy_order_ids = [row["featureId"] for row in legacy_rows]
        if builder_ids != legacy_order_ids:
            raise ValueError(f"raw no-featureId row/fid identity order differs from legacy builder order: "
                             f"{layer}; collision-safe rejection")
        binding_mode = "builder-identity"
    raw_by_feature_id = {}
    for raw_row, bfid in zip(raw_rows, builder_ids):
        if bfid in raw_by_feature_id:
            raise ValueError(f"raw state bound twice: {layer} featureId={bfid}")
        raw_by_feature_id[bfid] = raw_row
    raw_geoms = [raw_by_feature_id[fid]["geometry"] for fid in legacy_ids]
    raw_fid_refs = [raw_by_feature_id[fid]["fid"] for fid in legacy_ids]
    for index, (raw_geom, legacy_row, record) in enumerate(zip(raw_geoms, legacy_rows, records)):
        raw_state = _geom_state(raw_geom)
        legacy_state = _geom_state(legacy_row["geometry"])
        if raw_state == "GEOMETRY":
            if legacy_state != "GEOMETRY" or not same_geometry(raw_geom, legacy_row["geometry"]):
                raise ValueError(f"raw nonempty geometry differs from legacy at {layer}/{index}")
        elif raw_state == "EMPTY":
            if legacy_state not in ("NULL", "EMPTY"):
                raise ValueError(f"legacy non-empty geometry contradicts raw EMPTY at {layer}/{index}")
        elif legacy_state != "NULL":
            raise ValueError(f"legacy geometry contradicts raw NULL at {layer}/{index}")
        if record["featureId"] != legacy_row["featureId"]:
            raise ValueError(f"bound record featureId mismatch at {layer}/{index}")
    binding = {
        "rawTable": f"T{year}_{layer}", "legacyTable": f"T{year}_{layer}",
        "bindingMode": binding_mode, "rawHasFeatureId": raw_has_fid,
        "legacyFids": [row["fid"] for row in legacy_rows],
        "rawFids": raw_fid_refs, "featureIds": legacy_ids,
        "rawStates": {record["featureId"]: _geom_state(raw_geom)
                      for record, raw_geom in zip(records, raw_geoms)},
        "standardAttributesChecked": ["name", "code", "kind", "provinceName",
                                      "provinceCode", "year", "level"],
        "sourceVersionsExpected": sorted(expected_versions),
        "rawSourceVersionEvidence": raw_meta["versionValues"],
        "identityProof": identity_proof,
        "ambiguousIdenticalAttributes": ambiguity,
        "trustedBuilderComparison": trusted_proof_used,
        "builderIdentityComparison": {
            "method": "sealed_frozen_builder._read_layer_actual_identity_resolution",
            "builderInput": builder_input,
            "builderSha256": sha256(FROZEN_REPO / "tools" / "build_native_annual.py"),
            "rawHasFeatureId": raw_has_fid,
            "rawFeatureIdUsed": raw_has_fid,
            "rawAttributeSchema": raw_meta["attributeSchema"],
            "rawPickedColumns": raw_meta["pickedColumns"],
            "rawVersionColumns": raw_meta["versionColumns"],
            "rawVersionValues": raw_meta["versionValues"],
            "orderSequenceChecked": not raw_has_fid,
            "legacyOrderFeatureIds": legacy_ids,
            "builderOrderFeatureIds": builder_ids,
            "rows": comparison_rows,
            "allStandardAttributesMatchedLegacy": True,
        },
    }
    return records, raw_geoms, binding


class _RawBoundConverter:
    def __init__(self, base, layer_data):
        self._base = base
        self._layer_data = layer_data

    def _read_layer(self, source, year, level):
        if level in self._layer_data:
            records, geoms = self._layer_data[level]
            return [dict(record) for record in records], list(geoms)
        return self._base._read_layer(source, year, level)

    def __getattr__(self, name):
        return getattr(self._base, name)


def load_frozen_converter():
    global _STATE_READ_ORIG
    module = load_module("ctamap_frozen_converter_r2", FROZEN_REPO / "tools" / "annual_formats.py")
    if _STATE_READ_ORIG is None:
        _STATE_READ_ORIG = module._read_layer
    module._read_layer = _stateful_read_layer
    return module


def load_frozen_checker():
    return load_module("ctamap_frozen_checker_r2", FROZEN_REPO / "qa" / "check_annual_formats.py")


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def safe_rel_key(key):
    if not isinstance(key, str) or not key or "\\" in key or ":" in key:
        raise ValueError(f"unsafe relative object key: {key!r}")
    if key.startswith("/"):
        raise ValueError(f"absolute object key forbidden: {key!r}")
    if any(part in ("", ".", "..") for part in key.split("/")):
        raise ValueError(f"unsafe relative object key: {key!r}")
    return key


def safe_resolve(root, key):
    safe_rel_key(key)
    root = Path(root).resolve()
    path = (root / key).resolve()
    if root not in path.parents:
        raise ValueError(f"object key escapes root: {key!r}")
    return path


def assert_no_absolute_paths(value, where="$"):
    if isinstance(value, dict):
        for key, item in value.items():
            assert_no_absolute_paths(item, f"{where}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            assert_no_absolute_paths(item, f"{where}[{index}]")
    elif isinstance(value, str):
        if re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith("\\\\"):
            raise ValueError(f"absolute local path leaked in public manifest at {where}: {value!r}")


class FakeCatalog:
    CATALOG_PATH = None
    GRADED_DIR = None

    def __init__(self, sources=None):
        self.sources = sources or {}

    def _resolve_gpkg(self, year):
        return self.sources.get(year, (None, None))

    def _load_island_overlay(self, year, source, version):
        return None


def sqlite_ro(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro",
                                    uri=True, timeout=10))


def registered_feature_layers(gpkg):
    """Read real GPKG registration; never infer a layer from a filename."""
    with sqlite_ro(gpkg) as connection:
        connection.execute("PRAGMA query_only=ON")
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError(f"GPKG quick_check failed: {Path(gpkg).name}")
        rows = connection.execute(
            "SELECT table_name FROM gpkg_contents WHERE data_type='features' ORDER BY table_name").fetchall()
        result = {}
        for (table,) in rows:
            columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]
            geom = connection.execute(
                "SELECT column_name, geometry_type_name, srs_id, z, m "
                "FROM gpkg_geometry_columns WHERE table_name=?", (table,)).fetchall()
            if len(geom) != 1:
                raise ValueError(f"registered layer has invalid geometry metadata: {table}")
            result[table] = {
                "columns": columns, "geometryColumn": geom[0][0],
                "geometryType": geom[0][1].upper(), "srsId": geom[0][2],
                "z": geom[0][3], "m": geom[0][4],
                "description": connection.execute(
                    "SELECT description FROM gpkg_contents WHERE table_name=?", (table,)).fetchone()[0],
            }
    return result


def validate_registered_layers(gpkg, expected_tables, geometry_types,
                               public_fields=None, descriptions=False):
    registry = registered_feature_layers(gpkg)
    expected = set(expected_tables)
    missing = sorted(expected - set(registry))
    extra = sorted(set(registry) - expected)
    if missing:
        raise ValueError(f"missing registered layer(s): {missing}")
    if extra:
        raise ValueError(f"unexpected registered layer(s): {extra}")
    for table in sorted(expected):
        info = registry[table]
        if info["geometryType"] != geometry_types[table]:
            raise ValueError(f"registered geometry mismatch for {table}: {info['geometryType']}")
        if info["srsId"] != 4326 or info["z"] != 0 or info["m"] != 0:
            raise ValueError(f"registered CRS/dimension mismatch for {table}: {info}")
        if info["geometryColumn"] != "geom":
            raise ValueError(f"registered geometry column mismatch for {table}: {info['geometryColumn']}")
        if public_fields is not None and info["columns"] != ["fid", "geom", *public_fields]:
            raise ValueError(f"registered public fields mismatch for {table}: {info['columns']}")
        if descriptions and not (info.get("description") or "").strip():
            raise ValueError(f"registered layer lacks required description/attribution: {table}")
    return registry


def resolve_locked_legacy(legacy_index_path, year, legacy_root=None):
    """Find exact legacy year entry from locked index and verify bytes/SHA of all objects."""
    index_path = Path(legacy_index_path).resolve(strict=True)
    index_doc = read_json(index_path)
    if not isinstance(index_doc, dict) or not isinstance(index_doc.get("years"), list):
        raise ValueError("legacy index structure invalid")
    entries = [item for item in index_doc["years"] if isinstance(item, dict) and item.get("year") == year]
    if len(entries) != 1:
        raise ValueError(f"legacy index must contain exactly one entry for year {year}")
    entry = entries[0]
    root = Path(legacy_root).resolve() if legacy_root else index_path.parent.resolve()
    gpkg = entry.get("gpkg")
    formats = entry.get("formats")
    if (not isinstance(gpkg, dict) or not isinstance(formats, dict) or
            set(formats) != set(FORMATS) - {"gpkg"}):
        raise ValueError(f"legacy entry formats invalid for year {year}")
    objects = {"gpkg": gpkg, **formats}
    verified = {}
    for role, meta in objects.items():
        if not isinstance(meta, dict):
            raise ValueError(f"legacy object metadata invalid: {role}")
        key = safe_rel_key(meta.get("key"))
        size, digest = meta.get("bytes"), meta.get("sha256")
        if type(size) is not int or size <= 0 or not isinstance(digest, str) or not HASH.fullmatch(digest):
            raise ValueError(f"legacy object binding invalid: {role}")
        path = safe_resolve(root, key)
        if not path.is_file():
            raise ValueError(f"legacy object missing: {key}")
        if path.stat().st_size != size or sha256(path) != digest:
            raise ValueError(f"legacy object hash/bytes mismatch: {key}")
        verified[role] = {"key": key, "bytes": size, "sha256": digest, "path": str(path)}
    return {
        "indexPath": str(index_path), "indexSha256": sha256(index_path),
        "legacyRoot": str(root), "year": year, "entry": entry,
        "gpkg": verified["gpkg"], "formats": {k: verified[k] for k in FORMATS if k != "gpkg"},
        "sourceRecorded": entry.get("source"), "lockedVerified": True,
    }


def synthetic_provenance(year):
    return {
        "kind": "synthetic-fixture-only", "year": year,
        "sourceVersion": None, "baseVersion": None, "sourceLabel": None,
        "effectiveSourceSha256": None, "effectiveSourceBytes": None,
        "license": "synthetic-fixture-test-only", "publicEligible": False,
        "verified": False,
        "note": "synthetic fixture input; no real effective-source provenance or public license claimed",
    }


def provenance_from_manifest(manifest_path, year, effective_source, public_license):
    manifest = read_json(manifest_path)
    sources = manifest.get("sources") if isinstance(manifest, dict) else None
    source = sources.get(str(year)) if isinstance(sources, dict) else None
    if not isinstance(source, dict):
        raise ValueError(f"provenance manifest missing effective source for {year}")
    source_version = source.get("source_label") or source.get("base_version")
    sha, size = source.get("sha256"), source.get("bytes")
    if not isinstance(source_version, str) or not source_version or not isinstance(sha, str) or not HASH.fullmatch(sha):
        raise ValueError(f"provenance manifest source fields invalid for {year}")
    path = Path(effective_source)
    if not path.is_file() or path.stat().st_size != size or sha256(path) != sha:
        raise ValueError(f"effective source file does not match provenance manifest for {year}")
    if not isinstance(public_license, str) or not public_license.strip():
        raise ValueError("public license must be explicitly supplied for verified real provenance")
    return {
        "kind": "real-effective-source", "year": year,
        "sourceVersion": source_version, "baseVersion": source.get("base_version"),
        "sourceLabel": source.get("source_label"),
        "effectiveSourceSha256": sha, "effectiveSourceBytes": size,
        "license": public_license.strip(), "publicEligible": True, "verified": True,
    }


def validate_provenance(provenance, year):
    if not isinstance(provenance, dict) or provenance.get("year") != year:
        raise ValueError("provenance year missing or mismatched")
    if provenance.get("kind") == "synthetic-fixture-only":
        return provenance
    if provenance.get("kind") != "real-effective-source":
        raise ValueError("unverified/provisional provenance is not allowed; use synthetic fixture only")
    if (provenance.get("verified") is not True or
            not isinstance(provenance.get("effectiveSourceSha256"), str) or
            not HASH.fullmatch(provenance["effectiveSourceSha256"]) or
            not isinstance(provenance.get("sourceVersion"), str) or
            not provenance["sourceVersion"].strip() or
            not isinstance(provenance.get("license"), str) or not provenance["license"].strip()):
        raise ValueError("real provenance must be verified with source SHA/version/license")
    return provenance


def file_record(path):
    path = Path(path)
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": sha256(path)}


def load_admission_lock(manifest_path, year):
    path = Path(manifest_path).resolve(strict=True)
    doc = read_json(path)
    sources = doc.get("sources") if isinstance(doc, dict) else None
    source = sources.get(str(year)) if isinstance(sources, dict) else None
    if not isinstance(source, dict):
        raise ValueError(f"admission lock missing source entry for {year}")
    label = source.get("source_label") or source.get("base_version")
    team_ok = (isinstance(label, str) and year == 1999
               and label == "full-1949-2026-macau-composed-v1")
    if not isinstance(label, str) or not (re.match(r"^(?:R1|R2)(?:\+NLD)?$", label) or team_ok):
        raise ValueError(f"admission lock source label invalid for {year}: {label!r}")
    sha, size = source.get("sha256"), source.get("bytes")
    if not isinstance(sha, str) or not HASH.fullmatch(sha) or type(size) is not int or size <= 0:
        raise ValueError(f"admission lock source binding invalid for {year}")
    code = doc.get("frozen_code_sha256")
    if not isinstance(code, dict):
        raise ValueError("admission lock missing frozen_code_sha256")
    return {
        "manifestFile": file_record(path), "source": source, "codeHashes": code,
        "sourceLabel": label, "baseVersion": source.get("base_version") or label,
        "effectiveSourceSha256": sha, "effectiveSourceBytes": size,
        "sourceFile": source.get("file"),
        "syntheticFixture": bool(doc.get("syntheticFixture", False)),
    }


def _pick_object(meta):
    return {"key": meta.get("key"), "bytes": meta.get("bytes"), "sha256": meta.get("sha256")}


def _normalize_package_files(files):
    if not isinstance(files, dict):
        raise ValueError("package files metadata missing")
    gpkg = files.get("gpkg")
    formats = files.get("formats")
    if not isinstance(gpkg, dict) or not isinstance(formats, dict) or set(formats) != {"shp", "kml", "geojson"}:
        raise ValueError("package files structure invalid")
    return {"gpkg": _pick_object(gpkg),
            "formats": {fmt: _pick_object(formats[fmt]) for fmt in ("shp", "kml", "geojson")}}


def verify_legacy_generation_chain(legacy_index_path, year, legacy_root,
                                   builder_receipt_path, admission_manifest_path,
                                   effective_source_path=None):
    """Bind old three-layer package to frozen builder receipt and admission lock."""
    locked = resolve_locked_legacy(legacy_index_path, year, legacy_root)
    receipt_path = Path(builder_receipt_path).resolve(strict=True)
    receipt = read_json(receipt_path)
    required = ("schemaVersion", "year", "precision", "source", "source_sha256",
                "source_version", "identity_version", "converter_sha256", "builder_sha256", "files")
    if not isinstance(receipt, dict) or any(k not in receipt for k in required):
        raise ValueError("builder receipt missing required fields")
    if receipt.get("year") != year or receipt.get("precision") != "native":
        raise ValueError("builder receipt year/precision mismatch")
    if type(receipt.get("identity_version")) is not int or receipt["identity_version"] < 1:
        raise ValueError("builder receipt identity_version invalid")
    for field in ("source_sha256", "builder_sha256", "converter_sha256"):
        if not isinstance(receipt.get(field), str) or not HASH.fullmatch(receipt[field]):
            raise ValueError(f"builder receipt field invalid: {field}")
    legacy_norm = _normalize_package_files({
        "gpkg": locked["gpkg"],
        "formats": locked["formats"],
    })
    receipt_norm = _normalize_package_files(receipt.get("files"))
    if receipt_norm != legacy_norm:
        raise ValueError("builder receipt files do not match locked legacy package objects")
    lock = load_admission_lock(admission_manifest_path, year)
    if lock["codeHashes"].get("tools/build_native_annual.py") != receipt["builder_sha256"]:
        raise ValueError("builder receipt builder_sha256 does not match admission lock")
    if lock["codeHashes"].get("tools/annual_formats.py") != receipt["converter_sha256"]:
        raise ValueError("builder receipt converter_sha256 does not match admission lock")
    receipt_source = receipt.get("source") or receipt.get("source_label")
    if receipt_source != lock["sourceLabel"]:
        raise ValueError("builder receipt source label does not match admission lock")
    receipt_version = receipt.get("source_version")
    if receipt_version not in (lock["baseVersion"], lock["sourceLabel"]):
        raise ValueError("builder receipt source_version does not match admission lock")
    if receipt["source_sha256"] != lock["effectiveSourceSha256"]:
        raise ValueError("builder receipt source_sha256 does not match admission lock")
    effective_file = None
    if effective_source_path is not None:
        source_path = Path(effective_source_path)
        if (not source_path.is_file() or source_path.stat().st_size != lock["effectiveSourceBytes"] or
                sha256(source_path) != lock["effectiveSourceSha256"]):
            raise ValueError("effective source file does not match admission lock")
        effective_file = {"checked": True, **file_record(source_path)}
    else:
        effective_file = {"checked": False, "reason": "lock metadata used; large source file not reread"}
    return {
        "year": year, "lockedLegacy": locked,
        "legacyIndex": {"file": file_record(locked["indexPath"]),
                        "sha256": locked["indexSha256"]},
        "legacyObjects": legacy_norm,
        "builderReceipt": {
            "file": file_record(receipt_path),
            "source": receipt.get("source"), "source_version": receipt.get("source_version"),
            "source_sha256": receipt["source_sha256"],
            "builder_sha256": receipt["builder_sha256"],
            "converter_sha256": receipt["converter_sha256"],
            "identity_version": receipt["identity_version"],
            "precision": receipt.get("precision"),
            "grade": receipt.get("grade"),
            "files": receipt_norm,
        },
        "admissionLock": {
            "file": lock["manifestFile"], "source": lock["source"],
            "codeHashes": lock["codeHashes"], "sourceLabel": lock["sourceLabel"],
            "baseVersion": lock["baseVersion"], "sourceFile": lock["sourceFile"],
            "syntheticFixture": lock.get("syntheticFixture", False),
        },
        "sourceRelation": {
            "baseVersion": lock["baseVersion"], "sourceLabel": lock["sourceLabel"],
            "effectiveSourceSha256": lock["effectiveSourceSha256"],
            "effectiveSourceBytes": lock["effectiveSourceBytes"],
            "sourceFile": lock["sourceFile"],
        },
        "effectiveSourceFile": effective_file,
        "receiptMatchesLegacyObjects": True,
        "receiptMatchesAdmissionLock": True,
        "lockedIndexVerified": True,
    }


def verify_builder_receipt_metadata(receipt_path, index_path, year, admission_manifest_path,
                                    independent_verification_path=None):
    """Light metadata-only sample check; does not reread legacy object files."""
    receipt_path, index_path = Path(receipt_path).resolve(strict=True), Path(index_path).resolve(strict=True)
    receipt, index = read_json(receipt_path), read_json(index_path)
    entries = [item for item in index.get("years", []) if isinstance(item, dict) and item.get("year") == year]
    if len(entries) != 1:
        raise ValueError("sample index year missing/duplicate")
    entry = entries[0]
    if _normalize_package_files(receipt.get("files")) != _normalize_package_files(entry):
        raise ValueError("sample receipt files do not match index entry bindings")
    lock = load_admission_lock(admission_manifest_path, year)
    if receipt.get("source_sha256") != lock["effectiveSourceSha256"]:
        raise ValueError("sample receipt source_sha256 does not match admission lock")
    if receipt.get("source") != lock["sourceLabel"] or receipt.get("source_version") not in (
            lock["baseVersion"], lock["sourceLabel"]):
        raise ValueError("sample receipt source label/version mismatch")
    if receipt.get("builder_sha256") != lock["codeHashes"].get("tools/build_native_annual.py") or receipt.get(
            "converter_sha256") != lock["codeHashes"].get("tools/annual_formats.py"):
        raise ValueError("sample receipt builder/converter mismatch")
    result = {
        "schemaVersion": 1, "kind": "real-1955-metadata-only-binding-sample",
        "year": year,
        "indexFile": file_record(index_path),
        "receiptFile": file_record(receipt_path),
        "admissionLockFile": lock["manifestFile"],
        "indexEntry": {"source": entry.get("source"), "grade": entry.get("grade"),
                       "gpkg": entry.get("gpkg"), "formats": entry.get("formats")},
        "receiptRecorded": {
            "source": receipt.get("source"), "source_version": receipt.get("source_version"),
            "source_sha256": receipt.get("source_sha256"),
            "builder_sha256": receipt.get("builder_sha256"),
            "converter_sha256": receipt.get("converter_sha256"),
            "identity_version": receipt.get("identity_version"),
            "precision": receipt.get("precision"), "grade": receipt.get("grade"),
        },
        "indexContainsSourceSha256": any("source_sha256" in item for item in
                                         [entry, entry.get("gpkg") or {},
                                          *(entry.get("formats") or {}).values()] if isinstance(item, dict)),
        "objectsReread": False, "zipOrGeometryReread": False,
        "metadataOnlyVerified": True, "fullChainVerified": False,
        "note": "metadata sample only; four legacy object bytes/geometry not reread in this check",
    }
    if independent_verification_path is not None:
        p = Path(independent_verification_path)
        result["independentVerificationFile"] = file_record(p)
    return result


PUBLISHER_DIRECT_DOWNLOAD_CATEGORY = "publisher-public-download-only"
AUTHORIZATION_CATEGORIES = (
    "public-download-and-redistribution",
    "public-reuse",
    PUBLISHER_DIRECT_DOWNLOAD_CATEGORY,
)


def _authorization_rights_issues(category, rights_set):
    """Old categories keep requiring download+redistribution; the new category is
    publisher-site direct public download only and rejects reader redistribution claims."""
    if category in ("public-download-and-redistribution", "public-reuse"):
        return [] if {"public-download", "redistribution"}.issubset(rights_set) else ["insufficient-use-rights"]
    if category == PUBLISHER_DIRECT_DOWNLOAD_CATEGORY:
        issues = []
        if not {"public-download"}.issubset(rights_set):
            issues.append("insufficient-use-rights")
        if {"redistribution", "public-reuse"} & rights_set:
            issues.append("reader-redistribution-rights-undeclared-and-not-granted")
        return issues
    return ["invalid-authorization-category"]


def evaluate_trusted_authorization(chain, year, approval_id=None,
                                   trusted_manifest_path=None, trusted_manifest_sha256=None):
    """Public eligibility only from fixed trusted approval manifest + verified evidence/receipt bytes."""
    path = Path(trusted_manifest_path) if trusted_manifest_path else TRUSTED_APPROVAL_MANIFEST
    expected_sha = trusted_manifest_sha256 or TRUSTED_APPROVAL_MANIFEST_SHA256

    def reject(reason, **extra):
        result = {"authorized": False, "publicEligible": False,
                  "license": "research-preview-unlicensed", "reason": reason}
        if path.is_file():
            result["trustedManifestFile"] = file_record(path)
        result.update(extra)
        return result

    if not path.is_file():
        return reject("trusted-approval-manifest-missing")
    actual_manifest_sha = sha256(path)
    if not isinstance(expected_sha, str) or actual_manifest_sha != expected_sha:
        return reject("trusted-approval-manifest-sha-mismatch",
                      actualManifestSha256=actual_manifest_sha)
    try:
        doc = read_json(path)
    except Exception as exc:
        return reject(f"trusted-approval-manifest-unreadable:{type(exc).__name__}")
    if (not isinstance(doc, dict) or doc.get("schemaVersion") != 1 or
            doc.get("kind") != "ctamap-trusted-license-approval-manifest" or
            not isinstance(doc.get("approvals"), list)):
        return reject("trusted-approval-manifest-invalid")
    root = path.parent
    source = (chain or {}).get("sourceRelation") or {}
    builder = (chain or {}).get("builderReceipt") or {}
    legacy_objects = (chain or {}).get("legacyObjects")
    candidates = [entry for entry in doc["approvals"]
                  if isinstance(entry, dict) and
                  (approval_id is None or entry.get("approvalId") == approval_id)]
    if not candidates:
        return reject("no-matching-trusted-approval")
    rejected = []
    for entry in candidates:
        issues = []
        approval = entry.get("approvalId")
        if not isinstance(approval, str) or not approval.strip():
            issues.append("missing-approval-id")
        category = entry.get("authorizationCategory")
        if category not in AUTHORIZATION_CATEGORIES:
            issues.append("invalid-authorization-category")
        elif category == PUBLISHER_DIRECT_DOWNLOAD_CATEGORY:
            for required_field in ("originalSource", "attribution"):
                required_value = entry.get(required_field)
                if not isinstance(required_value, str) or not required_value.strip():
                    issues.append(f"missing-{required_field}")
        if entry.get("sourceVersion") != source.get("sourceLabel"):
            issues.append("source-version-mismatch")
        if entry.get("sourceLabel") != source.get("sourceLabel"):
            issues.append("source-label-mismatch")
        if entry.get("baseVersion") != source.get("baseVersion"):
            issues.append("base-version-mismatch")
        if entry.get("effectiveSourceSha256") != source.get("effectiveSourceSha256"):
            issues.append("source-sha-mismatch")
        years = entry.get("years")
        if (not isinstance(years, list) or not years or
                any(type(item) is not int for item in years)):
            issues.append("missing-or-invalid-year-coverage")
        elif year not in years:
            issues.append("year-not-covered")
        rights = entry.get("useRights")
        if isinstance(rights, list):
            rights_set = {str(item) for item in rights}
        elif isinstance(rights, dict):
            rights_set = {str(key) for key, value in rights.items() if value is True}
        else:
            rights_set = set()
        if category in AUTHORIZATION_CATEGORIES:
            issues.extend(_authorization_rights_issues(category, rights_set))
        license_text = entry.get("license")
        if not isinstance(license_text, str) or not license_text.strip():
            issues.append("missing-license-text")
        # Evidence file bytes/digest and content must match the approval entry.
        evidence_meta = entry.get("evidence")
        evidence_doc = None
        try:
            if not isinstance(evidence_meta, dict) or set(evidence_meta) != {"key", "bytes", "sha256"}:
                raise ValueError("evidence-meta-invalid")
            key = safe_rel_key(evidence_meta["key"])
            ev_path = safe_resolve(root, key)
            if (not ev_path.is_file() or ev_path.stat().st_size != evidence_meta["bytes"] or
                    sha256(ev_path) != evidence_meta["sha256"]):
                raise ValueError("evidence-bytes-or-sha-mismatch")
            evidence_doc = read_json(ev_path)
            if not isinstance(evidence_doc, dict):
                raise ValueError("evidence-not-object")
            if evidence_doc.get("license") != license_text:
                raise ValueError("evidence-license-mismatch")
            if evidence_doc.get("authorizationCategory") != category:
                raise ValueError("evidence-category-mismatch")
            if evidence_doc.get("sourceVersion") != entry.get("sourceVersion"):
                raise ValueError("evidence-source-version-mismatch")
            if evidence_doc.get("effectiveSourceSha256") != entry.get("effectiveSourceSha256"):
                raise ValueError("evidence-source-sha-mismatch")
            ev_years = evidence_doc.get("years")
            if not isinstance(ev_years, list) or year not in ev_years:
                raise ValueError("evidence-year-coverage-mismatch")
            ev_rights = evidence_doc.get("useRights")
            if isinstance(ev_rights, list):
                ev_rights_set = {str(item) for item in ev_rights}
            elif isinstance(ev_rights, dict):
                ev_rights_set = {str(key) for key, value in ev_rights.items() if value is True}
            else:
                ev_rights_set = set()
            ev_rights_issues = _authorization_rights_issues(category, ev_rights_set)
            if ev_rights_issues:
                raise ValueError("evidence-use-rights-insufficient" if ev_rights_issues[0] == "insufficient-use-rights"
                                 else "evidence-" + ev_rights_issues[0])
            if category == PUBLISHER_DIRECT_DOWNLOAD_CATEGORY:
                for required_field in ("originalSource", "attribution"):
                    required_value = evidence_doc.get(required_field)
                    if not isinstance(required_value, str) or not required_value.strip():
                        raise ValueError(f"evidence-{required_field}-missing")
                    if required_value != entry.get(required_field):
                        raise ValueError(f"evidence-{required_field}-mismatch")
            if evidence_doc.get("reviewStatus", evidence_doc.get("status")) != "approved":
                raise ValueError("evidence-not-approved")
        except Exception as exc:
            issues.append(f"evidence-invalid:{type(exc).__name__}:{exc}")
        # Actual independent re-verification receipt bytes + reviewed digest + old receipt context.
        receipt_meta = entry.get("reverificationReceipt")
        reviewed = entry.get("reviewedDigest")
        try:
            if not isinstance(reviewed, str) or not HASH.fullmatch(reviewed):
                raise ValueError("reviewed-digest-missing")
            if not isinstance(receipt_meta, dict) or set(receipt_meta) != {"key", "bytes", "sha256"}:
                raise ValueError("receipt-meta-invalid")
            rkey = safe_rel_key(receipt_meta["key"])
            receipt_path = safe_resolve(root, rkey)
            if (not receipt_path.is_file() or receipt_path.stat().st_size != receipt_meta["bytes"] or
                    sha256(receipt_path) != receipt_meta["sha256"]):
                raise ValueError("receipt-bytes-or-sha-mismatch")
            actual_receipt_sha = sha256(receipt_path)
            if reviewed != actual_receipt_sha:
                raise ValueError("reviewed-digest-mismatch")
            receipt_doc = read_json(receipt_path)
            if not isinstance(receipt_doc, dict):
                raise ValueError("receipt-not-object")
            if receipt_doc.get("year") != year:
                raise ValueError("receipt-year-mismatch")
            if receipt_doc.get("sourceVersion") not in (entry.get("sourceVersion"), entry.get("baseVersion")):
                raise ValueError("receipt-source-version-mismatch")
            if receipt_doc.get("effectiveSourceSha256") != entry.get("effectiveSourceSha256"):
                raise ValueError("receipt-source-sha-mismatch")
            if receipt_doc.get("builderSha256") != builder.get("builder_sha256"):
                raise ValueError("receipt-builder-mismatch")
            if receipt_doc.get("converterSha256") != builder.get("converter_sha256"):
                raise ValueError("receipt-converter-mismatch")
            if receipt_doc.get("identityVersion") != builder.get("identity_version"):
                raise ValueError("receipt-identity-mismatch")
            if receipt_doc.get("judgment") not in ("pass", "passed"):
                raise ValueError("receipt-judgment-not-pass")
            if receipt_doc.get("legacyObjects") != legacy_objects:
                raise ValueError("receipt-legacy-objects-mismatch")
        except Exception as exc:
            issues.append(f"reverification-invalid:{type(exc).__name__}:{exc}")
        if issues:
            rejected.append({"approvalId": approval, "issues": issues})
            continue
        return {
            "authorized": True, "publicEligible": True, "license": license_text.strip(),
            "reason": "trusted-approval-and-reverification-verified",
            "approvalId": approval, "authorizationCategory": category,
            "sourceVersion": entry.get("sourceVersion"), "baseVersion": entry.get("baseVersion"),
            "sourceLabel": entry.get("sourceLabel"), "effectiveSourceSha256": entry.get("effectiveSourceSha256"),
            "years": years, "useRights": sorted(rights_set),
            "trustedManifestFile": file_record(path),
            "evidenceFile": file_record(safe_resolve(root, safe_rel_key(evidence_meta["key"]))),
            "reverificationReceiptFile": file_record(safe_resolve(root, safe_rel_key(receipt_meta["key"]))),
            "reviewedDigest": reviewed,
        }
    return reject("no-valid-trusted-approval", rejectedApprovals=rejected)


def make_synthetic_source(path, year=SYNTHETIC_YEAR):
    import geopandas as gpd
    import pyogrio
    from shapely.geometry import MultiPolygon, Polygon

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    p1 = Polygon([(116.0, 40.0), (116.2, 40.0), (116.2, 40.2), (116.0, 40.2), (116.0, 40.0)])
    p2 = Polygon([(116.3, 40.0), (116.4, 40.0), (116.4, 40.1), (116.3, 40.1), (116.3, 40.0)])
    layers = {
        "province": ([{"省": "测试省", "省级码": "110000", "省类型": "省", "year": str(year),
                       "internal_note": "SYNTHETIC_IGNORE"}], [p1]),
        "prefecture": ([{"地名": "测试市", "区划码": "110100", "地级类": "地级市", "省级": "测试省",
                         "省级码": "110000", "year": str(year)}], [MultiPolygon([p1, p2])]),
        "county": ([
            {"地名": "测试县", "区划码": "110101", "县级类": "县", "省级": "测试省",
             "省级码": "110000", "year": str(year)},
            {"地名": "同形县", "区划码": "110103", "县级类": "县", "省级": "测试省",
             "省级码": "110000", "year": str(year)},
            {"地名": "空面县", "区划码": "110102", "县级类": "县", "省级": "测试省",
             "省级码": "110000", "year": str(year)},
        ], [p2, p2, None]),
    }
    for level, (rows, geoms) in layers.items():
        frame = gpd.GeoDataFrame(rows, geometry=geoms, crs="EPSG:4326")
        pyogrio.write_dataframe(frame, path, layer=f"T{year}_{level}", driver="GPKG",
                                geometry_type="MultiPolygon", append=level != "province",
                                encoding="UTF-8")
    return path


def build_legacy_with_frozen_builder(source, output, work, year=SYNTHETIC_YEAR):
    builder = load_frozen_builder()
    before = sha256(FROZEN_REPO / "tools" / "build_native_annual.py")
    result = builder.build(Path(output), Path(work), [year], catalog_module=FakeCatalog(
        {year: (Path(source), "R1")}), verify=True)
    after = sha256(FROZEN_REPO / "tools" / "build_native_annual.py")
    if before != after:
        raise AssertionError("frozen builder changed during synthetic fixture")
    return result, before


def _normalize(geometry):
    if geometry is None or geometry.is_empty:
        return None
    geometry = geometry.normalize()
    if geometry.geom_type == "MultiPolygon" and len(geometry.geoms) == 1:
        geometry = geometry.geoms[0]
    return geometry


def same_geometry(left, right):
    import shapely
    if left is None or right is None:
        return left is None and right is None
    left_empty, right_empty = bool(left.is_empty), bool(right.is_empty)
    if left_empty or right_empty:
        return left_empty and right_empty
    a, b = _normalize(left), _normalize(right)
    if a is None or b is None:
        return a is None and b is None
    return bool(shapely.equals_exact(a, b, 0.0))


def _text_value(value):
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def verify_single_layer_gpkg(path, year, layer, records, geoms, check_registry=True):
    import pyogrio
    import pyproj

    if check_registry:
        validate_registered_layers(path, [f"T{year}_{layer}"], {f"T{year}_{layer}": "MULTIPOLYGON"},
                                   public_fields=FIELDS)
    frame = pyogrio.read_dataframe(path, layer=f"T{year}_{layer}", on_invalid="raise")
    if len(frame) != len(records):
        raise AssertionError(f"single GPKG row count mismatch: {layer}")
    if frame.crs is None or not pyproj.CRS.from_user_input(frame.crs).equals(
            pyproj.CRS.from_epsg(4326), ignore_axis_order=True):
        raise AssertionError(f"single GPKG CRS mismatch: {layer}")
    expected_null = sum(1 for g in geoms if _geom_state(g) == "NULL")
    expected_empty = sum(1 for g in geoms if _geom_state(g) == "EMPTY")
    with sqlite_ro(path) as connection:
        actual_null = connection.execute(
            f'SELECT count(*) FROM "T{year}_{layer}" WHERE geom IS NULL').fetchone()[0]
    if actual_null != expected_null:
        raise AssertionError(f"single GPKG SQL NULL geometry count mismatch: {layer}: "
                             f"{actual_null} != {expected_null}")
    geometry_name = frame.geometry.name
    actual_empty = 0
    for index, (_, row) in enumerate(frame.iterrows()):
        expected_record = records[index]
        for field in FIELDS:
            actual = row[field]
            if field == "year":
                if int(actual) != int(expected_record[field]):
                    raise AssertionError(f"single GPKG year mismatch: {layer}/{index}")
            elif _text_value(actual) != _text_value(expected_record[field]):
                raise AssertionError(f"single GPKG field mismatch: {layer}/{field}/{index}")
        actual_geometry = row[geometry_name]
        if _geom_state(actual_geometry) != _geom_state(geoms[index]):
            raise AssertionError(f"single GPKG geometry state mismatch: {layer}/{index}: "
                                 f"{_geom_state(actual_geometry)} != {_geom_state(geoms[index])}")
        if _geom_state(actual_geometry) == "EMPTY":
            actual_empty += 1
        elif not same_geometry(actual_geometry, geoms[index]):
            raise AssertionError(f"single GPKG geometry mismatch: {layer}/{index}")
    if actual_empty != expected_empty:
        raise AssertionError(f"single GPKG EMPTY geometry count mismatch: {layer}: "
                             f"{actual_empty} != {expected_empty}")
    return {"rows": len(frame), "nullGeometry": expected_null,
            "emptyGeometry": expected_empty, "fields": list(FIELDS)}


def write_single_layer_gpkg(converter, source, year, layer, target):
    import geopandas as gpd
    import pyogrio
    from shapely.geometry import MultiPolygon

    records, geoms = converter._read_layer(Path(source), year, layer)
    clean = []
    for geometry in geoms:
        if geometry is None:
            clean.append(None)
        elif bool(geometry.is_empty):
            clean.append(MultiPolygon())
        elif geometry.geom_type == "Polygon":
            clean.append(MultiPolygon([geometry]))
        else:
            clean.append(geometry)
    data = {field: ([int(r[field]) for r in records] if field == "year"
                    else [r[field] for r in records]) for field in FIELDS}
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp.gpkg")
    try:
        pyogrio.write_dataframe(gpd.GeoDataFrame(data, geometry=clean, crs="EPSG:4326"),
                                temporary, layer=f"T{year}_{layer}", driver="GPKG",
                                geometry_type="MultiPolygon", encoding="UTF-8")
        with closing(sqlite3.connect(temporary)) as connection:
            connection.execute("UPDATE gpkg_contents SET last_change=?",
                               (f"{year}-01-01T00:00:00.000Z",))
            connection.commit()
        os.replace(temporary, target)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
    verify_single_layer_gpkg(target, year, layer, records, geoms)
    return records, geoms


WECHAT_LINE = "请关注公众号锐多宝"
PUBLICATION_CONFIG_ENV = "CTAMAP_PUBLICATION_CONFIG"


def load_publication_config(path=None):
    raw = str(path) if path is not None else os.environ.get(PUBLICATION_CONFIG_ENV, "")
    if not raw.strip():
        return None
    config_path = Path(raw)
    if not config_path.is_file():
        raise ValueError("publication config file missing")
    try:
        doc = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"publication config unreadable: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("publication config must be object")
    for key in ("version", "source", "citation", "researchReference"):
        value = doc.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"publication config missing {key}")
    if doc.get("wechat", WECHAT_LINE) != WECHAT_LINE:
        raise ValueError("publication config wechat must be exact: 请关注公众号锐多宝")
    coverage = doc.get("versionCoverage", "")
    if not isinstance(coverage, str):
        raise ValueError("publication config versionCoverage invalid")
    return {
        "version": doc["version"].strip(),
        "versionCoverage": coverage.strip(),
        "source": doc["source"].strip(),
        "citation": doc["citation"].strip(),
        "researchReference": doc["researchReference"].strip(),
        "wechat": WECHAT_LINE,
    }


def publication_citation_bytes(config):
    version_line = f"版本：{config['version']}"
    if config.get("versionCoverage"):
        version_line += f"（覆盖 {config['versionCoverage']} 年）"
    lines = [
        "CTAmap 数据来源、引用与说明",
        "",
        "【数据来源】",
        config["source"],
        version_line,
        "",
        "【引用】",
        config["citation"],
        "",
        "【说明】",
        config["researchReference"],
        config["wechat"],
        "",
    ]
    return ("\n".join(lines)).encode("utf-8")


def publication_readme_bytes(year, fmt, scope, base_readme, config):
    version_line = f"版本：{config['version']}"
    if config.get("versionCoverage"):
        version_line += f"（覆盖 {config['versionCoverage']} 年同一公开团队修订版）"
    info = (
        "\n\n--- 团队发布信息 ---\n"
        f"数据年份：{year}\n"
        f"{version_line}\n"
        f"格式/层：{str(fmt).upper()}；{scope}\n"
        f"数据来源：{config['source']}\n"
        f"地图研究参考说明：{config['researchReference']}\n"
        "引用：\n" + config["citation"] + "\n"
        + config["wechat"] + "\n"
    )
    return base_readme + info.encode("utf-8")


def _download_readme(year, title, license_text):
    return (
        f"CTAmap {year} {title}\n"
        "字段：" + ", ".join(FIELDS) + "\n"
        "坐标系：WGS84（EPSG:4326），二维经纬度；未做几何简化。\n"
        "SHP/KML/GeoJSON 为该层独立数据集的格式转换；缺失几何/缺码按源保留。\n"
        f"许可/归属：{license_text}\n"
    ).encode("utf-8")


def layer_readme(year, layer, license_text):
    return _download_readme(year, f"单层原精度下载（{layer}）", license_text)


def whole_year_readme(year, layers, license_text):
    return _download_readme(year, f"整年四层原精度下载（{layers}）", license_text)


def write_zip(target, entries):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, payload in entries:
            info = zipfile.ZipInfo(name, date_time=ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, payload)


def _sidecar_bytes(year, layer, records, geoms):
    states = [{"featureId": record["featureId"], "geometryState": _geom_state(geometry),
               "properties": {field: record[field] for field in FIELDS}}
              for record, geometry in zip(records, geoms)]
    payload = {"schemaVersion": 1, "kind": "ctamap-geometry-state-sidecar",
               "year": year, "layer": layer, "featureIdField": "featureId",
               "states": states,
               "note": "per-featureId state and eight public fields; restores lossy format rows"}
    return json.dumps(payload, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def build_single_layer_archives(converter, source, year, layer, staging, target_root, license_text):
    records, geoms = converter._read_layer(Path(source), year, layer)
    missing = [record for record, geometry in zip(records, geoms)
               if _geom_state(geometry) == "NULL"]
    base_readme = layer_readme(year, layer, license_text)
    publication_config = load_publication_config()
    base = f"CTAmap_{year}_{layer}"
    sidecar = _sidecar_bytes(year, layer, records, geoms)
    outputs = {}
    for fmt in ("shp", "kml", "geojson"):
        readme = (publication_readme_bytes(year, fmt, layer, base_readme, publication_config)
                  if publication_config else base_readme)
        entries = [("README.txt", readme)]
        if publication_config:
            entries.append(("CITATION.txt", publication_citation_bytes(publication_config)))
        if missing:
            entries.append((f"{base}_缺失几何清单.txt",
                            converter._missing_list_bytes(year, layer, missing)))
        if fmt == "shp":
            native_geoms = [None if _geom_state(g) == "EMPTY" else g for g in geoms]
            entries.extend(converter._shapefile_paths(Path(staging), year, layer, records, native_geoms))
            entries.append((f"{base}_geometry_states.json", sidecar))
        elif fmt == "kml":
            entries.append((f"{base}.kml", converter._kml_bytes(year, layer, records, geoms)))
            entries.append((f"{base}_geometry_states.json", sidecar))
        else:
            entries.append((f"{base}.geojson", converter._geojson_bytes(records, geoms)))
        target = Path(target_root) / admin_layer_key(year, layer, fmt)
        write_zip(target, entries)
        outputs[fmt] = target
    return records, geoms, missing, outputs


def _canonical_props(props):
    return {field: ("" if props.get(field) is None else
                    str(int(props[field])) if field == "year" else str(props[field]))
            for field in FIELDS}


def _expected_props(record):
    return _canonical_props(record)


def _zip_scan_token(archive):
    """Bind a CRC/scan result to a specific open ZipFile object and its central directory."""
    raw = getattr(archive, "fp", None)
    fp = getattr(raw, "raw", raw)
    handle = getattr(fp, "handle", None)
    try:
        import msvcrt
        fd = msvcrt.get_osfhandle(handle)
    except Exception:
        try:
            fd = fp.fileno() if hasattr(fp, "fileno") else None
        except Exception:
            fd = None
    entries = tuple((info.filename, int(info.header_offset), int(info.file_size),
                     int(info.compress_size), int(info.CRC)) for info in archive.infolist())
    fp = getattr(archive, "fp", None)
    try:
        if fp is not None and hasattr(fp, "fileno"):
            current = os.fstat(fp.fileno())
            return {
                "instanceId": id(archive), "filename": str(getattr(archive, "filename", "")),
                "osHandle": int(fd) if isinstance(fd, int) and fd >= 0 else None,
                "fileKey": (int(current.st_dev), int(current.st_ino), int(current.st_size),
                            int(current.st_mtime_ns)),
                "startDir": int(getattr(archive, "start_dir", -1)),
                "centralDirectoryEntries": entries,
            }
    except (OSError, ValueError):
        pass
    return {
        "instanceId": id(archive), "filename": str(getattr(archive, "filename", "")),
        "osHandle": int(fd) if isinstance(fd, int) and fd >= 0 else None,
        "fileKey": None,
        "startDir": int(getattr(archive, "start_dir", -1)),
        "centralDirectoryEntries": entries,
    }


def _read_zip_members_with_full_crc(archive, needed_names=None, cache_needed=True):
    """Validate all members from one open ZIP with bounded streaming reads."""
    infos = archive.infolist()
    needed = set(needed_names or [])
    members = []
    errors = []
    cached = {}
    chunk_size = 1024 * 1024
    for info in infos:
        try:
            total = 0
            chunks = []
            with archive.open(info) as stream:
                while True:
                    chunk = stream.read(chunk_size)
                    if not chunk:
                        break
                    total += len(chunk)
                    if cache_needed and info.filename in needed:
                        chunks.append(chunk)
            if cache_needed and info.filename in needed:
                cached[info.filename] = b"".join(chunks)
            if total != info.file_size:
                raise ValueError(f"member size mismatch: expected {info.file_size}, read {total}")
            members.append({"name": info.filename, "bytes": total,
                            "crc32": f"{info.CRC:08x}"})
        except Exception as exc:
            errors.append({"name": info.filename, "error": f"{type(exc).__name__}: {exc}"})
    report = {
        "zipPath": Path(str(getattr(archive, "filename", "open.zip"))).name,
        "allMembersRead": len(members) + len(errors) == len(infos),
        "memberCount": len(infos),
        "allMembersCrcOk": (len(errors) == 0 and len(members) == len(infos)),
        "fullZipCrcChecked": (len(errors) == 0 and len(members) == len(infos)),
        "members": members,
        "errors": errors,
        "scanToken": _zip_scan_token(archive),
    }
    if report["fullZipCrcChecked"]:
        archive._r11_crc_evidence = (report, _zip_scan_token(archive))
    return report, cached


def _require_open_scan_valid(archive, report):
    """Only accept a CRC report produced by, and still bound to, this open instance."""
    if not isinstance(report, dict) or not report.get("fullZipCrcChecked") or not report.get("allMembersCrcOk"):
        raise AssertionError("archive passed without a valid full ZIP CRC scan")
    evidence = getattr(archive, "_r11_crc_evidence", None)
    if not evidence or evidence[0] is not report:
        raise AssertionError("CRC report was not issued for this open ZipFile instance")
    current_token = _zip_scan_token(archive)
    if evidence[1] != current_token:
        raise AssertionError("open ZIP state changed after CRC scan")
    fp = getattr(archive, "fp", None)
    try:
        if fp is not None and hasattr(fp, "fileno"):
            stat_now = os.fstat(fp.fileno())
            key = (int(stat_now.st_dev), int(stat_now.st_ino), int(stat_now.st_size),
                   int(stat_now.st_mtime_ns))
            if key != evidence[1].get("fileKey"):
                raise AssertionError("open ZIP file content changed after CRC scan")
    except (AttributeError, OSError, TypeError):
        pass


def full_zip_crc_check(zip_path):
    """Validate all members from a path or the current open ZipFile instance."""
    if isinstance(zip_path, zipfile.ZipFile):
        report, _ = _read_zip_members_with_full_crc(zip_path, cache_needed=False)
        return report
    zip_path = Path(zip_path)
    with zipfile.ZipFile(zip_path) as archive:
        report, _ = _read_zip_members_with_full_crc(archive, cache_needed=False)
    report["zipPath"] = zip_path.name
    return report


def _small_parts_by_id(zip_path, payload_bytes, year, layer, checker):
    """Parse and validate the writer's SHP compatibility manifest.

    tools/annual_formats.py may drop rings GDAL misclassifies as holes and keeps
    the complete original geometry in ``<base>_small_parts.json``. The schema and
    the legitimacy rules here mirror qa/check_annual_formats.py so this pipeline
    accepts exactly the documents the official checker accepts, and nothing more.
    """
    from shapely.geometry import shape
    try:
        payload = json.loads(payload_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AssertionError(f"{zip_path.name}: invalid small parts manifest: {exc}")
    parts = payload.get("parts") if isinstance(payload, dict) else None
    if (not isinstance(payload, dict) or payload.get("year") != year or
            payload.get("level") != layer or not isinstance(parts, list) or not parts):
        raise AssertionError(f"{zip_path.name}: invalid small parts manifest header")
    by_id = {}
    for part in parts:
        if (not isinstance(part, dict) or set(part) != {"featureId", "geometry", "removed"} or
                not isinstance(part.get("featureId"), str) or not part["featureId"] or
                part["featureId"] in by_id):
            raise AssertionError(f"{zip_path.name}: invalid small parts residual record")
        removed = part.get("removed")
        if (not isinstance(removed, list) or not removed or
                any(item not in ("exterior", "hole") for item in removed)):
            raise AssertionError(f"{zip_path.name}: invalid small parts removed ring list")
        geometry = part.get("geometry")
        if checker is not None:
            try:
                checker.check_geojson_geometry(geometry, "small parts geometry")
            except ValueError as exc:
                raise AssertionError(f"{zip_path.name}: invalid small parts geometry: {exc}")
        by_id[part["featureId"]] = {"geometry": shape(geometry),
                                    "removed": list(removed)}
    return by_id


def _validate_small_parts_restore(zip_path, fid, actual, residual):
    """Accept a sidecar substitution only for genuinely collapsed rings.

    Every ring the manifest declares removed must be an actual ring of the
    restored original geometry, absent from the SHP readback, and degenerate
    (< 1e-14 deg2). Nothing else may differ between the SHP and the original.
    This is the same rule qa/check_annual_formats.py applies.
    """
    import shapely
    from shapely.geometry import Polygon
    restored = residual["geometry"]
    declared = residual["removed"]
    if _geom_state(restored) != "GEOMETRY" or restored.geom_type not in ("Polygon", "MultiPolygon"):
        raise AssertionError(f"{zip_path.name}: small parts geometry unusable for {fid}")
    if actual is None or _geom_state(actual) != "GEOMETRY":
        raise AssertionError(f"{zip_path.name}: small parts need SHP geometry for {fid}")

    def same_ring(a, b):
        return bool(shapely.equals_exact(shapely.normalize(a), shapely.normalize(b), 0.0))

    original_parts = [restored] if restored.geom_type == "Polygon" else list(restored.geoms)
    actual_parts = [actual] if actual.geom_type == "Polygon" else list(actual.geoms)
    unused = list(actual_parts)
    removed = []
    for polygon in original_parts:
        match = next((i for i, candidate in enumerate(unused)
                      if same_ring(polygon.exterior, candidate.exterior)), None)
        if match is None:
            if Polygon(polygon.exterior).area >= 1e-14:
                raise AssertionError(f"{zip_path.name}: small parts removed normal exterior for {fid}")
            removed.append("exterior")
            continue
        candidate = unused.pop(match)
        holes = list(candidate.interiors)
        for ring in polygon.interiors:
            hit = next((i for i, hole in enumerate(holes) if same_ring(ring, hole)), None)
            if hit is None:
                if Polygon(ring).area >= 1e-14:
                    raise AssertionError(f"{zip_path.name}: small parts removed normal hole for {fid}")
                removed.append("hole")
            else:
                holes.pop(hit)
        if holes:
            raise AssertionError(f"{zip_path.name}: small parts added or changed holes for {fid}")
    if unused:
        raise AssertionError(f"{zip_path.name}: small parts added or changed parts for {fid}")
    if not removed or sorted(removed) != sorted(declared):
        raise AssertionError(f"{zip_path.name}: small parts removed ring declaration mismatch for {fid}")


def restore_layer_archive(zip_path, fmt, year, layer, checker=None,
                          archive_obj=None, crc_report=None):
    """Parse normal ZIP package and restore all feature states by featureId.

    Full ZIP CRC validation is performed over all members from the same open
    ZipFile handle; callers verifying several layers in one archive can pass
    archive_obj/crc_report from a single full pass.
    """
    import pyogrio
    from shapely.geometry import MultiPolygon, shape
    zip_path = Path(zip_path)
    base = f"CTAmap_{year}_{layer}"
    suffix = {"shp": ".shp", "kml": ".kml", "geojson": ".geojson"}[fmt]
    member = base + suffix
    sidecar_name = f"{base}_geometry_states.json"
    small_parts_name = f"{base}_small_parts.json"
    needed = {member} if fmt == "geojson" else {member, sidecar_name}
    if fmt == "shp":
        needed.update({base + ext for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg")})
        needed.add(small_parts_name)
    own_archive = archive_obj is None
    archive = zipfile.ZipFile(zip_path) if own_archive else archive_obj
    try:
        if crc_report is None:
            crc_report, cached = _read_zip_members_with_full_crc(archive, needed)
            _require_open_scan_valid(archive, crc_report)
        else:
            _require_open_scan_valid(archive, crc_report)
            names_available = {info.filename for info in archive.infolist()}
            cached = {name: archive.read(name) for name in needed if name in names_available}
        if not crc_report.get("fullZipCrcChecked") or not crc_report.get("allMembersCrcOk"):
            raise AssertionError(f"{zip_path.name}: full ZIP CRC check failed: {crc_report.get('errors')}")
        names = {info.filename for info in archive.infolist()}
        if member not in names:
            raise AssertionError(f"{zip_path.name}: missing member {member}")
        crc_meta = {"fullZipCrcChecked": True, "fullZipCrcMemberCount": crc_report["memberCount"],
                    "fullZipCrcAllMembersOk": True,
                    "fullZipCrcErrors": crc_report["errors"]}
        if fmt == "geojson":
            raw = json.loads(cached[member].decode("utf-8-sig"))
            if raw.get("type") != "FeatureCollection" or not isinstance(raw.get("features"), list):
                raise AssertionError(f"{zip_path.name}: invalid GeoJSON collection")
            rows = []
            for feature in raw["features"]:
                if feature.get("type") != "Feature":
                    raise AssertionError(f"{zip_path.name}: invalid GeoJSON feature")
                props = _canonical_props(feature.get("properties") or {})
                geometry_node = feature.get("geometry")
                geometry = None if geometry_node is None else shape(geometry_node)
                rows.append({"properties": props, "geometry": geometry,
                             "geometryState": _geom_state(geometry),
                             "featureId": props.get("featureId"), "source": "native-geojson"})
            return {"rows": rows, "nativeReaderRows": len(rows),
                    "sidecarRecoveredRows": 0, "geometryStatePreserved": True,
                    "nativeReadback": {"reader": "GeoJSON native", "rows": len(rows),
                                       "losslessForNullAndEmpty": True},
                    "sidecarRecovery": {"performed": False},
                    **crc_meta}
        if sidecar_name not in names:
            raise AssertionError(f"{zip_path.name}: missing geometry sidecar {sidecar_name}")
        sidecar = json.loads(cached[sidecar_name].decode("utf-8-sig"))
        states = sidecar.get("states")
        if (sidecar.get("kind") != "ctamap-geometry-state-sidecar" or
                sidecar.get("year") != year or sidecar.get("layer") != layer or
                sidecar.get("featureIdField") != "featureId" or
                not isinstance(states, list) or not states):
            raise AssertionError(f"{zip_path.name}: invalid geometry sidecar")
        sidecar_by_id = {}
        for item in states:
            fid = item.get("featureId")
            if not isinstance(fid, str) or not fid or fid in sidecar_by_id:
                raise AssertionError(f"{zip_path.name}: invalid sidecar featureId")
            if item.get("geometryState") not in ("NULL", "EMPTY", "GEOMETRY"):
                raise AssertionError(f"{zip_path.name}: invalid sidecar state")
            if (not isinstance(item.get("properties"), dict) or
                    set(item["properties"]) != set(FIELDS)):
                raise AssertionError(f"{zip_path.name}: sidecar properties incomplete")
            if item["properties"].get("featureId") != fid:
                raise AssertionError(f"{zip_path.name}: sidecar featureId binding mismatch")
            sidecar_by_id[fid] = item
        if fmt == "shp":
            native = {}
            for raw_props, actual in checker.shp_records(archive, member, zip_path):
                props = _canonical_props(checker.canonical(raw_props))
                fid = props.get("featureId")
                if fid in native:
                    raise AssertionError(f"{zip_path.name}: duplicate native SHP featureId {fid}")
                native[fid] = {"props": props, "geometry": actual}
            small_parts = {}
            if small_parts_name in names:
                small_parts = _small_parts_by_id(zip_path, cached[small_parts_name], year,
                                                 layer, checker)
                unknown = set(small_parts) - set(native)
                if unknown:
                    raise AssertionError(f"{zip_path.name}: small parts reference missing SHP "
                                         f"features {sorted(unknown)[:5]}")
                for fid in small_parts:
                    state = sidecar_by_id[fid]["geometryState"] if fid in sidecar_by_id else None
                    if state != "GEOMETRY":
                        raise AssertionError(f"{zip_path.name}: small parts feature {fid} is not "
                                             f"GEOMETRY in the geometry sidecar")
            restored = []
            recovered = 0
            small_restored = 0
            small_ids = []
            for fid, item in sidecar_by_id.items():
                state = item["geometryState"]
                expected = _canonical_props(item["properties"])
                if fid in native:
                    if native[fid]["props"] != expected:
                        raise AssertionError(f"{zip_path.name}: SHP properties differ for {fid}")
                    actual = native[fid]["geometry"]
                    if state == "NULL":
                        if actual is not None:
                            raise AssertionError(f"{zip_path.name}: SHP expected null shape for {fid}")
                        geometry = None
                    elif state == "EMPTY":
                        if _geom_state(actual) not in ("NULL", "EMPTY"):
                            raise AssertionError(f"{zip_path.name}: SHP expected null shape for EMPTY {fid}")
                        geometry = MultiPolygon()
                    else:
                        if _geom_state(actual) != "GEOMETRY":
                            raise AssertionError(f"{zip_path.name}: SHP sidecar declares GEOMETRY without geometry {fid}")
                        residual = small_parts.get(fid)
                        if residual is None:
                            geometry = actual
                        else:
                            # GDAL collapsed a degenerate ring; the writer kept the
                            # original geometry in <base>_small_parts.json. Restore it
                            # only if the difference is exactly the declared collapsed
                            # rings, then let the caller compare against the source.
                            _validate_small_parts_restore(zip_path, fid, actual, residual)
                            geometry = residual["geometry"]
                            small_restored += 1
                            small_ids.append(fid)
                else:
                    recovered += 1
                    if state == "NULL":
                        geometry = None
                    elif state == "EMPTY":
                        geometry = MultiPolygon()
                    else:
                        raise AssertionError(f"{zip_path.name}: SHP dropped nonempty geometry {fid}")
                restored.append({"properties": expected, "featureId": fid,
                                 "geometry": geometry, "geometryState": state,
                                 "source": "shp-native" if fid in native else "shp-sidecar"})
            if set(native) - set(sidecar_by_id):
                raise AssertionError(f"{zip_path.name}: native SHP rows missing in sidecar")
            if small_restored != len(small_parts):
                raise AssertionError(f"{zip_path.name}: small parts not fully applied")
            return {"rows": restored, "nativeReaderRows": len(native),
                    "sidecarRecoveredRows": recovered, "geometryStatePreserved": True,
                    "smallPartsRestoredRows": small_restored,
                    "smallPartsRestoredFeatureIds": small_ids,
                    "nativeReadback": {"reader": "GDAL/OGR Shapefile", "rows": len(native),
                                       "geometryMergesEmptyAndNull": True,
                                       "losslessWithoutSidecar": False},
                    "sidecarRecovery": {"performed": True, "recoveredRows": recovered,
                                        "allEightFieldsBound": True,
                                        "statesFromSidecar": True,
                                        "smallPartsPerformed": bool(small_restored),
                                        "smallPartsRestoredRows": small_restored},
                    **crc_meta}
        if fmt == "kml":
            xml_by_id = {}
            for raw_props, actual in checker.kml_records(archive, member):
                props = _canonical_props(checker.canonical(raw_props))
                fid = props.get("featureId")
                if fid in xml_by_id:
                    raise AssertionError(f"{zip_path.name}: duplicate XML KML featureId {fid}")
                xml_by_id[fid] = {"props": props, "geometry": actual}
            native_rows = -1
            try:
                frame = pyogrio.read_dataframe(
                    "/vsizip/" + zip_path.resolve().as_posix() + "/" + member,
                    on_invalid="raise")
                native_rows = len(frame)
            except Exception:
                pass
            restored = []
            recovered = 0
            for fid, item in sidecar_by_id.items():
                state = item["geometryState"]
                expected = _canonical_props(item["properties"])
                if fid in xml_by_id:
                    if xml_by_id[fid]["props"] != expected:
                        raise AssertionError(f"{zip_path.name}: KML XML properties differ for {fid}")
                    actual = xml_by_id[fid]["geometry"]
                    if state == "NULL":
                        if actual is not None:
                            raise AssertionError(f"{zip_path.name}: KML XML unexpected geometry for NULL {fid}")
                        geometry = None
                    elif state == "EMPTY":
                        if _geom_state(actual) not in ("NULL", "EMPTY"):
                            raise AssertionError(f"{zip_path.name}: KML XML unexpected geometry for EMPTY {fid}")
                        geometry = MultiPolygon()
                    else:
                        if _geom_state(actual) != "GEOMETRY":
                            raise AssertionError(f"{zip_path.name}: KML sidecar declares GEOMETRY without geometry {fid}")
                        geometry = actual
                else:
                    recovered += 1
                    if state == "NULL":
                        geometry = None
                    elif state == "EMPTY":
                        geometry = MultiPolygon()
                    else:
                        raise AssertionError(f"{zip_path.name}: KML dropped nonempty geometry {fid}")
                restored.append({"properties": expected, "featureId": fid,
                                 "geometry": geometry, "geometryState": state,
                                 "source": "kml-xml" if fid in xml_by_id else "kml-sidecar"})
            if set(xml_by_id) - set(sidecar_by_id):
                raise AssertionError(f"{zip_path.name}: KML XML rows missing in sidecar")
            return {"rows": restored, "xmlPlacemarks": len(xml_by_id),
                    "nativeKmlReaderRows": native_rows, "sidecarRecoveredRows": recovered,
                    "geometryStatePreserved": True,
                    "nativeReadback": {"xmlPlacemarks": len(xml_by_id),
                                       "mainstreamReader": "GDAL KML",
                                       "mainstreamRows": native_rows,
                                       "mainstreamLossless": False},
                    "sidecarRecovery": {"performed": True, "recoveredRows": recovered,
                                        "allEightFieldsBound": True,
                                        "statesFromSidecar": True},
                    **crc_meta}
    finally:
        if own_archive:
            archive.close()
    raise ValueError(f"unknown archive format: {fmt}")


def verify_layer_archive(checker, zip_path, fmt, year, layer, records, geoms,
                         archive_obj=None, crc_report=None):
    restored = restore_layer_archive(zip_path, fmt, year, layer, checker=checker,
                                     archive_obj=archive_obj, crc_report=crc_report)
    rows = restored["rows"]
    if len(rows) != len(records):
        raise AssertionError(f"{Path(zip_path).name}: restored row count {len(rows)} != {len(records)}")
    by_id = {row["featureId"]: row for row in rows}
    if len(by_id) != len(rows):
        raise AssertionError(f"{Path(zip_path).name}: duplicate restored featureId")
    for record, geometry in zip(records, geoms):
        row = by_id.get(record["featureId"])
        if row is None:
            raise AssertionError(f"{Path(zip_path).name}: missing featureId {record['featureId']}")
        if row["properties"] != _expected_props(record):
            raise AssertionError(f"{Path(zip_path).name}: properties differ for {record['featureId']}")
        if _geom_state(row["geometry"]) != _geom_state(geometry):
            raise AssertionError(f"{Path(zip_path).name}: geometry state differs for {record['featureId']}")
        if _geom_state(geometry) == "GEOMETRY" and not same_geometry(row["geometry"], geometry):
            raise AssertionError(f"{Path(zip_path).name}: geometry differs for {record['featureId']}")
    return {"features": len(rows), "restoredRows": len(rows),
            "nativeRows": restored.get("nativeReaderRows", restored.get("xmlPlacemarks", len(rows))),
            "sidecarRecoveredRows": restored.get("sidecarRecoveredRows", 0),
            "smallPartsRestoredRows": restored.get("smallPartsRestoredRows", 0),
            "smallPartsRestoredFeatureIds": restored.get("smallPartsRestoredFeatureIds", []),
            "fullZipCrcChecked": restored.get("fullZipCrcChecked"),
            "fullZipCrcAllMembersOk": restored.get("fullZipCrcAllMembersOk"),
            "fullZipCrcMemberCount": restored.get("fullZipCrcMemberCount")}


def prepare_fresh_root(root):
    root = Path(root)
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"output root is not empty; refusing duplicate/derived overwrite: {root}")
    root.mkdir(parents=True, exist_ok=True)
    return root


def verify_maritime_segments_geometry(geometry, expected_segment, label):
    if geometry is None or geometry.geom_type != "LineString":
        raise AssertionError(f"{label}: maritime geometry is not LineString")
    points = list(geometry.coords)
    if len(points) != len(expected_segment):
        raise AssertionError(f"{label}: maritime vertex count mismatch")
    for point, expected in zip(points, expected_segment):
        if float(point[0]) != float(expected[0]) or float(point[1]) != float(expected[1]):
            raise AssertionError(f"{label}: maritime coordinate mismatch")


def verify_maritime_archive(zip_path, fmt, segments):
    import pyogrio
    zip_path = Path(zip_path)
    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
    if fmt == "shp":
        if "maritime.shp" not in names:
            raise AssertionError(f"{zip_path.name}: missing maritime.shp")
        uri = "/vsizip/" + zip_path.resolve().as_posix() + "/maritime.shp"
        frame = pyogrio.read_dataframe(uri, encoding="UTF-8", on_invalid="raise")
        if len(frame) != 10:
            raise AssertionError(f"{zip_path.name}: maritime shp rows != 10")
        for index, (_, row) in enumerate(frame.iterrows()):
            verify_maritime_segments_geometry(row[frame.geometry.name], segments[index],
                                              f"{zip_path.name} shp {index}")
    elif fmt == "kml":
        with zipfile.ZipFile(zip_path) as archive:
            if "maritime.kml" not in names:
                raise AssertionError(f"{zip_path.name}: missing maritime.kml")
            root = ET.fromstring(archive.read("maritime.kml"))
        placemarks = root.findall(".//k:Placemark", KML_NS)
        if len(placemarks) != 10:
            raise AssertionError(f"{zip_path.name}: maritime kml placemarks != 10")
        for index, placemark in enumerate(placemarks):
            line = placemark.find("k:LineString", KML_NS)
            if line is None:
                raise AssertionError(f"{zip_path.name}: maritime kml missing LineString")
            coords = (line.findtext("k:coordinates", default="", namespaces=KML_NS) or "").split()
            points = [(float(token.split(",")[0]), float(token.split(",")[1])) for token in coords]
            if len(points) != len(segments[index]):
                raise AssertionError(f"{zip_path.name}: maritime kml vertex mismatch")
            for point, expected in zip(points, segments[index]):
                if point[0] != expected[0] or point[1] != expected[1]:
                    raise AssertionError(f"{zip_path.name}: maritime kml coordinate mismatch")
    else:
        with zipfile.ZipFile(zip_path) as archive:
            if "maritime.geojson" not in names:
                raise AssertionError(f"{zip_path.name}: missing maritime.geojson")
            payload = json.loads(archive.read("maritime.geojson").decode("utf-8"))
        features = payload.get("features", [])
        if payload.get("type") != "FeatureCollection" or len(features) != 10:
            raise AssertionError(f"{zip_path.name}: maritime geojson feature count != 10")
        for index, feature in enumerate(features):
            geom = feature.get("geometry", {})
            if geom.get("type") != "LineString":
                raise AssertionError(f"{zip_path.name}: maritime geojson not LineString")
            points = [(float(p[0]), float(p[1])) for p in geom.get("coordinates", [])]
            if len(points) != len(segments[index]):
                raise AssertionError(f"{zip_path.name}: maritime geojson vertex mismatch")
            for point, expected in zip(points, segments[index]):
                if point[0] != expected[0] or point[1] != expected[1]:
                    raise AssertionError(f"{zip_path.name}: maritime geojson coordinate mismatch")
    return {"features": 10, "vertices": 199}


def validate_maritime_metadata(metadata_path, maritime_root=None, expected_year=None,
                               source_segments_path=None):
    """Verify frozen r2 metadata/object bindings and actual pointwise geometry."""
    import pyogrio
    metadata_path = Path(metadata_path).resolve(strict=True)
    root = Path(maritime_root).resolve() if maritime_root else metadata_path.parent.resolve()
    meta = read_json(metadata_path)
    if meta.get("layer") != "maritime":
        raise ValueError("maritime metadata layer mismatch")
    if expected_year is not None and meta.get("year") is not None and meta.get("year") != expected_year:
        raise ValueError("maritime metadata explicit year mismatch")
    if meta.get("geometryType") not in ("LineString", "LINESTRING"):
        raise ValueError("maritime metadata geometryType must be LineString")
    if meta.get("featureCount") != 10 or meta.get("vertexCount") != 199:
        raise ValueError("maritime metadata count must be 10/199")
    if meta.get("materialVersion") != MARITIME_VERSION:
        raise ValueError("maritime materialVersion is not the locked immutable version")
    if not isinstance(meta.get("materialVersion"), str) or not meta["materialVersion"]:
        raise ValueError("maritime metadata materialVersion missing")
    temporal = meta.get("temporal") or {}
    if temporal.get("historicalUse") is not False:
        raise ValueError("maritime metadata must be shared modern, not historical measurement")
    source = meta.get("source") or {}
    if not isinstance(source.get("sha256"), str) or not HASH.fullmatch(source["sha256"]):
        raise ValueError("maritime metadata source sha256 missing")
    if not isinstance(source.get("license"), str) or not source["license"].strip():
        raise ValueError("maritime metadata license missing")
    review = meta.get("licenseReview") or {}
    if not review.get("officialReviewStatus") or not review.get("officialReviewNote"):
        raise ValueError("maritime metadata official review status/note missing")
    formats = (meta.get("api") or {}).get("formats")
    if not isinstance(formats, dict) or set(formats) != set(FORMATS):
        raise ValueError("maritime metadata formats incomplete")
    storage = meta.get("storage")
    if not isinstance(storage, dict) or not isinstance(storage.get("objects"), dict):
        raise ValueError("maritime storage.objects missing or null")
    if storage["objects"] != formats:
        raise ValueError("maritime storage objects differ from API formats")
    if maritime_object_manifest_sha(formats) != MARITIME_OBJECT_MANIFEST_SHA256:
        raise ValueError("maritime object manifest digest mismatch; changed attribution/content requires new immutable materialVersion/key")
    attribution_text = (meta.get("attribution") or {}).get("text")
    if not isinstance(attribution_text, str) or not attribution_text:
        raise ValueError("maritime metadata attribution text missing")
    for token in ("现代参考", "historicalUse=false", "CC BY", source["sha256"]):
        if token not in attribution_text:
            raise ValueError(f"maritime attribution text missing token: {token}")
    object_checks, paths = {}, {}
    for fmt in FORMATS:
        info = formats[fmt]
        if not isinstance(info, dict):
            raise ValueError(f"maritime format metadata invalid: {fmt}")
        key = safe_rel_key(info.get("key"))
        if (type(info.get("bytes")) is not int or info["bytes"] <= 0 or
                not isinstance(info.get("sha256"), str) or not HASH.fullmatch(info["sha256"])):
            raise ValueError(f"maritime format binding invalid: {fmt}")
        path = safe_resolve(root, key)
        if not path.is_file():
            raise ValueError(f"maritime object missing: {key}")
        actual_size, actual_sha = path.stat().st_size, sha256(path)
        if actual_size != info["bytes"] or actual_sha != info["sha256"]:
            raise ValueError(f"maritime object size/SHA mismatch: {key}")
        paths[fmt] = path
        object_checks[fmt] = {"key": key, "bytes": actual_size, "sha256": actual_sha, "match": True}
    segments_path = (Path(source_segments_path) if source_segments_path
                     else root / "source" / "maritime_segments.json")
    if not segments_path.is_file():
        raise ValueError("maritime source segments missing; cannot prove same-source geometry")
    segment_doc = read_json(segments_path)
    segments = segment_doc.get("segments")
    if not isinstance(segments, list) or len(segments) != 10 or sum(len(s) for s in segments) != 199:
        raise ValueError("maritime source segments invalid")
    validate_registered_layers(paths["gpkg"], ["maritime"], {"maritime": "LINESTRING"})
    frame = pyogrio.read_dataframe(paths["gpkg"], layer="maritime", on_invalid="raise")
    if len(frame) != 10:
        raise ValueError("maritime GPKG feature count != 10")
    for index, (_, row) in enumerate(frame.iterrows()):
        verify_maritime_segments_geometry(row[frame.geometry.name], segments[index],
                                          f"maritime gpkg {index}")
    registry = registered_feature_layers(paths["gpkg"])
    if (registry["maritime"].get("description") or "") != attribution_text:
        raise ValueError("maritime GPKG gpkg_contents.description attribution mismatch")
    for fmt in ("shp", "kml", "geojson"):
        verify_maritime_archive(paths[fmt], fmt, segments)
    return {
        "metadata": meta, "root": str(root), "formats": object_checks,
        "paths": {k: str(v) for k, v in paths.items()}, "segments": segments,
        "attributionText": attribution_text, "materialVersion": meta["materialVersion"],
        "sourceSha256": source["sha256"], "license": source["license"],
        "licenseReview": review, "temporal": temporal,
    }


SHARED_MANIFEST_SCHEMA = "ctamap.maritime-release-zips-successor.v2"
SHARED_WECHAT_LINE = "请关注公众号锐多宝"
SHARED_LOCKED_GPKG_SHA = "bea2930ef9e37b2485b213fa60375c30290d9d7c86bede4944fce917bd745ec5"
SHARED_ZIP_FORMATS = ("shp", "kml", "geojson")
SHARED_LOCKED_GPKG_BYTES = 106496


def _shared_manifest_payload(doc):
    return {
        "schema": "ctamap.maritime-release-zips.objects.v2",
        "sourceMaterialVersion": doc.get("sourceMaterialVersion"),
        "sourceObjectManifestSha256": doc.get("sourceObjectManifestSha256"),
        "sourceGpkgSha256": doc.get("sourceGpkgSha256"),
        "sourceGpkgBytes": doc.get("sourceGpkgBytes"),
        "source": doc.get("source"),
        "declaration": doc.get("declaration"),
        "geometry": doc.get("geometry"),
        "allYearsShared": doc.get("allYearsShared"),
        "originalMembers": doc.get("originalMembers"),
        "attachments": doc.get("attachments"),
        "formats": doc.get("formats"),
    }


def shared_manifest_public_block(doc):
    return {
        "schema": SHARED_MANIFEST_SCHEMA,
        "releaseVersion": doc.get("releaseVersion"),
        "releaseObjectManifestSha256": doc.get("releaseObjectManifestSha256"),
        "sourceMaterialVersion": doc.get("sourceMaterialVersion"),
        "sourceObjectManifestSha256": doc.get("sourceObjectManifestSha256"),
        "sourceGpkgSha256": doc.get("sourceGpkgSha256"),
        "sourceGpkgBytes": doc.get("sourceGpkgBytes"),
        "source": doc.get("source"),
        "declaration": doc.get("declaration"),
        "geometry": doc.get("geometry"),
        "allYearsShared": doc.get("allYearsShared"),
        "attachments": doc.get("attachments"),
    }


def validate_shared_maritime_manifest(manifest_path, expected_sha256, maritime):
    manifest_path = Path(manifest_path)
    if not manifest_path.is_file():
        raise ValueError("shared maritime manifest missing")
    if not isinstance(expected_sha256, str) or not HASH.fullmatch(expected_sha256):
        raise ValueError("shared maritime manifest sha invalid")
    actual_sha = sha256(manifest_path)
    if actual_sha != expected_sha256:
        raise ValueError("shared maritime manifest sha mismatch")
    try:
        doc = read_json(manifest_path)
    except Exception as exc:
        raise ValueError(f"shared maritime manifest unreadable: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schema") != SHARED_MANIFEST_SCHEMA:
        raise ValueError("shared maritime manifest schema invalid")
    if doc.get("sourceMaterialVersion") != MARITIME_VERSION:
        raise ValueError("shared manifest sourceMaterialVersion mismatch")
    if doc.get("sourceObjectManifestSha256") != MARITIME_OBJECT_MANIFEST_SHA256:
        raise ValueError("shared manifest sourceObjectManifestSha256 mismatch")
    baseline_meta = (maritime or {}).get("metadata") or {}
    baseline_formats = (baseline_meta.get("api") or {}).get("formats") or {}
    baseline_gpkg = baseline_formats.get("gpkg") or {}
    if (doc.get("sourceGpkgSha256") != baseline_gpkg.get("sha256")
            or doc.get("sourceGpkgBytes") != baseline_gpkg.get("bytes")
            or doc.get("sourceGpkgSha256") != SHARED_LOCKED_GPKG_SHA
            or doc.get("sourceGpkgBytes") != SHARED_LOCKED_GPKG_BYTES):
        raise ValueError("shared manifest original GPKG pin mismatch")
    geometry = doc.get("geometry")
    if geometry != {"featureCount": 10, "vertexCount": 199, "gpkgUnchanged": True}:
        raise ValueError("shared manifest geometry 10/199 invalid")
    if doc.get("allYearsShared") is not True:
        raise ValueError("shared manifest allYearsShared invalid")
    source = doc.get("source")
    if not isinstance(source, dict):
        raise ValueError("shared manifest source declaration invalid")
    for key in ("dataset", "file", "sha256", "license", "attributionSha256", "officialReviewStatus"):
        if not isinstance(source.get(key), str) or not source[key].strip():
            raise ValueError(f"shared manifest source.{key} missing")
    if not HASH.fullmatch(source["sha256"]) or source["sha256"] != (baseline_meta.get("source") or {}).get("sha256"):
        raise ValueError("shared manifest source sha mismatch")
    if not HASH.fullmatch(source["attributionSha256"]):
        raise ValueError("shared manifest attribution sha invalid")
    declaration = doc.get("declaration")
    if (not isinstance(declaration, dict) or declaration.get("researchReference") is not True
            or declaration.get("wechatText") != SHARED_WECHAT_LINE
            or declaration.get("preserveOriginalFormatReadme") is not True
            or declaration.get("attachmentsIncludeSource") is not True):
        raise ValueError("shared manifest declaration invalid")
    payload = _shared_manifest_payload(doc)
    rec_sha = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":")).encode("utf-8")).hexdigest()
    if rec_sha != doc.get("releaseObjectManifestSha256"):
        raise ValueError("shared manifest releaseObjectManifestSha256 mismatch")
    release_version = doc.get("releaseVersion")
    if not isinstance(release_version, str) or release_version != "maritime-publiczip-v1-" + rec_sha[:12]:
        raise ValueError("shared manifest releaseVersion immutable key version mismatch")
    if not isinstance(doc.get("attachments"), list) or not doc["attachments"]:
        raise ValueError("shared manifest attachments missing")
    attachments = {}
    for item in doc["attachments"]:
        if not isinstance(item, dict) or set(item) != {"arcname", "bytes", "sha256"}:
            raise ValueError("shared manifest attachment entry invalid")
        arc = item["arcname"]
        if not isinstance(arc, str) or not arc or "/" in arc or "\\" in arc or arc in attachments:
            raise ValueError("shared manifest attachment arcname invalid")
        if type(item["bytes"]) is not int or item["bytes"] <= 0 or not isinstance(item["sha256"], str) or not HASH.fullmatch(item["sha256"]):
            raise ValueError("shared manifest attachment pin invalid")
        attachments[arc] = item
    if set(attachments) != {"CITATION.txt", "README.txt"}:
        raise ValueError("shared manifest attachments must be CITATION.txt and README.txt")
    original_members = doc.get("originalMembers")
    formats = doc.get("formats")
    if not isinstance(original_members, dict) or set(original_members) != set(SHARED_ZIP_FORMATS):
        raise ValueError("shared manifest originalMembers missing")
    if not isinstance(formats, dict) or set(formats) != set(SHARED_ZIP_FORMATS):
        raise ValueError("shared manifest formats missing")
    root = manifest_path.parent
    for fmt in SHARED_ZIP_FORMATS:
        pin = formats[fmt]
        if not isinstance(pin, dict) or set(pin) != {"key", "bytes", "sha256"}:
            raise ValueError(f"shared manifest format pin invalid: {fmt}")
        expected_key = f"objects/{fmt}/maritime.{fmt}.zip"
        if pin["key"] != expected_key:
            raise ValueError(f"shared manifest format key version/name invalid: {fmt}")
        if type(pin["bytes"]) is not int or pin["bytes"] <= 0 or not isinstance(pin["sha256"], str) or not HASH.fullmatch(pin["sha256"]):
            raise ValueError(f"shared manifest format pin invalid: {fmt}")
        release_path = root / expected_key
        if not release_path.is_file() or release_path.stat().st_size != pin["bytes"] or sha256(release_path) != pin["sha256"]:
            raise ValueError(f"shared manifest release zip file mismatch: {fmt}")
        members_list = original_members[fmt]
        if not isinstance(members_list, list) or not members_list:
            raise ValueError(f"shared manifest originalMembers invalid: {fmt}")
        member_pins = {}
        for m in members_list:
            if not isinstance(m, dict) or set(m) != {"name", "bytes", "sha256"}:
                raise ValueError(f"shared manifest original member pin invalid: {fmt}")
            name = m["name"]
            if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in member_pins:
                raise ValueError(f"shared manifest original member name invalid: {fmt}")
            if type(m["bytes"]) is not int or m["bytes"] <= 0 or not isinstance(m["sha256"], str) or not HASH.fullmatch(m["sha256"]):
                raise ValueError(f"shared manifest original member pin invalid: {fmt}")
            member_pins[name] = m
        if "ATTRIBUTION.txt" not in member_pins or member_pins["ATTRIBUTION.txt"]["sha256"] != source["attributionSha256"]:
            raise ValueError(f"shared manifest attribution member pin mismatch: {fmt}")
        expected_exts = {"shp": (".shp", ".shx", ".dbf", ".prj", ".cpg"),
                         "kml": (".kml",), "geojson": (".geojson",)}[fmt]
        for ext in expected_exts:
            if not any(name.lower().endswith(ext) for name in member_pins):
                raise ValueError(f"shared manifest original geometry member missing: {fmt}/{ext}")
        with zipfile.ZipFile(release_path) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ValueError(f"shared release zip has duplicate members: {fmt}")
            expected_names = set(member_pins) | set(attachments)
            if set(names) != expected_names:
                raise ValueError(f"shared release zip member set mismatch: {fmt}")
            for name, m in member_pins.items():
                data = archive.read(name)
                if len(data) != m["bytes"] or hashlib.sha256(data).hexdigest() != m["sha256"]:
                    raise ValueError(f"shared release zip original member mismatch: {fmt}/{name}")
            for arc, a_pin in attachments.items():
                data = archive.read(arc)
                if len(data) != a_pin["bytes"] or hashlib.sha256(data).hexdigest() != a_pin["sha256"]:
                    raise ValueError(f"shared release zip attachment pin mismatch: {fmt}/{arc}")
                try:
                    archive.read(arc).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"shared release zip attachment not UTF-8: {fmt}/{arc}") from exc
    # Wechat exact line must appear in both attachments in each release zip (all formats share exact text).
    with zipfile.ZipFile(root / formats["shp"]["key"]) as archive:
        for arc in ("CITATION.txt", "README.txt"):
            text = archive.read(arc).decode("utf-8")
            if SHARED_WECHAT_LINE not in text.splitlines():
                raise ValueError(f"shared release attachment missing exact wechat line: {arc}")
    return {"doc": doc, "root": root, "path": manifest_path, "sha256": actual_sha,
            "publicBlock": shared_manifest_public_block(doc)}


def build_admin_layer_set(legacy_index_path, year, derived_root, work_dir,
                          builder_receipt_path, admission_manifest_path,
                          legacy_root=None, legacy_gpkg=None,
                          effective_source_path=None, approval_id=None,
                          synthetic_fixture=False, raw_source_path=None,
                          builder_identity_comparison_path=None,
                          trusted_manifest_path=None, trusted_manifest_sha256=None):
    """Admin layer interface bound to frozen builder receipt + lock + raw three-state source."""
    if bool(trusted_manifest_path) != bool(trusted_manifest_sha256):
        raise ValueError("trusted manifest path and sha256 must be supplied together")
    if trusted_manifest_sha256 is not None and not HASH.fullmatch(str(trusted_manifest_sha256)):
        raise ValueError("trusted manifest sha256 invalid")
    trusted_proof_doc = None
    trusted_proof_sha = None
    trusted_proof_path = None
    if builder_identity_comparison_path is not None:
        trusted_proof_path = Path(builder_identity_comparison_path).resolve(strict=True)
        trusted_proof_doc = read_json(trusted_proof_path)
        trusted_proof_sha = sha256(trusted_proof_path)
    if raw_source_path is not None:
        raw_resolved = Path(raw_source_path).resolve(strict=True)
        if effective_source_path is not None and Path(effective_source_path).resolve() != raw_resolved:
            raise ValueError("raw source and effective source differ")
        effective_source_path = str(raw_resolved)
    chain = verify_legacy_generation_chain(
        legacy_index_path, year, legacy_root, builder_receipt_path, admission_manifest_path,
        effective_source_path=effective_source_path)
    locked = chain["lockedLegacy"]
    lock_synthetic = bool(chain["admissionLock"].get("syntheticFixture", False))
    if lock_synthetic and not synthetic_fixture:
        raise ValueError("synthetic admission lock requires --synthetic-fixture; cannot claim real/public provenance")
    if synthetic_fixture and not lock_synthetic:
        raise ValueError("synthetic fixture requires a synthetic-marked admission lock")
    if synthetic_fixture:
        auth = {"authorized": False, "publicEligible": False,
                "license": "synthetic-fixture-test-only", "reason": "synthetic-fixture-only"}
    else:
        auth = evaluate_trusted_authorization(
            chain, year, approval_id=approval_id,
            trusted_manifest_path=trusted_manifest_path,
            trusted_manifest_sha256=trusted_manifest_sha256)
    admin_gpkg = Path(locked["gpkg"]["path"])
    if legacy_gpkg is not None and Path(legacy_gpkg).resolve() != admin_gpkg.resolve():
        raise ValueError("legacy_gpkg does not match locked legacy index object")
    if sha256(admin_gpkg) != locked["gpkg"]["sha256"]:
        raise ValueError("legacy GPKG hash changed after lock read")
    validate_registered_layers(admin_gpkg, [f"T{year}_{level}" for level in ADMIN_LEVELS],
                               {f"T{year}_{level}": "MULTIPOLYGON" for level in ADMIN_LEVELS},
                               public_fields=FIELDS)
    if synthetic_fixture:
        license_value = "synthetic-fixture-test-only"
        provenance_public = {
            "kind": "synthetic-fixture-only", "year": year, "sourceVersion": None,
            "baseVersion": None, "sourceLabel": None, "effectiveSourceSha256": None,
            "effectiveSourceBytes": None, "license": license_value,
            "publicEligible": False, "verified": False,
            "authorization": {"authorized": False, "publicEligible": False,
                              "reason": "synthetic-fixture-only"},
            "note": "synthetic fixture; real source label/SHA in generation chain is fixture metadata only",
        }
    else:
        license_value = auth["license"]
        def public_file_meta(record):
            return {"bytes": record["bytes"], "sha256": record["sha256"]} if record else None
        provenance_public = {
            "kind": "real-effective-source", "year": year,
            "sourceVersion": chain["sourceRelation"]["sourceLabel"],
            "baseVersion": chain["sourceRelation"]["baseVersion"],
            "sourceLabel": chain["sourceRelation"]["sourceLabel"],
            "effectiveSourceSha256": chain["sourceRelation"]["effectiveSourceSha256"],
            "effectiveSourceBytes": chain["sourceRelation"]["effectiveSourceBytes"],
            "license": license_value, "publicEligible": auth["publicEligible"],
            "verified": True,
            "authorization": {
                "authorized": auth["authorized"], "publicEligible": auth["publicEligible"],
                "reason": auth["reason"], "approvalId": auth.get("approvalId"),
                "authorizationCategory": auth.get("authorizationCategory"),
                "sourceVersion": auth.get("sourceVersion"), "baseVersion": auth.get("baseVersion"),
                "sourceLabel": auth.get("sourceLabel"),
                "effectiveSourceSha256": auth.get("effectiveSourceSha256"),
                "years": auth.get("years"), "useRights": auth.get("useRights"),
                "reviewedDigest": auth.get("reviewedDigest"),
                "trustedManifestFile": public_file_meta(auth.get("trustedManifestFile")),
                "evidenceFile": public_file_meta(auth.get("evidenceFile")),
                "reverificationReceiptFile": public_file_meta(auth.get("reverificationReceiptFile")),
            },
        }
    derived_root = prepare_fresh_root(derived_root)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    converter, checker = load_frozen_converter(), load_frozen_checker()
    raw_layer_data = {}
    raw_bindings = {}
    raw_meta = None
    builder_comparison = None
    trusted_proof_record = None
    source_versions = {chain["sourceRelation"]["baseVersion"], chain["sourceRelation"]["sourceLabel"]}
    if raw_source_path is not None:
        raw_path = Path(raw_source_path).resolve(strict=True)
        raw_meta = file_record(raw_path)
        if (raw_meta["sha256"] != chain["sourceRelation"]["effectiveSourceSha256"] or
                raw_meta["bytes"] != chain["sourceRelation"]["effectiveSourceBytes"]):
            raise ValueError("raw source file does not match locked effective source binding")
        if trusted_proof_path is not None:
            proof_copy = derived_root / "trusted-builder-identity-comparison.json"
            shutil.copyfile(trusted_proof_path, proof_copy)
            trusted_proof_record = file_record(proof_copy)
        for raw_layer in ADMIN_LEVELS:
            raw_records, raw_geoms, binding = _raw_bound_layer(
                converter, admin_gpkg, raw_path, year, raw_layer,
                source_versions=source_versions, temp_root=work_dir,
                synthetic_fixture=synthetic_fixture,
                trusted_builder_comparison=trusted_proof_doc,
                trusted_builder_comparison_sha256=trusted_proof_sha)
            raw_layer_data[raw_layer] = (raw_records, raw_geoms)
            raw_bindings[raw_layer] = binding
        comparison_path = derived_root / "builder-identity-comparison.json"
        write_json(comparison_path, {
            "schemaVersion": 1, "kind": "ctamap-builder-identity-comparison-r8",
            "year": year, "rawSourceSha256": raw_meta["sha256"],
            "rawSourceBytes": raw_meta["bytes"],
            "syntheticFixture": bool(synthetic_fixture),
            "builderSha256": sha256(FROZEN_REPO / "tools" / "build_native_annual.py"),
            "sealedBuilderUnchanged": True,
            "layers": {layer: {
                "builderIdentityComparison": raw_bindings[layer]["builderIdentityComparison"],
                "identityProof": raw_bindings[layer].get("identityProof"),
                "ambiguousIdenticalAttributes": raw_bindings[layer].get("ambiguousIdenticalAttributes"),
                "trustedBuilderComparison": raw_bindings[layer].get("trustedBuilderComparison"),
            } for layer in ADMIN_LEVELS},
        })
        builder_comparison = file_record(comparison_path)
        work_converter = _RawBoundConverter(converter, raw_layer_data)
    else:
        work_converter = converter
    entries = {}
    source_fields_public = {
        "sourceVersion": provenance_public.get("sourceVersion"),
        "sourceLabel": provenance_public.get("sourceLabel"),
        "baseVersion": provenance_public.get("baseVersion"),
        "effectiveSourceSha256": provenance_public.get("effectiveSourceSha256"),
        "publicEligible": provenance_public.get("publicEligible"),
    }
    for layer in ADMIN_LEVELS:
        staging = work_dir / "staging" / str(year) / layer
        staging.mkdir(parents=True, exist_ok=True)
        gpkg_target = derived_root / admin_layer_key(year, layer, "gpkg")
        gpkg_target.parent.mkdir(parents=True, exist_ok=True)
        records, geoms = write_single_layer_gpkg(work_converter, admin_gpkg, year, layer, gpkg_target)
        records2, geoms2, missing, format_targets = build_single_layer_archives(
            work_converter, admin_gpkg, year, layer, staging, derived_root, license_value)
        if records2 != records or len(geoms2) != len(geoms):
            raise AssertionError("layer source read mismatch")
        verify_single_layer_gpkg(gpkg_target, year, layer, records, geoms)
        formats = {"gpkg": meta_file(gpkg_target, admin_layer_key(year, layer, "gpkg"))}
        archive_checks = {}
        for fmt, path in format_targets.items():
            chk = verify_layer_archive(checker, path, fmt, year, layer, records, geoms)
            archive_checks[fmt] = chk
            formats[fmt] = meta_file(path, admin_layer_key(year, layer, fmt))
        empty_count = sum(1 for geometry in geoms if _geom_state(geometry) == "EMPTY")
        entries[layer] = {
            "year": year, "layer": layer,
            "version": "admin-layer-v1-" + locked["gpkg"]["sha256"][:12],
            "registeredLayer": f"T{year}_{layer}", "geometryType": "MultiPolygon",
            "featureCount": len(records), "nullGeometry": len(missing),
            "emptyGeometry": empty_count,
            "license": license_value,
            "source": {
                "legacyGpkgKey": locked["gpkg"]["key"],
                "legacyGpkgSha256": locked["gpkg"]["sha256"],
                "legacyGpkgBytes": locked["gpkg"]["bytes"],
                **source_fields_public,
            },
            "formats": formats, "missingGeometry": len(missing),
            "archiveVerification": archive_checks,
        }
        if raw_source_path is not None:
            entries[layer]["rawGeometryBinding"] = raw_bindings[layer]
    source_legacy_public = {
        "indexKey": "index.json", "indexSha256": locked["indexSha256"],
        "gpkg": {"key": locked["gpkg"]["key"], "bytes": locked["gpkg"]["bytes"],
                 "sha256": locked["gpkg"]["sha256"]},
        "formats": {fmt: {"key": v["key"], "bytes": v["bytes"], "sha256": v["sha256"]}
                    for fmt, v in locked["formats"].items()},
        "recordedSource": locked["sourceRecorded"], "lockedIndexVerified": True,
        "unchangedRequired": True,
    }
    index = {
        "schemaVersion": 1, "kind": "layer-derived-index-admin",
        "packageVersion": "layer-native-v1", "year": year,
        "derivedVersion": "admin-layer-v1-" + locked["gpkg"]["sha256"][:12],
        "license": license_value, "syntheticFixture": bool(synthetic_fixture),
        "sourceLegacy": {
            "indexPath": locked["indexPath"], "indexSha256": locked["indexSha256"],
            "gpkgPath": locked["gpkg"]["path"], "gpkg": source_legacy_public["gpkg"],
            "formats": source_legacy_public["formats"],
            "recordedSource": locked["sourceRecorded"], "lockedIndexVerified": True,
        },
        "sourceProvenance": provenance_public, "generationChain": chain,
        "authorization": auth, "layers": entries,
        "rollback": {"legacyArtifactsUnchanged": True, "derivedRoot": str(derived_root.resolve()),
                     "doNotOverwriteLegacy": True},
    }
    public_raw = None
    if raw_source_path is not None:
        identity_modes = {layer: (raw_bindings[layer].get("identityProof") or {}).get("mode")
                          for layer in ADMIN_LEVELS}
        catalog_backed = {layer: (raw_bindings[layer].get("identityProof") or {}).get("catalogBacked")
                          for layer in ADMIN_LEVELS}
        index["rawGeometrySource"] = {
            "path": str(raw_path), **raw_meta,
            "bindings": raw_bindings,
            "builderIdentityComparison": builder_comparison,
            "trustedBuilderComparison": trusted_proof_record,
            "note": "raw states bound through sealed builder actual identity/proof and standard attributes",
        }
        public_raw = {
            "kind": "raw-effective-source", "bytes": raw_meta["bytes"],
            "sha256": raw_meta["sha256"],
            "tablePattern": "T{year}_{layer}",
            "bindingModes": {layer: raw_bindings[layer]["bindingMode"] for layer in ADMIN_LEVELS},
            "identityProofModes": identity_modes,
            "catalogBacked": catalog_backed,
            "syntheticOnlyFakeCatalog": bool(synthetic_fixture),
            "rawStatesByLayer": {layer: raw_bindings[layer]["rawStates"] for layer in ADMIN_LEVELS},
            "builderIdentityComparison": {
                "kind": "ctamap-builder-identity-comparison-r8",
                "bytes": builder_comparison["bytes"], "sha256": builder_comparison["sha256"],
            },
            "trustedBuilderComparison": (None if trusted_proof_record is None else {
                "rawSourceSha256": trusted_proof_record["sha256"],
                "bytes": trusted_proof_record["bytes"],
                "scope": "synthetic-test-only" if synthetic_fixture else "owner-pinned",
            }),
        }
    write_json(derived_root / "layer-index.json", index)
    source_sha_public = provenance_public.get("effectiveSourceSha256") or locked["gpkg"]["sha256"]
    source_sha_basis = ("effective-source" if provenance_public.get("effectiveSourceSha256")
                        else "synthetic-legacy-gpkg")
    public_manifest = {
        "schemaVersion": 1, "kind": "ctamap-layer-public-manifest",
        "packageVersion": "layer-native-v1", "year": year,
        "derivedVersion": index["derivedVersion"], "license": license_value,
        "syntheticFixture": bool(synthetic_fixture),
        "adapterVersion": "layer-native-v1-preview-r8",
        "rawGeometrySource": public_raw,
        "previewOnly": not bool(provenance_public.get("publicEligible") is True),
        "use": ("local research preview; no public redistribution authorization"
                if provenance_public.get("publicEligible") is not True else "approved publication scope"),
        "formatCapabilities": FORMAT_CAPABILITIES,
        "sourceProvenance": provenance_public, "legacy": source_legacy_public,
        "layers": {
            layer: {
                "version": entries[layer]["version"],
                "materialVersion": entries[layer]["version"],
                "sourceSha256": source_sha_public,
                "sourceSha256Basis": source_sha_basis,
                "sourceVersion": provenance_public.get("sourceVersion"),
                "geometryType": entries[layer]["geometryType"],
                "shared": False, "historicalUse": False, "temporal": "annual-snapshot",
                "featureCount": entries[layer]["featureCount"],
                "nullGeometry": entries[layer]["nullGeometry"],
                "emptyGeometry": entries[layer]["emptyGeometry"],
                "license": entries[layer]["license"],
                "source": entries[layer]["source"],
                "formats": entries[layer]["formats"],
            } for layer in ADMIN_LEVELS
        },
        "layerOmitted": {
            "legacyIndex": "old index still returns old three-layer whole-year package unchanged",
            "newPackage": "new four-layer package requires explicit new package index/version",
        },
        "rollback": {"legacyArtifactsUnchanged": True, "derivedTreeIsolated": True},
    }
    assert_no_absolute_paths(public_manifest)
    write_json(derived_root / "public-manifest.json", public_manifest)
    return {"index": index, "publicManifest": public_manifest, "locked": locked,
            "chain": chain, "authorization": auth, "license": license_value}


def verify_admin_derived(derived_root, year, admin_gpkg, legacy_index_path=None, locked=None,
                          trusted_manifest_path=None, trusted_manifest_sha256=None):
    derived_root = Path(derived_root)
    index = read_json(derived_root / "layer-index.json")
    public = read_json(derived_root / "public-manifest.json")
    assert_no_absolute_paths(public)
    if index.get("year") != year or public.get("year") != year:
        raise ValueError("admin derived index year mismatch")
    if index.get("derivedVersion") != public.get("derivedVersion") or index.get("license") != public.get("license"):
        raise ValueError("derived public manifest top-level version/license mismatch")
    if bool(index.get("syntheticFixture", False)) != bool(public.get("syntheticFixture", False)):
        raise ValueError("derived synthetic flag mismatch")
    if public.get("sourceProvenance") != index.get("sourceProvenance"):
        raise ValueError("derived public sourceProvenance differs from private index")
    if index["sourceLegacy"].get("gpkg", {}).get("sha256") != sha256(admin_gpkg):
        raise ValueError("admin derived index legacy GPKG binding mismatch")
    if public["legacy"].get("gpkg", {}).get("sha256") != sha256(admin_gpkg):
        raise ValueError("public manifest legacy GPKG binding mismatch")
    chain = index.get("generationChain")
    if not isinstance(chain, dict) or chain.get("receiptMatchesLegacyObjects") is not True or chain.get(
            "receiptMatchesAdmissionLock") is not True:
        raise ValueError("derived admin generation chain missing/invalid")
    if locked is not None:
        locked_objects = {
            "gpkg": {"key": locked["gpkg"]["key"], "bytes": locked["gpkg"]["bytes"],
                     "sha256": locked["gpkg"]["sha256"]},
            "formats": {fmt: {"key": locked["formats"][fmt]["key"],
                              "bytes": locked["formats"][fmt]["bytes"],
                              "sha256": locked["formats"][fmt]["sha256"]}
                        for fmt in ("shp", "kml", "geojson")},
        }
        if chain.get("legacyObjects") != locked_objects:
            raise ValueError("derived chain legacy objects differ from locked index")
        if index["sourceLegacy"].get("indexSha256") != locked["indexSha256"]:
            raise ValueError("derived private legacy index SHA mismatch")
        expected_legacy = {
            "indexKey": "index.json", "indexSha256": locked["indexSha256"],
            "gpkg": locked_objects["gpkg"], "formats": locked_objects["formats"],
            "recordedSource": locked["sourceRecorded"], "lockedIndexVerified": True,
            "unchangedRequired": True,
        }
        if public.get("legacy") != expected_legacy:
            raise ValueError("derived public legacy binding differs from locked index")
        if legacy_index_path is not None:
            receipt_path = chain.get("builderReceipt", {}).get("file", {}).get("path")
            admission_path = chain.get("admissionLock", {}).get("file", {}).get("path")
            if not receipt_path or not admission_path:
                raise ValueError("derived chain missing receipt/admission paths")
            fresh = verify_legacy_generation_chain(
                legacy_index_path, year, locked.get("legacyRoot"), receipt_path, admission_path)
            for key in ("legacyObjects", "builderReceipt", "admissionLock", "sourceRelation"):
                if fresh.get(key) != chain.get(key):
                    raise ValueError(f"derived chain does not match live receipt/lock: {key}")
    prov = index.get("sourceProvenance") or {}
    if prov.get("kind") == "synthetic-fixture-only":
        if (prov.get("publicEligible") is not False or prov.get("sourceVersion") is not None or
                prov.get("effectiveSourceSha256") is not None or
                index.get("license") != "synthetic-fixture-test-only" or
                public.get("license") != "synthetic-fixture-test-only"):
            raise ValueError("synthetic source provenance must stay synthetic/null")
    elif prov.get("kind") == "real-effective-source":
        if (prov.get("effectiveSourceSha256") != chain["sourceRelation"].get("effectiveSourceSha256") or
                prov.get("sourceVersion") != chain["sourceRelation"].get("sourceLabel") or
                prov.get("sourceLabel") != chain["sourceRelation"].get("sourceLabel") or
                prov.get("baseVersion") != chain["sourceRelation"].get("baseVersion") or
                prov.get("license") != index.get("license")):
            raise ValueError("derived source provenance differs from generation chain")
        if prov.get("publicEligible") is True:
            approval_id = (prov.get("authorization") or {}).get("approvalId")
            verified_auth = evaluate_trusted_authorization(
                chain, year, approval_id=approval_id,
                trusted_manifest_path=trusted_manifest_path,
                trusted_manifest_sha256=trusted_manifest_sha256)
            if not verified_auth.get("publicEligible") or verified_auth.get("license") != prov.get("license"):
                raise ValueError("public eligibility no longer matches fixed trusted approval and receipt bytes")
        elif prov.get("license") != "research-preview-unlicensed":
            raise ValueError("unapproved real source must remain research-preview-unlicensed")
    else:
        raise ValueError("derived source provenance kind invalid")
    converter, checker = load_frozen_converter(), load_frozen_checker()
    raw_info = index.get("rawGeometrySource")
    raw_path = None
    if raw_info:
        raw_path = Path(raw_info.get("path", ""))
        if (not raw_path.is_file() or raw_path.stat().st_size != raw_info.get("bytes") or
                sha256(raw_path) != raw_info.get("sha256")):
            raise ValueError("derived rawGeometrySource file binding mismatch")
        if (raw_info.get("sha256") != chain.get("sourceRelation", {}).get("effectiveSourceSha256") or
                raw_info.get("bytes") != chain.get("sourceRelation", {}).get("effectiveSourceBytes")):
            raise ValueError("derived rawGeometrySource differs from locked source")
    validated = {}
    for layer in ADMIN_LEVELS:
        entry = index["layers"][layer]
        if entry.get("year") != year or entry.get("registeredLayer") != f"T{year}_{layer}":
            raise ValueError(f"admin layer identity/year mismatch: {layer}")
        formats = entry.get("formats")
        if not isinstance(formats, dict) or set(formats) != set(FORMATS):
            raise ValueError(f"admin layer formats incomplete: {layer}")
        for fmt, meta in formats.items():
            key = safe_rel_key(meta.get("key"))
            path = safe_resolve(derived_root, key)
            if (not path.is_file() or path.stat().st_size != meta.get("bytes") or
                    sha256(path) != meta.get("sha256")):
                raise ValueError(f"admin layer format binding mismatch: {layer}/{fmt}")
        if raw_path is not None:
            source_versions = {chain["sourceRelation"]["baseVersion"], chain["sourceRelation"]["sourceLabel"]}
            trusted_meta = raw_info.get("trustedBuilderComparison")
            trusted_doc = None
            trusted_sha = None
            if trusted_meta:
                trusted_path = Path(trusted_meta.get("path", ""))
                if (not trusted_path.is_file() or trusted_path.stat().st_size != trusted_meta.get("bytes") or
                        sha256(trusted_path) != trusted_meta.get("sha256")):
                    raise ValueError("trusted builder comparison copy file binding mismatch")
                trusted_doc = read_json(trusted_path)
                trusted_sha = trusted_meta["sha256"]
            records, geoms, raw_binding = _raw_bound_layer(
                converter, admin_gpkg, raw_path, year, layer,
                source_versions=source_versions, temp_root=derived_root,
                synthetic_fixture=bool(index.get("syntheticFixture", False)),
                trusted_builder_comparison=trusted_doc,
                trusted_builder_comparison_sha256=trusted_sha)
            if raw_binding != (raw_info.get("bindings") or {}).get(layer):
                raise ValueError(f"derived raw binding changed: {layer}")
            comp_meta = raw_info.get("builderIdentityComparison")
            if comp_meta:
                comp_path = derived_root / "builder-identity-comparison.json"
                if (not comp_path.is_file() or comp_path.stat().st_size != comp_meta.get("bytes") or
                        sha256(comp_path) != comp_meta.get("sha256")):
                    raise ValueError("builder identity comparison file binding mismatch")
        else:
            records, geoms = converter._read_layer(admin_gpkg, year, layer)
        verify_single_layer_gpkg(derived_root / formats["gpkg"]["key"], year, layer, records, geoms)
        for fmt in ("shp", "kml", "geojson"):
            verify_layer_archive(checker, derived_root / formats[fmt]["key"], fmt,
                                 year, layer, records, geoms)
        if locked is not None:
            if entry["source"].get("legacyGpkgKey") != locked["gpkg"]["key"] or entry["source"].get(
                    "legacyGpkgSha256") != locked["gpkg"]["sha256"] or entry["source"].get(
                    "legacyGpkgBytes") != locked["gpkg"]["bytes"]:
                raise ValueError(f"derived layer legacy source differs from locked index: {layer}")
        for field in ("sourceVersion", "sourceLabel", "baseVersion", "effectiveSourceSha256", "publicEligible"):
            if entry["source"].get(field) != prov.get(field):
                raise ValueError(f"derived layer source provenance mismatch: {layer}/{field}")
        if entry.get("version") != index.get("derivedVersion") or entry.get("license") != index.get("license"):
            raise ValueError(f"derived layer version/license differs from manifest: {layer}")
        source_sha_expected = prov.get("effectiveSourceSha256") or (locked["gpkg"]["sha256"] if locked else None)
        source_sha_basis = ("effective-source" if prov.get("effectiveSourceSha256")
                            else "synthetic-legacy-gpkg")
        reconstructed_public_layer = {
            "version": entry["version"], "materialVersion": entry["version"],
            "sourceSha256": source_sha_expected, "sourceSha256Basis": source_sha_basis,
            "sourceVersion": prov.get("sourceVersion"),
            "geometryType": entry["geometryType"],
            "shared": False, "historicalUse": False, "temporal": "annual-snapshot",
            "featureCount": len(records),
            "nullGeometry": sum(1 for g in geoms if _geom_state(g) == "NULL"),
            "emptyGeometry": sum(1 for g in geoms if _geom_state(g) == "EMPTY"),
            "license": entry["license"], "source": entry["source"], "formats": formats,
        }
        if entry.get("featureCount") != len(records) or entry.get("nullGeometry") != reconstructed_public_layer["nullGeometry"]:
            raise ValueError(f"derived layer counts differ from actual objects: {layer}")
        if public.get("layers", {}).get(layer) != reconstructed_public_layer:
            raise ValueError(f"derived public manifest layer differs from verified private/actual: {layer}")
        validated[layer] = {"formats": formats, "records": records, "geoms": geoms}
    return validated, index, public


def materialize_shared_maritime(maritime, shared_root, shared_manifest=None):
    shared_root = Path(shared_root)
    shared_root.mkdir(parents=True, exist_ok=True)
    formats = maritime["metadata"]["api"]["formats"]
    result = {}
    for fmt in FORMATS:
        if shared_manifest is not None and fmt != "gpkg":
            pin = shared_manifest["doc"]["formats"][fmt]
            src_path = shared_manifest["root"] / pin["key"]
            expected_bytes, expected_sha = pin["bytes"], pin["sha256"]
            key = maritime_shared_key(fmt)
        else:
            meta = formats[fmt]
            key = maritime_shared_key(fmt)
            src_path = Path(maritime["paths"][fmt])
            expected_bytes, expected_sha = meta["bytes"], meta["sha256"]
        dest = shared_root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if (not dest.is_file() or dest.stat().st_size != expected_bytes or
                    sha256(dest) != expected_sha):
                raise ValueError(f"shared maritime destination conflict: {key}")
        else:
            temporary = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
            try:
                shutil.copyfile(src_path, temporary)
                os.replace(temporary, dest)
            finally:
                try:
                    if temporary.exists():
                        temporary.unlink()
                except OSError:
                    pass
        if dest.stat().st_size != expected_bytes or sha256(dest) != expected_sha:
            raise ValueError(f"shared maritime canonical object mismatch: {key}")
        result[fmt] = {"key": key, "bytes": expected_bytes, "sha256": expected_sha}
    if shared_manifest is None:
        if maritime_object_manifest_sha(result) != MARITIME_OBJECT_MANIFEST_SHA256:
            raise ValueError("shared maritime canonical object manifest digest mismatch")
    else:
        doc = shared_manifest["doc"]
        if (result["gpkg"]["sha256"] != doc["sourceGpkgSha256"]
                or result["gpkg"]["bytes"] != doc["sourceGpkgBytes"]):
            raise ValueError("shared GPKG does not match immutable original GPKG pin")
        for fmt in ("shp", "kml", "geojson"):
            pin = doc["formats"][fmt]
            if (result[fmt]["bytes"] != pin["bytes"] or result[fmt]["sha256"] != pin["sha256"]):
                raise ValueError(f"shared release ZIP pin mismatch: {fmt}")
    return result


def compose_four_layer(legacy_index_path, year, derived_root, maritime_metadata_path,
                       whole_root, work_dir, maritime_root=None, shared_root=None,
                       shared_manifest_path=None, shared_manifest_sha256=None,
                       trusted_manifest_path=None, trusted_manifest_sha256=None,
                       legacy_root=None):
    """Compose four-layer GPKG/archives 与 ecb canonical keys and verified bindings."""
    if bool(trusted_manifest_path) != bool(trusted_manifest_sha256):
        raise ValueError("trusted manifest path and sha256 must be supplied together")
    if trusted_manifest_sha256 is not None and not HASH.fullmatch(str(trusted_manifest_sha256)):
        raise ValueError("trusted manifest sha256 invalid")
    locked = resolve_locked_legacy(legacy_index_path, year, legacy_root=legacy_root)
    admin_gpkg = Path(locked["gpkg"]["path"])
    if sha256(admin_gpkg) != locked["gpkg"]["sha256"]:
        raise ValueError("legacy GPKG changed before compose")
    admin_validated, derived_index, derived_public = verify_admin_derived(
        derived_root, year, admin_gpkg, legacy_index_path=legacy_index_path, locked=locked,
        trusted_manifest_path=trusted_manifest_path,
        trusted_manifest_sha256=trusted_manifest_sha256)
    if derived_index["sourceLegacy"].get("indexSha256") != locked["indexSha256"]:
        raise ValueError("derived admin index legacy index SHA mismatch")
    if derived_index["sourceLegacy"].get("gpkg", {}).get("sha256") != locked["gpkg"]["sha256"]:
        raise ValueError("derived admin index legacy package mismatch")
    maritime = validate_maritime_metadata(maritime_metadata_path, maritime_root, expected_year=year)
    maritime_meta = maritime["metadata"]
    if bool(shared_manifest_path) != bool(shared_manifest_sha256):
        raise ValueError("shared manifest path and sha256 must be supplied together")
    shared_manifest = (validate_shared_maritime_manifest(shared_manifest_path, shared_manifest_sha256, maritime)
                       if shared_manifest_path else None)
    maritime_formats = maritime_meta["api"]["formats"]
    whole_root = prepare_fresh_root(whole_root)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    license_value = derived_public.get("license")
    if not isinstance(license_value, str) or not license_value.strip():
        raise ValueError("derived public manifest license missing")
    shared_root = Path(shared_root) if shared_root else whole_root
    shared_formats = materialize_shared_maritime(maritime, shared_root, shared_manifest)
    import pyogrio
    gpkg_target = whole_root / whole_package_key(year, "gpkg")
    gpkg_target.parent.mkdir(parents=True, exist_ok=True)
    temp_gpkg = gpkg_target.with_name(f".{gpkg_target.name}.{os.getpid()}.tmp.gpkg")
    try:
        for index, layer in enumerate(ADMIN_LEVELS):
            layer_gpkg = Path(derived_root) / derived_index["layers"][layer]["formats"]["gpkg"]["key"]
            frame = pyogrio.read_dataframe(layer_gpkg, layer=f"T{year}_{layer}", on_invalid="raise")
            pyogrio.write_dataframe(frame, temp_gpkg, layer=f"T{year}_{layer}", driver="GPKG",
                                    geometry_type="MultiPolygon", append=index > 0, encoding="UTF-8")
        mframe = pyogrio.read_dataframe(Path(maritime["paths"]["gpkg"]), layer="maritime",
                                        on_invalid="raise")
        pyogrio.write_dataframe(mframe, temp_gpkg, layer="maritime", driver="GPKG",
                                geometry_type="LineString", append=True, encoding="UTF-8")
        with closing(sqlite3.connect(temp_gpkg)) as connection:
            connection.execute("UPDATE gpkg_contents SET last_change=?",
                               (f"{year}-01-01T00:00:00.000Z",))
            for layer in ADMIN_LEVELS:
                desc = (f"CTAmap {year} {layer} native layer; packageVersion=layer-native-v1; "
                        f"legacyGpkgSha256={locked['gpkg']['sha256']}; license={license_value}")
                connection.execute("UPDATE gpkg_contents SET description=? WHERE table_name=?",
                                   (desc, f"T{year}_{layer}"))
            connection.execute("UPDATE gpkg_contents SET description=? WHERE table_name='maritime'",
                               (maritime["attributionText"] + "\n\n" + MARITIME_ADDENDUM,))
            connection.commit()
        os.replace(temp_gpkg, gpkg_target)
    finally:
        try:
            if temp_gpkg.exists():
                temp_gpkg.unlink()
        except OSError:
            pass
    validate_registered_layers(
        gpkg_target,
        [f"T{year}_{level}" for level in ADMIN_LEVELS] + ["maritime"],
        {f"T{year}_{level}": "MULTIPOLYGON" for level in ADMIN_LEVELS} | {"maritime": "LINESTRING"},
        descriptions=True)
    admin_checks = {}
    for layer in ADMIN_LEVELS:
        records, geoms = admin_validated[layer]["records"], admin_validated[layer]["geoms"]
        verify_single_layer_gpkg(gpkg_target, year, layer, records, geoms, check_registry=False)
        admin_checks[layer] = {"rows": len(records), "fields": list(FIELDS),
                               "nullGeometry": sum(1 for g in geoms if g is None)}
    m_frame = pyogrio.read_dataframe(gpkg_target, layer="maritime", on_invalid="raise")
    if len(m_frame) != 10:
        raise ValueError("composed GPKG maritime row count mismatch")
    for index, (_, row) in enumerate(m_frame.iterrows()):
        verify_maritime_segments_geometry(row[m_frame.geometry.name], maritime["segments"][index],
                                          f"composed gpkg maritime {index}")
    registry = registered_feature_layers(gpkg_target)
    expected_maritime_description = maritime["attributionText"] + "\n\n" + MARITIME_ADDENDUM
    if registry["maritime"].get("description") != expected_maritime_description:
        raise ValueError("composed GPKG maritime description attribution/addendum mismatch")
    for layer in ADMIN_LEVELS:
        if locked["gpkg"]["sha256"] not in (registry[f"T{year}_{layer}"].get("description") or ""):
            raise ValueError(f"composed GPKG admin description missing source binding: {layer}")
    checker = load_frozen_checker()
    format_outputs = {}
    whole_archive_verification = {}
    for fmt in ("shp", "kml", "geojson"):
        entries = []
        derived_crc_checks = {}
        for layer in ADMIN_LEVELS:
            layer_zip = Path(derived_root) / derived_index["layers"][layer]["formats"][fmt]["key"]
            prefix = f"CTAmap_{year}_{layer}"
            with zipfile.ZipFile(layer_zip) as archive:
                names_all = [info.filename for info in archive.infolist()]
                if len(names_all) != len(set(names_all)):
                    raise ValueError(f"derived layer ZIP has duplicate members: {layer_zip.name}")
                needed = {name for name in names_all if name.startswith(prefix)}
                crc_report, cached = _read_zip_members_with_full_crc(archive, needed)
                if not crc_report.get("fullZipCrcChecked") or not crc_report.get("allMembersCrcOk"):
                    raise ValueError(f"derived layer ZIP full CRC failed: {layer_zip.name}: "
                                     f"{crc_report.get('errors')}")
                derived_crc_checks[layer] = {
                    "fullZipCrcChecked": True, "fullZipCrcMemberCount": crc_report["memberCount"],
                    "allMembersCrcOk": True, "errors": crc_report["errors"]}
                for name in names_all:
                    if name.startswith(prefix):
                        entries.append((name, cached[name]))
        m_zip = Path(maritime["paths"][fmt])
        with zipfile.ZipFile(m_zip) as archive:
            for name in archive.namelist():
                if name.startswith("maritime.") or name == "ATTRIBUTION.txt":
                    entries.append((name, archive.read(name)))
        entries = [(name, data) for name, data in entries if name != "README.txt"]
        base_readme = whole_year_readme(year, "province,prefecture,county,maritime", license_value)
        publication_config = load_publication_config()
        whole_readme = (publication_readme_bytes(year, fmt, "province,prefecture,county,maritime",
                                                 base_readme, publication_config)
                        if publication_config else base_readme)
        entries.insert(0, ("README.txt", whole_readme))
        if publication_config:
            if any(name == "CITATION.txt" for name, _ in entries):
                raise ValueError("whole archive already contains CITATION.txt")
            entries.append(("CITATION.txt", publication_citation_bytes(publication_config)))
        entries.append(("ATTRIBUTION-ADDENDUM.txt", MARITIME_ADDENDUM.encode("utf-8")))
        target = whole_root / whole_package_key(year, fmt)
        write_zip(target, entries)
        with zipfile.ZipFile(target) as archive:
            needed = {"ATTRIBUTION-ADDENDUM.txt"}
            crc_report, cached = _read_zip_members_with_full_crc(archive, needed)
            if not crc_report.get("fullZipCrcChecked") or not crc_report.get("allMembersCrcOk"):
                raise ValueError(f"whole archive full CRC failed: {target.name}: {crc_report.get('errors')}")
            members = {info.filename for info in archive.infolist()}
            if "ATTRIBUTION-ADDENDUM.txt" not in members or cached.get(
                    "ATTRIBUTION-ADDENDUM.txt", b"").decode("utf-8") != MARITIME_ADDENDUM:
                raise ValueError("whole archive maritime attribution addendum mismatch")
            admin_archive_checks = {}
            for layer in ADMIN_LEVELS:
                admin_archive_checks[layer] = verify_layer_archive(
                    checker, target, fmt, year, layer,
                    admin_validated[layer]["records"], admin_validated[layer]["geoms"],
                    archive_obj=archive, crc_report=crc_report)
            verify_maritime_archive(target, fmt, maritime["segments"])
            whole_archive_verification[fmt] = {
                "fullZipCrcChecked": True,
                "fullZipCrcMemberCount": crc_report["memberCount"],
                "allMembersCrcOk": True,
                "errors": crc_report["errors"],
                "derivedLayerArchiveCrc": derived_crc_checks,
                "adminLayerRestoreChecks": admin_archive_checks,
            }
        format_outputs[fmt] = meta_file(target, whole_package_key(year, fmt))
    format_outputs["gpkg"] = meta_file(gpkg_target, whole_package_key(year, "gpkg"))
    public_formats = {fmt: {"key": format_outputs[fmt]["key"], "bytes": format_outputs[fmt]["bytes"],
                            "sha256": format_outputs[fmt]["sha256"]} for fmt in FORMATS}
    whole_meta = {
        "schemaVersion": 1, "kind": "layer-four-layer-whole-package",
        "packageVersion": "layer-native-v1", "year": year, "license": license_value,
        "legacy": {"indexKey": "index.json", "indexSha256": locked["indexSha256"],
                   "gpkg": derived_public["legacy"]["gpkg"], "lockedIndexVerified": True,
                   "unchangedRequired": True},
        "layers": ["province", "prefecture", "county", "maritime"],
        "layerNames": {"province": f"T{year}_province", "prefecture": f"T{year}_prefecture",
                       "county": f"T{year}_county", "maritime": "maritime"},
        "formats": public_formats,
        "layerOmitted": {"newPackage": "four-layer package can serve same route when layer omitted under new package version",
                         "legacyIndex": "old index still returns old three-layer package unchanged"},
        "sharedMaritime": {
            "materialVersion": maritime["materialVersion"],
            "objectManifestSha256": MARITIME_OBJECT_MANIFEST_SHA256,
            "sourceSha256": maritime["sourceSha256"],
            "license": maritime["license"],
            "officialReviewStatus": maritime["licenseReview"].get("officialReviewStatus"),
            "temporal": "shared-modern-reference", "historicalUse": False,
            "attributionText": maritime["attributionText"],
            "attributionAddendum": MARITIME_ADDENDUM,
            "formats": shared_formats,
        },
        "checks": {
            "adminGpkg": admin_checks, "maritimeGpkg": {"rows": 10, "vertices": 199},
            "formats": ["gpkg", "shp", "kml", "geojson"],
            "gpkgDescriptionsVerified": True, "maritimeModernReferencePreserved": True,
        },
        "archiveVerification": whole_archive_verification,
    }
    write_json(whole_root / "whole-layer-index.json", whole_meta)
    maritime_public = {
        "version": maritime["materialVersion"], "materialVersion": maritime["materialVersion"],
        "objectManifestSha256": MARITIME_OBJECT_MANIFEST_SHA256,
        "label": maritime_meta.get("label"), "geometryType": "LineString",
        "featureCount": 10, "vertexCount": 199, "shared": True,
        "temporal": "shared-modern-reference", "temporalDetail": maritime["temporal"],
        "historicalUse": False,
        "sourceSha256": maritime["sourceSha256"], "license": maritime["license"],
        "licenseReview": maritime["licenseReview"],
        "attributionAddendum": MARITIME_ADDENDUM,
        "formats": shared_formats,
    }
    if shared_manifest is not None:
        maritime_public["downloadZipSuccessor"] = shared_manifest["publicBlock"]
        whole_meta["sharedMaritime"]["downloadZipSuccessor"] = shared_manifest["publicBlock"]
    public_whole = {
        "schemaVersion": 1, "kind": "ctamap-layer-public-manifest",
        "packageVersion": "layer-native-v1", "year": year, "license": license_value,
        "syntheticFixture": bool(derived_public.get("syntheticFixture", False)),
        "adapterVersion": derived_public.get("adapterVersion", "layer-native-v1-preview-r8"),
        "rawGeometrySource": derived_public.get("rawGeometrySource"),
        "previewOnly": derived_public.get("previewOnly", True),
        "use": derived_public.get("use", "local research preview; no public redistribution authorization"),
        "formatCapabilities": FORMAT_CAPABILITIES,
        "sourceProvenance": derived_public["sourceProvenance"],
        "legacy": derived_public["legacy"],
        "layers": {
            **{layer: dict(derived_public["layers"][layer]) for layer in ADMIN_LEVELS},
            "maritime": maritime_public,
        },
        "whole": {
            "version": "layer-native-v1", "year": year,
            "layerNames": {"province": f"T{year}_province", "prefecture": f"T{year}_prefecture",
                           "county": f"T{year}_county", "maritime": "maritime"},
            "formats": public_formats,
            "layerOmitted": "can serve same route without layer under new package version",
        },
        "layerOmitted": {
            "legacyIndex": "old index unchanged; returns old three-layer package",
            "newManifest": "four-layer package available for no-layer route when caller selects new package version",
        },
        "rollback": {"legacyUnchanged": True, "derivedTreeIsolated": True},
    }
    assert_no_absolute_paths(public_whole)
    write_json(whole_root / "public-manifest.json", public_whole)
    write_json(whole_root / "layer-index.json", {
        "schemaVersion": 1, "kind": "layer-derived-index-composed",
        "packageVersion": "layer-native-v1", "year": year,
        "adminDerivedIndex": str(Path(derived_root) / "layer-index.json"),
        "whole": whole_meta, "legacyNoLayerMeaning": "layer omitted legacy index unchanged",
        "rollback": {"derivedRoot": str(whole_root), "legacyUnchanged": True},
    })
    return {"wholeMeta": whole_meta, "publicManifest": public_whole,
            "adminValidated": admin_validated, "maritime": maritime}


def resolve_request(legacy_index_path, layer_index_path, year, fmt, layer=None,
                    package="legacy", new_index_path=None):
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {FORMATS}")

    def required_object(entry, label):
        if fmt == "gpkg":
            meta = entry.get("gpkg")
            if not isinstance(meta, dict):
                formats = entry.get("formats")
                meta = formats.get("gpkg") if isinstance(formats, dict) else None
            if not isinstance(meta, dict):
                raise KeyError(f"missing gpkg object for {label}")
            return meta
        formats = entry.get("formats")
        if not isinstance(formats, dict) or fmt not in formats:
            raise KeyError(f"missing format object for {label}: {fmt}")
        meta = formats[fmt]
        if not isinstance(meta, dict):
            raise KeyError(f"invalid format object for {label}: {fmt}")
        return meta

    if layer is None:
        if package == "legacy":
            doc = read_json(legacy_index_path)
            entries = [item for item in doc.get("years", []) if item.get("year") == year]
            if len(entries) != 1:
                raise KeyError(f"legacy year missing/duplicate: {year}")
            return {"source": "legacy-whole-year", "package": "legacy", "year": year,
                    "format": fmt, "object": required_object(entries[0], "legacy")}
        if package == "new-four-layer":
            doc = read_json(Path(new_index_path or layer_index_path))
            whole = doc["whole"] if isinstance(doc.get("whole"), dict) else doc
            if type(doc.get("year")) is not int or doc["year"] != year:
                raise ValueError("new manifest request year mismatch or missing")
            if type(whole.get("year")) is not int or whole["year"] != year:
                raise ValueError("whole entry year mismatch or missing")
            meta = required_object(whole, "new-four-layer")
            if meta.get("key") != whole_package_key(year, fmt):
                raise ValueError("whole object key does not match requested year and format")
            if type(meta.get("bytes")) is not int or meta["bytes"] <= 0 or not isinstance(meta.get("sha256"), str) or not HASH.fullmatch(meta["sha256"]):
                raise ValueError("whole object bytes or SHA invalid")
            return {"source": "new-four-layer", "package": "new-four-layer", "year": year,
                    "format": fmt, "object": meta}
        raise ValueError(f"unknown package selector: {package}")
    if layer in ADMIN_LEVELS:
        doc = read_json(layer_index_path)
        if doc.get("year") != year:
            raise ValueError("derived admin layer index year mismatch")
        entry = doc.get("layers", {}).get(layer)
        if not isinstance(entry, dict):
            raise KeyError(f"missing layer entry: {layer}")
        return {"source": "derived-admin-layer", "year": year, "layer": layer,
                "format": fmt, "object": required_object(entry, f"admin/{layer}")}
    if layer == "maritime":
        raise KeyError("maritime is shared; use shared maritime manifest/metadata mapping")
    raise KeyError(f"unknown layer: {layer}")


def run_synthetic_fixture(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    source = make_synthetic_source(root / "source" / f"T{SYNTHETIC_YEAR}.gpkg")
    legacy_out, legacy_work = root / "legacy-out", root / "legacy-work"
    legacy_result, frozen_builder_sha = build_legacy_with_frozen_builder(source, legacy_out, legacy_work)
    legacy_index = legacy_out / "index.json"
    legacy_gpkg = legacy_out / "downloads" / f"T{SYNTHETIC_YEAR}.gpkg"
    legacy_receipt = legacy_work / "receipts" / f"{SYNTHETIC_YEAR}.receipt.json"
    legacy_hashes_before = {str(p.relative_to(legacy_out)): sha256(p)
                            for p in sorted(legacy_out.rglob("*")) if p.is_file()}
    locked = resolve_locked_legacy(legacy_index, SYNTHETIC_YEAR)
    admission_manifest = root / "synthetic-admission-manifest.json"
    write_json(admission_manifest, {
        "schemaVersion": 1, "syntheticFixture": True,
        "frozen_code_sha256": {
            "tools/build_native_annual.py": sha256(FROZEN_REPO / "tools" / "build_native_annual.py"),
            "tools/annual_formats.py": sha256(FROZEN_REPO / "tools" / "annual_formats.py"),
        },
        "sources": {str(SYNTHETIC_YEAR): {
            "base_version": "R1", "source_label": "R1", "file": source.name,
            "bytes": source.stat().st_size, "sha256": sha256(source),
        }},
    })
    admin_out, admin_work = root / "derived-admin-out", root / "derived-admin-work"
    admin_result = build_admin_layer_set(
        legacy_index, SYNTHETIC_YEAR, admin_out, admin_work,
        legacy_receipt, admission_manifest, legacy_root=legacy_out, synthetic_fixture=True)
    if MARITIME_R2 is None:
        raise RuntimeError(
            f"{_MARITIME_ROOT_ENV} must point to a maritime fixture root for synthetic-smoke")
    m_meta_path = MARITIME_R2 / "metadata.json"
    whole_out = root / "four-layer-out"
    compose_result = compose_four_layer(legacy_index, SYNTHETIC_YEAR, admin_out, m_meta_path,
                                        whole_out, root / "four-layer-work")
    legacy_hashes_after = {str(p.relative_to(legacy_out)): sha256(p)
                           for p in sorted(legacy_out.rglob("*")) if p.is_file()}
    if legacy_hashes_after != legacy_hashes_before:
        raise AssertionError("legacy three-layer bytes changed")
    whole_meta = compose_result["wholeMeta"]
    public_whole = compose_result["publicManifest"]
    public_admin = admin_result["publicManifest"]
    duplicate_rejected = False
    try:
        build_admin_layer_set(legacy_index, SYNTHETIC_YEAR, admin_out, root / "dup-work",
                              legacy_receipt, admission_manifest, synthetic_fixture=True)
    except FileExistsError:
        duplicate_rejected = True
    missing_rejected = False
    try:
        compose_four_layer(legacy_index, SYNTHETIC_YEAR, admin_out,
                           root / "no-such-maritime-metadata.json", root / "missing-maritime-out",
                           root / "missing-work")
    except (ValueError, FileNotFoundError):
        missing_rejected = True
    legacy_no_layer = resolve_request(legacy_index, admin_out / "layer-index.json", SYNTHETIC_YEAR, "gpkg")
    new_no_layer = resolve_request(legacy_index, whole_out / "layer-index.json", SYNTHETIC_YEAR, "gpkg",
                                   package="new-four-layer", new_index_path=whole_out / "whole-layer-index.json")
    old_entry_missing_other_format = False
    try:
        broken = root / "broken-legacy-index.json"
        doc = read_json(legacy_index)
        doc["years"][0] = {k: v for k, v in doc["years"][0].items() if k != "formats"}
        write_json(broken, doc)
        resolve_request(broken, admin_out / "layer-index.json", SYNTHETIC_YEAR, "shp")
    except KeyError:
        old_entry_missing_other_format = True
    assert_no_absolute_paths(public_admin)
    assert_no_absolute_paths(public_whole)
    receipt = {
        "schemaVersion": 1, "kind": "layer-pipeline-synthetic-fixture-receipt-r3",
        "normalEntry": "layer_pipeline.py synthetic-smoke", "year": SYNTHETIC_YEAR,
        "frozenBuilder": {"sha256": frozen_builder_sha, "unchangedDuringFixture": True},
        "syntheticOnly": True,
        "generationChainVerified": bool(admin_result["chain"]["receiptMatchesLegacyObjects"] and
                                        admin_result["chain"]["receiptMatchesAdmissionLock"]),
        "authorization": admin_result["authorization"],
        "sourceProvenance": {"kind": "synthetic-fixture-only", "publicEligible": False,
                             "license": "synthetic-fixture-test-only",
                             "note": "cannot prove real effective source; synthetic candidate only"},
        "legacy": {
            "lockedIndexVerified": locked["lockedVerified"], "indexSha256": locked["indexSha256"],
            "gpkg": {k: locked["gpkg"][k] for k in ("key", "bytes", "sha256")},
            "threeLayerBytesUnchanged": legacy_hashes_after == legacy_hashes_before,
            "fileHashesBefore": legacy_hashes_before, "fileHashesAfter": legacy_hashes_after,
            "noLayerLegacyEntry": legacy_no_layer,
            "missingOtherFormatRejected": old_entry_missing_other_format,
        },
        "adminLayers": {layer: {
            "verified": True, "featureCount": len(compose_result["adminValidated"][layer]["records"]),
            "nullGeometry": sum(1 for g in compose_result["adminValidated"][layer]["geoms"] if g is None),
            "formats": compose_result["adminValidated"][layer]["formats"],
            "source": admin_result["index"]["layers"][layer]["source"],
        } for layer in ADMIN_LEVELS},
        "newFourLayer": {
            "whole": whole_meta, "noLayerSameRouteEntry": new_no_layer,
            "duplicateDirectoryRejected": duplicate_rejected,
            "missingLayerRejected": missing_rejected, "publicManifestNoAbsolutePaths": True,
        },
        "rollback": {"legacyUnchanged": True, "derivedTrees": [str(admin_out), str(whole_out)]},
        "realYearsEvidence": "only existing small index metadata; no full real-year validation in this run",
        "allOk": True,
    }
    write_json(root / "receipts/synthetic_fixture.json", receipt)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    smoke = sub.add_parser("synthetic-smoke")
    smoke.add_argument("--root", required=True)
    split = sub.add_parser("split-admin")
    split.add_argument("--legacy-index", required=True)
    split.add_argument("--year", type=int, required=True)
    split.add_argument("--output", required=True)
    split.add_argument("--work-dir", required=True)
    split.add_argument("--legacy-root")
    split.add_argument("--builder-receipt", required=True)
    split.add_argument("--admission-manifest", required=True)
    split.add_argument("--effective-source")
    split.add_argument("--raw-source")
    split.add_argument("--builder-identity-comparison")
    split.add_argument("--approval-id")
    split.add_argument("--trusted-manifest",
                       help="explicit trusted approval manifest path; default stays fail-closed")
    split.add_argument("--trusted-manifest-sha256",
                       help="explicit SHA-256 pinned to --trusted-manifest")
    split.add_argument("--synthetic-fixture", action="store_true")
    compose = sub.add_parser("compose-four")
    compose.add_argument("--legacy-index", required=True)
    compose.add_argument("--year", type=int, required=True)
    compose.add_argument("--derived-root", required=True)
    compose.add_argument("--legacy-root")
    compose.add_argument("--maritime-metadata", required=True)
    compose.add_argument("--maritime-root")
    compose.add_argument("--shared-root")
    compose.add_argument("--output", required=True)
    compose.add_argument("--work-dir", required=True)
    compose.add_argument("--shared-manifest")
    compose.add_argument("--shared-manifest-sha256")
    compose.add_argument("--trusted-manifest",
                         help="explicit trusted approval manifest path; default stays fail-closed")
    compose.add_argument("--trusted-manifest-sha256",
                         help="explicit SHA-256 pinned to --trusted-manifest")
    args = parser.parse_args(argv)
    try:
        if args.command == "synthetic-smoke":
            result = run_synthetic_fixture(args.root)
            print(json.dumps({"allOk": result["allOk"],
                              "receipt": str(Path(args.root) / "receipts/synthetic_fixture.json")}, ensure_ascii=False))
            return 0
        if args.command == "split-admin":
            result = build_admin_layer_set(
                args.legacy_index, args.year, args.output, args.work_dir,
                args.builder_receipt, args.admission_manifest, legacy_root=args.legacy_root,
                effective_source_path=args.effective_source,
                raw_source_path=args.raw_source,
                builder_identity_comparison_path=args.builder_identity_comparison,
                approval_id=args.approval_id,
                trusted_manifest_path=args.trusted_manifest,
                trusted_manifest_sha256=args.trusted_manifest_sha256,
                synthetic_fixture=args.synthetic_fixture)
            pub = result["publicManifest"]
            print(json.dumps({"layers": sorted(result["index"]["layers"]),
                              "publicEligible": pub["sourceProvenance"].get("publicEligible"),
                              "license": pub.get("license"),
                              "publicManifest": str(Path(args.output) / "public-manifest.json")},
                             ensure_ascii=False))
            return 0
        if args.command == "compose-four":
            result = compose_four_layer(args.legacy_index, args.year, args.derived_root,
                                        args.maritime_metadata, args.output, args.work_dir,
                                        maritime_root=args.maritime_root,
                                        shared_root=args.shared_root,
                                        shared_manifest_path=args.shared_manifest,
                                        shared_manifest_sha256=args.shared_manifest_sha256,
                                        trusted_manifest_path=args.trusted_manifest,
                                        trusted_manifest_sha256=args.trusted_manifest_sha256,
                                        legacy_root=args.legacy_root)
            print(json.dumps({"layers": result["wholeMeta"]["layers"],
                              "publicManifest": str(Path(args.output) / "public-manifest.json")}, ensure_ascii=False))
            return 0
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
