#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the homepage map assets for CTAmap (public/home/map/*.json).

Reads the local CTAmap catalog SQLite **read-only**, one year at a time, and
writes one projected, simplified JSON per year plus an index.json holding the
projection, graticule, scale and per-year metadata.

Design notes
------------
* Every year is rendered from that year's own province-level geometry
  (feature.level == 'province').  Years are never merged or borrowed from a
  neighbouring era.  Simplified results are cached in memory by `geometry_id`
  so identical catalog geometries are processed once.
* Carrier features (names such as "外缘与归属待核覆盖" / "无省级归属…") are not
  administrative units and are excluded from rendering and counts.
* Projection: spherical Albers equal-area conic, standard parallels 25°N and
  47°N, central meridian 105°E.  Coordinates are projected into a fixed
  1000-wide viewBox shared by every year.
* Output contains only projected SVG path data, unit names/codes and
  per-year counts.  No raw catalog `properties`, source paths or research
  fields are written to the public assets.

Usage (from the repository root)
--------------------------------
    python tools/home/build_home_map.py
    # or a single year / range while iterating:
    python tools/home/build_home_map.py --years 2026-2026 --out /tmp/out

Requires Python 3.10+, shapely and numpy.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np
from shapely import make_valid
from shapely.geometry import MultiPolygon, Polygon, shape
from shapely.ops import unary_union

# --------------------------------------------------------------------------
# Map document constants (derived from the catalog extents, see EXTENT)
# --------------------------------------------------------------------------
def _default_db():
    """Resolve the catalog path without hard-coding a machine path.

    Preference: --db argument, then the project-root ``local_paths.py``
    (``get_path('CTAMAP_CATALOG')``), then the ``CTAMAP_CATALOG`` env var.
    """
    import os

    project_root = Path(__file__).resolve().parents[2]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    try:
        from local_paths import get_path  # type: ignore

        candidate = Path(get_path("CTAMAP_CATALOG"))
        if candidate.exists():
            return candidate
    except Exception:
        pass
    env = os.environ.get("CTAMAP_CATALOG")
    if env and Path(env).exists():
        return Path(env)
    return None

YEAR_MIN, YEAR_MAX = 1949, 2026
VIEW_W = 1000.0
PAD_RATIO = 0.035

# Geographic extent used only to size the shared viewBox: outer bounds of the
# province geometries in the catalog (mainland + Taiwan + South China Sea
# islands down to ~3.8°N).
EXTENT = (73.3, 3.6, 135.3, 53.8)  # lon_min, lat_min, lon_max, lat_max

# Albers equal-area conic (spherical).
LON0, LAT1, LAT2 = 105.0, 25.0, 47.0
_N = (math.sin(math.radians(LAT1)) + math.sin(math.radians(LAT2))) / 2
_C = math.cos(math.radians(LAT1)) ** 2 + 2 * _N * math.sin(math.radians(LAT1))
_RHO0 = math.sqrt(_C) / _N

# Ring filtering (degrees^2): at 1000 px, 1 px ≈ 0.05°, so rings below
# ~0.004 deg² are sub-pixel.  Tiny rings in the South China Sea box are
# exported as point markers ("islands") so the archipelago still reads.
MIN_RING_AREA = 0.0035
SCS_BOX = (104.0, 2.0, 123.0, 23.0)
ISLAND_MAX_AREA = 0.05
OUTLINE_MIN_AREA = 0.02

CARRIER_MARKERS = ("覆盖", "待核", "无省级归属", "不统计")


# --------------------------------------------------------------------------
# Projection helpers
# --------------------------------------------------------------------------
def project(lon, lat):
    """Lon/lat (degrees) -> Albers plane coordinates (unit sphere)."""
    lon = np.radians(np.asarray(lon, dtype=np.float64))
    lat = np.radians(np.asarray(lat, dtype=np.float64))
    rho = np.sqrt(_C - 2 * _N * np.sin(lat)) / _N
    theta = _N * (lon - math.radians(LON0))
    x = rho * np.sin(theta)
    y = _RHO0 - rho * np.cos(theta)
    return x, y


