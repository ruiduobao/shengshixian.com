from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import export_year
import store


YEAR = 1997
TABLES = {"county": "county_原生", "prefecture": "prefecture_admin", "province": "province_admin"}
WGS84 = (
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],'
    'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433],AUTHORITY["EPSG","4326"]]'
)
SRS = dict(srs_name="WGS 84", srs_id=4326, organization="EPSG", organization_coordsys_id=4326,
           definition=WGS84, description="Test CRS")
FIELDS = (
    ("orig_fid", "INTEGER", 1, None, 1, 0),
    ("geom", "MULTIPOLYGON", 0, None, 0, 1),
    ('县"名', "TEXT", 0, None, 0, 0),
    ("year", "INTEGER", 0, None, 0, 0),
    ("CTA_FEATURE_ID", "TEXT", 0, "'source'", 0, 0),
)


def square(x, y, *, cached=True, order="<"):
    byte = int(order == "<")
    coordinates = (x, y, x+1, y, x+1, y+1, x, y+1, x, y)
    polygon = struct.pack(order + "BIII10d", byte, 3, 1, 5, *coordinates)
    multipolygon = struct.pack(order + "BII", byte, 6, 1) + polygon
    header = b"GP\0" + struct.pack(order + "Bi", byte | (2 if cached else 0), 4326)
    return header + (struct.pack(order + "4d", x, x+1, y, y+1) if cached else b"") + multipolygon


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    original = square(100, 20)
    empty = b"GP\0\x11" + struct.pack("<iBII", 4326, 1, 6, 0)
    amended = square(110, 25, cached=False, order=">")
    geometry_ids = [hashlib.sha256(blob).hexdigest() for blob in (original, empty, amended)]
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript((ROOT / "src" / "schema.sql").read_text(encoding="utf-8"))
        db.execute("INSERT INTO snapshot(year,snapshot) VALUES (?,?)", (YEAR, f"{YEAR}-12-31"))
        db.executemany("INSERT INTO geometry VALUES (?,?)", zip(geometry_ids, (original, empty, amended)))
        cells = ("源名", "旧字段原值", YEAR, None)
        db.executemany("INSERT INTO attribute_value VALUES (?,?)", enumerate(cells, 1))
        db.executemany("INSERT INTO attribute_vector VALUES (?,?)", ((1, b"\x01\x02"), (2, b"\x04\x02")))
        for layer_id, (level, table) in enumerate(TABLES.items(), 1):
            metadata = json.dumps({"identifier": table, "description": "原生层"})
            db.execute("INSERT INTO layer VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                layer_id, YEAR, level, table, "unavailable/06/source.gpkg", "0" * 64, 3,
                "geom", "MULTIPOLYGON", 4326, 0, 0, "", metadata, json.dumps(SRS),
            ))
            db.executemany("INSERT INTO layer_column VALUES (?,?,?,?,?,?,?,?)", (
                (layer_id, ordinal, *field) for ordinal, field in enumerate(FIELDS)
            ))
            for fid, geom_id, vector_id in ((3, geometry_ids[0], 1), (17, None, 2), (91, geometry_ids[1], 2)):
                feature_id = f"feature-{level}-{fid}"
                entity_id = f"entity-{level}-{fid}"
                db.execute("INSERT INTO entity VALUES (?)", (entity_id,))
                db.execute("INSERT INTO feature VALUES (?,?,?,?,?,?,?)",
                           (feature_id, layer_id, fid, entity_id, geom_id, vector_id, 3))
        db.executemany("INSERT INTO revision (revision_id,parent_revision) VALUES (?,?)", ((2, 1), (3, 2)))
        db.executemany("INSERT INTO feature_override VALUES (?,?,?,?)", (
            (2, "feature-county-3", json.dumps({'县"名': "历史修订"}), geometry_ids[2]),
            (3, "feature-county-3", json.dumps({'县"名': "当前修订"}), None),
        ))
    return path


