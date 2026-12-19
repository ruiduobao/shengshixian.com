#!/usr/bin/env python3
"""Small-transaction topology check/plan front-end for the native-feature producer.

Reuses the existing verified-list, single-FID loader and producer generator.
It never scans a nationwide layer: neighbors are candidates returned by the
GeoPackage RTree index (or a bounded small-layer fallback) for the old/new
bounding boxes of the selected features, across all provinces.

Commands:
  check: validate geometry, shared-edge adjacency, overlaps, gaps/footprint,
         unchanged neighbor SHAs and baseline evidence; write no objects.
  plan:  run check, then invoke build_native_feature_patch.build_package only
         when validation succeeds; failures leave no publishable objects.

See native_feature_update_plan.md in this directory for thresholds and
interface details.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOL_DIR.parent
SERVER_DIR = PROJECT_ROOT / "server"
for _path in (str(SERVER_DIR), str(TOOL_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import native_features as nf  # noqa: E402

try:
    import shapely
    from shapely import STRtree
    from shapely.geometry import LineString, box, shape
except ImportError as exc:  # pragma: no cover
    raise SystemExit("拓扑校验需要 shapely>=2（项目 requirements-annual.txt 已声明）") from exc

SCHEMA_REPORT = "ctamap-native-feature-update-plan-v1"
PRODUCER_PATH = TOOL_DIR / "build_native_feature_patch.py"

# Existing project conventions (web-next/qa/audit_native_topology.py and
# web-next/src/editor/validateChange.js): areas are EPSG:4326 planar degrees^2.
OVERLAP_MIN_DEG2 = 1e-8      # below this: numerical noise, ignored
SLIVER_MAX_DEG2 = 5e-5       # <= this: MACHINE_NOISE warning; above: ERROR
AREA_EPS_DEG2 = 1e-9         # degenerate geometry area floor
MIN_AREA = 1e-12
AREA_REL_TOL = 1e-8          # relative area conservation tolerance
FALLBACK_SCAN_LIMIT = 2000   # bounded fallback only when RTree is absent
LON_RANGE = (-180.0, 180.0)
LAT_RANGE = (-90.0, 90.0)


def _load_producer():
    spec = importlib.util.spec_from_file_location("ctamap_build_native_feature_patch", str(PRODUCER_PATH))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


producer = _load_producer()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    return _sha256_bytes(Path(path).read_bytes())


def _code_version():
    nf_path = SERVER_DIR / "native_features.py"
    raw = nf_path.read_bytes()
    return {
        "schema": "ctamap-native-feature-plan-code-version-v1",
        "producer": {"path": str(PRODUCER_PATH), "sha256": _file_sha256(PRODUCER_PATH)},
        "validator": {"path": str(Path(__file__).resolve()), "sha256": _file_sha256(Path(__file__).resolve())},
        "nativeFeatures": {
            "path": str(nf_path),
            "sha256": _sha256_bytes(raw),
            "normalizedLfSha256": _sha256_bytes(raw.replace(b"\r\n", b"\n")),
        },
        "shapely": {"version": getattr(shapely, "__version__", None)},
    }


def _write_report(report: dict) -> None:
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def _new_report(args, command: str):
    outer_evidence = None
    if getattr(args, "outer_boundary_evidence", None) is not None:
        value = args.outer_boundary_evidence.strip()
        if value:
            outer_evidence = {"kind": "outer_boundary_evidence", "value": value}
    if getattr(args, "scope_lock", None) is not None:
        outer_evidence = {
            "kind": "scope_lock",
            "value": args.scope_lock,
            "outer_boundary_evidence": outer_evidence["value"] if outer_evidence else None,
        }
    return {
        "schema": SCHEMA_REPORT,
        "command": command,
        "codeVersion": _code_version(),
        "baselineRoot": {
            "baseVersion": getattr(args, "base_version", None),
            "rootIndexSha256": getattr(args, "base_root_index_sha256", None),
            "manifestSha256": getattr(args, "base_manifest_sha256", None),
            "parentVersion": None,
            "parentEvidence": False,
        },
        "scope": None,
        "affected": [],
        "transaction": {
            "selectedIds": [],
            "neighbors": [],
            "neighborIds": [],
            "spatialIndex": {},
            "crossProvinceNeighbors": [],
            "crossProvincePairs": [],
        },
        "provableScope": {
            "neighborSetComplete": False,
            "hasNeighbors": False,
            "parentEvidence": False,
            "conservationBasis": None,
            "limitations": [],
        },
        "outerBoundaryAuthorization": outer_evidence,
        "validation": {"ok": False, "conclusion": "rejected", "errors": [], "warnings": [], "metrics": {}},
        "producer": None,
        "publicationBinding": None,
    }


def _errors(report):
    return report["validation"]["errors"]


def _warnings(report):
    return report["validation"]["warnings"]


def _add_error(report, code, message, **detail):
    entry = {"code": code, "message": message}
    if detail:
        entry["detail"] = detail
    _errors(report).append(entry)


def _add_warning(report, code, message, **detail):
    entry = {"code": code, "message": message}
    if detail:
        entry["detail"] = detail
    _warnings(report).append(entry)


def _feature_sha(feature) -> str:
    return producer.feature_sha256(feature)


def _geometry_sha(feature):
    if not feature or feature.get("geometry") is None:
        return None
    return _sha256_bytes(producer.canonical_json(feature["geometry"]).encode("utf-8"))


def _feature_geometry_object(feature, report, label, code="invalid_geometry"):
    if not isinstance(feature, dict) or feature.get("type") != "Feature":
        _add_error(report, code, f"{label} 不是 GeoJSON Feature", label=label)
        return None, None
    geometry = feature.get("geometry")
    if not isinstance(geometry, dict):
        _add_error(report, code, f"{label} 缺少有效面几何（geometry 为 null 或非对象）", label=label)
        return None, None
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype not in ("Polygon", "MultiPolygon") or not isinstance(coords, list) or not coords:
        _add_error(report, code, f"{label} 几何类型必须为非空 Polygon/MultiPolygon", label=label,
                   geometryType=gtype)
        return None, None
    polygons = [coords] if gtype == "Polygon" else coords
    if not isinstance(polygons, list) or not polygons:
        _add_error(report, code, f"{label} 几何坐标结构无效", label=label)
        return None, None

    def check_point(point, ring_label):
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            _add_error(report, code, f"{ring_label} 坐标点无效", label=label)
            return None
        x, y = point[0], point[1]
        if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            _add_error(report, code, f"{ring_label} 坐标非数值", label=label)
            return None
        x, y = float(x), float(y)
        if not (math.isfinite(x) and math.isfinite(y)):
            _add_error(report, code, f"{ring_label} 坐标非有限值", label=label)
            return None
        if not (LON_RANGE[0] <= x <= LON_RANGE[1] and LAT_RANGE[0] <= y <= LAT_RANGE[1]):
            _add_error(report, code, f"{ring_label} 坐标超出经纬度范围", label=label, x=x, y=y)
            return None
        return x, y

    ok = True
    for pid, polygon in enumerate(polygons):
        if not isinstance(polygon, list) or not polygon:
            _add_error(report, code, f"{label} 多边形 {pid} 缺少环", label=label)
            ok = False
            continue
        for rid, ring in enumerate(polygon):
            rlabel = f"{label} polygon[{pid}] ring[{rid}]"
            if not isinstance(ring, list) or len(ring) < 4:
                _add_error(report, code, f"{rlabel} 点数不足或环结构无效", label=label)
                ok = False
                continue
            points = []
            for point in ring:
                checked = check_point(point, rlabel)
                if checked is None:
                    ok = False
                else:
                    points.append(checked)
            if len(points) != len(ring):
                continue
            if points[0] != points[-1]:
                _add_error(report, code, f"{rlabel} 首尾未闭合", label=label)
                ok = False
            for i in range(len(points) - 1):
                if points[i] == points[i + 1]:
                    _add_error(report, code, f"{rlabel} 存在连续重复坐标点", label=label)
                    ok = False
                    break
    if not ok:
        return None, None
    try:
        geom = shape(geometry)
    except Exception as exc:  # noqa: BLE001
        _add_error(report, code, f"{label} 几何解析失败：{exc}", label=label)
        return None, None
    if geom.is_empty:
        _add_error(report, code, f"{label} 几何为空", label=label)
        return None, None
    if not geom.is_valid:
        reason = shapely.is_valid_reason(geom)
        _add_error(report, code, f"{label} 几何无效：{reason}", label=label, reason=reason)
        return None, None
    area = float(geom.area)
    if not math.isfinite(area) or area <= AREA_EPS_DEG2:
        _add_error(report, code, f"{label} 几何退化（面积={area:.3e}）", label=label, area=area)
        return None, None
    return geom, geometry


def _hole_count(geom) -> int:
    polygons = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
    return sum(len(polygon.interiors) for polygon in polygons)


def _polygons_of(geom):
    return list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]


def _shared_edge_pairs(geom_map):
    """Same semantics as web-next/src/editor/topology.js + server/topology.py."""
    ids = sorted(geom_map)
    segments, owners, lines = [], [], []
    for owner in ids:
        geom = geom_map[owner]
        for polygon in _polygons_of(geom):
            for ring in [polygon.exterior, *list(polygon.interiors)]:
                coords = list(ring.coords)
                for a, b in zip(coords, coords[1:]):
                    a = (float(a[0]), float(a[1]))
                    b = (float(b[0]), float(b[1]))
                    if a == b:
                        continue
                    segments.append((a, b))
                    owners.append(owner)
                    lines.append(LineString((a, b)))
    if not lines:
        return []
    tree = STRtree(lines)
    pairs = set()
    eps = sys.float_info.epsilon

    def collinear(a, b, c):
        x = (b[0] - a[0]) * (c[1] - a[1])
        y = (b[1] - a[1]) * (c[0] - a[0])
        error = eps * 8 * (
            abs(x) + abs(y)
            + (abs(b[0] - a[0]) + abs(c[0] - a[0])) * max(abs(a[1]), abs(b[1]), abs(c[1]))
            + (abs(b[1] - a[1]) + abs(c[1] - a[1])) * max(abs(a[0]), abs(b[0]), abs(c[0]))
        )
        return abs(x - y) <= error

    for i, (a, b) in enumerate(segments):
        owner = owners[i]
        line = lines[i]
        xmin, ymin, xmax, ymax = line.bounds
        margin = 16 * eps * max(1, abs(xmin), abs(ymin), abs(xmax), abs(ymax))
        query_box = box(xmin - margin, ymin - margin, xmax + margin, ymax + margin)
        for candidate in tree.query(query_box):
            j = int(candidate)
            if j <= i:
                continue
            other = owners[j]
            if other == owner:
                continue
            c, d = segments[j]
            if not collinear(a, b, c) or not collinear(a, b, d):
                continue
            axis = 0 if a[0] != b[0] else 1
            if max(min(a[axis], b[axis]), min(c[axis], d[axis])) < min(
                max(a[axis], b[axis]), max(c[axis], d[axis])
            ):
                pairs.add(tuple(sorted((owner, other))))
    return [list(pair) for pair in sorted(pairs)]


def _overlap_map(geom_map):
    ids = sorted(geom_map)
    geoms = [geom_map[i] for i in ids]
    result = {}
    if len(geoms) < 2:
        return result
    tree = STRtree(geoms)
    for idx, geom in enumerate(geoms):
        for candidate in tree.query(geom):
            j = int(candidate)
            if j <= idx:
                continue
            other = geoms[j]
            if not geom.intersects(other):
                continue
            inter = geom.intersection(other)
            if inter.is_empty:
                continue
            area = float(inter.area)
            if area > OVERLAP_MIN_DEG2:
                result[(ids[idx], ids[j])] = area
    return result


def _query_candidates(conn, info, boxes, report, side_label):
    table = info["table"]
    geom_col = info.get("geom") or "geom"
    rtree = f"rtree_{table}_geom"
    has_rtree = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (rtree,)
    ).fetchone() is not None
    if has_rtree:
        registered = None
        try:
            registered = conn.execute(
                "SELECT 1 FROM gpkg_extensions WHERE table_name=? AND column_name=? "
                "AND extension_name='gpkg_rtree_index'",
                (table, geom_col),
            ).fetchone() is not None
        except sqlite3.Error:
            registered = None
        ids = set()
        for bbox in boxes:
            rows = conn.execute(
                f'SELECT id FROM "{rtree}" WHERE maxx >= ? AND minx <= ? AND maxy >= ? AND miny <= ?',
                (bbox[0], bbox[2], bbox[1], bbox[3]),
            ).fetchall()
            ids.update(int(row[0]) for row in rows)
        return ids, {
            "mode": "gpkg_rtree",
            "rtree": rtree,
            "registered": registered,
            "candidateCount": len(ids),
        }
    count = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    if count > FALLBACK_SCAN_LIMIT:
        raise producer.BuildError(
            "spatial_index_missing",
            f"{table} 缺少 GPKG RTree 且行数 {count} 超过有界回退扫描上限 {FALLBACK_SCAN_LIMIT}；"
            "无法证明 old+new 邻面集合完整，拒绝继续",
        )
    ids = set()
    for row in conn.execute(f'SELECT fid FROM "{table}"').fetchall():
        fid = int(row[0])
        raw = nf._fetch_raw_one(conn, info, fid)
        if raw is None or raw.get("geom") is None:
            continue
        try:
            geojson_geom = nf._decode_gpkg_geometry(raw["geom"])
            if geojson_geom is None:
                continue
            bounds = shape(geojson_geom).bounds
        except Exception:
            # Conservatively include rows whose fallback bbox cannot be decoded;
            # their geometry will be rejected by the normal validator below.
            ids.add(fid)
            continue
        for bbox in boxes:
            if (bounds[0] <= bbox[2] and bbox[0] <= bounds[2]
                    and bounds[1] <= bbox[3] and bbox[1] <= bounds[3]):
                ids.add(fid)
                break
    return ids, {
        "mode": "fallback_small_scan",
        "rowCount": count,
        "limit": FALLBACK_SCAN_LIMIT,
        "candidateCount": len(ids),
    }


def _feature_id_for_fid(cat_conn, year, level, fid):
    rows = cat_conn.execute(
        "SELECT fid, feature_id FROM feature WHERE year=? AND level=? AND fid=?",
        (year, level, fid),
    ).fetchall()
    ids = sorted({str(row[1]) for row in rows if row[1] is not None and str(row[1])})
    if len(ids) == 1:
        return ids[0]
    if len(ids) > 1:
        raise producer.BuildError(
            "neighbor_identity_ambiguous",
            f"目录中 fid={fid} 对应多个 identity：{ids}",
        )
    if nf._is_graded_county(year, level):
        entry = nf._load_reference_entries(year).get(int(fid))
        if isinstance(entry, dict) and entry.get("featureId"):
            return entry["featureId"]
    return None


def _try_load_side(conn, cat_conn, info, year, level, fid, role):
    raw = nf._fetch_raw_one(conn, info, fid)
    if raw is None:
        return None, None
    feature_id = _feature_id_for_fid(cat_conn, year, level, fid)
    if feature_id is None:
        raise producer.BuildError(
            "neighbor_identity_unresolved",
            f"{role} 侧邻面 fid={fid} 无目录/分级参考身份；无法证明邻面身份，拒绝继续",
        )
    try:
        side = producer._resolve_side(
            conn, cat_conn, info, year, level, feature_id, role, fid, None, None
        )
    except ValueError as exc:
        raise producer.BuildError(
            "invalid_geometry", f"{role} 侧邻面 fid={fid} 几何解析失败：{exc}"
        ) from exc
    return feature_id, side


def _resolve_selected(producer_arg, base_ctx, next_ctx, year, level, target, report):
    feature_id = target["featureId"]
    try:
        base_side = producer_arg._resolve_side(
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
        next_side = producer_arg._resolve_side(
            next_ctx["conn"], next_ctx["cat"], next_ctx["table_info"], year, level,
            feature_id, "next", target["nextFid"], next_expected_code, next_expected_name,
        )
    except producer.BuildError:
        raise
    except ValueError as exc:
        raise producer.BuildError("invalid_geometry", f"目标 {feature_id} 几何解析失败：{exc}") from exc
    return base_side, next_side


def _base_triple(args):
    base_version = args.base_version
    if not base_version:
        raise producer.BuildError("args_invalid", "必须提供 --base-version（或由父版本提供）")
    base_version = producer._require_sha(base_version, "--base-version")
    return base_version


def _provable_scope(report, parent, selected_count, neighbors, spatial_index):
    scope = report["provableScope"]
    scope.update({
        "neighborSetComplete": True,
        "hasNeighbors": bool(neighbors),
        "parentEvidence": parent is not None,
        "spatialIndex": spatial_index,
        "selectedCount": selected_count,
        "neighborCount": len(neighbors),
        "conservationBasis": "transaction-footprint" if neighbors else "selected-only",
    })
    limitations = []
    if not neighbors:
        limitations.append(
            "old+new bbox 空间索引未发现同年同层邻面；守恒与拓扑仅基于选中要素本身（selected-only），"
            "不能证明与外部邻面的边界关系"
        )
    if parent is None:
        limitations.append(
            "未提供 parent-version 证据；未做父版本活跃身份/引用 pin 约束，父范围守恒未证明"
        )
    for side_label, meta in spatial_index.items():
        if meta.get("mode") == "fallback_small_scan":
            limitations.append(
                f"{side_label} 侧缺少 GPKG RTree，使用有界小图层回退扫描（行数 {meta.get('rowCount')} / 上限 {FALLBACK_SCAN_LIMIT}）"
            )
        if meta.get("registered") is False:
            limitations.append(f"{side_label} 侧 RTree 表存在但 gpkg_rtree_index 未登记")
    scope["limitations"] = limitations


def _execute(args, report):
    targets, list_fixture, warnings = producer.load_targets(Path(args.verified_list).resolve())
    for warning in warnings:
        _warnings(report).append({"source": "producer", **warning})
    fixture_mode = bool(args.fixture or list_fixture)

    base_version = _base_triple(args)
    root_sha = producer._require_sha(args.base_root_index_sha256, "--base-root-index-sha256")
    manifest_sha = producer._require_sha(args.base_manifest_sha256, "--base-manifest-sha256")
    report["baselineRoot"].update({
        "baseVersion": base_version,
        "rootIndexSha256": root_sha,
        "manifestSha256": manifest_sha,
    })
    if getattr(args, "scope_lock", None) is not None:
        producer._require_sha(args.scope_lock, "--scope-lock")

    scopes = {(t["year"], t["level"]) for t in targets}
    if len(scopes) != 1:
        raise producer.BuildError("scope_mismatch", "一次小事务仅允许同一 year/level 的目标")
    year, level = next(iter(scopes))
    report["scope"] = {
        "year": year,
        "level": level,
        "province": sorted({t["province"] for t in targets}),
        "provinceScope": "all" if any(t["province"] == "all" for t in targets) else "selected",
    }

    receipt_entries, _receipt_sha = producer.load_review_receipt(
        Path(args.review_receipt).resolve() if args.review_receipt else None,
        fixture_mode,
    )
    base_triple = {
        "baseVersion": base_version,
        "rootIndexSha256": root_sha,
        "manifestSha256": manifest_sha,
    }
    parent = None
    if args.parent_version_file:
        parent = producer._load_parent_version(
            Path(args.parent_version_file).resolve(),
            Path(args.parent_package_root).resolve() if args.parent_package_root else None,
            base_triple,
            args.parent_version_sha,
        )
    report["baselineRoot"]["parentVersion"] = parent["sha"] if parent else None
    report["baselineRoot"]["parentEvidence"] = parent is not None

    base_path, next_path = producer._resolve_gpkg_paths(args, year)
    base_catalog_path = Path(args.catalog).resolve()
    next_catalog_path = Path(args.next_catalog).resolve() if args.next_catalog else base_catalog_path
    for label, path in (("base catalog", base_catalog_path), ("next catalog", next_catalog_path)):
        if not path.is_file():
            raise producer.BuildError("catalog_missing", f"{label} 不存在：{path}")

    with ExitStack() as stack:
        base_conn = stack.enter_context(closing(nf._connect_ro(base_path)))
        next_conn = stack.enter_context(closing(nf._connect_ro(next_path)))
        base_cat = stack.enter_context(closing(nf._connect_ro(base_catalog_path)))
        next_cat = stack.enter_context(closing(nf._connect_ro(next_catalog_path)))
        base_info = producer._new_info(nf._column_info(base_conn, year, level))
        next_info = producer._new_info(nf._column_info(next_conn, year, level))
        if base_info["table"] != next_info["table"] or base_info["table"] != f"T{year}_{level}":
            raise producer.BuildError("source_table_mismatch", "GPKG 图层名与 year/level 不一致或双侧不一致")
        base_ctx = {"conn": base_conn, "cat": base_cat, "table_info": base_info}
        next_ctx = {"conn": next_conn, "cat": next_cat, "table_info": next_info}

        selected = []
        selected_old_geoms, selected_new_geoms = {}, {}
        selected_old_sides, selected_new_sides = {}, {}
        geometry_ok = True
        hole_ok = True

        for target in targets:
            feature_id = target["featureId"]
            base_side, next_side = _resolve_selected(
                producer, base_ctx, next_ctx, year, level, target, report
            )
            old_feature = base_side["feature"] if base_side is not None else None
            new_feature = next_side["feature"] if next_side is not None else None
            old_fid = base_side["fid"] if base_side is not None else None
            new_fid = next_side["fid"] if next_side is not None else None
            if old_feature is None and new_feature is None:
                raise producer.BuildError("target_not_found", f"目标 {feature_id} 在 base/next 均未命中")
            old_sha = _feature_sha(old_feature) if old_feature is not None else None
            new_sha = _feature_sha(new_feature) if new_feature is not None else None
            if old_feature is not None and new_feature is not None and old_sha == new_sha:
                raise producer.BuildError(
                    "unchanged_feature", f"要素 {feature_id} 8 字段与几何均未变化；拒绝生成空/假几何 patch"
                )
            op = "add" if old_feature is None else ("delete" if new_feature is None else "update")
            entry = {
                "featureId": feature_id,
                "year": year,
                "level": level,
                "op": op,
                "oldFid": old_fid,
                "newFid": new_fid,
                "oldFeatureSha256": old_sha,
                "newFeatureSha256": new_sha,
                "oldGeometrySha256": _geometry_sha(old_feature),
                "newGeometrySha256": _geometry_sha(new_feature),
                "provinceCode": (new_feature or old_feature)["properties"].get("provinceCode"),
            }
            report["affected"].append(entry)

            old_geom = None
            if old_feature is not None:
                old_geom, _ = _feature_geometry_object(old_feature, report, f"目标 {feature_id} base 几何")
                if old_geom is None:
                    geometry_ok = False
            new_geom = None
            if new_feature is not None:
                new_geom, _ = _feature_geometry_object(new_feature, report, f"目标 {feature_id} next 几何")
                if new_geom is None:
                    geometry_ok = False
            if old_geom is not None and new_geom is not None and _hole_count(old_geom) != _hole_count(new_geom):
                hole_ok = False
                _add_error(
                    report, "hole_count_changed",
                    f"目标 {feature_id} 环/洞数量由 {_hole_count(old_geom)} 变为 {_hole_count(new_geom)}；拒绝未解释的孔洞增减",
                    featureId=feature_id,
                )
            if old_geom is not None:
                selected_old_geoms[feature_id] = old_geom
                selected_old_sides[feature_id] = base_side
            if new_geom is not None:
                selected_new_geoms[feature_id] = new_geom
                selected_new_sides[feature_id] = next_side
            selected.append({
                "target": target, "featureId": feature_id, "op": op,
                "base_side": base_side, "next_side": next_side,
                "old_fid": old_fid, "new_fid": new_fid,
                "old_feature": old_feature, "new_feature": new_feature,
                "old_sha": old_sha, "new_sha": new_sha,
                "old_geom": old_geom, "new_geom": new_geom,
                "affected": entry,
            })

        report["transaction"]["selectedIds"] = [entry["featureId"] for entry in report["affected"]]
        report["validation"]["metrics"]["geometryValid"] = geometry_ok
        report["validation"]["metrics"]["holeCountsPreserved"] = hole_ok

        # Parent active-identity/publication evidence and sourceFid identity claims.
        scope_key = f"{year}/{level}"
        parent_scope_items = {}
        if parent is not None:
            parent_scope_items = dict(parent["patches_by_scope"].get(scope_key, {}))
            for entry in selected:
                parent_item = parent_scope_items.get(entry["featureId"])
                if parent_item is not None:
                    parent_pdata = parent["patch_data_by_scope"][scope_key].get(entry["featureId"])
                    if parent_pdata is None:
                        raise producer.BuildError("parent_manifest_invalid", "父版本 manifest 缺少对应 patch 对象")
                    parent_to = parent_pdata.get("to")
                    active_feature_sha = None if parent_to is None else parent_to.get("featureSha256")
                    if entry["old_sha"] != active_feature_sha:
                        raise producer.BuildError(
                            "active_identity_base_mismatch",
                            "该 identity 已有激活最新项，本批必须基于当前最新 featureSha；"
                            "从旧基线修改同条须人工协调，拒绝覆盖",
                        )
                    parent_from = parent_pdata.get("from")
                    affected_entry = entry.get("affected")
                    if affected_entry is not None:
                        affected_entry["parentActiveFeatureSha256"] = active_feature_sha
                        affected_entry["cumulativeBaseFeatureSha256"] = parent_pdata.get("baseFeatureSha256")
                        affected_entry["cumulativeFromFeatureSha256"] = (
                            None if parent_from is None else parent_from.get("featureSha256")
                        )
                        affected_entry["cumulativeFromProvinceCode"] = (
                            None if parent_from is None else parent_from.get("provinceCode")
                        )
        claims = {}
        for feature_id, item in parent_scope_items.items():
            claims[feature_id] = item
        for entry in selected:
            parent_pdata = (
                parent["patch_data_by_scope"][scope_key].get(entry["featureId"])
                if parent is not None and entry["featureId"] in parent_scope_items
                else None
            )
            claim_base_fid = (
                (parent_pdata.get("sourceFid") or {}).get("base")
                if parent_pdata is not None
                else entry["old_fid"]
            )
            claims[entry["featureId"]] = {
                "featureId": entry["featureId"],
                "sourceFid": {"base": claim_base_fid, "next": entry["new_fid"]},
            }
        producer._check_source_fid_identity_claims(
            list(claims.values()), f"清单 {scope_key}", "sourceFid_identity_conflict"
        )

        if not geometry_ok:
            report["provableScope"].update({
                "neighborSetComplete": False,
                "hasNeighbors": False,
                "parentEvidence": parent is not None,
                "conservationBasis": None,
                "limitations": ["选中要素几何校验未通过；未执行邻面事务与守恒计算"],
            })
            return

        boxes = []
        for geom in list(selected_old_geoms.values()) + list(selected_new_geoms.values()):
            bounds = tuple(float(v) for v in geom.bounds)
            if bounds not in boxes:
                boxes.append(bounds)
        old_selected_fids = {entry["old_fid"] for entry in selected if entry["old_fid"] is not None}
        new_selected_fids = {entry["new_fid"] for entry in selected if entry["new_fid"] is not None}

        base_ids, base_index = _query_candidates(base_conn, base_info, boxes, report, "base")
        next_ids, next_index = _query_candidates(next_conn, next_info, boxes, report, "next")
        base_ids -= old_selected_fids
        next_ids -= new_selected_fids
        candidate_fids = sorted(base_ids | next_ids)
        spatial_index = {"base": base_index, "next": next_index}
        report["transaction"]["spatialIndex"] = spatial_index

        neighbor_records = []
        old_geoms = dict(selected_old_geoms)
        new_geoms = dict(selected_new_geoms)
        neighbor_geometry_ok = True
        for fid in candidate_fids:
            old_feature_id, old_side = _try_load_side(
                base_conn, base_cat, base_info, year, level, fid, "base"
            )
            new_feature_id, new_side = _try_load_side(
                next_conn, next_cat, next_info, year, level, fid, "next"
            )
            if old_side is None and new_side is None:
                continue
            if old_side is None or new_side is None:
                side = old_side or new_side
                feature = side["feature"]
                diff_id = feature["properties"]["featureId"]
                missing_side = "base" if old_side is None else "next"
                _add_error(
                    report, "unselected_feature_changed",
                    f"未选中的邻面 fid={fid} 在 {missing_side} 侧缺失，存在未解释的增加/消失",
                    featureId=diff_id, fid=fid, missingSide=missing_side,
                )
                rec_id = diff_id
                old_part = old_side["feature"] if old_side else None
                new_part = new_side["feature"] if new_side else None
                rec = {
                    "featureId": rec_id, "oldFid": old_side["fid"] if old_side else None,
                    "newFid": new_side["fid"] if new_side else None,
                    "oldFeatureSha256": _feature_sha(old_part) if old_part else None,
                    "newFeatureSha256": _feature_sha(new_part) if new_part else None,
                    "unchangedSha": False,
                    "provinceCode": feature["properties"].get("provinceCode"),
                    "oldSide": old_side, "newSide": new_side,
                }
                neighbor_records.append(rec)
                if old_side is not None:
                    old_feature_id = old_feature_id or rec_id
                    if old_feature_id in old_geoms:
                        _add_error(report, "neighbor_identity_ambiguous", f"邻面 identity 重复：{old_feature_id}")
                    else:
                        old_geoms[old_feature_id] = shape(old_part["geometry"])
                if new_side is not None:
                    new_feature_id = new_feature_id or rec_id
                    if new_feature_id in new_geoms:
                        _add_error(report, "neighbor_identity_ambiguous", f"邻面 identity 重复：{new_feature_id}")
                    else:
                        new_geoms[new_feature_id] = shape(new_part["geometry"])
                continue
            old_id_side = old_side["feature"]["properties"]["featureId"]
            new_id_side = new_side["feature"]["properties"]["featureId"]
            if old_id_side != new_id_side:
                _add_error(
                    report, "unselected_feature_changed",
                    f"未选中的邻面 fid={fid} 在 base/next 身份不同：{old_id_side} / {new_id_side}",
                    oldFeatureId=old_id_side, newFeatureId=new_id_side, fid=fid,
                )
                continue
            neighbor_id = old_id_side
            if neighbor_id in old_geoms or neighbor_id in new_geoms:
                _add_error(report, "neighbor_identity_ambiguous", f"邻面 identity 与选中或其它邻面重复：{neighbor_id}")
                continue
            old_feature = old_side["feature"]
            new_feature = new_side["feature"]
            old_sha, new_sha = _feature_sha(old_feature), _feature_sha(new_feature)
            old_geom, _ = _feature_geometry_object(old_feature, report, f"邻面 {neighbor_id} base 几何")
            new_geom, _ = _feature_geometry_object(new_feature, report, f"邻面 {neighbor_id} next 几何")
            if old_geom is None or new_geom is None:
                neighbor_geometry_ok = False
                continue
            if old_sha != new_sha:
                _add_error(
                    report, "unselected_feature_changed",
                    f"未选中的邻面 {neighbor_id} 前后 SHA 不一致，未改要素必须保持 SHA：{old_sha} / {new_sha}",
                    featureId=neighbor_id,
                )
            old_geoms[neighbor_id] = old_geom
            new_geoms[neighbor_id] = new_geom
            neighbor_records.append({
                "featureId": neighbor_id,
                "oldFid": old_side["fid"], "newFid": new_side["fid"],
                "oldFeatureSha256": old_sha, "newFeatureSha256": new_sha,
                "unchangedSha": old_sha == new_sha,
                "provinceCode": new_feature["properties"].get("provinceCode"),
            })

        selected_provinces = {
            code for rec in report["affected"] if (code := rec.get("provinceCode"))
        }
        neighbors_public = []
        for rec in neighbor_records:
            province = rec.get("provinceCode")
            public = {key: value for key, value in rec.items() if key not in ("oldSide", "newSide")}
            public["crossProvince"] = bool(province and province not in selected_provinces)
            neighbors_public.append(public)
        report["transaction"]["neighbors"] = neighbors_public
        report["transaction"]["neighborIds"] = sorted(rec["featureId"] for rec in neighbor_records)
        report["transaction"]["crossProvinceNeighbors"] = [
            rec["featureId"] for rec in neighbors_public if rec.get("crossProvince")
        ]
        enc = {
            "selectedCount": len(selected),
            "neighborCount": len(neighbor_records),
            "selectedGeometries": len(selected_old_geoms) + len(selected_new_geoms),
            "neighborGeometries": len(old_geoms) + len(new_geoms),
        }
        report["transaction"]["counts"] = enc
        _provable_scope(report, parent, len(selected), neighbor_records, spatial_index)

        if not neighbor_geometry_ok:
            report["provableScope"]["neighborSetComplete"] = True
            report["provableScope"]["limitations"].append("邻面几何校验未通过；未执行完整拓扑度量")
            return

        # Shared-edge adjacency before/after (topology-core semantics).
        adjacency_before = _shared_edge_pairs(old_geoms)
        adjacency_after = _shared_edge_pairs(new_geoms)
        pair_before = {tuple(pair) for pair in adjacency_before}
        pair_after = {tuple(pair) for pair in adjacency_after}
        common_ids = set(old_geoms) & set(new_geoms)
        lost_adjacency = [
            list(pair) for pair in sorted(pair_before - pair_after)
            if pair[0] in common_ids and pair[1] in common_ids
        ]
        gained_adjacency = [
            list(pair) for pair in sorted(pair_after - pair_before)
            if pair[0] in common_ids and pair[1] in common_ids
        ]
        if lost_adjacency:
            _add_error(
                report, "adjacency_lost",
                f"前后共边邻接丢失：{lost_adjacency[:20]}；可能形成新空隙/未同步共边",
                pairs=lost_adjacency,
            )
        if gained_adjacency:
            _add_error(
                report, "adjacency_gained",
                f"前后出现新的共边邻接：{gained_adjacency[:20]}；拒绝未解释的邻接变化",
                pairs=gained_adjacency,
            )

        # Overlaps before/after using Shapely STRtree on the small transaction.
        overlap_before = _overlap_map(old_geoms)
        overlap_after = _overlap_map(new_geoms)
        new_overlaps = []
        for pair in sorted(set(overlap_before) | set(overlap_after)):
            before_area = float(overlap_before.get(pair, 0.0))
            after_area = float(overlap_after.get(pair, 0.0))
            delta = after_area - before_area
            if delta > OVERLAP_MIN_DEG2:
                severity = "error" if after_area > SLIVER_MAX_DEG2 else "warning"
                item = {
                    "a": pair[0], "b": pair[1],
                    "beforeDeg2": round(before_area, 12),
                    "afterDeg2": round(after_area, 12),
                    "deltaDeg2": round(delta, 12),
                    "severity": severity,
                }
                new_overlaps.append(item)
                if severity == "error":
                    _add_error(
                        report, "new_overlap",
                        f"{pair[0]} 与 {pair[1]} 新增重叠 {after_area:.10f} 平方度（超过 {SLIVER_MAX_DEG2:g}）",
                        pair=list(pair), beforeDeg2=before_area, afterDeg2=after_area,
                    )
                else:
                    _add_warning(
                        report, "machine_noise_overlap",
                        f"{pair[0]} 与 {pair[1]} 重叠增量 {delta:.3e} 平方度 <= {SLIVER_MAX_DEG2:g}，按机器噪声告警",
                        pair=list(pair), deltaDeg2=delta,
                    )

        # Transaction footprint / new gap conservation.
        old_union = shapely.union_all([old_geoms[i] for i in sorted(old_geoms)]) if old_geoms else None
        new_union = shapely.union_all([new_geoms[i] for i in sorted(new_geoms)]) if new_geoms else None
        old_union_area = float(old_union.area) if old_union is not None and not old_union.is_empty else 0.0
        new_union_area = float(new_union.area) if new_union is not None and not new_union.is_empty else 0.0
        lost_area = gained_area = 0.0
        if old_union is not None and not old_union.is_empty:
            if new_union is not None and not new_union.is_empty:
                lost_area = float(old_union.difference(new_union).area)
                gained_area = float(new_union.difference(old_union).area)
            else:
                lost_area = old_union_area
        elif new_union is not None and not new_union.is_empty:
            gained_area = new_union_area
        footprint_tol = max(OVERLAP_MIN_DEG2, AREA_REL_TOL * max(old_union_area, new_union_area, MIN_AREA))
        footprint_conserved = lost_area <= footprint_tol and gained_area <= footprint_tol
        outer_authorized = report["outerBoundaryAuthorization"] is not None
        selected_added = [entry["featureId"] for entry in selected if entry["op"] == "add"]
        selected_deleted = [entry["featureId"] for entry in selected if entry["op"] == "delete"]
        if (selected_added or selected_deleted) and not outer_authorized:
            _add_error(
                report, "unexplained_feature_add_delete",
                f"选中要素存在未解释的消失/增加：added={selected_added}, deleted={selected_deleted}；"
                "需显式史证或范围锁",
                added=selected_added, deleted=selected_deleted,
            )
        if not footprint_conserved:
            detail = {
                "lostDeg2": round(lost_area, 12),
                "gainedDeg2": round(gained_area, 12),
                "toleranceDeg2": round(footprint_tol, 12),
            }
            if not outer_authorized:
                if lost_area > footprint_tol:
                    _add_error(
                        report, "new_gap",
                        f"整体活动 footprint 丢失 {lost_area:.10f} 平方度；存在新增空隙或未解释的边界收缩",
                        **detail,
                    )
                if gained_area > footprint_tol:
                    _add_error(
                        report, "outer_boundary_changed_unexplained",
                        f"整体活动 footprint 增加 {gained_area:.10f} 平方度；外边界真变需显式史证/范围锁",
                        **detail,
                    )
            else:
                _add_warning(
                    report, "outer_boundary_change_authorized",
                    "外边界变化已由显式史证/范围锁授权",
                    authorization=report["outerBoundaryAuthorization"],
                    **detail,
                )

        selected_connected = None
        if len(selected) > 1 and not selected_added and not selected_deleted:
            selected_ids = {entry["featureId"] for entry in selected}
            graph = {sid: set() for sid in selected_ids}
            for pair in pair_before | pair_after:
                if pair[0] in selected_ids and pair[1] in selected_ids:
                    graph[pair[0]].add(pair[1])
                    graph[pair[1]].add(pair[0])
            start = sorted(selected_ids)[0]
            seen, stack_ids = {start}, [start]
            while stack_ids:
                current = stack_ids.pop()
                for other in graph[current]:
                    if other not in seen:
                        seen.add(other)
                        stack_ids.append(other)
            selected_connected = seen == selected_ids
            if not selected_connected:
                _add_error(
                    report, "selected_not_connected",
                    f"同批选中要素不是通过共边连通的一组面：{sorted(selected_ids)}",
                    selectedIds=sorted(selected_ids),
                )

        cross_province_pairs = []
        province_by_id = {}
        for rec in report["affected"]:
            province_by_id[rec["featureId"]] = rec.get("provinceCode")
        for rec in neighbors_public:
            province_by_id[rec["featureId"]] = rec.get("provinceCode")
        for pair in sorted(pair_before | pair_after):
            pa, pb = province_by_id.get(pair[0]), province_by_id.get(pair[1])
            if pa and pb and pa != pb:
                cross_province_pairs.append({"a": pair[0], "b": pair[1],
                                             "aProvince": pa, "bProvince": pb})
        report["transaction"]["crossProvincePairs"] = cross_province_pairs

        unchanged_neighbors_sha_ok = all(rec["unchangedSha"] for rec in neighbor_records)
        metrics = {
            "geometryValid": geometry_ok,
            "holeCountsPreserved": hole_ok,
            "adjacencyBefore": adjacency_before,
            "adjacencyAfter": adjacency_after,
            "adjacencyPreserved": not lost_adjacency and not gained_adjacency,
            "lostAdjacency": lost_adjacency,
            "gainedAdjacency": gained_adjacency,
            "overlapBeforeDeg2": round(sum(overlap_before.values()), 12),
            "overlapAfterDeg2": round(sum(overlap_after.values()), 12),
            "newOverlaps": new_overlaps,
            "footprintBeforeDeg2": round(old_union_area, 12),
            "footprintAfterDeg2": round(new_union_area, 12),
            "footprintLostDeg2": round(lost_area, 12),
            "footprintGainedDeg2": round(gained_area, 12),
            "newGapAreaDeg2": round(lost_area, 12),
            "footprintToleranceDeg2": round(footprint_tol, 12),
            "footprintConserved": footprint_conserved,
            "outerBoundaryChange": not footprint_conserved,
            "outerBoundaryAuthorized": outer_authorized,
            "unchangedNeighborsShaOk": unchanged_neighbors_sha_ok,
            "selectedConnected": selected_connected,
            "parentEvidence": parent is not None,
            "neighborCount": len(neighbor_records),
            "crossProvinceNeighborCount": len(report["transaction"]["crossProvinceNeighbors"]),
            "crossProvincePairCount": len(cross_province_pairs),
        }
        if not unchanged_neighbors_sha_ok:
            _add_error(
                report, "unselected_feature_changed",
                "至少一个未选中的邻面 SHA 前后不一致；未改要素必须保持 SHA",
            )
        report["validation"]["metrics"] = metrics


def _finalize(report):
    errors = report["validation"]["errors"]
    report["validation"]["ok"] = not errors
    report["validation"]["conclusion"] = "accepted" if not errors else "rejected"
    return report


def run_command(args, command: str) -> int:
    report = _new_report(args, command)
    if command == "plan" and not getattr(args, "out", None):
        _add_error(report, "args_invalid", "plan 模式必须提供 --out")
        _finalize(report)
        _write_report(report)
        return 2
    try:
        _execute(args, report)
    except producer.BuildError as exc:
        _add_error(report, exc.code, exc.message)
    except ValueError as exc:
        _add_error(report, "invalid_geometry", f"输入或几何无效：{exc}")
    except (OSError, sqlite3.Error) as exc:
        _add_error(report, "io_error", f"读取/计算失败：{exc}")
    except Exception as exc:  # noqa: BLE001
        _add_error(report, "internal_error", f"{type(exc).__name__}: {exc}")
    _finalize(report)
    if report["validation"]["ok"] and command == "plan":
        try:
            summary = producer.build_package(args)
            report["producer"] = summary
            validation_canonical = json.dumps(
                {
                    "codeVersion": report["codeVersion"],
                    "baselineRoot": report["baselineRoot"],
                    "affected": report["affected"],
                    "transaction": report["transaction"],
                    "validation": report["validation"],
                },
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
            report["publicationBinding"] = {
                "schema": "ctamap-native-feature-plan-publication-binding-v1",
                "baseVersion": summary.get("baseVersion"),
                "parentVersion": summary.get("parentVersion"),
                "version": summary.get("version"),
                "versionSha256": (summary.get("version") or {}).get("sha256"),
                "manifestSha256ByScope": {
                    scope_key: ref.get("sha256")
                    for scope_key, ref in (summary.get("scopes") or {}).items()
                },
                "objects": summary.get("objects"),
                "validationReportSha256": _sha256_bytes(validation_canonical),
            }
        except producer.BuildError as exc:
            _add_error(report, exc.code, exc.message)
            report["validation"]["ok"] = False
            report["validation"]["conclusion"] = "rejected"
        except Exception as exc:  # noqa: BLE001
            _add_error(report, "producer_error", f"{type(exc).__name__}: {exc}")
            report["validation"]["ok"] = False
            report["validation"]["conclusion"] = "rejected"
    _write_report(report)
    return 0 if report["validation"]["ok"] else 2


def build_parser():
    parser = argparse.ArgumentParser(
        description="Check/plan a small native-feature boundary transaction reusing the producer."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p, require_out=False):
        p.add_argument("--verified-list", required=True)
        p.add_argument("--out", required=require_out)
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
        p.add_argument("--outer-boundary-evidence",
                       help="explicit historical evidence reference authorizing outer boundary/add-delete change")
        p.add_argument("--scope-lock",
                       help="explicit 64-hex lowercase scope lock authorizing outer boundary/add-delete change")
        p.add_argument("--publication-job-id", default=None,
                       help="owner-approved publish job id for immutable version publication metadata")
        p.add_argument("--publication-job-version", default=None,
                       help="owner-approved publish job version (positive integer)")
        p.add_argument("--publication-export-digest-sha256", default=None,
                       help="server export_digest_sha256 binding this job/version")
        p.add_argument("--publication-base-root-version", default=None,
                       help="approved export base.root_version expected root")
        p.add_argument("--publication-base-active-version", default=None,
                       help="approved export base.active_version expected base")

    check_p = sub.add_parser("check", help="validate transaction only; write no objects")
    add_common(check_p, require_out=False)
    plan_p = sub.add_parser("plan", help="validate then run the existing producer if accepted")
    add_common(plan_p, require_out=True)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_command(args, args.command)


if __name__ == "__main__":
    raise SystemExit(main())
