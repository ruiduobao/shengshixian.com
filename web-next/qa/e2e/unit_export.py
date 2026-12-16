#!/usr/bin/env python3
"""Independent Playwright check for selected-region downloads on the Atlas page.

Drives the real UI: selects a feature via the search box, opens the detail
drawer, clicks the "下载" trigger, downloads all six formats via
``.re-downloads .re-format-btn[data-format=...]`` and parses each real file.
Also verifies that downloads never navigate away and that old region / full-year
jump controls are absent from the selected-only dialog.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import struct
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
FORMAT_ORDER = ("geojson", "kml", "svg", "jpg", "shp", "csv")
EXTENSIONS = {"geojson": "geojson", "kml": "kml", "svg": "svg", "jpg": "jpg", "shp": "zip", "csv": "csv"}
KML_NS = "http://www.opengis.net/kml/2.2"
SVG_NS = "http://www.w3.org/2000/svg"
DBF_FIELDS = ("featureId", "code", "name", "level", "provinceCd", "provinceNm", "year", "kind")


@dataclass(frozen=True)
class Scenario:
    key: str
    name: str
    code: str
    level: str
    province: str
    year: int


SCENARIOS = (
    Scenario("nanshan-county", "南山区", "440305", "county", "440000", 2024),
    Scenario("shenzhen-prefecture", "深圳市", "440300", "prefecture", "440000", 2024),
)


def check(errors: list[str], condition: bool, message: str) -> None:
    if not condition:
        errors.append(message)


def fetch_json(url: str, timeout: float = 60.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def normalize_base_url(raw: str) -> str:
    parsed = urlsplit(raw.strip())
    if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS:
        raise ValueError("--base-url must be a loopback http origin")
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("--base-url must be an origin without path/query/fragment")
    port = parsed.port or 80
    return f"http://{parsed.hostname}:{port}"


def fetch_source_feature(base: str, scenario: Scenario) -> dict:
    query = urllib.parse.urlencode({"year": scenario.year, "level": scenario.level, "province": scenario.province})
    data = fetch_json(f"{base}/api/features?{query}")
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        raise AssertionError("unexpected /api/features response")
    matches = []
    for item in data["features"]:
        props = item.get("properties") if isinstance(item, dict) else None
        if isinstance(props, dict) and props.get("name") == scenario.name and props.get("code") == scenario.code:
            matches.append(item)
    if len(matches) != 1:
        raise AssertionError(f"expected one source feature for {scenario.name}, got {len(matches)}")
    return matches[0]


def clean_properties(props: dict) -> dict:
    return {key: props.get(key) for key in FIELDS}


def expected_filename(scenario: Scenario, feature: dict, fmt: str) -> str:
    props = feature["properties"]
    name = props.get("name")
    code = props.get("code") or props.get("featureId")
    return f"CTAmap_{name}_{scenario.year}_{code}.{EXTENSIONS[fmt]}"


def feature_polygons(feature: dict) -> list:
    geometry = feature.get("geometry")
    if not isinstance(geometry, dict):
        raise ValueError("source feature has no geometry")
    kind = geometry.get("type")
    coords = geometry.get("coordinates")
    if not isinstance(coords, list):
        raise ValueError("source feature has invalid coordinates")
    if kind == "Polygon":
        return [coords]
    if kind == "MultiPolygon":
        return coords
    raise ValueError("unsupported geometry type: %r" % (kind,))


def source_bbox(feature: dict):
    xs = []
    ys = []
    for polygon in feature_polygons(feature):
        for ring in polygon:
            for position in ring:
                xs.append(float(position[0]))
                ys.append(float(position[1]))
    if not xs:
        raise ValueError("empty source geometry")
    return (min(xs), min(ys), max(xs), max(ys))


DEG = math.pi / 180.0
EARTH_RADIUS = 6371.0088
LON0 = 105.0 * DEG
LAT0 = 35.0 * DEG
LAT1 = 25.0 * DEG
LAT2 = 47.0 * DEG
_N = (math.sin(LAT1) + math.sin(LAT2)) / 2.0
_C = math.cos(LAT1) ** 2 + 2.0 * _N * math.sin(LAT1)
_RHO0 = math.sqrt(max(0.0, _C - 2.0 * _N * math.sin(LAT0))) / _N
OUTPUT_LONG_SIDE = 2400
MIN_ASPECT = 0.25
MAX_ASPECT = 4.0


def project(lon: float, lat: float):
    phi = max(-math.pi / 2 + 0.001, min(math.pi / 2 - 0.001, lat * DEG))
    rho = math.sqrt(max(0.0, _C - 2.0 * _N * math.sin(phi))) / _N
    theta = _N * (lon * DEG - LON0)
    return (rho * math.sin(theta) * EARTH_RADIUS, (rho * math.cos(theta) - _RHO0) * EARTH_RADIUS)



def projected_ring(raw_ring):
    if not isinstance(raw_ring, list):
        return None
    points = []
    for pos in raw_ring:
        if not isinstance(pos, list) or len(pos) < 2:
            continue
        lon = pos[0]
        lat = pos[1]
        if not isinstance(lon, (int, float)) or not isinstance(lat, (int, float)):
            continue
        lon = float(lon)
        lat = float(lat)
        if not (math.isfinite(lon) and math.isfinite(lat)):
            continue
        if lon < -180 or lon > 180 or lat < -90 or lat > 90:
            continue
        x, y = project(lon, lat)
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        if points and abs(points[-1][0] - x) < 1e-9 and abs(points[-1][1] - y) < 1e-9:
            continue
        points.append((x, y))
    if len(points) > 1:
        dx = abs(points[0][0] - points[-1][0])
        dy = abs(points[0][1] - points[-1][1])
        if dx < 1e-9 and dy < 1e-9:
            points.pop()
    if len(points) >= 3:
        return points
    return None


def build_projected_layout(feature):
    polygons = []
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    for raw_poly in feature_polygons(feature):
        if not isinstance(raw_poly, list) or not raw_poly:
            continue
        outer = projected_ring(raw_poly[0])
        if outer is None:
            continue
        rings = [outer]
        for raw_hole in raw_poly[1:]:
            hole = projected_ring(raw_hole)
            if hole is not None:
                rings.append(hole)
        polygons.append(rings)
        for ring in rings:
            for x, y in ring:
                min_x = min(min_x, x)
                max_x = max(max_x, x)
                min_y = min(min_y, y)
                max_y = max(max_y, y)
    if not polygons:
        raise ValueError("feature has no drawable polygons")
    span_x = max_x - min_x
    span_y = max_y - min_y
    extent = max(span_x, span_y)
    pad = extent * 0.08
    dx = min_x - pad
    dy = min_y - pad
    width = span_x + pad * 2
    height = span_y + pad * 2
    aspect = width / height
    if aspect > MAX_ASPECT:
        nw = height * MAX_ASPECT
        dx -= (nw - width) / 2
        width = nw
    elif aspect < MIN_ASPECT:
        nh = width / MIN_ASPECT
        dy -= (nh - height) / 2
        height = nh
    aspect = width / height
    if aspect >= 1:
        px_w = OUTPUT_LONG_SIDE
        px_h = max(1, int(math.floor(OUTPUT_LONG_SIDE / aspect + 0.5)))
    else:
        px_h = OUTPUT_LONG_SIDE
        px_w = max(1, int(math.floor(OUTPUT_LONG_SIDE * aspect + 0.5)))
    digits = min(6, max(2, int(math.ceil(math.log10(12000.0 / extent)))))
    return {
        "polygons": polygons,
        "min_x": dx,
        "min_y": dy,
        "width": width,
        "height": height,
        "px_w": px_w,
        "px_h": px_h,
        "digits": digits,
        "extent": extent,
    }


def validate_geojson(path, feature, scenario):
    errors = []
    raw = path.read_bytes()
    check(errors, not raw.startswith(b"\xef\xbb\xbf"), "GeoJSON must not have a BOM")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return ["GeoJSON is not valid UTF-8 JSON: %s" % exc]
    check(errors, isinstance(data, dict) and data.get("type") == "FeatureCollection", "type must be FeatureCollection")
    features = data.get("features") if isinstance(data, dict) else None
    check(errors, isinstance(features, list) and len(features) == 1, "must contain one feature")
    if isinstance(features, list) and len(features) == 1 and isinstance(features[0], dict):
        out = features[0]
        check(errors, out.get("type") == "Feature", "feature type must be Feature")
        check(errors, out.get("properties") == clean_properties(feature["properties"]), "properties mismatch")
        check(errors, out.get("geometry") == feature.get("geometry"), "geometry mismatch")
    return errors




def kml_coords(text):
    if text is None:
        raise ValueError("missing coordinates")
    pts = []
    for token in text.split():
        parts = token.split(",")
        if len(parts) != 2:
            raise ValueError("bad coordinate token")
        lon = float(parts[0])
        lat = float(parts[1])
        if not (math.isfinite(lon) and math.isfinite(lat)):
            raise ValueError("non-finite coordinate")
        if lon < -180 or lon > 180 or lat < -90 or lat > 90:
            raise ValueError("coordinate out of range")
        pts.append((lon, lat))
    if not pts:
        raise ValueError("empty coordinates")
    return pts





def validate_kml(path, feature, scenario):
    errors = []
    try:
        root = ET.fromstring(path.read_bytes().decode("utf-8"))
    except Exception as exc:
        return ["KML is not valid UTF-8 XML: %s" % exc]
    ns = "{%s}" % KML_NS
    check(errors, root.tag == ns + "kml", "root is not KML 2.2")
    docs = root.findall(ns + "Document")
    check(errors, len(docs) == 1, "expected one Document")
    if not docs:
        return errors
    marks = docs[0].findall(ns + "Placemark")
    check(errors, len(marks) == 1, "expected one Placemark")
    if not marks:
        return errors
    mark = marks[0]
    name_el = mark.find(ns + "name")
    want = str(feature["properties"].get("name"))
    check(errors, name_el is not None and (name_el.text or "").strip() == want, "Placemark name mismatch")
    got = {}
    for data in mark.findall(".//" + ns + "Data"):
        val = data.find(ns + "value")
        got[data.attrib.get("name")] = (val.text or "") if val is not None else ""
    want_data = {k: str(v) for k, v in clean_properties(feature["properties"]).items() if v is not None}
    check(errors, got == want_data, "ExtendedData mismatch")
    polys = mark.findall(".//" + ns + "Polygon")
    check(errors, len(polys) == len(feature_polygons(feature)), "polygon count mismatch")
    pts = []
    for poly in polys:
        for elem in poly.findall(".//" + ns + "coordinates"):
            try:
                ring = kml_coords(elem.text)
            except Exception as exc:
                errors.append("KML coords: %s" % exc)
                continue
            pts.extend(ring)
            check(errors, ring[0] == ring[-1], "KML ring not closed")
    if pts:
        box = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
        src = source_bbox(feature)
        check(errors, all(abs(a - b) < 1e-7 for a, b in zip(box, src)), "KML bbox mismatch")
    return errors




def validate_svg(path, feature, scenario, layout):
    errors = []
    try:
        root = ET.fromstring(path.read_bytes().decode("utf-8"))
    except Exception as exc:
        return ["SVG XML error: %s" % exc]
    ns = "{%s}" % SVG_NS
    check(errors, root.tag == ns + "svg", "root is not SVG")
    try:
        w = int(root.attrib.get("width", "0"))
        h = int(root.attrib.get("height", "0"))
        check(errors, w == layout["px_w"] and h == layout["px_h"], "SVG dimensions mismatch")
        vb = [float(x) for x in root.attrib.get("viewBox", "").split()]
        check(errors, len(vb) == 4 and vb[2] > 0 and vb[3] > 0, "SVG viewBox invalid")
    except Exception as exc:
        errors.append("SVG attributes error: %s" % exc)
    paths = root.findall(".//" + ns + "path")
    check(errors, len(paths) >= 1, "SVG has no path geometry")
    for path_el in paths:
        d = path_el.attrib.get("d", "")
        check(errors, "M" in d and "Z" in d and "L" in d, "SVG path data invalid")
    title = root.find(ns + "title")
    check(errors, title is not None and (title.text or "").strip() == str(feature["properties"].get("name")), "SVG title mismatch")
    return errors


def validate_jpg(path, feature, scenario, layout):
    errors = []
    raw = path.read_bytes()
    check(errors, raw[:2] == b"\xff\xd8" and raw[-2:] == b"\xff\xd9", "JPG markers invalid")
    try:
        from PIL import Image
        with Image.open(path) as image:
            check(errors, image.format == "JPEG", "PIL format is not JPEG")
            check(errors, image.size == (layout["px_w"], layout["px_h"]), "JPG dimensions mismatch")
            rgb = image.convert("RGB").resize((48, 48))
            pixels = list(rgb.getdata())
            colors = set(pixels)
            nonwhite = sum(1 for r, g, b in pixels if min(r, g, b) < 245)
            check(errors, len(colors) > 10, "JPG looks blank")
            check(errors, nonwhite > 20, "JPG content mostly white")
    except Exception as exc:
        errors.append("PIL decode failed: %s" % exc)
    return errors


def validate_shp_zip(path, feature, scenario, layout):
    errors = []
    try:
        import shapefile
    except Exception as exc:
        return ["pyshp missing: %s" % exc]
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        exts = sorted(Path(n).suffix.lower() for n in names)
        check(errors, exts == [".cpg", ".dbf", ".prj", ".shp", ".shx"], "ZIP members mismatch")
        bases = set(Path(n).stem for n in names)
        check(errors, len(bases) == 1, "ZIP member basenames differ")
        base = next(iter(bases)) if bases else ""
        files = {ext: archive.read(base + ext) for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg") if base + ext in names}
    if len(files) == 5:
        check(errors, b"GCS_WGS_1984" in files[".prj"], "PRJ is not WGS84")
        check(errors, files[".cpg"].strip().upper() == b"UTF-8", "CPG is not UTF-8")
        reader = shapefile.Reader(
            shp=io.BytesIO(files[".shp"]),
            shx=io.BytesIO(files[".shx"]),
            dbf=io.BytesIO(files[".dbf"]),
        )
        shapes = reader.shapes()
        check(errors, len(shapes) == 1, "SHP record count mismatch")
        if len(shapes) == 1:
            check(errors, shapes[0].shapeType == 5, "SHP shape type is not polygon")
            box = tuple(shapes[0].bbox)
            src = source_bbox(feature)
            check(errors, all(abs(a - b) < 1e-7 for a, b in zip(box, src)), "SHP bbox mismatch")
            check(errors, len(shapes[0].points) > 10, "SHP has too few points")
        records = reader.records()
        check(errors, len(records) == 1, "DBF record count mismatch")
        if records:
            row = records[0].as_dict()
            props = feature["properties"]
            check(errors, row.get("name") == props.get("name"), "DBF name mismatch")
            check(errors, row.get("code") == props.get("code"), "DBF code mismatch")
            check(errors, str(row.get("year")) == str(props.get("year")), "DBF year mismatch")
            check(errors, row.get("level") == props.get("level"), "DBF level mismatch")
            check(errors, row.get("provinceCd") == props.get("provinceCode"), "DBF province code mismatch")
    return errors


def validate_csv(path, feature, scenario):
    errors = []
    raw = path.read_bytes()
    check(errors, raw.startswith(b"\xef\xbb\xbf"), "CSV missing UTF-8 BOM")
    try:
        text = raw.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except Exception as exc:
        return ["CSV decode error: %s" % exc]
    check(errors, len(rows) == 2, "CSV must have header plus one row")
    if len(rows) >= 2:
        check(errors, tuple(rows[0]) == FIELDS, "CSV header mismatch")
        expected = ["" if feature["properties"].get(k) is None else str(feature["properties"].get(k)) for k in FIELDS]
        check(errors, rows[1] == expected, "CSV row mismatch")
    return errors


def run_scenario(browser, base, scenario):
    source = fetch_source_feature(base, scenario)
    props = source["properties"]
    feature_id = str(props["featureId"])
    layout = build_projected_layout(source)
    downloads = Path(tempfile.mkdtemp(prefix="ctamap-export-"))
    context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN", accept_downloads=True)
    page = context.new_page()
    page.set_default_timeout(30000)
    page_errors = []
    nav_events = []
    popups = []
    blocked = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.on("popup", lambda p: popups.append(p.url))
    page.on("framenavigated", lambda frame: nav_events.append(frame.url) if frame == page.main_frame else None)
    url = "%s/atlas/?year=%d&level=%s&province=%s" % (base, scenario.year, scenario.level, scenario.province)
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_selector("#atlas-search", state="visible")
    page.wait_for_function("() => { const s = document.querySelector('.stage__year-sub'); return s && s.textContent.includes('个单元') && !document.querySelector('.stage__progress'); }")
    search = page.locator("#atlas-search")
    search.click()
    search.fill(scenario.name)
    def find_results(name, code):
        items = page.locator("#atlas-search-results .search__item")
        return items.filter(has_text=name).filter(has_text=code).first
    page.wait_for_function(
        """(spec) => [...document.querySelectorAll('#atlas-search-results .search__item')].some(el => {
          const n = (el.querySelector('.search__name')?.textContent || '').trim();
          const m = el.querySelector('.search__meta')?.textContent || '';
          return n === spec.name && m.includes(spec.code);
        })""",
        arg={"name": scenario.name, "code": scenario.code},
    )
    page.locator("#atlas-search-results .search__item").filter(has_text=scenario.name).filter(has_text=scenario.code).first.click()
    page.wait_for_selector(".detail", state="visible")
    page.wait_for_function("(name) => { const h = document.querySelector('.detail .detail__title h2'); return h && h.textContent.trim() === name; }", arg=scenario.name)
    page.wait_for_function("(code) => (document.querySelector('.detail__sub code')?.textContent || '').includes(code)"
        , arg=scenario.code)
    trigger = page.locator(".detail__export .re-trigger")
    trigger.wait_for(state="visible")
    errors = []
    results = {}
    check(errors, trigger.count() == 1, "detail export trigger missing")
    if trigger.count() == 1:
        check(errors, trigger.inner_text().strip() == "下载", "detail trigger text is not 下载")
        trigger.click()
        page.wait_for_selector(".re-dialog", state="visible")
        page.wait_for_selector(".re-downloads", state="visible")
        page.wait_for_function("() => { const b = [...document.querySelectorAll('.re-downloads .re-format-btn')]; return b.length === 6 && b.every(x => !x.disabled); }")
        dialog_text = page.locator(".re-dialog").inner_text()
        attrs = page.locator(".re-downloads .re-format-btn").evaluate_all("els => els.map(e => e.dataset.format)")
        check(errors, sorted(attrs) == sorted(FORMAT_ORDER), "format button set mismatch")
        check(errors, "全年" not in dialog_text and "GeoPackage" not in dialog_text and "导出范围" not in dialog_text, "old region/full-year controls present")
        check(errors, page.locator(".re-dialog input, .re-dialog a[href]").count() == 0, "old checkbox/link controls present")
        context_text = page.locator(".re-dialog .re-context").inner_text()
        check(errors, scenario.name in context_text and scenario.code in context_text and str(scenario.year) in context_text, "dialog context mismatch")
        selected_url = page.url
        nav_baseline = len(nav_events)
        pages_baseline = len(context.pages)
        for fmt in FORMAT_ORDER:
            dest = downloads / ("download_%s.%s" % (fmt, EXTENSIONS[fmt]))
            ferr = []
            try:
                btn = page.locator(".re-downloads .re-format-btn[data-format='%s']" % fmt)
                with page.expect_download(timeout=60000) as info:
                    btn.click()
                download = info.value
                download.save_as(str(dest))
                suggested = download.suggested_filename
                expected = expected_filename(scenario, source, fmt)
                check(ferr, suggested == expected, "filename mismatch")
                try:
                    page.wait_for_function("(n) => (document.querySelector('.re-status')?.textContent || '').includes(n)", arg=expected, timeout=10000)
                except Exception:
                    ferr.append("status missing filename")
                check(ferr, page.url == selected_url, "download navigated the page")
                check(ferr, len(nav_events) == nav_baseline and len(context.pages) == pages_baseline and not popups, "download changed page/location invariance")
                check(ferr, page.locator(".re-dialog").is_visible(), "dialog closed after download")
                ferr.extend(validate_download(fmt, dest, source, scenario, layout))
                results[fmt] = {"filename": suggested, "size": dest.stat().st_size, "errors": ferr}
            except Exception as exc:
                results[fmt] = {"filename": "", "size": 0, "errors": ferr + [str(exc)]}
    errors.extend("page error: " + error for error in page_errors)
    context.close()
    return {"scenario": scenario.key, "downloads": str(downloads), "errors": errors, "formats": results}


def validate_download(fmt, path, feature, scenario, layout):
    if fmt == "geojson":
        return validate_geojson(path, feature, scenario)
    if fmt == "kml":
        return validate_kml(path, feature, scenario)
    if fmt == "svg":
        return validate_svg(path, feature, scenario, layout)
    if fmt == "jpg":
        return validate_jpg(path, feature, scenario, layout)
    if fmt == "shp":
        return validate_shp_zip(path, feature, scenario, layout)
    if fmt == "csv":
        return validate_csv(path, feature, scenario)
    raise ValueError("unknown format: " + fmt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="existing loopback HTTP origin; default starts isolated server")
    parser.add_argument("--dist", type=Path, help="site directory for isolated server")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()
    from contextlib import nullcontext
    from harness import IsolatedSite
    from playwright.sync_api import sync_playwright

    report = []
    try:
        site_manager = nullcontext(None) if args.base_url else IsolatedSite(dist=args.dist)
        with site_manager as site, sync_playwright() as playwright:
            base = normalize_base_url(args.base_url or site.base_url)
            browser = playwright.chromium.launch(headless=not args.headed)
            try:
                for scenario in SCENARIOS:
                    try:
                        report.append(run_scenario(browser, base, scenario))
                    except Exception as exc:
                        report.append({"scenario": scenario.key, "errors": [str(exc)], "formats": {}})
            finally:
                browser.close()
    except Exception as exc:
        report.append({"scenario": "startup", "errors": [str(exc)], "formats": {}})
    passed = sum(not result.get("errors") and not item.get("errors") for item in report for result in item.get("formats", {}).values())
    print(json.dumps({"passed": passed, "expected": len(SCENARIOS) * len(FORMAT_ORDER), "scenarios": report}, ensure_ascii=False, indent=2), flush=True)
    return 0 if passed == len(SCENARIOS) * len(FORMAT_ORDER) and len(report) == len(SCENARIOS) else 1


if __name__ == "__main__":
    sys.exit(main())