def test_base_native_fields_and_gis_ids(database, tmp_path):
    output = tmp_path / "base"
    result = export_year.export_year(database, YEAR, output, revision=1)
    assert result["revision"] == 1
    assert sorted(path.name for path in output.iterdir()) == sorted(f"T{YEAR}_{level}.gpkg" for level in TABLES)
    with closing(store.open_db(database)) as source:
        for info in result["layers"]:
            assert (info["features"], info["indexed"]) == (3, 1)
            assert info["feature_id_column"] == "cta_feature_id_2"
            table = export_year.quote(info["layer"])
            _, expected = store.read_layer(source, YEAR, info["level"], revision=1)
            with closing(sqlite3.connect(output / info["file"])) as gpkg:
                assert gpkg.execute(f"PRAGMA table_info({table})").fetchall()[:len(FIELDS)] == [
                    (ordinal, *field[:-1]) for ordinal, field in enumerate(FIELDS)
                ]
                assert gpkg.execute(f"SELECT * FROM {table} ORDER BY orig_fid").fetchall() == [
                    row["values"] + (row["feature_id"], row["entity_id"]) for row in expected
                ]
                index = export_year.quote(f"rtree_{info['layer']}_geom")
                assert gpkg.execute(f"SELECT * FROM {index}").fetchall() == [(3, 100, 101, 20, 21)]
                assert gpkg.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cli_historical_revision_mapping_and_ogr_read(database, tmp_path):
    pyogrio = pytest.importorskip("pyogrio")
    from pyogrio.raw import read

    output = tmp_path / "historical"
    proc = subprocess.run([sys.executable, "-B", str(ROOT / "src" / "export_year.py"),
                           "--db", str(database), "--year", str(YEAR), "--out", str(output),
                           "--level", "county", "--revision", "2", "--stable-ids", "mapping"],
                          check=True, capture_output=True, text=True, encoding="utf-8")
    report = json.loads(proc.stdout)
    layer = report["layers"][0]
    assert report["revision"] == 2
    assert len(list(output.iterdir())) == 1
    path = output / layer["file"]
    assert pyogrio.list_layers(path).tolist() == [[TABLES["county"], "MultiPolygon"], ["cta_id_map", None]]
    mapping = pyogrio.read_info(path, layer="cta_id_map")
    assert mapping["fields"].tolist() == ["source_fid", "feature_id", "entity_id"]
    info = pyogrio.read_info(path, layer=TABLES["county"])
    assert (info["crs"], info["features"], info["fid_column"]) == ("EPSG:4326", 3, "orig_fid")
    assert tuple(info["total_bounds"]) == (110, 25, 111, 26)
    _, fids, _, _ = read(path, layer=TABLES["county"], bbox=(110.1, 25.1, 110.9, 25.9), return_fids=True)
    assert fids.tolist() == [3]
    with closing(sqlite3.connect(path)) as gpkg:
        native = gpkg.execute('SELECT * FROM "county_原生" WHERE orig_fid=3').fetchone()
        assert native == (3, square(110, 25, cached=False, order=">"), "历史修订", YEAR, "旧字段原值")
        assert gpkg.execute("SELECT source_fid, feature_id, entity_id FROM cta_id_map ORDER BY source_fid").fetchall() == [
            (fid, f"feature-county-{fid}", f"entity-county-{fid}") for fid in (3, 17, 91)
        ]


def test_latest_and_failed_multilayer_retry(database, tmp_path):
    output = tmp_path / "retry"
    with closing(store.open_db(database, readonly=False)) as source, source:
        source.execute("DELETE FROM feature WHERE layer_id=3")
        source.execute("DELETE FROM layer_column WHERE layer_id=3")
        source.execute("DELETE FROM layer WHERE layer_id=3")
    with pytest.raises(KeyError):
        export_year.export_year(database, YEAR, output)
    with pytest.raises(KeyError, match="Unknown revision"):
        export_year.export_year(database, YEAR, output, level="county", revision=999)
    assert not output.exists()
    assert list(tmp_path.glob(".cta-export-*")) == []
    report = export_year.export_year(database, YEAR, output, level="county", stable_ids="none")
    assert report["revision"] == 3
    path = output / report["layers"][0]["file"]
    with closing(sqlite3.connect(path)) as gpkg:
        row = gpkg.execute('SELECT * FROM "county_原生" WHERE orig_fid=3').fetchone()
        assert row == (3, square(110, 25, cached=False, order=">"), "当前修订", YEAR, "旧字段原值")
    before = hashlib.sha256(path.read_bytes()).digest()
    with pytest.raises(FileExistsError):
        export_year.export_year(database, YEAR, output, level="county")
    assert hashlib.sha256(path.read_bytes()).digest() == before


def test_publication_refuses_directory_created_during_export(database, tmp_path, monkeypatch):
    output = tmp_path / "racing-directory"
    publish = export_year.publish_directory

    def raced_publish(source, target):
        target.mkdir()
        publish(source, target)

    monkeypatch.setattr(export_year, "publish_directory", raced_publish)
    with pytest.raises(OSError):
        export_year.export_year(database, YEAR, output, level="province")
    assert output.is_dir() and list(output.iterdir()) == []
    assert list(tmp_path.glob(".cta-export-*")) == []
