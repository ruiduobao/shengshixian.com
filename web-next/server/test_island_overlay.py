import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import island_overlay as overlay


def polygon(x, y, size=0.004):
    return [[[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class IslandOverlayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'catalog.sqlite'
        self.source = self.root / 'source.gpkg'
        self.corrected = self.root / 'T2026_NLD.gpkg'
        self.source.write_bytes(b'source')
        self.corrected.write_bytes(b'corrected')
        (self.root / 'receipt.txt').write_text('reviewed', encoding='utf8')
        self.island = polygon(113.798, 22.410)
        self.mainland = polygon(113.5, 22.2)
        self.other = polygon(114, 22.6)
        self.create_catalog(False)
        self.manifest = self.make_manifest(False)
        self.write_manifest()

    def create_catalog(self, already_correct):
        if self.db.exists():
            self.db.unlink()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript('CREATE TABLE feature (year INTEGER, level TEXT, province TEXT, feature_id TEXT, properties TEXT, geometry_id INTEGER); CREATE TABLE geometry (geometry_id INTEGER, body TEXT);')
            for n, (level, codes) in enumerate(overlay._CODES.items()):
                for j, code in enumerate(codes):
                    polys = [self.mainland if j == 0 else self.other]
                    if (j == 1) == already_correct:
                        polys.append(self.island)
                    geom = {'type': 'MultiPolygon', 'coordinates': polys} if len(polys) > 1 else {'type': 'Polygon', 'coordinates': polys[0]}
                    props = dict(featureId=code+'-id', code=code, name=code, level=level, provinceCode='440000', provinceName='广东省', year=2026, kind='unit', extra='not exposed')
                    ident = n * 2 + j + 1
                    conn.execute('INSERT INTO geometry VALUES (?,?)', (ident, json.dumps(geom)))
                    conn.execute('INSERT INTO feature VALUES (?,?,?,?,?,?)', (2026, level, '440000', code+'-id', json.dumps(props), ident))
            conn.commit()

    def make_manifest(self, already_correct):
        levels = {}
        for level, codes in overlay._CODES.items():
            source = [self.mainland] + ([] if already_correct else [self.island])
            target = [self.other] + ([self.island] if already_correct else [])
            def geom(polys):
                return {'type': 'Polygon', 'coordinates': polys[0]} if len(polys) == 1 else {'type': 'MultiPolygon', 'coordinates': polys}
            levels[level] = dict(source_feature_id=codes[0]+'-id', target_feature_id=codes[1]+'-id', source_geometry_sha256=overlay.geometry_hash(geom(source)), target_geometry_sha256=overlay.geometry_hash(geom(target)), polygon_sha256=overlay.geometry_hash(self.island), point=[113.8, 22.412], bbox=overlay._bbox(self.island))
        return dict(schema=1, year=2026, status='approved', version='R1', catalog_sha256=sha(self.db), source_gpkg_sha256=sha(self.source), corrected_gpkg_sha256=sha(self.corrected), receipts=[dict(path='receipt.txt', sha256=sha(self.root / 'receipt.txt'))], levels=levels)

    def write_manifest(self):
        (self.root / '2026.json').write_text(json.dumps(self.manifest), encoding='utf8')

    def load(self, year=2026):
        return overlay.load_overlay(self.root, year, self.db, self.source, self.corrected, 'R1')

    def test_migrate_and_preserve_contract(self):
        patch = self.load()
        with closing(sqlite3.connect(self.db)) as conn:
            features = [overlay._read_feature(conn, 2026, 'county', c+'-id') for c in overlay._CODES['county']]
        result = overlay.apply_features(patch, 2026, 'county', '440000', features)
        self.assertEqual(result[0]['geometry']['coordinates'], self.mainland)
        self.assertEqual(result[1]['geometry']['coordinates'][-1], self.island)
        self.assertEqual(result[0]['properties'], features[0]['properties'])
        self.assertNotIn('extra', result[0]['properties'])
        self.assertEqual(overlay.corrected_feature(patch, 2026, 'county', '440000', '440305-id'), result[1])
        self.assertEqual(overlay.resolve_download(patch, 2026, self.source, 'R1'), (self.corrected, 'R1'))
        self.assertIsNone(overlay.corrected_feature(patch, 2025, 'county', '440000', '440305-id'))
        self.assertIsNone(self.load(2025))
        self.assertIsNone(overlay.load_overlay(None, 2026, self.db, self.source, self.corrected, 'R1'))
        with self.assertRaises(overlay.OverlayError):
            overlay.apply_features(patch, 2026, 'county', '440000', features[:1])

    def test_already_correct_is_not_duplicated(self):
        self.create_catalog(True)
        self.manifest = self.make_manifest(True)
        self.write_manifest()
        patch = self.load()
        feature = overlay.corrected_feature(patch, 2026, 'county', '440000', '440305-id')
        self.assertEqual(feature['geometry']['coordinates'].count(self.island), 1)

    def test_rejects_unapproved_and_bad_evidence(self):
        for field, value in [('status', 'draft'), ('year', 2025), ('source_gpkg_sha256', '0'*64), ('corrected_gpkg_sha256', '0'*64), ('catalog_sha256', '0'*64), ('receipts', [])]:
            with self.subTest(field=field):
                old = self.manifest[field]
                self.manifest[field] = value
                self.write_manifest()
                with self.assertRaises(overlay.OverlayError):
                    self.load()
                self.manifest[field] = old
        self.manifest['receipts'][0]['path'] = '../outside'
        self.write_manifest()
        with self.assertRaises(overlay.OverlayError):
            self.load()

    def test_rejects_point_matching_another_feature(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('INSERT INTO geometry VALUES (?,?)', (99, json.dumps({'type': 'Polygon', 'coordinates': self.island})))
            conn.execute('INSERT INTO feature VALUES (?,?,?,?,?,?)', (2026, 'county', '440000', 'other', '{}', 99))
            conn.commit()
        self.manifest['catalog_sha256'] = sha(self.db)
        self.write_manifest()
        with self.assertRaises(overlay.OverlayError):
            self.load()

    def test_rejects_wrong_polygon_or_bbox(self):
        for field, value in [('point', [113.9, 22.412]), ('bbox', [113.7, 22.4, 113.8, 22.42]), ('polygon_sha256', '0'*64)]:
            with self.subTest(field=field):
                spec = self.manifest['levels']['county']
                old = spec[field]
                spec[field] = value
                self.write_manifest()
                with self.assertRaises(overlay.OverlayError):
                    self.load()
                spec[field] = old


if __name__ == '__main__':
    unittest.main()
