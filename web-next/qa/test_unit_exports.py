#!/usr/bin/env python3
"""Independent content checks for the browser export modules.

This test calls the real ES modules in Node, writes their Blob payloads to an
isolated temporary directory, and validates the bytes with Python, Shapely,
pyogrio/GDAL and pyproj. It does not use the application's own writers or
server and never writes inside the repository.

Run from any directory:
    python -B -X utf8 qa/test_unit_exports.py
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import traceback
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pyogrio
import pyproj
import shapely
from shapely.geometry import shape

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


ROOT = Path(__file__).resolve().parents[1]
EXPORT_DIR = ROOT / "src" / "export"
PUBLIC_GD_FILE = ROOT / "runtime" / "cloud-release" / "packages" / "2020" / "features" / "prefecture" / "440000.json"

KML_NS = "http://www.opengis.net/kml/2.2"
SVG_NS = "http://www.w3.org/2000/svg"
PUBLIC_FIELDS = (
    "featureId",
    "code",
    "name",
    "level",
    "provinceCode",
    "provinceName",
    "year",
    "kind",
)
DBF_FIELDS = (
    ("featureId", "featureId"),
    ("code", "code"),
    ("name", "name"),
    ("level", "level"),
    ("provinceCode", "provinceCd"),
    ("provinceName", "provinceNm"),
    ("year", "year"),
    ("kind", "kind"),
)


class CheckFailure(AssertionError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


def close_value(actual: float, expected: float, tolerance: float, what: str) -> None:
    require(
        math.isfinite(actual) and abs(actual - expected) <= tolerance,
        f"{what}: got {actual!r}, expected {expected!r} (tolerance {tolerance})",
    )


def signed_area(points: list[tuple[float, float]]) -> float:
    """Shoelace signed area in lon/lat or projected x/y (positive = CCW)."""
    total = 0.0
    count = len(points)
    for index in range(count):
        x1, y1 = points[index]
        x2, y2 = points[(index + 1) % count]
        total += x1 * y2 - x2 * y1
    return total / 2.0


def oriented_ring(points: list[tuple[float, float]], clockwise: bool) -> list[tuple[float, float]]:
    area = signed_area(points)
    require(abs(area) > 1e-15, "fixture ring has zero area")
    is_clockwise = area < 0
    if is_clockwise == clockwise:
        return list(points)
    return list(reversed(points))


def open_ring(raw_ring) -> list[tuple[float, float]]:
    require(isinstance(raw_ring, list), "GeoJSON ring must be a list")
    points: list[tuple[float, float]] = []
    for position in raw_ring:
        require(
            isinstance(position, (list, tuple)) and len(position) >= 2,
            "GeoJSON position must have at least lon/lat",
        )
        lon, lat = position[0], position[1]
        require(
            isinstance(lon, (int, float))
            and not isinstance(lon, bool)
            and isinstance(lat, (int, float))
            and not isinstance(lat, bool)
            and math.isfinite(float(lon))
            and math.isfinite(float(lat)),
            "fixture coordinate must be a finite number",
        )
        require(-180 <= float(lon) <= 180 and -90 <= float(lat) <= 90, "fixture coordinate outside lon/lat range")
        points.append((float(lon), float(lat)))
    require(len(points) >= 4, "fixture ring must contain a closed triangle or larger")
    require(points[0] == points[-1], "fixture ring must be explicitly closed")
    opened = points[:-1]
    require(len(opened) >= 3, "fixture ring must have at least three distinct vertices")
    for index in range(len(opened)):
        require(
            opened[index] != opened[(index + 1) % len(opened)],
            "fixture ring must not contain consecutive duplicate vertices",
        )
    require(abs(signed_area(opened)) > 0, "fixture ring must have non-zero area")
    return opened


def feature_polygons(feature: dict) -> list[list[list[tuple[float, float]]]]:
    geometry = feature.get("geometry")
    require(isinstance(geometry, dict), "fixture feature must have an object geometry")
    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates")
    require(geometry_type in ("Polygon", "MultiPolygon"), f"unsupported fixture geometry: {geometry_type}")
    require(isinstance(coordinates, list) and coordinates, "fixture geometry has no coordinates")
    raw_polygons = [coordinates] if geometry_type == "Polygon" else coordinates
    polygons = []
    for raw_polygon in raw_polygons:
        require(isinstance(raw_polygon, list) and raw_polygon, "fixture polygon has no rings")
        rings = [open_ring(raw_ring) for raw_ring in raw_polygon]
        polygons.append(rings)
    return polygons


def cyclic_ring_match(
    actual: list[tuple[float, float]],
    expected: list[tuple[float, float]],
    tolerance: float,
    allow_reverse: bool = False,
) -> bool:
    """Compare two open rings without requiring the same starting vertex."""
    if len(actual) != len(expected):
        return False
    count = len(actual)
    targets = [expected]
    if allow_reverse:
        targets.append(list(reversed(expected)))
    for target in targets:
        start_x, start_y = target[0]
        starts = sorted(
            range(count),
            key=lambda index: (actual[index][0] - start_x) ** 2 + (actual[index][1] - start_y) ** 2,
        )
        for start in starts[: min(5, count)]:
            matched = True
            for offset in range(count):
                ax, ay = actual[(start + offset) % count]
                ex, ey = target[offset]
                if abs(ax - ex) > tolerance or abs(ay - ey) > tolerance:
                    matched = False
                    break
            if matched:
                return True
    return False


def js_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        require(math.isfinite(float(value)), "fixture property number must be finite")
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    return str(value)


def build_fixtures() -> list[tuple[str, dict]]:
    require(PUBLIC_GD_FILE.is_file(), f"public Guangdong fixture not found: {PUBLIC_GD_FILE}")
    public_data = json.loads(PUBLIC_GD_FILE.read_text(encoding="utf-8"))
    require(isinstance(public_data.get("features"), list), "public Guangdong file is not a FeatureCollection")
    matches = [
        feature
        for feature in public_data["features"]
        if isinstance(feature, dict)
        and isinstance(feature.get("properties"), dict)
        and feature["properties"].get("code") == "440400"
    ]
    require(len(matches) == 1, f"expected exactly one 440400 feature in {PUBLIC_GD_FILE}, got {len(matches)}")
    zhuhai = matches[0]
    require(zhuhai.get("type") == "Feature", "public Zhuhai object is not a GeoJSON Feature")
    require(zhuhai["properties"].get("name") == "珠海市", "public 440400 feature is not 珠海市")
    require(zhuhai["properties"].get("provinceName") == "广东省", "public 440400 feature is not in 广东省")
    require(zhuhai.get("geometry", {}).get("type") == "MultiPolygon", "public Zhuhai must be MultiPolygon")
    public_polygons = feature_polygons(zhuhai)
    require(len(public_polygons) >= 10, "public Zhuhai fixture does not have enough island components")

    # Synthetic Guangdong-area geometry. The first outer ring is CCW and its
    # hole is CW (opposite of Shapefile), while the second outer ring is CW
    # (opposite of KML). This exercises both orientation normalizers.
    outer_with_hole_ccw = [
        [113.10, 22.10],
        [114.10, 22.10],
        [114.10, 23.10],
        [113.10, 23.10],
        [113.10, 22.10],
    ]
    hole_cw = [
        [113.40, 22.40],
        [113.40, 22.80],
        [113.80, 22.80],
        [113.80, 22.40],
        [113.40, 22.40],
    ]
    second_outer_cw = [
        [114.60, 21.40],
        [114.90, 21.95],
        [115.25, 21.40],
        [114.60, 21.40],
    ]

    def synthetic_properties(feature_id: str, code: str, name: str, kind: str) -> dict:
        return {
            # Chinese plus characters that are unsafe in filenames and XML.
            "featureId": feature_id,
            "code": code,
            "name": name,
            "level": "county",
            "provinceCode": "440000",
            "provinceName": "广东省",
            "year": 2020,
            "kind": kind,
            # Must never leak into DBF, KML or SVG.
            "notPublic": "SHOULD_NOT_APPEAR_9f3a",
        }

    polygon_fixture = {
        "type": "Feature",
        "properties": synthetic_properties(
            "测试/东湾:001",
            "440399",
            '东湾<测试>&"引号" \'单引号\'',
            "测试孔洞",
        ),
        "geometry": {"type": "Polygon", "coordinates": [outer_with_hole_ccw, hole_cw]},
    }
    multipolygon_fixture = {
        "type": "Feature",
        "properties": synthetic_properties(
            "测试/群岛:002",
            "440398",
            "东湾群岛<多部件>&\"引号\"",
            "测试群岛",
        ),
        "geometry": {
            "type": "MultiPolygon",
            "coordinates": [
                [second_outer_cw],
                [outer_with_hole_ccw, hole_cw],
            ],
        },
    }

    fixtures = [
        ("gd_zhuhai_public_2020", zhuhai),
        ("synthetic_polygon_hole_cn", polygon_fixture),
        ("synthetic_multipolygon_cn", multipolygon_fixture),
    ]
    for label, feature in fixtures:
        feature_polygons(feature)
    return fixtures


NODE_HARNESS = r"""
import { pathToFileURL } from "node:url";
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";

