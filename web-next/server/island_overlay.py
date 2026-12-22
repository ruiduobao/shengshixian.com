"""Optional, read-only, prevalidated Neilingding Island display overlay.

No configuration or files are created here. See load_overlay's docstring for the
manifest format. A caller should load once before serving requests, and reload
or restart if any of the validated inputs change.
"""
from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import math
import re
import sqlite3
import threading
from dataclasses import dataclass
from contextlib import closing
from pathlib import Path
from types import MappingProxyType


class OverlayError(ValueError):
    """An existing overlay is incomplete, unreviewed, or inconsistent."""


_CODES = {"prefecture": ("440400", "440300"), "county": ("440402", "440305")}
_SHA = re.compile(r"^[0-9a-f]{64}$")


_DIGEST_LOCK = threading.Lock()
_DIGEST_CACHE = {}
_DIGEST_INFLIGHT = {}


def _digest(path):
    """SHA-256 with path+stat cache; unchanged large files are hashed once.

    Hashing runs outside the cache lock so independent files (for example one
    overlay per year) can be verified concurrently. Concurrent requests for
    the exact same path+stat share one in-flight digest instead of hashing
    the same bytes again.
    """
    resolved = Path(path).resolve()
    stat = resolved.stat()
    key = (str(resolved), stat.st_size, stat.st_mtime_ns)
    with _DIGEST_LOCK:
        cached = _DIGEST_CACHE.get(key)
        if cached is not None:
            return cached
        inflight = _DIGEST_INFLIGHT.get(key)
        if inflight is None:
            inflight = concurrent.futures.Future()
            _DIGEST_INFLIGHT[key] = inflight
            owner = True
        else:
            owner = False
    if not owner:
        return inflight.result()
    try:
        h = hashlib.sha256()
        with resolved.open("rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                h.update(block)
        value = h.hexdigest()
    except BaseException as exc:
        with _DIGEST_LOCK:
            _DIGEST_INFLIGHT.pop(key, None)
        inflight.set_exception(exc)
        raise
    with _DIGEST_LOCK:
        stale = [k for k in _DIGEST_CACHE if k[0] == key[0] and k != key]
        for stale_key in stale:
            del _DIGEST_CACHE[stale_key]
        _DIGEST_CACHE[key] = value
        _DIGEST_INFLIGHT.pop(key, None)
    inflight.set_result(value)
    return value


def geometry_hash(value):
    """SHA-256 of compact, UTF-8, sorted-key JSON; also used for polygons."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _check_hash(value, expected, label):
    if not isinstance(expected, str) or not _SHA.fullmatch(expected) or value != expected:
        raise OverlayError(f"{label} SHA-256 mismatch")


def _local_file(root, name):
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise OverlayError("receipt path must be relative to overlay directory")
    root = Path(root).resolve()
    result = (root / name).resolve()
    if not result.is_relative_to(root) or not result.is_file():
        raise OverlayError("invalid receipt path")
    return result


def _polygons(geometry):
    if not isinstance(geometry, dict):
        raise OverlayError("missing geometry")
    kind, coords = geometry.get("type"), geometry.get("coordinates")
    if kind == "Polygon":
        polygons = [coords]
    elif kind == "MultiPolygon":
        polygons = coords
    else:
        raise OverlayError("geometry must be Polygon or MultiPolygon")
    if not isinstance(polygons, list) or not polygons:
        raise OverlayError("empty geometry")
    for poly in polygons:
        if not isinstance(poly, list) or not poly:
            raise OverlayError("empty polygon")
        for ring in poly:
            if not isinstance(ring, list) or len(ring) < 4 or ring[0] != ring[-1]:
                raise OverlayError("invalid polygon ring")
            for p in ring:
                if (not isinstance(p, list) or len(p) < 2 or
                    any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in p[:2]) or
                    not -180 <= p[0] <= 180 or not -90 <= p[1] <= 90):
                    raise OverlayError("invalid geographic coordinate")
    return polygons


def _inside_ring(point, ring):
    x, y = point
    inside = False
    for a, b in zip(ring, ring[1:]):
        cross = (x-a[0])*(b[1]-a[1]) - (y-a[1])*(b[0]-a[0])
        if abs(cross) < 1e-12 and min(a[0], b[0]) <= x <= max(a[0], b[0]) and min(a[1], b[1]) <= y <= max(a[1], b[1]):
            return True
        if (a[1] > y) != (b[1] > y) and x < (b[0]-a[0])*(y-a[1])/(b[1]-a[1])+a[0]:
            inside = not inside
    return inside


def _contains(poly, point):
    return _inside_ring(point, poly[0]) and not any(_inside_ring(point, ring) for ring in poly[1:])


def _bbox(poly):
    points = [p for ring in poly for p in ring]
    return [min(p[0] for p in points), min(p[1] for p in points),
            max(p[0] for p in points), max(p[1] for p in points)]


def _make_geometry(polygons):
    if not polygons:
        raise OverlayError("migration would leave an empty source geometry")
    return {"type": "Polygon", "coordinates": polygons[0]} if len(polygons) == 1 else {"type": "MultiPolygon", "coordinates": polygons}


def _read_feature(conn, year, level, feature_id):
    rows = conn.execute(
        "SELECT f.properties, g.body FROM feature f LEFT JOIN geometry g ON g.geometry_id=f.geometry_id "
        "WHERE f.year=? AND f.level=? AND f.province=? AND f.feature_id=?",
        (year, level, "440000", feature_id)).fetchall()
    if len(rows) != 1:
        raise OverlayError("feature ID is missing or not unique")
    props, geom = rows[0]
    props = json.loads(props)
    fields = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
    return {"type": "Feature", "properties": {field: props.get(field) for field in fields}, "geometry": json.loads(geom)}


@dataclass(frozen=True)
class Overlay:
    year: int
    corrected_path: Path
    source_path: Path
    version: str
    # Private JSON snapshots prevent accidental mutation by callers.
    _features: object
    _original_hashes: object


def load_overlay(overlay_dir, year, catalog_path, source_gpkg_path, corrected_gpkg_path, version):
    """Load <overlay_dir>/<year>.json, or return None if absent/disabled.

    Manifest v1: schema=1, year, status='approved', catalog_sha256,
    source_gpkg_sha256, corrected_gpkg_sha256, version, receipts (nonempty
    list of {path, sha256}, relative to overlay_dir), levels with exactly
    prefecture and county. Each level has source_feature_id, target_feature_id,
    source_geometry_sha256, target_geometry_sha256, polygon_sha256, point
    [lon,lat], and bbox [minlon,minlat,maxlon,maxlat]. Bbox is the exact
    bbox of the reviewed display polygon; hashes use geometry_hash().

    The caller supplies actual source and corrected GPKG paths for this year;
    the manifest binds both file contents and the original R1/R2 version.
    Existing invalid manifests raise OverlayError, never silently fall back.
    """
    if overlay_dir is None:
        return None
    if isinstance(year, bool) or not isinstance(year, int) or not 1949 <= year <= 2026:
        raise OverlayError("invalid year")
    path = Path(overlay_dir) / f"{year}.json"
    if not path.exists():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("schema") != 1 or manifest.get("year") != year or manifest.get("status") != "approved":
            raise OverlayError("manifest schema, year or approval invalid")
        if version not in ("R1", "R2") or manifest.get("version") != version:
            raise OverlayError("source version mismatch")
        if Path(corrected_gpkg_path).name != f"T{year}_NLD.gpkg":
            raise OverlayError("corrected GPKG filename does not match year")
        for file_path, field in ((catalog_path, "catalog_sha256"), (source_gpkg_path, "source_gpkg_sha256"), (corrected_gpkg_path, "corrected_gpkg_sha256")):
            _check_hash(_digest(file_path), manifest.get(field), field)
        receipts = manifest.get("receipts")
        if not isinstance(receipts, list) or not receipts:
            raise OverlayError("review receipts required")
        for receipt in receipts:
            _check_hash(_digest(_local_file(overlay_dir, receipt["path"])), receipt["sha256"], "receipt")
        levels = manifest.get("levels")
        if not isinstance(levels, dict) or set(levels) != set(_CODES):
            raise OverlayError("both reviewed levels are required")
        features, originals = {}, {}
        uri = Path(catalog_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            for level, codes in _CODES.items():
                spec = levels[level]
                src = _read_feature(conn, year, level, spec["source_feature_id"])
                dst = _read_feature(conn, year, level, spec["target_feature_id"])
                for feature, code, role in ((src, codes[0], "source"), (dst, codes[1], "target")):
                    props = feature["properties"]
                    if (str(props.get("code")) != code or props.get("featureId") != spec[role + "_feature_id"] or
                        props.get("level") != level or str(props.get("provinceCode")) != "440000" or props.get("year") != year):
                        raise OverlayError(f"{level} {role} feature properties mismatch")
                    _check_hash(geometry_hash(feature["geometry"]), spec[role + "_geometry_sha256"], role + " geometry")
                point, bbox = spec["point"], spec["bbox"]
                if (not isinstance(point, list) or len(point) != 2 or
                    not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in point) or
                    not 113.78 <= point[0] <= 113.82 or not 22.40 <= point[1] <= 22.43):
                    raise OverlayError("verification point outside Neilingding Island")
                source_polys, target_polys = _polygons(src["geometry"]), _polygons(dst["geometry"])
                matches = [(side, i, poly) for side, polys in (("source", source_polys), ("target", target_polys))
                           for i, poly in enumerate(polys) if _contains(poly, point)]
                if len(matches) != 1:
                    raise OverlayError("verification point must identify exactly one polygon")
                for other_id, body in conn.execute(
                    "SELECT f.feature_id, g.body FROM feature f LEFT JOIN geometry g ON g.geometry_id=f.geometry_id "
                    "WHERE f.year=? AND f.level=? AND f.province=? AND f.feature_id NOT IN (?,?)",
                    (year, level, "440000", spec["source_feature_id"], spec["target_feature_id"])):
                    if body and any(_contains(poly, point) for poly in _polygons(json.loads(body))):
                        raise OverlayError(f"verification point also matches feature {other_id}")
                side, index, polygon = matches[0]
                actual_bbox = _bbox(polygon)
                if (bbox != actual_bbox or not 113.75 <= bbox[0] <= bbox[2] <= 113.85 or
                    not 22.38 <= bbox[1] <= bbox[3] <= 22.45):
                    raise OverlayError("polygon bbox mismatch or outside island guard")
                _check_hash(geometry_hash(polygon), spec["polygon_sha256"], "polygon")
                if sum(geometry_hash(p) == spec["polygon_sha256"] for p in source_polys + target_polys) != 1:
                    raise OverlayError("polygon is duplicated")
                if side == "source":
                    src["geometry"] = _make_geometry(source_polys[:index] + source_polys[index+1:])
                    dst["geometry"] = _make_geometry(target_polys + [polygon])
                for feature, role in ((src, "source"), (dst, "target")):
                    key = (level, feature["properties"]["featureId"])
                    features[key] = json.dumps(feature, ensure_ascii=False, separators=(",", ":"))
                    originals[key] = spec[role + "_geometry_sha256"]
        return Overlay(year, Path(corrected_gpkg_path).resolve(), Path(source_gpkg_path).resolve(), version,
                       MappingProxyType(features), MappingProxyType(originals))
    except OverlayError:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error) as exc:
        raise OverlayError(f"invalid overlay for {year}: {exc}") from exc


def corrected_feature(overlay, year, level, province, feature_id):
    """Return a corrected Feature, or None when this key is not overlaid."""
    if overlay is None or year != overlay.year or province != "440000":
        return None
    value = overlay._features.get((level, feature_id))
    return json.loads(value) if value is not None else None


def apply_features(overlay, year, level, province, features):
    """Replace matching features, preserving order and checking source geometry."""
    if overlay is None or year != overlay.year or level not in _CODES or province != "440000":
        return features
    result, seen = [], set()
    for feature in features:
        fid = feature.get("properties", {}).get("featureId")
        key = (level, fid)
        if key in overlay._features:
            if key in seen or geometry_hash(feature.get("geometry")) != overlay._original_hashes[key]:
                raise OverlayError("feature collection differs from validated catalog")
            seen.add(key)
            result.append(json.loads(overlay._features[key]))
        else:
            result.append(feature)
    expected = {key for key in overlay._features if key[0] == level}
    if seen != expected:
        raise OverlayError("feature collection missing reviewed features")
    return result


def apply_catalog(overlay, year, entry):
    """Catalog entries are province aggregates; Guangdong's extent is unchanged."""
    return copy.deepcopy(entry)


def resolve_download(overlay, year, original_path, original_version):
    if overlay is None or overlay.year != year:
        return original_path, original_version
    if original_version != overlay.version or original_path is None or Path(original_path).resolve() != overlay.source_path:
        raise OverlayError("source path or version changed after overlay validation")
    return overlay.corrected_path, overlay.version
