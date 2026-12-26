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


class ConcurrentDigestTests(unittest.TestCase):
    def test_concurrent_digest_single_flight_and_distinct_parallel(self):
        import concurrent.futures
        import threading
        import types
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            first = root / "first.bin"
            second = root / "second.bin"
            first.write_bytes(b"a" * 4096)
            second.write_bytes(b"b" * 4096)
            real_sha256 = hashlib.sha256
            calls = []
            lock = threading.Lock()

            def counting_sha256(*args, **kwargs):
                with lock:
                    calls.append(1)
                return real_sha256(*args, **kwargs)

            with patch.object(overlay, "hashlib", types.SimpleNamespace(sha256=counting_sha256)):
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                    values = list(executor.map(lambda _: overlay._digest(first), range(8)))
            self.assertEqual(len(set(values)), 1)
            self.assertEqual(len(calls), 1)

            both_active = threading.Event()
            state = {"active": 0, "max_active": 0}

            class SlowHash:
                def update(self, _block):
                    with lock:
                        state["active"] += 1
                        state["max_active"] = max(state["max_active"], state["active"])
                        if state["active"] >= 2:
                            both_active.set()
                    both_active.wait(2.0)
                    with lock:
                        state["active"] -= 1

                def hexdigest(self):
                    return "0" * 64

            third = root / "third.bin"
            fourth = root / "fourth.bin"
            third.write_bytes(b"c" * 4096)
            fourth.write_bytes(b"d" * 4096)
            with patch.object(overlay, "hashlib", types.SimpleNamespace(sha256=lambda: SlowHash())):
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    values = list(executor.map(overlay._digest, (third, fourth)))
            self.assertEqual(len(values), 2)
            self.assertTrue(both_active.is_set(), "both distinct paths must enter hashing concurrently")
            self.assertEqual(state["max_active"], 2)

    def test_digest_owner_failure_releases_waiters_then_retry_and_stat_change(self):
        import concurrent.futures
        import threading
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "sample.bin"
            path.write_bytes(b"first-version")
            real_open = Path.open
            state = {"fail": True, "opens": 0}
            owner_started = threading.Event()
            release_fail = threading.Event()
            waiter_entered_result = threading.Event()
            lock = threading.Lock()

            def failing_open(self, *args, **kwargs):
                if Path(self).resolve() == path.resolve() and state["fail"]:
                    with lock:
                        state["opens"] += 1
                    owner_started.set()
                    release_fail.wait(2.0)
                    raise OSError("simulated read failure")
                return real_open(self, *args, **kwargs)

            with patch.object(Path, "open", failing_open):
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    owner = executor.submit(overlay._digest, path)
                    self.assertTrue(owner_started.wait(2.0))
                    inflight = [
                        future for key, future in list(overlay._DIGEST_INFLIGHT.items())
                        if key[0] == str(path.resolve())
                    ]
                    self.assertEqual(len(inflight), 1, "owner must expose one in-flight digest future")
                    original_result = inflight[0].result

                    def observed_result(*args, **kwargs):
                        waiter_entered_result.set()
                        return original_result(*args, **kwargs)

                    inflight[0].result = observed_result
                    waiter = executor.submit(overlay._digest, path)
                    self.assertTrue(waiter_entered_result.wait(2.0),
                                    "waiter must enter the shared Future.result")
                    self.assertFalse(waiter.done(), "waiter must remain blocked until the owner fails")
                    release_fail.set()
                    with self.assertRaises(OSError):
                        owner.result(timeout=2.0)
                    with self.assertRaises(OSError):
                        waiter.result(timeout=2.0)
                    self.assertEqual(state["opens"], 1)
                self.assertNotIn(True, [key[0] == str(path.resolve()) for key in overlay._DIGEST_INFLIGHT])

            state["fail"] = False
            expected = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(overlay._digest(path), expected)
            self.assertEqual(state["opens"], 1)

            path.write_bytes(b"second-version-longer")
            changed = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertNotEqual(changed, expected)
            self.assertEqual(overlay._digest(path), changed)


if __name__ == '__main__':
    unittest.main()