const [projectDir, workDir] = process.argv.slice(2);
const moduleUrl = (rel) => pathToFileURL(path.join(projectDir, rel)).href;
const shpMod = await import(moduleUrl("src/export/shp.js"));
const kmlMod = await import(moduleUrl("src/export/kml.js"));
const imgMod = await import(moduleUrl("src/export/images.js"));
for (const [name, fn] of [["shpBlob", shpMod.shpBlob], ["kmlBlob", kmlMod.kmlBlob], ["imageBlob", imgMod.imageBlob]]) {
  if (typeof fn !== "function") throw new Error(`${name} is not exported as a function`);
}

const fixtures = JSON.parse(await readFile(path.join(workDir, "fixtures.json"), "utf8"));
const manifest = [];
for (const item of fixtures) {
  const jobs = [
    ["shp", () => shpMod.shpBlob(item.feature)],
    ["kml", () => kmlMod.kmlBlob(item.feature)],
    ["svg", () => imgMod.imageBlob(item.feature, "svg")],
  ];
  for (const [kind, run] of jobs) {
    try {
      const blob = await run();
      if (!(blob instanceof Blob)) {
        throw new Error(`expected Blob, got ${Object.prototype.toString.call(blob)}`);
      }
      const bytes = Buffer.from(await blob.arrayBuffer());
      if (!bytes.length) throw new Error("Blob is empty");
      const fileName = `${item.id}__${kind}.bin`;
      await writeFile(path.join(workDir, fileName), bytes);
      manifest.push({ id: item.id, kind, ok: true, type: blob.type, size: bytes.length, file: fileName });
    } catch (error) {
      manifest.push({
        id: item.id,
        kind,
        ok: false,
        error: error && error.stack ? error.stack : String(error),
      });
    }
  }
}
await writeFile(path.join(workDir, "manifest.json"), JSON.stringify(manifest, null, 2), "utf8");
"""


def run_node_exports(fixtures: list[tuple[str, dict]], work_dir: Path) -> dict[tuple[str, str], dict]:
    payload = [{"id": label, "feature": feature} for label, feature in fixtures]
    (work_dir / "fixtures.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    harness_path = work_dir / "harness.mjs"
    harness_path.write_text(NODE_HARNESS, encoding="utf-8")
    process = subprocess.run(
        ["node", str(harness_path), str(ROOT), str(work_dir)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if process.returncode != 0:
        raise CheckFailure(
            "Node export harness failed with exit code "
            f"{process.returncode}\nSTDOUT:\n{process.stdout}\nSTDERR:\n{process.stderr}"
        )
    manifest_path = work_dir / "manifest.json"
    require(manifest_path.is_file(), "Node harness did not write manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    records: dict[tuple[str, str], dict] = {}
    for record in manifest:
        records[(record["id"], record["kind"])] = record
    return records


# ---------- Shapefile / ZIP ----------


def unpack_shp(data: bytes) -> dict:
    require(len(data) >= 108, "SHP too short for header and first record")
    require(struct.unpack_from(">I", data, 0)[0] == 9994, "SHP file code is not 9994")
    require(data[4:24] == b"\x00" * 20, "SHP unused header bytes are not zero")
    file_length_words = struct.unpack_from(">I", data, 24)[0]
    require(file_length_words * 2 == len(data), "SHP header file length does not match byte length")
    version, shape_type = struct.unpack_from("<II", data, 28)
    require(version == 1000, f"SHP version is {version}, expected 1000")
    require(shape_type == 5, f"SHP shape type is {shape_type}, expected 5 (Polygon)")
    header_bbox = struct.unpack_from("<4d", data, 36)
    require(data[68:100] == b"\x00" * 32, "SHP Z/M ranges should be zero for 2D polygons")

    record_number, content_words = struct.unpack_from(">II", data, 100)
    require(record_number == 1, f"SHP first record number is {record_number}, expected 1")
    content_bytes = content_words * 2
    require(108 + content_bytes == len(data), "SHP record content length does not match file length")
    require(struct.unpack_from("<I", data, 108)[0] == 5, "SHP record shape type is not 5")
    record_bbox = struct.unpack_from("<4d", data, 112)
    part_count, point_count = struct.unpack_from("<II", data, 144)
    require(part_count >= 1, "SHP record has no parts")
    require(point_count >= 4, "SHP record has too few points")
    parts = list(struct.unpack_from(f"<{part_count}I", data, 152))
    require(parts[0] == 0, "SHP first part offset is not zero")
    for previous, current in zip(parts, parts[1:]):
        require(previous < current, f"SHP part offsets are not strictly increasing: {parts}")
    require(parts[-1] < point_count, "SHP part offset points past the point array")

    points_offset = 152 + 4 * part_count
    require(
        points_offset + 16 * point_count == 108 + content_bytes,
        "SHP record size does not equal 44 + 4*nparts + 16*npoints bytes",
    )
    flat = struct.unpack_from(f"<{point_count * 2}d", data, points_offset)
    points = [(flat[2 * index], flat[2 * index + 1]) for index in range(point_count)]

    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    computed_bbox = (min(xs), min(ys), max(xs), max(ys))
    for index, name in enumerate(("minX", "minY", "maxX", "maxY")):
        close_value(header_bbox[index], computed_bbox[index], 1e-12, f"SHP header bbox {name}")
        close_value(record_bbox[index], computed_bbox[index], 1e-12, f"SHP record bbox {name}")
    for index in range(4):
        require(header_bbox[index] == record_bbox[index], "SHP header bbox and record bbox differ")

    rings = []
    for part_index, start in enumerate(parts):
        end = parts[part_index + 1] if part_index + 1 < len(parts) else point_count
        require(end - start >= 4, f"SHP part {part_index} has fewer than 4 points")
        rings.append(points[start:end])
    return {
        "bbox": header_bbox,
        "content_words": content_words,
        "part_count": part_count,
        "point_count": point_count,
        "rings": rings,
    }


def unpack_shx(data: bytes, shp_info: dict) -> None:
    require(len(data) == 108, f"SHX for one record should be 108 bytes, got {len(data)}")
    require(struct.unpack_from(">I", data, 0)[0] == 9994, "SHX file code is not 9994")
    file_length_words = struct.unpack_from(">I", data, 24)[0]
    require(file_length_words * 2 == len(data), "SHX header file length does not match byte length")
    version, shape_type = struct.unpack_from("<II", data, 28)
    require(version == 1000 and shape_type == 5, "SHX version/shape type are not 1000/5")
    shx_bbox = struct.unpack_from("<4d", data, 36)
    for index, name in enumerate(("minX", "minY", "maxX", "maxY")):
        require(shx_bbox[index] == shp_info["bbox"][index], f"SHX bbox {name} differs from SHP")
    offset_words, content_words = struct.unpack_from(">II", data, 100)
    require(offset_words == 50, f"SHX record offset is {offset_words} words, expected 50 (100 bytes)")
    require(content_words == shp_info["content_words"], "SHX record content length differs from SHP record")


def unpack_dbf(data: bytes) -> tuple[list[tuple[str, int]], dict[str, str]]:
    require(len(data) >= 33, "DBF too short")
    require(data[0] == 0x03, f"DBF version is 0x{data[0]:02x}, expected 0x03")
    record_count = struct.unpack_from("<I", data, 4)[0]
    header_length = struct.unpack_from("<H", data, 8)[0]
    record_length = struct.unpack_from("<H", data, 10)[0]
    require(record_count == 1, f"DBF record count is {record_count}, expected 1")

    offset = 32
    fields: list[tuple[str, int]] = []
    while offset < len(data) and data[offset] != 0x0D:
        require(offset + 32 <= len(data), "DBF field descriptor is truncated")
        descriptor = data[offset : offset + 32]
        raw_name = descriptor[:11].split(b"\x00", 1)[0]
        require(1 <= len(raw_name) <= 10, f"DBF field name length {len(raw_name)} exceeds 10 bytes")
        name = raw_name.decode("ascii")
        field_type = chr(descriptor[11])
        width = descriptor[16]
        decimals = descriptor[17]
        require(field_type == "C", f"DBF field {name} is type {field_type!r}, expected C")
        require(width > 0, f"DBF field {name} has zero width")
        require(decimals == 0, f"DBF field {name} has non-zero decimal count")
        fields.append((name, width))
        offset += 32
    require(offset < len(data) and data[offset] == 0x0D, "DBF field descriptor terminator 0x0D is missing")
    require(header_length == offset + 1, "DBF header length field is inconsistent with descriptors")
    require(header_length + record_length + 1 == len(data), "DBF total length is inconsistent with header/record length")
    require(record_length == 1 + sum(width for _, width in fields), "DBF record length is inconsistent with field widths")
    require(data[header_length + record_length] == 0x1A, "DBF EOF marker 0x1A is missing")

    record = data[header_length : header_length + record_length]
    require(record[0] == 0x20, f"DBF record active flag is 0x{record[0]:02x}, expected 0x20")
    cursor = 1
    values: dict[str, str] = {}
    for name, width in fields:
        raw_value = record[cursor : cursor + width]
        cursor += width
        try:
            text = raw_value.decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise CheckFailure(f"DBF field {name} is not valid UTF-8: {error}") from error
        values[name] = text.rstrip(" ")
    require(cursor == record_length, "DBF record parser did not consume the full record")
    require(len({name for name, _ in fields}) == len(fields), "DBF contains duplicate field names")
    return fields, values


def validate_shp(
    label: str,
    feature: dict,
    polygons: list[list[list[tuple[float, float]]]],
    payload: bytes,
    meta: dict,
    work_dir: Path,
) -> None:
    require(meta["type"].lower() == "application/zip", f"SHP blob MIME is {meta['type']!r}, expected application/zip")
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as error:
        raise CheckFailure(f"shpBlob payload is not a valid ZIP archive: {error}") from error

    with archive:
        name_list = archive.namelist()
        require(len(name_list) == len(set(name_list)), "ZIP contains duplicate entry names")
        require(len(name_list) == 5, f"ZIP should contain exactly 5 shapefile sidecar files, got {name_list}")
        require(archive.testzip() is None, "ZIP CRC check failed")

        parts_by_ext: dict[str, tuple[str, bytes]] = {}
        for name in name_list:
            require(name == os.path.basename(name) and "/" not in name and "\\" not in name, f"unsafe ZIP entry path: {name!r}")
            require(all(ord(char) < 128 for char in name), f"ZIP entry name is not ASCII-safe: {name!r}")
            stem, extension = os.path.splitext(name)
            extension = extension.lower()
            require(extension in (".shp", ".shx", ".dbf", ".prj", ".cpg"), f"unexpected sidecar in ZIP: {name!r}")
            require(extension not in parts_by_ext, f"duplicate sidecar extension in ZIP: {name!r}")
            require(bool(stem), "empty shapefile base name")
            parts_by_ext[extension] = (stem, archive.read(name))

        require(
            set(parts_by_ext) == {".shp", ".shx", ".dbf", ".prj", ".cpg"},
            f"ZIP sidecars are {sorted(parts_by_ext)}, expected .shp/.shx/.dbf/.prj/.cpg",
        )
        bases = {stem for stem, _ in parts_by_ext.values()}
        require(len(bases) == 1, f"shapefile sidecars do not share one basename: {bases}")
        base = next(iter(bases))
        require(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", base) is not None, f"unsafe shapefile basename: {base!r}")

        shp_bytes = parts_by_ext[".shp"][1]
        shx_bytes = parts_by_ext[".shx"][1]
        dbf_bytes = parts_by_ext[".dbf"][1]
        prj_text = parts_by_ext[".prj"][1].decode("utf-8", errors="strict")
        cpg_text = parts_by_ext[".cpg"][1].decode("utf-8", errors="strict").strip()
        require(cpg_text.upper() in ("UTF-8", "UTF8", "65001"), f".cpg does not declare UTF-8: {cpg_text!r}")

    # Raw SHP / SHX structure and ring geometry.
    shp_info = unpack_shp(shp_bytes)
    unpack_shx(shx_bytes, shp_info)

    expected_rings: list[tuple[bool, list[tuple[float, float]]]] = []
    for rings in polygons:
        for ring_index, ring in enumerate(rings):
            outer = ring_index == 0
            expected_rings.append((outer, oriented_ring(ring, clockwise=outer)))
    require(
        len(shp_info["rings"]) == len(expected_rings),
        f"SHP contains {len(shp_info['rings'])} parts/rings, expected {len(expected_rings)}",
    )
    for ring_index, ((outer, expected_ring), raw_ring) in enumerate(zip(expected_rings, shp_info["rings"])):
        require(raw_ring[0] == raw_ring[-1], f"SHP ring {ring_index} is not closed")
        actual_ring = raw_ring[:-1]
        area = signed_area(actual_ring)
        if outer:
            require(area < 0, f"SHP ring {ring_index} is an outer ring but is not clockwise (area={area})")
        else:
            require(area > 0, f"SHP ring {ring_index} is a hole but is not counterclockwise (area={area})")
        require(len(actual_ring) == len(expected_ring), f"SHP ring {ring_index} vertex count differs from fixture")
        require(
            cyclic_ring_match(actual_ring, expected_ring, 1e-9, allow_reverse=False),
            f"SHP ring {ring_index} coordinates/order differ from fixture",
        )

    # PRJ must be parseable WGS84 geographic CRS.
    try:
        prj_crs = pyproj.CRS.from_wkt(prj_text)
    except Exception as error:
        raise CheckFailure(f".prj is not valid WKT: {error}\n{prj_text}") from error
    require(prj_crs.is_geographic, ".prj is not a geographic CRS")
    require(
        abs(prj_crs.ellipsoid.semi_major_metre - 6378137.0) < 1.0,
        f".prj ellipsoid semi-major axis is {prj_crs.ellipsoid.semi_major_metre}",
    )
    require(
        "WGS" in (prj_crs.datum.name or "").upper() or "1984" in (prj_crs.datum.name or ""),
        f".prj datum is not WGS84-related: {prj_crs.datum.name!r}",
    )

    # Raw DBF values and field whitelist.
    fields, dbf_values = unpack_dbf(dbf_bytes)
    expected_dbf_names = {dbf_name for _, dbf_name in DBF_FIELDS}
    actual_dbf_names = {name for name, _ in fields}
    require(actual_dbf_names == expected_dbf_names, f"DBF fields are {sorted(actual_dbf_names)}, expected {sorted(expected_dbf_names)}")
    properties = feature["properties"]
    for property_name, dbf_name in DBF_FIELDS:
        expected_value = js_text(properties.get(property_name)) or ""
        require(
            dbf_values[dbf_name] == expected_value,
            f"DBF field {dbf_name} is {dbf_values[dbf_name]!r}, expected {expected_value!r}",
        )
    require("notPublic" not in dbf_values and "SHOULD_NOT_APPEAR_9f3a" not in json.dumps(dbf_values, ensure_ascii=False), "private property leaked into DBF")

    # Extract to a temporary directory and read with GDAL/pyogrio.
    layer_dir = work_dir / f"layer_{label}"
    layer_dir.mkdir(parents=True, exist_ok=True)
    for extension, (_, content) in parts_by_ext.items():
        (layer_dir / f"{base}{extension}").write_bytes(content)
    shp_path = layer_dir / f"{base}.shp"

    layers = pyogrio.list_layers(str(shp_path))
    require(len(layers) == 1, f"GDAL sees {len(layers)} layers in extracted shapefile, expected 1")
    info = pyogrio.read_info(str(shp_path))
    require(info.get("features") == 1, f"GDAL reports {info.get('features')} features, expected 1")
    require(info.get("geometry_type") in ("Polygon", "MultiPolygon"), f"GDAL geometry type is {info.get('geometry_type')!r}")
    gdf = pyogrio.read_dataframe(str(shp_path))
    require(len(gdf) == 1, f"pyogrio read {len(gdf)} rows, expected 1")
    require("notPublic" not in gdf.columns, "private property leaked through GDAL columns")
    gdf_attribute_columns = set(gdf.columns) - {"geometry"}
    require(
        gdf_attribute_columns == expected_dbf_names,
        f"GDAL columns are {sorted(gdf_attribute_columns)}, expected {sorted(expected_dbf_names)}",
    )

    row = gdf.iloc[0]
    for property_name, dbf_name in DBF_FIELDS:
        expected_value = js_text(properties.get(property_name)) or ""
        actual_value = row[dbf_name]
        require(
            str(actual_value) == expected_value,
            f"GDAL decoded {dbf_name} as {actual_value!r}, expected {expected_value!r}",
        )

    require(gdf.crs is not None, "GDAL did not restore a CRS from .prj")
    gdal_crs = pyproj.CRS.from_user_input(gdf.crs)
    require(gdal_crs.is_geographic, "GDAL CRS is not geographic")
    require(abs(gdal_crs.ellipsoid.semi_major_metre - 6378137.0) < 1.0, "GDAL CRS ellipsoid is not WGS84")

    actual_geometry = gdf.geometry.iloc[0]
    require(actual_geometry is not None and not actual_geometry.is_empty, "GDAL returned empty geometry")
    require(actual_geometry.geom_type in ("Polygon", "MultiPolygon"), f"GDAL geometry is {actual_geometry.geom_type}")
    actual_polygons = [actual_geometry] if actual_geometry.geom_type == "Polygon" else list(actual_geometry.geoms)
    require(len(actual_polygons) == len(polygons), f"GDAL geometry has {len(actual_polygons)} polygons, expected {len(polygons)}")
    expected_holes = sum(len(rings) - 1 for rings in polygons)
    actual_holes = sum(len(polygon.interiors) for polygon in actual_polygons)
    require(actual_holes == expected_holes, f"GDAL geometry has {actual_holes} holes, expected {expected_holes}")

    expected_geometry = shape(feature["geometry"])
    difference = actual_geometry.symmetric_difference(expected_geometry)
    require(difference.is_empty or difference.area < 1e-10, f"GDAL geometry differs from input (symmetric difference area={difference.area})")
    require(
        shapely.normalize(actual_geometry).equals_exact(shapely.normalize(expected_geometry), 1e-8),
        "GDAL geometry coordinates do not exactly match input after normalization",
    )


# ---------- KML ----------


def parse_kml_coordinates(element: ET.Element, label: str) -> list[tuple[float, float]]:
    require(element is not None, f"KML {label} coordinates element is missing")
    text = (element.text or "").strip()
    require(text, f"KML {label} coordinates is empty")
    points = []
    for token in text.split():
        parts = token.split(",")
        require(len(parts) == 2, f"KML coordinate tuple is not lon,lat only: {token!r}")
        try:
            lon = float(parts[0])
            lat = float(parts[1])
        except ValueError as error:
            raise CheckFailure(f"KML coordinate is not numeric: {token!r}") from error
        require(math.isfinite(lon) and math.isfinite(lat), f"KML coordinate is not finite: {token!r}")
        require(-180 <= lon <= 180 and -90 <= lat <= 90, f"KML coordinate outside lon/lat range: {token!r}")
        points.append((lon, lat))
    require(len(points) >= 4, f"KML ring {label} has fewer than 4 coordinate tuples")
    require(
        abs(points[0][0] - points[-1][0]) <= 1e-9 and abs(points[0][1] - points[-1][1]) <= 1e-9,
        f"KML ring {label} is not closed",
    )
    opened = points[:-1]
    for index in range(len(opened)):
        nxt = opened[(index + 1) % len(opened)]
        require(
            abs(opened[index][0] - nxt[0]) > 1e-12 or abs(opened[index][1] - nxt[1]) > 1e-12,
            f"KML ring {label} contains consecutive duplicate vertices",
        )
    return opened


def parse_kml_polygon(polygon_el: ET.Element, label: str) -> list[list[tuple[float, float]]]:
    namespace = {"k": KML_NS}
    outer_nodes = polygon_el.findall("k:outerBoundaryIs", namespace)
    require(len(outer_nodes) == 1, f"KML {label} Polygon has {len(outer_nodes)} outerBoundaryIs, expected 1")
    outer_node = outer_nodes[0]
    outer_linear = outer_node.findall("k:LinearRing", namespace)
    require(len(outer_linear) == 1, f"KML {label} outerBoundaryIs has {len(outer_linear)} LinearRing elements")
    outer_coordinates = outer_linear[0].findall("k:coordinates", namespace)
    require(len(outer_coordinates) == 1, f"KML {label} outer LinearRing has {len(outer_coordinates)} coordinates elements")
    outer = parse_kml_coordinates(outer_coordinates[0], f"{label}.outer")
    outer_area = signed_area(outer)
    require(outer_area > 0, f"KML {label} outer ring is not counterclockwise (area={outer_area})")

    inner_nodes = polygon_el.findall("k:innerBoundaryIs", namespace)
    rings = [outer]
    for inner_index, inner_node in enumerate(inner_nodes):
        inner_linear = inner_node.findall("k:LinearRing", namespace)
        require(len(inner_linear) == 1, f"KML {label} innerBoundaryIs {inner_index} has {len(inner_linear)} LinearRing elements")
        inner_coordinates = inner_linear[0].findall("k:coordinates", namespace)
        require(len(inner_coordinates) == 1, f"KML {label} inner LinearRing has {len(inner_coordinates)} coordinates elements")
        inner = parse_kml_coordinates(inner_coordinates[0], f"{label}.inner{inner_index}")
        inner_area = signed_area(inner)
        require(inner_area < 0, f"KML {label} inner ring {inner_index} is not clockwise (area={inner_area})")
        rings.append(inner)
    return rings


def kml_polygon_signature(rings: list[list[tuple[float, float]]]) -> tuple:
    outer = oriented_ring(rings[0], clockwise=False)
    inners = [oriented_ring(ring, clockwise=True) for ring in rings[1:]]

    def key(ring: list[tuple[float, float]]) -> tuple:
        start = min(range(len(ring)), key=lambda index: ring[index])
        rotated = ring[start:] + ring[:start]
        return tuple((round(x, 8) + 0.0, round(y, 8) + 0.0) for x, y in rotated)

    return (key(outer), tuple(sorted(key(inner) for inner in inners)))


def validate_kml(
    label: str,
    feature: dict,
    polygons: list[list[list[tuple[float, float]]]],
    payload: bytes,
    meta: dict,
) -> None:
    mime = meta["type"].lower()
    require(
        mime.split(";")[0].strip() == "application/vnd.google-earth.kml+xml",
        f"KML blob MIME is {meta['type']!r}",
    )
    require("charset=utf-8" in mime, f"KML blob does not declare UTF-8: {meta['type']!r}")
    try:
        payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise CheckFailure(f"KML payload is not valid UTF-8: {error}") from error
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as error:
        raise CheckFailure(f"KML payload is not well-formed XML: {error}") from error

    namespace = {"k": KML_NS}
    require(root.tag == f"{{{KML_NS}}}kml", f"KML root is {root.tag!r}, expected KML 2.2 kml")
    document = root.find("k:Document", namespace)
    require(document is not None, "KML Document element is missing")
    placemarks = document.findall("k:Placemark", namespace)
    require(len(placemarks) == 1, f"KML contains {len(placemarks)} Placemarks, expected 1")
    placemark = placemarks[0]

    properties = feature["properties"]
    name_nodes = placemark.findall("k:name", namespace)
    require(len(name_nodes) == 1, f"KML Placemark has {len(name_nodes)} name elements, expected 1")
    expected_name = str(properties["name"])
    require((name_nodes[0].text or "") == expected_name, f"KML name is {name_nodes[0].text!r}, expected {expected_name!r}")

    extended = placemark.find("k:ExtendedData", namespace)
    require(extended is not None, "KML ExtendedData is missing")
    data_entries = []
    for data_node in extended.findall("k:Data", namespace):
        data_name = data_node.attrib.get("name")
        value_nodes = data_node.findall("k:value", namespace)
        require(len(value_nodes) == 1, f"KML Data {data_name!r} has {len(value_nodes)} value elements")
        value_text = value_nodes[0].text or ""
        data_entries.append((data_name, value_text))
    expected_entries = []
    for field in PUBLIC_FIELDS:
        value = js_text(properties.get(field))
        if value is not None:
            expected_entries.append((field, value))
    require(data_entries == expected_entries, f"KML ExtendedData is {data_entries!r}, expected {expected_entries!r}")
    require("notPublic" not in dict(data_entries), "private property leaked into KML")

    geometry_nodes = [
        child
        for child in list(placemark)
        if child.tag in (f"{{{KML_NS}}}Polygon", f"{{{KML_NS}}}MultiGeometry")
    ]
    require(len(geometry_nodes) == 1, f"KML Placemark has {len(geometry_nodes)} geometry containers, expected 1")
    geometry_node = geometry_nodes[0]
    if feature["geometry"]["type"] == "Polygon":
        require(geometry_node.tag == f"{{{KML_NS}}}Polygon", "KML Polygon feature was not written as a Polygon")
        polygon_nodes = [geometry_node]
    else:
        require(geometry_node.tag == f"{{{KML_NS}}}MultiGeometry", "KML MultiPolygon feature was not written as MultiGeometry")
        polygon_nodes = geometry_node.findall("k:Polygon", namespace)
        require(
            len(polygon_nodes) == len(polygons),
            f"KML MultiGeometry has {len(polygon_nodes)} Polygon children, expected {len(polygons)}",
        )
        require(
            all(child.tag == f"{{{KML_NS}}}Polygon" for child in list(geometry_node)),
            "KML MultiGeometry contains a non-Polygon child",
        )

    actual_polygons = [
        parse_kml_polygon(polygon_node, f"{label}.polygon{index}")
        for index, polygon_node in enumerate(polygon_nodes)
    ]
    require(len(actual_polygons) == len(polygons), "KML polygon count differs from fixture")
    expected_polygons = [
        [oriented_ring(rings[0], clockwise=False)] + [oriented_ring(ring, clockwise=True) for ring in rings[1:]]
        for rings in polygons
    ]
    expected_signatures = [kml_polygon_signature(rings) for rings in expected_polygons]
    unmatched = list(range(len(expected_polygons)))
    for actual_index, actual_rings in enumerate(actual_polygons):
        signature = kml_polygon_signature(actual_rings)
        match_index = next((index for index in unmatched if expected_signatures[index] == signature), None)
        if match_index is None:
            raise CheckFailure(
                f"KML polygon {actual_index} coordinates or hole assignment do not match any expected polygon"
            )
        unmatched.remove(match_index)
        expected_rings = expected_polygons[match_index]
        require(
            len(actual_rings) == len(expected_rings),
            f"KML polygon {actual_index} has {len(actual_rings)} rings, expected {len(expected_rings)}",
        )
        require(
            cyclic_ring_match(actual_rings[0], expected_rings[0], 1e-8, allow_reverse=False),
            f"KML polygon {actual_index} outer ring coordinates/order differ from fixture",
        )
        unused_inners = list(range(1, len(expected_rings)))
        for actual_ring_index, actual_ring in enumerate(actual_rings[1:], start=1):
            inner_match = next(
                (
                    expected_ring_index
                    for expected_ring_index in unused_inners
                    if cyclic_ring_match(actual_ring, expected_rings[expected_ring_index], 1e-8, allow_reverse=False)
                ),
                None,
            )
            if inner_match is None:
                raise CheckFailure(f"KML polygon {actual_index} inner ring {actual_ring_index} does not match fixture")
            unused_inners.remove(inner_match)
        require(not unused_inners, f"KML polygon {actual_index} is missing one or more inner rings")
    require(not unmatched, "KML is missing one or more expected polygons")


# ---------- SVG ----------


PATH_TOKEN = re.compile(r"[MLZ]|[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")


def parse_svg_path(d: str) -> list[list[tuple[float, float]]]:
    require(isinstance(d, str) and d.strip(), "SVG path has empty d attribute")
    tokens = PATH_TOKEN.findall(d)
    residue = PATH_TOKEN.sub("", d)
    residue = residue.replace(" ", "").replace("\t", "").replace("\r", "").replace("\n", "").replace(",", "")
    require(residue == "", f"SVG path contains unsupported syntax: {d[:120]!r}")
    require(tokens, "SVG path has no tokens")

    def is_number(token: str) -> bool:
        return token not in ("M", "L", "Z") and bool(PATH_TOKEN.fullmatch(token))

    subpaths: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] | None = None
    index = 0
    while index < len(tokens):
        command = tokens[index]
        require(command in ("M", "L", "Z"), f"SVG path uses unsupported command: {command!r}")
        index += 1
        if command in ("M", "L"):
            if command == "M":
                require(current is None, "SVG path starts a new subpath while previous subpath is not closed")
            else:
                require(current is not None, "SVG path has L without an open subpath")
            require(index + 1 < len(tokens) and is_number(tokens[index]) and is_number(tokens[index + 1]), f"SVG {command} lacks a coordinate pair")
            first = (float(tokens[index]), float(tokens[index + 1]))
            index += 2
            if command == "M":
                current = [first]
                subpaths.append(current)
            else:
                current.append(first)
            while index + 1 < len(tokens) and is_number(tokens[index]) and is_number(tokens[index + 1]):
                current.append((float(tokens[index]), float(tokens[index + 1])))
                index += 2
        else:  # Z
            require(current is not None and len(current) >= 3, "SVG Z closes a subpath with fewer than 3 vertices")
            current = None
    require(current is None, "SVG path has an unclosed subpath")
    require(subpaths, "SVG path has no subpaths")

    for subpath in subpaths:
        count = len(subpath)
        if count > 3 and abs(subpath[0][0] - subpath[-1][0]) <= 1e-9 and abs(subpath[0][1] - subpath[-1][1]) <= 1e-9:
            subpath.pop()
        require(len(subpath) >= 3, "SVG subpath has fewer than 3 unique vertices")
        require(all(math.isfinite(x) and math.isfinite(y) for x, y in subpath), "SVG path coordinate is not finite")
    return subpaths


DEG = math.pi / 180.0
EARTH_RADIUS = 6371.0088
LON0 = 105.0 * DEG
LAT0 = 35.0 * DEG
LAT1 = 25.0 * DEG
LAT2 = 47.0 * DEG
ALBERS_N = (math.sin(LAT1) + math.sin(LAT2)) / 2.0
ALBERS_C = math.cos(LAT1) ** 2 + 2.0 * ALBERS_N * math.sin(LAT1)
ALBERS_RHO0 = math.sqrt(max(0.0, ALBERS_C - 2.0 * ALBERS_N * math.sin(LAT0))) / ALBERS_N


def project_lonlat(lon: float, lat: float) -> tuple[float, float]:
    phi = max(-math.pi / 2.0 + 0.001, min(math.pi / 2.0 - 0.001, lat * DEG))
    rho = math.sqrt(max(0.0, ALBERS_C - 2.0 * ALBERS_N * math.sin(phi))) / ALBERS_N
    theta = ALBERS_N * (lon * DEG - LON0)
    return (
        rho * math.sin(theta) * EARTH_RADIUS,
        (rho * math.cos(theta) - ALBERS_RHO0) * EARTH_RADIUS,
    )


def validate_svg(
    label: str,
    feature: dict,
    polygons: list[list[list[tuple[float, float]]]],
    payload: bytes,
    meta: dict,
) -> None:
    mime = meta["type"].lower()
    require(mime.split(";")[0].strip() == "image/svg+xml", f"SVG blob MIME is {meta['type']!r}")
    require("charset=utf-8" in mime, f"SVG blob does not declare UTF-8: {meta['type']!r}")
    try:
        payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise CheckFailure(f"SVG payload is not valid UTF-8: {error}") from error
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as error:
        raise CheckFailure(f"SVG payload is not well-formed XML: {error}") from error

    require(root.tag == f"{{{SVG_NS}}}svg", f"SVG root is {root.tag!r}")
    view_box_text = root.attrib.get("viewBox")
    require(view_box_text is not None, "SVG root lacks viewBox")
    view_box_parts = [part for part in view_box_text.replace(",", " ").split() if part]
    require(len(view_box_parts) == 4, f"SVG viewBox has {len(view_box_parts)} numbers: {view_box_text!r}")
    min_x, min_y, view_width, view_height = (float(part) for part in view_box_parts)
    require(
        all(math.isfinite(value) for value in (min_x, min_y, view_width, view_height)) and view_width > 0 and view_height > 0,
        f"SVG viewBox is invalid: {view_box_text!r}",
    )
    try:
        pixel_width = float(root.attrib["width"])
        pixel_height = float(root.attrib["height"])
    except (KeyError, ValueError) as error:
        raise CheckFailure("SVG root lacks numeric width/height attributes") from error
    require(pixel_width > 0 and pixel_height > 0, f"SVG width/height are invalid: {pixel_width}x{pixel_height}")
    view_aspect = view_width / view_height
    pixel_aspect = pixel_width / pixel_height
    require(
        abs(pixel_aspect - view_aspect) <= max(1.0 / min(pixel_width, pixel_height), 1e-6) * 1.5 + 1e-6,
        f"SVG width/height aspect {pixel_aspect} does not match viewBox aspect {view_aspect}",
    )
    require(0.24 <= view_aspect <= 4.01, f"SVG viewBox aspect {view_aspect} is outside the configured 0.25..4 clamp")

    # The background rect should cover the viewBox.
    rects = root.findall(f".//{{{SVG_NS}}}rect")
    require(rects, "SVG has no background rect")
    background_matches = 0
    for rect in rects:
        try:
            rect_x = float(rect.attrib["x"])
            rect_y = float(rect.attrib["y"])
            rect_width = float(rect.attrib["width"])
            rect_height = float(rect.attrib["height"])
        except (KeyError, ValueError):
            continue
        if (
            abs(rect_x - min_x) <= 1e-6
            and abs(rect_y - min_y) <= 1e-6
            and abs(rect_width - view_width) <= 1e-6
            and abs(rect_height - view_height) <= 1e-6
        ):
            background_matches += 1
    require(background_matches == 1, "SVG background rect does not exactly cover the viewBox")

    titles = root.findall(f"{{{SVG_NS}}}title")
    require(len(titles) == 1, f"SVG has {len(titles)} title elements, expected 1")
    expected_title = str(feature["properties"]["name"]).strip()
    require((titles[0].text or "") == expected_title, f"SVG title is {titles[0].text!r}, expected {expected_title!r}")
    require(titles[0].attrib.get("id") == "ctamap-title", "SVG title id is not ctamap-title")
    require("ctamap-title" in root.attrib.get("aria-labelledby", ""), "SVG aria-labelledby does not reference ctamap-title")

    groups = root.findall(f"{{{SVG_NS}}}g")
    require(len(groups) == 1, f"SVG has {len(groups)} top-level groups, expected 1")
    group = groups[0]
    require(group.attrib.get("fill-rule") == "evenodd", "SVG drawing group does not set fill-rule=evenodd")
    paths = group.findall(f"{{{SVG_NS}}}path")
    require(len(paths) == len(polygons), f"SVG has {len(paths)} paths, expected one per polygon ({len(polygons)})")
    require(len(root.findall(f".//{{{SVG_NS}}}path")) == len(paths), "SVG contains paths outside the drawing group")
    for forbidden_tag in ("script", "foreignObject", "image", "use"):
        require(not root.findall(f".//{{{SVG_NS}}}{forbidden_tag}"), f"SVG contains forbidden <{forbidden_tag}> element")
    for element in root.iter():
        for attribute_name, attribute_value in element.attrib.items():
            local_name = attribute_name.rsplit("}", 1)[-1]
            if local_name in ("href", "src"):
                require(
                    not re.match(r"^(?:https?:|file:|data:|javascript:)", attribute_value.strip(), re.I),
                    f"SVG contains an external reference: {attribute_value!r}",
                )

    # Independent Albers projection of all expected rings.
    projected_polygons = [
        [[project_lonlat(lon, lat) for lon, lat in ring] for ring in rings]
        for rings in polygons
    ]
    all_projected = [point for rings in projected_polygons for ring in rings for point in ring]
    projected_min_x = min(point[0] for point in all_projected)
    projected_max_x = max(point[0] for point in all_projected)
    projected_min_y = min(point[1] for point in all_projected)
    projected_max_y = max(point[1] for point in all_projected)
    extent = max(projected_max_x - projected_min_x, projected_max_y - projected_min_y)
    require(extent > 0, "projected fixture geometry has zero extent")
    require(
        min_x <= projected_min_x + 1e-6
        and min_y <= projected_min_y + 1e-6
        and min_x + view_width >= projected_max_x - 1e-6
        and min_y + view_height >= projected_max_y - 1e-6,
        "SVG viewBox does not contain the independently projected geometry",
    )
    # The projection is allowed to be rounded for display, but the error must
    # remain at display precision rather than hiding misplaced geometry.
    digits = min(6, max(2, math.ceil(math.log10(12000.0 / extent))))
    coordinate_tolerance = 0.6 * (10.0 ** (-digits)) + 1e-6

    for polygon_index, (path, expected_rings) in enumerate(zip(paths, projected_polygons)):
        d_attr = path.attrib.get("d")
        require(d_attr is not None, f"SVG path {polygon_index} has no d attribute")
        actual_rings = parse_svg_path(d_attr)
        require(
            len(actual_rings) == len(expected_rings),
            f"SVG path {polygon_index} has {len(actual_rings)} subpaths, expected {len(expected_rings)} (one per ring)",
        )
        for ring_index, (actual_ring, expected_ring) in enumerate(zip(actual_rings, expected_rings)):
            require(
                len(actual_ring) == len(expected_ring),
                f"SVG polygon {polygon_index} ring {ring_index} has {len(actual_ring)} vertices, expected {len(expected_ring)}",
            )
            for x, y in actual_ring:
                require(
                    min_x - 1e-6 <= x <= min_x + view_width + 1e-6
                    and min_y - 1e-6 <= y <= min_y + view_height + 1e-6,
                    f"SVG path coordinate ({x}, {y}) lies outside viewBox {view_box_text!r}",
                )
            require(
                cyclic_ring_match(actual_ring, expected_ring, coordinate_tolerance, allow_reverse=True),
                f"SVG polygon {polygon_index} ring {ring_index} does not match the independently projected ring",
            )

        if len(expected_rings) > 1:
            # Holes must remain holes and lie inside the outer ring.
            actual_outer = actual_rings[0]
            actual_holes = actual_rings[1:]
            outer_polygon = shapely.geometry.Polygon(actual_outer, actual_holes)
            require(outer_polygon.is_valid, f"SVG polygon {polygon_index} with holes is not a valid polygon")
            require(len(outer_polygon.interiors) == len(actual_holes), f"SVG polygon {polygon_index} lost hole rings")
            outer_only = shapely.geometry.Polygon(actual_outer)
            for hole_index, hole in enumerate(actual_holes):
                hole_polygon = shapely.geometry.Polygon(hole)
                require(hole_polygon.is_valid, f"SVG polygon {polygon_index} hole {hole_index} is invalid")
                require(
                    outer_only.contains(hole_polygon) or outer_only.covers(hole_polygon),
                    f"SVG polygon {polygon_index} hole {hole_index} is not contained by its outer ring",
                )


def main() -> int:
    for filename in ("shp.js", "kml.js", "images.js"):
        source_path = EXPORT_DIR / filename
        if not source_path.is_file():
            print(f"FAIL source module is not ready: {source_path}")
            return 1

    try:
        fixtures = build_fixtures()
    except Exception as error:
        print(f"FAIL fixture preparation: {error}")
        return 1

    validators = {
        "shp": validate_shp,
        "kml": validate_kml,
        "svg": validate_svg,
    }
    passed = 0
    failed = 0
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="ctamap_export_qa_") as temp_name:
        work_dir = Path(temp_name)
        try:
            records = run_node_exports(fixtures, work_dir)
        except Exception as error:
            print(f"FAIL Node export generation: {error}")
            return 1

        for label, feature in fixtures:
            polygons = feature_polygons(feature)
            for kind, validator in validators.items():
                record = records.get((label, kind))
                if record is None:
                    failed += 1
                    message = f"{label} [{kind}]: Node harness produced no record"
                    failures.append(message)
                    print(f"FAIL {message}")
                    continue
                if not record.get("ok"):
                    failed += 1
                    message = f"{label} [{kind}]: export call failed:\n{record.get('error')}"
                    failures.append(message)
                    print(f"FAIL {message}")
                    continue
                try:
                    payload = (work_dir / record["file"]).read_bytes()
                    require(len(payload) == record["size"], f"payload size {len(payload)} differs from manifest {record['size']}")
                    require(payload, "empty payload")
                    validator(label, feature, polygons, payload, record, work_dir) if kind == "shp" else validator(
                        label, feature, polygons, payload, record
                    )
                    passed += 1
                    print(f"PASS {label} [{kind}] {len(payload)} bytes")
                except Exception as error:
                    failed += 1
                    detail = str(error) if isinstance(error, CheckFailure) else traceback.format_exc()
                    message = f"{label} [{kind}]: {detail}"
                    failures.append(message)
                    print(f"FAIL {message}")

    print(f"\nSummary: {passed} passed, {failed} failed")
    if failures:
        print("Failures:")
        for message in failures:
            print(f"- {message}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