def _extent_plane():
    lons = np.linspace(EXTENT[0], EXTENT[2], 161)
    lats = np.linspace(EXTENT[1], EXTENT[3], 161)
    glon, glat = np.meshgrid(lons, lats)
    x, y = project(glon.ravel(), glat.ravel())
    return float(x.min()), float(y.min()), float(x.max()), float(y.max())


_PX0, _PY0, _PX1, _PY1 = _extent_plane()
_SCALE = (VIEW_W * (1 - 2 * PAD_RATIO)) / (_PX1 - _PX0)
VIEW_H = round(VIEW_W * (_PY1 - _PY0) / (_PX1 - _PX0), 1)
_OFF_X = VIEW_W * PAD_RATIO - _PX0 * _SCALE
_OFF_Y = VIEW_H * PAD_RATIO - _PY0 * _SCALE


def to_px(lon, lat):
    x, y = project(lon, lat)
    px = np.asarray(x) * _SCALE + _OFF_X
    py = VIEW_H - (np.asarray(y) * _SCALE + _OFF_Y)
    return px, py


# --------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------
def rd(points, tol):
    """Iterative Douglas-Peucker on a coordinate sequence (ndarray Nx2)."""
    pts = np.asarray(points, dtype=np.float64)
    n = len(pts)
    if n <= 2:
        return pts
    keep = np.zeros(n, dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    tol2 = tol * tol
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        ax, ay = pts[a]
        bx, by = pts[b]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        px, py = pts[a + 1 : b, 0], pts[a + 1 : b, 1]
        if seg2 == 0.0:
            dist2 = (px - ax) ** 2 + (py - ay) ** 2
        else:
            t = np.clip(((px - ax) * dx + (py - ay) * dy) / seg2, 0.0, 1.0)
            dist2 = (px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2
        idx = int(np.argmax(dist2))
        if dist2[idx] > tol2:
            k = a + 1 + idx
            keep[k] = True
            stack.append((a, k))
            stack.append((k, b))
    return pts[keep]


def ring_area_signed(ring):
    r = np.asarray(ring, dtype=np.float64)
    return float(np.sum(r[:-1, 0] * r[1:, 1] - r[1:, 0] * r[:-1, 1]) / 2.0)


def poly_parts(geom):
    """Yield rings-lists from Polygon/MultiPolygon/GeometryCollection dicts."""
    t = geom["type"]
    if t == "Polygon":
        yield geom["coordinates"]
    elif t == "MultiPolygon":
        for poly in geom["coordinates"]:
            yield poly
    elif t == "GeometryCollection":
        for g in geom["geometries"]:
            yield from poly_parts(g)
    else:
        raise ValueError(f"unsupported geometry type {t}")


def in_scs(lon, lat):
    return SCS_BOX[0] <= lon <= SCS_BOX[2] and SCS_BOX[1] <= lat <= SCS_BOX[3]


def simplify_rings(geom, tol):
    """Return (rings, islands).

    rings   : list of simplified outer rings (lon/lat ndarray, closed)
    islands : list of (lon, lat) centroids for tiny South China Sea islets
    """
    rings, islands = [], []
    for poly in poly_parts(geom):
        outer = np.asarray(poly[0], dtype=np.float64)
        area = abs(ring_area_signed(outer))
        cx, cy = float(outer[:, 0].mean()), float(outer[:, 1].mean())
        if area < MIN_RING_AREA:
            if in_scs(cx, cy) and area <= ISLAND_MAX_AREA:
                islands.append((cx, cy))
            continue
        if area < ISLAND_MAX_AREA * 0.2 and in_scs(cx, cy) and len(outer) <= 12:
            islands.append((cx, cy))
            continue
        simp = rd(outer, tol)
        if len(simp) >= 4:
            simp[-1] = simp[0]
            rings.append(simp)
    return rings, islands


def _join_nums(nums):
    """Concatenate numbers with the fewest valid SVG separators.

    A leading '-' starts a new number without a separator, so "3-2" is 3, -2.
    """
    out = ""
    for v in nums:
        text = str(v)
        if out and not text.startswith("-"):
            out += " "
        out += text
    return out


def rings_to_path(rings_px, min_pts=3):
    """Projected rings -> one compact SVG path string.

    Coordinates are rounded to whole viewBox units (viewBox is 1000 wide, so
    <1/1000 of the map width); following points are encoded as relative
    integer deltas, which roughly halves the payload versus absolute decimals.
    """
    out = []
    for px, py in rings_px:
        if len(px) < min_pts + 1:
            continue
        pts, last = [], None
        for x, y in zip(px[:-1], py[:-1]):
            q = (int(round(float(x))), int(round(float(y))))
            if q != last:
                pts.append(q)
                last = q
        if len(pts) < min_pts:
            continue
        x0, y0 = pts[0]
        seg = ["M" + _join_nums((x0, y0))]
        cx, cy = x0, y0
        deltas = []
        for x, y in pts[1:]:
            dx, dy = x - cx, y - cy
            if dx == 0 and dy == 0:
                continue
            deltas.extend((dx, dy))
            cx, cy = x, y
        if not deltas:
            continue
        seg.append("l" + _join_nums(deltas))
        seg.append("Z")
        out.append("".join(seg))
    return "".join(out)


def project_rings(rings):
    out = []
    for r in rings:
        x, y = to_px(r[:, 0], r[:, 1])
        out.append((x, y))
    return out


# Radius (viewBox units) of the marker drawn for units too small to keep a
# visible outline at this scale, e.g. Macao (~0.05° across ≈ 1 px).
MIN_MARKER_RADIUS = 1.6


def marker_path(px, py):
    """A small diamond centred on (px, py) so tiny units stay drawable."""
    x, y = int(round(float(px))), int(round(float(py)))
    r = MIN_MARKER_RADIUS
    pts = [
        (int(round(x + r)), y),
        (x, int(round(y + r))),
        (int(round(x - r)), y),
        (x, int(round(y - r))),
    ]
    unique = []
    for p in pts:
        if p not in unique:
            unique.append(p)
    if len(unique) < 3:
        return ""
    x0, y0 = unique[0]
    seg = ["M" + _join_nums((x0, y0))]
    cx, cy = x0, y0
    deltas = []
    for x1, y1 in unique[1:]:
        deltas.extend((x1 - cx, y1 - cy))
        cx, cy = x1, y1
    if not deltas:
        return ""
    seg.append("l" + _join_nums(deltas))
    seg.append("Z")
    return "".join(seg)


def project_points(points):
    if not points:
        return []
    arr = np.asarray(points, dtype=np.float64)
    x, y = to_px(arr[:, 0], arr[:, 1])
    # de-duplicate on a 2.5 px grid so dense islet clusters stay light
    seen, out = set(), []
    for a, b in zip(x, y):
        key = (round(float(a) / 2.5), round(float(b) / 2.5))
        if key in seen:
            continue
        seen.add(key)
        out.append([round(float(a), 1), round(float(b), 1)])
    return out


def is_carrier(props):
    """True when a province row is a coverage carrier, not an administrative unit.

    Mirrors ``tools/overview/build_overview._is_carrier`` exactly so home and
    overview agree on the province code set for every year (DA4-009):

    1. ``identity.isCarrier == True`` is authoritative.
    2. Descriptive carrier names (``…覆盖`` / ``…待核`` / ``无省级归属…``) are
       skipped, as on the front end.
    3. A name that is *exactly* one marker word is a placeholder name, not a
       carrier signal.
    """
    identity = props.get("identity")
    if isinstance(identity, dict) and identity.get("isCarrier") is True:
        return True
    name = str(props.get("name") or "").strip()
    if name in CARRIER_MARKERS:
        return False
    return any(m in name for m in CARRIER_MARKERS)


def unit_short(name):
    for suf in ("特别行政区", "维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "省", "市", "地区"):
        if name.endswith(suf) and len(name) > len(suf):
            return name[: -len(suf)]
    return name


def is_taiwan(unit):
    return unit["code"] == "710000" or unit["name"].startswith("台湾")


# --------------------------------------------------------------------------
# Static map furniture: graticule, scale bar, annotations
# --------------------------------------------------------------------------
def build_graticule():
    meridians, parallels = [], []

    def to_path(arr):
        arr = np.asarray(arr, dtype=np.float64)
        x, y = to_px(arr[:, 0], arr[:, 1])
        pts = [(round(float(a), 1), round(float(b), 1)) for a, b in zip(x, y)]
        return "M" + "L".join(f"{a} {b}" for a, b in pts), x, y

    lon_labels, lat_labels = [], []
    for lon in range(70, 141, 10):
        lats = np.linspace(EXTENT[1], EXTENT[3], 120)
        arr = np.column_stack([np.full_like(lats, lon), lats])
        d, x, y = to_path(arr)
        i = int(np.argmin(y))
        meridians.append({"d": d, "lon": lon})
        lon_labels.append({"lon": lon, "x": round(float(x[i]), 1), "y": round(float(y[i]), 1)})
    for lat in range(10, 61, 10):
        lons = np.linspace(EXTENT[0], EXTENT[2], 160)
        arr = np.column_stack([lons, np.full_like(lons, lat)])
        d, x, y = to_path(arr)
        i = int(np.argmin(x))
        parallels.append({"d": d, "lat": lat})
        lat_labels.append({"lat": lat, "x": round(float(x[i]), 1), "y": round(float(y[i]), 1)})
    return {
        "meridians": meridians,
        "parallels": parallels,
        "lonLabels": lon_labels,
        "latLabels": lat_labels,
    }


def build_scale_and_meta():
    # Local scale along the central meridian at 35°N.  Albers is equal-area,
    # so scale differs by direction; the bar is labelled "约".
    lat = 35.0
    _, y_a = project(LON0, lat - 0.5)
    _, y_b = project(LON0, lat + 0.5)
    px_per_deg_lat = abs(float(y_b - y_a)) * _SCALE
    bar_km = 500
    bar_px = round(bar_km / 111.32 * px_per_deg_lat, 1)
    return {
        "scaleBar": {"km": bar_km, "px": bar_px, "label": "约 500 千米", "refLat": lat},
        "caption": {
            "projection": "阿尔伯斯等积圆锥投影 · 标准纬线 25°N、47°N · 中央经线 105°E",
            "boundary": "界线据 CTAmap R1 省级区划数据简化绘制",
            "scope": "含台湾省、香港特别行政区、澳门特别行政区及南海诸岛",
        },
    }


# --------------------------------------------------------------------------
# Catalog access
# --------------------------------------------------------------------------
def open_ro(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def read_year(conn, year):
    cur = conn.execute(
        """
        SELECT f.province, f.geometry_id, f.properties, g.body
        FROM feature f JOIN geometry g ON g.geometry_id = f.geometry_id
        WHERE f.year = ? AND f.level = 'province'
        """,
        (year,),
    )
    rows = []
    for province, geometry_id, props_raw, geom_raw in cur.fetchall():
        props = json.loads(props_raw)
        if is_carrier(props):
            continue
        rows.append(
            {
                "code": str(props.get("code") or province or "").zfill(6),
                "name": str(props.get("name") or "").strip(),
                "geometry_id": geometry_id,
                "geom": json.loads(geom_raw),
            }
        )
    return rows


# --------------------------------------------------------------------------
# Main build
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="Build CTAmap homepage province map assets.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--db",
        default=None,
        help="catalog SQLite path, opened read-only (default: local_paths.get_path('CTAMAP_CATALOG'))",
    )
    ap.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parents[2] / "public" / "home" / "map"),
        help="output directory",
    )
    ap.add_argument("--tol", type=float, default=0.02, help="Douglas-Peucker tolerance in degrees")
    ap.add_argument("--years", default=f"{YEAR_MIN}-{YEAR_MAX}", help="e.g. 1949-2026 or 2026-2026")
    args = ap.parse_args()

    y0, _, y1 = args.years.partition("-")
    years = list(range(int(y0), int(y1 or y0) + 1))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    db_path = Path(args.db) if args.db else _default_db()
    if db_path is None or not db_path.exists():
        ap.error(
            "catalog database not found: pass --db PATH or set CTAMAP_CATALOG "
            "(or provide local_paths.get_path('CTAMAP_CATALOG'))"
        )
    conn = open_ro(db_path)
    manifest = json.loads(conn.execute("SELECT body FROM manifest LIMIT 1").fetchone()[0])

    geom_cache = {}   # geometry_id -> (rings, islands)
    path_cache = {}   # geometry_id -> (path, dots, bbox)

    t0 = time.time()
    index_years = []
    total_bytes = 0

    for year in years:
        units = read_year(conn, year)
        filled = []

        provinces = []
        union_inputs = []
        for u in units:
            gid = u["geometry_id"]

            if gid not in geom_cache:
                geom_cache[gid] = simplify_rings(u["geom"], args.tol)
            rings, islands = geom_cache[gid]

            if gid not in path_cache:
                # Full-resolution rings for the province silhouette, simplified.
                raw_rings = []
                largest_ring = None
                largest_area = -1.0
                for poly in poly_parts(u["geom"]):
                    outer = np.asarray(poly[0], dtype=np.float64)
                    area = abs(ring_area_signed(outer))
                    if area > largest_area:
                        largest_ring, largest_area = outer, area
                    if area < MIN_RING_AREA:
                        continue
                    cx, cy = float(outer[:, 0].mean()), float(outer[:, 1].mean())
                    if area < ISLAND_MAX_AREA * 0.2 and in_scs(cx, cy) and len(outer) <= 12:
                        continue
                    simp = rd(outer, args.tol)
                    if len(simp) >= 4:
                        simp[-1] = simp[0]
                        raw_rings.append(simp)
                if not raw_rings and largest_ring is not None:
                    # Units smaller than MIN_RING_AREA (e.g. Macao, ~0.001 deg²)
                    # would otherwise export an empty `path`, leaving an
                    # undrawable unit in the 78-year list. Keep their largest
                    # ring so every feature stays selectable and renderable.
                    simp = rd(largest_ring, args.tol * 0.25)
                    if len(simp) >= 4:
                        simp[-1] = simp[0]
                        raw_rings.append(simp)
                prpx = project_rings(raw_rings)
                path = rings_to_path(prpx)
                dots = project_points(islands)
                xs = [float(v) for x_, _ in prpx for v in x_]
                ys = [float(v) for _, y_ in prpx for v in y_]
                bbox = (
                    [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)]
                    if xs
                    else None
                )
                if not path or (bbox and (bbox[2] - bbox[0] < 2 or bbox[3] - bbox[1] < 2)):
                    # Last resort: the outline collapsed to (at most) one or two
                    # viewBox units — a speck that is neither visible nor
                    # reliably clickable. Draw a fixed-size diamond at the
                    # unit's projected centre so every unit in the 78-year list
                    # has a non-empty, visible `path`.
                    centre = None
                    if islands:
                        # `islands` are lon/lat centroids; project them once more.
                        x, y = to_px(np.array([islands[0][0]]), np.array([islands[0][1]]))
                        centre = [float(x[0]), float(y[0])]
                    elif largest_ring is not None:
                        x, y = to_px(
                            np.array([float(largest_ring[:, 0].mean())]),
                            np.array([float(largest_ring[:, 1].mean())]),
                        )
                        centre = [float(x[0]), float(y[0])]
                    if centre is not None:
                        marker = marker_path(centre[0], centre[1])
                        if marker:
                            path = marker
                            r = MIN_MARKER_RADIUS
                            bbox = [
                                round(centre[0] - r, 1),
                                round(centre[1] - r, 1),
                                round(centre[0] + r, 1),
                                round(centre[1] + r, 1),
                            ]
                path_cache[gid] = (path, dots, bbox)
            path, dots, bbox = path_cache[gid]

            provinces.append(
                {
                    "code": u["code"],
                    "name": u["name"],
                    "short": unit_short(u["name"]),
                    "path": path,
                    "dots": dots,
                    "bbox": bbox,
                }
            )
            if rings:
                polys = []
                for r in rings:
                    try:
                        pg = Polygon(r)
                        if pg.is_valid and not pg.is_empty:
                            polys.append(pg)
                    except Exception:
                        pass
                if polys:
                    union_inputs.append(MultiPolygon(polys) if len(polys) > 1 else polys[0])

        # ---- national outline -------------------------------------------------
        # The catalog's province polygons do not share exact edges (slivers of
        # a few metres), so a raw union is closed with a tiny buffer, then
        # simplified.  Interior holes are data slivers and are dropped.
        outline = ""
        if union_inputs:
            try:
                merged = unary_union(union_inputs)
                eps = 0.008
                closed = merged.buffer(eps, join_style=2).buffer(-eps, join_style=2)
                parts = list(closed.geoms) if hasattr(closed, "geoms") else [closed]
                out_rings = []
                for g in parts:
                    if getattr(g, "is_empty", True) or g.geom_type != "Polygon":
                        continue
                    if g.area < OUTLINE_MIN_AREA:
                        continue
                    outer = np.asarray(g.exterior.coords, dtype=np.float64)
                    simp = rd(outer, args.tol * 1.25)
                    if len(simp) >= 4:
                        simp[-1] = simp[0]
                        out_rings.append(simp)
                outline = rings_to_path(project_rings(out_rings))
            except Exception as exc:  # outline is decorative; keep the year usable
                print(f"  ! outline failed for {year}: {exc}", file=sys.stderr)

        provinces.sort(key=lambda p: (p["code"], p["name"]))
        doc = {"year": year, "outline": outline, "provinces": provinces}
        path_json = out_dir / f"{year}.json"
        with open(path_json, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
        size = path_json.stat().st_size
        total_bytes += size

        index_years.append({"year": year, "provinceCount": len(provinces), "filled": filled})
        print(
            f"  {year}: {len(provinces)} units, {size / 1024:.1f} KB, "
            f"outline={'ok' if outline else 'none'}"
        )
        del units

    # County counts for lightweight context (all county features per year).
    county_counts = {
        str(int(y)): int(c)
        for y, c in conn.execute("SELECT year, count(*) FROM feature WHERE level='county' GROUP BY year")
    }

    index = {
        "schema": "ctamap-home-map/1",
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": {
            "label": manifest.get("label"),
            "revision": manifest.get("revision"),
            "range": [YEAR_MIN, YEAR_MAX],
            "note": "省级界线取自 CTAmap 本地目录数据库；按年读取、逐环简化后投影。",
        },
        "projection": {
            "name": "Albers equal-area conic",
            "nameZh": "阿尔伯斯等积圆锥投影",
            "standardParallels": [LAT1, LAT2],
            "centralMeridian": LON0,
            "viewBox": [0, 0, VIEW_W, VIEW_H],
            "simplifyToleranceDeg": args.tol,
        },
        "graticule": build_graticule(),
        "annotations": build_scale_and_meta(),
        "years": index_years,
        "countyCounts": county_counts,
    }
    with open(out_dir / "index.json", "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, separators=(",", ":"))

    print(
        f"done: {len(years)} years, total {total_bytes / 1024 / 1024:.2f} MB, "
        f"viewBox {VIEW_W}x{VIEW_H}, {time.time() - t0:.1f}s"
    )


if __name__ == "__main__":
    main()
