#!/usr/bin/env python3
"""Rebuild a portable local synthetic 2018/2019 preview fixture for Compare R2 tests.

Usage (from the repo checkout):
    python -B web-next/qa/e2e/fixtures/build_compare_r2_synthetic_fixture.py --out <new-empty-directory>

The generator reads the sibling pinned ``compare_r2_targets.json`` and writes a
small synthetic native preview root, catalog sqlite, local paths file, and
manifest under the caller-provided directory.  It contains no old workstation
absolute paths and no real county/preview evidence; all coordinates are
synthetic.  Existing root/fixture pins are verified on every rebuild.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURE_PATH = HERE / "compare_r2_targets.json"
PATH_KEYS = ['CTAMAP_CATALOG', 'CTAMAP_R1_GPKG_DIR', 'CTAMAP_R2_GPKG_DIR', 'CTAMAP_GRADED_DIR', 'CTAMAP_ISLAND_DIR']

EXPECTED_FIXTURE_SHA256 = "08337b7a459e5c623b109321874f2864384e79eeb59c5740f7feb8d5af37c2df"
EXPECTED_ROOT_VERSION = "607edb86a23be7a2097958dec4cb9a993cdfc461ec49fea3b037d5ac86a1baab"
EXPECTED_ROOT_INDEX_SHA256 = "bd7fa7ec307252ee2c5ba6853a5acb233a618e4d8a07a55df08224c69ee451a8"
EXPECTED_GEOMETRY_SHA256 = "428836fc3ff0a7556842cc3f601e12e76dead04afa4ca4ef0d5b4b0a0f08e0ab"
# correct the geometry value at runtime from fixture; this constant is checked below.


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json_bytes(path: Path, obj) -> tuple[int, str]:
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path.write_bytes(data)
    return len(data), sha256_bytes(data)


def build_target_geometry():
    lon0, lon1 = 117.55, 118.25
    lat0, lat1 = 35.95, 36.55
    w, h = lon1 - lon0, lat1 - lat0
    perimeter = 2.0 * (w + h)
    positions = []
    segments = 3607  # + closing point = 3608 coordinate positions
    for i in range(segments):
        dist = perimeter * i / segments
        if dist <= w:
            lon, lat = lon0 + dist, lat0
        elif dist <= w + h:
            lon, lat = lon1, lat0 + (dist - w)
        elif dist <= 2 * w + h:
            lon, lat = lon1 - (dist - w - h), lat1
        else:
            lon, lat = lon0, lat1 - (dist - 2 * w - h)
        positions.append([round(lon, 6), round(lat, 6)])
    positions.append(list(positions[0]))
    return {"type": "Polygon", "coordinates": [positions]}


def feature_id_for(year, code):
    return hashlib.sha256(f"ctamap-synthetic-preview-{year}-{code}".encode("utf-8")).hexdigest()


def other_names():
    return [
        ("370100", "济南市"), ("370200", "青岛市"), ("370300", "淄博市"), ("370400", "枣庄市"),
        ("370500", "东营市"), ("370600", "烟台市"), ("370800", "济宁市"), ("370900", "泰安市"),
        ("371000", "威海市"), ("371100", "日照市"), ("371200", "莱芜市"), ("371300", "临沂市"),
        ("371400", "德州市"), ("371500", "聊城市"), ("371600", "滨州市"), ("371700", "菏泽市"),
    ]


def simple_square(lon, lat, half=0.03):
    return {"type": "Polygon", "coordinates": [[
        [lon - half, lat - half], [lon + half, lat - half],
        [lon + half, lat + half], [lon - half, lat + half],
        [lon - half, lat - half],
    ]]}


def build_features(year, fixture, target_geometry):
    count = int(fixture["counts_by_year"][str(year)])
    rows = other_names()
    if int(year) == 2019:
        rows = [row for row in rows if row[0] != "371200"]
    if len(rows) != count - 1:
        raise RuntimeError(f"fixture counts mismatch for {year}")
    props = dict(fixture["target"]["by_year"][str(year)]["properties"])
    props["year"] = int(year)
    features = [{"type": "Feature", "properties": props, "geometry": target_geometry}]
    centers = []
    for i in range(8):
        lat = 35.82 + i * 0.115
        centers.append((117.35, lat))
        centers.append((118.38, lat))
    for (code, name), (lon, lat) in zip(rows, centers[:len(rows)]):
        features.append({
            "type": "Feature",
            "properties": {
                "featureId": feature_id_for(year, code),
                "code": code,
                "name": name,
                "level": "prefecture",
                "provinceCode": "370000",
                "provinceName": "山东省",
                "year": int(year),
                "kind": "地级市",
            },
            "geometry": simple_square(lon, lat),
        })
    return features


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new empty directory for portable synthetic fixture")
    args = parser.parse_args(argv)
    out = args.out.expanduser().resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"refusing non-empty output directory: {out}")
    out.mkdir(parents=True, exist_ok=True)
    if not FIXTURE_PATH.is_file():
        raise SystemExit(f"missing sibling fixture: {FIXTURE_PATH}")
    fixture_bytes = FIXTURE_PATH.read_bytes()
    fixture_sha = sha256_bytes(fixture_bytes)
    if fixture_sha != EXPECTED_FIXTURE_SHA256:
        raise SystemExit(f"fixture hash mismatch: {fixture_sha} != {EXPECTED_FIXTURE_SHA256}")
    fixture = json.loads(fixture_bytes.decode("utf-8"))
    synthetic_pin = fixture.get("synthetic_fixture") or {}
    if synthetic_pin.get("root_version") != EXPECTED_ROOT_VERSION:
        raise SystemExit("fixture synthetic root_version pin mismatch")
    if synthetic_pin.get("root_index_sha256") != EXPECTED_ROOT_INDEX_SHA256:
        raise SystemExit("fixture synthetic root_index_sha256 pin mismatch")
    target_geometry = build_target_geometry()
    geom_sha = sha256_bytes(json.dumps(target_geometry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    expected_geom = fixture["target"]["by_year"]["2018"]["geometry_sha256"]
    if geom_sha != expected_geom or len(target_geometry["coordinates"][0]) != 3608:
        raise SystemExit(f"synthetic geometry mismatch: {geom_sha} != {expected_geom}")
    for year in ("2018", "2019"):
        spec = fixture["target"]["by_year"][year]
        if spec["geometry_sha256"] != geom_sha or int(spec["point_count"]) != 3608:
            raise SystemExit(f"target pin mismatch for {year}")

    root = out / "native-root"
    empty = out / "empty"
    empty.mkdir(parents=True, exist_ok=True)
    for sub in ("native-features/index/2018", "native-features/index/2019",
                "native-features/shards/2018/prefecture", "native-features/shards/2019/prefecture"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    root_years = {}
    shard_info = {}
    for year in (2018, 2019):
        features = build_features(year, fixture, target_geometry)
        shard_rel = f"native-features/shards/{year}/prefecture/370000.json"
        shard_bytes, shard_sha = write_json_bytes(root / shard_rel, {"type": "FeatureCollection", "features": features})
        year_index = {
            "schemaVersion": 1,
            "format": "ctamap-native-features",
            "precision": "native",
            "simplified": False,
            "year": year,
            "levels": {
                "province": {},
                "prefecture": {
                    "370000": {
                        "key": shard_rel,
                        "bytes": shard_bytes,
                        "sha256": shard_sha,
                        "features": len(features),
                        "catalogueOnlyIds": [],
                    }
                },
                "county": {},
            },
        }
        idx_rel = f"native-features/index/{year}.json"
        idx_bytes, idx_sha = write_json_bytes(root / idx_rel, year_index)
        root_years[str(year)] = {"key": idx_rel, "bytes": idx_bytes, "sha256": idx_sha}
        shard_info[str(year)] = {
            "features": len(features),
            "points_target": 3608,
            "geometry_sha256": geom_sha,
            "shard_sha256": shard_sha,
            "shard_bytes": shard_bytes,
        }

    coverage = {
        "mode": "narrow-preview-only",
        "complete": False,
        "fullCoverage": False,
        "notNationwide": True,
        "years": [2018, 2019],
        "levels": ["prefecture"],
        "provinces": ["370000"],
        "scopeIds": ["2018/prefecture/370000", "2019/prefecture/370000"],
    }
    root_index = {
        "schemaVersion": 1,
        "format": "ctamap-native-features",
        "precision": "native",
        "simplified": False,
        "scope": "narrow-preview-only",
        "fullCoverage": False,
        "partial": True,
        "previewOnly": True,
        "complete": False,
        "coverage": coverage,
        "years": root_years,
    }
    root_index_bytes, root_index_sha = write_json_bytes(root / "native-features/index.json", root_index)
    root_version = sha256_bytes(f"root:{root_index_sha}".encode("utf-8"))
    if root_index_sha != EXPECTED_ROOT_INDEX_SHA256 or root_version != EXPECTED_ROOT_VERSION:
        raise SystemExit(f"root pin mismatch: index={root_index_sha} version={root_version}")

    catalog_path = out / "catalog.sqlite"
    con = sqlite3.connect(str(catalog_path))
    con.execute("CREATE TABLE manifest (body TEXT)")
    body = {
        "years": [
            {
                "year": year,
                "sourceYear": year,
                "inherited": False,
                "levels": {
                    "province": [{"code": "370000", "name": "山东省", "count": int(fixture["counts_by_year"][str(year)]), "bbox": [117.15, 35.65, 118.5, 36.85]}],
                    "prefecture": [{"code": "370000", "name": "山东省", "count": int(fixture["counts_by_year"][str(year)]), "bbox": [117.15, 35.65, 118.5, 36.85]}],
                    "county": [],
                },
            }
            for year in (2018, 2019)
        ]
    }
    con.execute("INSERT INTO manifest(body) VALUES (?)", (json.dumps(body, ensure_ascii=False, separators=(",", ":")),))
    con.commit()
    con.close()
    catalog_sha = sha256_bytes(catalog_path.read_bytes())
    expected_catalog = synthetic_pin.get("catalog_sha256")
    if expected_catalog and catalog_sha != expected_catalog:
        raise SystemExit(f"catalog sqlite byte hash mismatch: {catalog_sha} != {expected_catalog}")

    paths = {}
    for key in PATH_KEYS:
        paths[key] = str(catalog_path.resolve()) if key == "CTAMAP_CATALOG" else str(empty.resolve())
    if len(paths) != int(synthetic_pin.get("paths_file_keys_count", len(paths))):
        raise SystemExit("paths key count mismatch")
    (out / "paths.json").write_text(json.dumps(paths, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")

    files = {}
    for path in sorted(out.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            rel = path.relative_to(out).as_posix()
            files[rel] = {"bytes": path.stat().st_size, "sha256": sha256_bytes(path.read_bytes())}
    manifest = {
        "schema": "ctamap.compare_r2_synthetic_fixture.v1",
        "description": "Portable rebuilt local isolated synthetic preview root/catalog for Compare 2018/2019 tests; no old preview or public coords used.",
        "root": "native-root",
        "root_version": root_version,
        "root_index_sha256": root_index_sha,
        "root_index_bytes": root_index_bytes,
        "catalog": "catalog.sqlite",
        "paths": "paths.json",
        "fixture": str(FIXTURE_PATH.name),
        "fixture_sha256": fixture_sha,
        "pinned_existing_root": True,
        "target": {
            "name": fixture["target"]["name"],
            "code": fixture["target"]["code"],
            "counts_by_year": fixture["counts_by_year"],
            "point_count": 3608,
            "geometry_sha256": geom_sha,
            "bbox": [117.55, 35.95, 118.25, 36.55],
        },
        "shards": shard_info,
        "files": files,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")
    print(json.dumps({
        "status": "REBUILT_PIN_MATCH",
        "out": str(out),
        "root_version": root_version,
        "root_index_sha256": root_index_sha,
        "geometry_sha256": geom_sha,
        "catalog_sha256": catalog_sha,
        "fixture_sha256": fixture_sha,
        "paths_key_count": len(paths),
        "env": {
            "CTAMAP_NATIVE_ROOT": str((root).resolve()),
            "CTAMAP_PATHS_FILE": str((out / "paths.json").resolve()),
        },
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
