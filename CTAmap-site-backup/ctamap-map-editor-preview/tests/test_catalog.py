"""Verify the browser-facing public and restricted catalog contracts."""

from contextlib import closing
import gzip
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from queue import Queue
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import Request, urlopen
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from build_local_catalog import SYSTEM, pin_to_one_cpu
import build_public_preview as package
from serve_catalog import POOL, PREVIEW, PreviewHandler


def response(root, path, *, method='GET', headers=None):
    try:
        stream = urlopen(Request(root + path, method=method, headers=headers or {}), timeout=10)
    except HTTPError as error:
        stream = error
    with stream:
        return stream.code, stream.headers, stream.read()


LOCAL = '/assets/catalog/local/index.json'
PUBLIC = '/assets/catalog/demo/index.json'
FORMAL = SYSTEM / 'data' / 'ctamap.sqlite'


class QuietHandler(PreviewHandler):
    def log_message(self, *_):
        pass


class CatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(('127.0.0.1', 0), QuietHandler)
        cls.thread = Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.root = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def get_json(self, path, headers=None):
        with urlopen(Request(self.root + path, headers=headers or {}), timeout=10) as response:
            body = response.read()
            if response.headers.get('Content-Encoding') == 'gzip':
                body = gzip.decompress(body)
            return json.loads(body), response.headers

    def read_shard(self, path, year, province, gzip_response=False):
        headers = {'Accept-Encoding': 'gzip'} if gzip_response else None
        shard, response = self.get_json(urljoin(path, province['url']), headers)
        if gzip_response:
            self.assertEqual(response['Content-Encoding'], 'gzip')
        self.assertEqual(shard['type'], 'FeatureCollection')
        self.assertEqual(shard['bbox'], province['bbox'])
        self.assertEqual(len(shard['features']), province['count'])
        self.assertEqual(len({f['id'] for f in shard['features']}), province['count'])
        for feature in shard['features']:
            props = feature['properties']
            self.assertEqual(feature['id'], props['featureId'])
            self.assertEqual(props['year'], year)
            self.assertEqual(props['provinceCode'], province['code'])
            self.assertIn(feature['geometry']['type'], ('Polygon', 'MultiPolygon'))
            self.assertTrue(feature['geometry']['coordinates'])
            self.assertIsInstance(props['name'], str)
            self.assertEqual(props['level'], 'county')
        return shard['features']

    def test_public_shards_are_open_source_year_observations(self):
        index, _ = self.get_json(PUBLIC)
        self.assertEqual((index['schemaVersion'], index['mode'], index['distribution']), (1, 'demo', 'public-open'))
        self.assertEqual([entry['year'] for entry in index['years']], [2017, 2026])
        self.assertEqual(index['years'][1]['date'], '2026-11-27')
        all_features, all_entities = set(), set()
        for year in index['years']:
            self.assertEqual({p['code'] for p in year['provinces']}, {'110000', '310000'})
            self.assertIn('OpenStreetMap contributors', year['source']['attribution'])
            self.assertIn('odbl/1-0', year['source']['licenseUrl'])
            for province in year['provinces']:
                for feature in self.read_shard(PUBLIC, year['year'], province):
                    props = feature['properties']
                    self.assertEqual(UUID(props['featureId']).version, 5)
                    self.assertEqual(UUID(props['entityId']).version, 5)
                    self.assertNotIn(props['featureId'], all_features)
                    self.assertNotIn(props['entityId'], all_entities)
                    all_features.add(props['featureId'])
                    all_entities.add(props['entityId'])
                    self.assertEqual(props['identity']['status'], 'demo-observation')
                    self.assertFalse(props['identity']['crossYearLink'])

    def test_private_sqlite_files_and_unknown_paths_are_inaccessible(self):
        for path in ('/.catalog-local/catalog.sqlite', '/assets/catalog/local/catalog.sqlite',
                     '/assets/catalog/local/shards/2026/invalid.geojson',
                     '/assets/catalog/local/%2e%2e/%2e%2e/.catalog-local/catalog.sqlite'):
            with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                self.get_json(path)
            self.assertEqual(error.exception.code, 404)
        with self.assertRaises(HTTPError) as error:
            self.get_json(LOCAL, {'Sec-Fetch-Site': 'cross-site'})
        self.assertEqual(error.exception.code, 403)

    def test_etag_selects_the_requested_representation(self):
        status, identity, plain = response(self.root, PUBLIC, headers={'Accept-Encoding': 'gzip;q=0, *;q=1'})
        self.assertEqual(status, 200)
        self.assertIsNone(identity.get('Content-Encoding'))
        self.assertEqual(identity['Cache-Control'], 'no-cache')
        accepts_gzip = {'Accept-Encoding': 'gzip'}
        status, compressed, body = response(self.root, PUBLIC, headers=accepts_gzip)
        self.assertEqual(status, 200)
        self.assertEqual(compressed['Content-Encoding'], 'gzip')
        self.assertEqual(gzip.decompress(body), plain)
        self.assertNotEqual(compressed['ETag'], identity['ETag'])
        status, head, body = response(self.root, PUBLIC, method='HEAD', headers=accepts_gzip)
        self.assertEqual((status, head['Content-Length'], body), (200, compressed['Content-Length'], b''))
        validators = {**accepts_gzip, 'If-None-Match': f'"other", W/{compressed["ETag"]}'}
        status, cached, body = response(self.root, PUBLIC, headers=validators)
        self.assertEqual((status, cached['ETag'], cached['Vary'], body), (304, compressed['ETag'], 'Accept-Encoding', b''))
        self.assertEqual(response(self.root, PUBLIC, headers={'If-None-Match': compressed['ETag']})[0], 200)

    def test_private_validation_follows_atomic_replacement(self):
        with TemporaryDirectory(prefix='preview-test-', dir=PREVIEW.parent) as scratch:
            pool = Path(scratch) / 'catalog.sqlite'
            for value in (1, 2):
                staged = pool.with_suffix('.staged')
                with closing(sqlite3.connect(staged)) as db, db:
                    db.execute('CREATE TABLE manifest (body TEXT)')
                    db.execute('INSERT INTO manifest VALUES (?)', (json.dumps({'generation': value}),))
                staged.replace(pool)
                with patch('serve_catalog.POOL', pool):
                    request_headers = {} if value == 1 else {'If-None-Match': tag}
                    status, headers, body = response(self.root, LOCAL, headers=request_headers)
                    self.assertEqual((status, json.loads(body)), (200, {'generation': value}))
                    self.assertEqual(headers['Cache-Control'], 'private, no-cache')
                    tag = headers['ETag']
                    self.assertEqual(response(self.root, LOCAL, headers={'If-None-Match': tag})[0], 304)
                    self.assertEqual(response(self.root, LOCAL, headers={
                        'If-None-Match': tag, 'Sec-Fetch-Site': 'cross-site',
                    })[0], 403)

    @unittest.skipUnless(POOL.is_file(), 'build the restricted catalog first')
    def test_local_http_has_complete_years_and_real_cross_year_semantics(self):
        index, headers = self.get_json(LOCAL)
        self.assertEqual((index['mode'], index['distribution']), ('local', 'restricted-local'))
        self.assertEqual(headers['Cache-Control'], 'private, no-cache')
        self.assertEqual([row['year'] for row in index['years']], list(range(1990, 2027)))
        self.assertTrue(all(row['provinces'][0]['code'] == '110000' for row in index['years']))
        by_year = {row['year']: {p['code']: p for p in row['provinces']} for row in index['years']}
        self.assertNotIn('500000', by_year[1997])
        self.assertIn('500000', by_year[1998])
        self.assertIn('820000', by_year[1995])
        self.assertIn('000000', by_year[1990])
        old = self.read_shard(LOCAL, 1990, by_year[1990]['110000'], gzip_response=True)
        new = self.read_shard(LOCAL, 2026, by_year[2026]['110000'], gzip_response=True)
        haidian = [next(f['properties'] for f in year if f['properties']['code'] == '110108') for year in (old, new)]
        self.assertNotEqual(haidian[0]['featureId'], haidian[1]['featureId'])
        self.assertEqual(haidian[0]['entityId'], haidian[1]['entityId'])
        for props in haidian:
            self.assertEqual(props['name'], '海淀区')
            self.assertEqual(props['identity']['status'], 'registered')
            self.assertFalse(props['identity']['isCarrier'])
        with self.assertRaises(HTTPError) as error:
            self.get_json('/assets/catalog/local/shards/1997/500000.geojson')
        self.assertEqual(error.exception.code, 404)

    @unittest.skipUnless(POOL.is_file() and FORMAL.is_file(), 'formal and generated databases are required')
    def test_every_pooled_observation_matches_the_formal_identity_registry(self):
        index, _ = self.get_json(LOCAL)
        with closing(sqlite3.connect(POOL.as_uri() + '?mode=ro', uri=True)) as pooled:
            pooled.execute('ATTACH DATABASE ? AS formal', (FORMAL.as_uri() + '?mode=ro',))
            pooled.execute('PRAGMA query_only = ON')
            expected = pooled.execute("SELECT count(*) FROM formal.observation WHERE level = 'county'").fetchone()[0]
            published = sum(p['count'] for year in index['years'] for p in year['provinces'])
            self.assertEqual(published, expected)
            self.assertEqual(pooled.execute('SELECT count(*) FROM feature').fetchone()[0], expected)
            self.assertEqual(pooled.execute('PRAGMA foreign_key_check').fetchall(), [])
            mismatches = pooled.execute('''
                SELECT count(*) FROM feature AS local
                LEFT JOIN formal.observation AS base USING (feature_id)
                LEFT JOIN formal.feature_identity AS identity USING (feature_id)
                LEFT JOIN formal.identity_continuation AS continuation ON continuation.to_feature_id = local.feature_id
                WHERE base.feature_id IS NULL OR base.level <> 'county' OR local.year <> base.year
                   OR local.fid <> base.source_fid
                   OR json_extract(properties, '$.featureId') IS NOT base.feature_id
                   OR json_extract(properties, '$.entityId') IS NOT base.entity_id
                   OR json_extract(properties, '$.code') IS NOT identity.code
                   OR json_extract(properties, '$.name') IS NOT identity.name
                   OR json_extract(properties, '$.identity.parentCode') IS NOT identity.parent_code
                   OR json_extract(properties, '$.identity.parentFid') IS NOT identity.parent_fid
                   OR json_extract(properties, '$.identity.binding') IS NOT identity.identity_binding
                   OR json_extract(properties, '$.identity.isCarrier') IS NOT identity.is_carrier
                   OR json_extract(properties, '$.identity.evidenceStatus') IS NOT continuation.evidence_status
            ''').fetchone()[0]
            self.assertEqual(mismatches, 0)
            geometry_count = pooled.execute('SELECT count(*) FROM geometry').fetchone()[0]
            self.assertLess(geometry_count, expected)


class MockWorker(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = ({'reviewMode': 'local-bearer'} if self.path == '/api/config'
                   else {'url': self.path, 'authorization': self.headers.get('Authorization')})
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode('utf-8'))

    def log_message(self, *_):
        pass


@unittest.skipUnless(shutil.which('node'), 'Node is required to exercise the preview gateway')
class OnlinePreviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = TemporaryDirectory(prefix='preview-test-', dir=PREVIEW.parent)
        cls.addClassCleanup(scratch.cleanup)
        work = Path(scratch.name)
        source = work / 'source'
        cls.old_release = work / 'open-old'
        cls.release = work / 'open-current'
        shutil.copytree(PREVIEW / package.DEMO, source / package.DEMO)
        shutil.copyfile(PREVIEW / 'index.html', source / 'index.html')
        for name in package.PUBLIC_ASSETS:
            target = source / 'assets' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PREVIEW / 'assets' / name, target)
        for name in ('assets/map-data.js', 'assets/unlisted.js', 'assets/catalog/demo/unlisted.md'):
            (source / name).write_text('excluded fixture', encoding='utf-8')
        manifest = json.loads((source / package.DEMO / 'index.json').read_bytes())
        test_shard = source / package.DEMO / manifest['years'][0]['provinces'][0]['url']
        with patch.object(package, 'ROOT', source), patch.dict(os.environ, {'CTAMAP_SITE_URL': ''}):
            package.build(cls.old_release)
            with (source / 'assets/app.js').open('ab') as app:
                app.write(b'\n// Current release\n')
            with test_shard.open('ab') as shard_body:
                shard_body.write(b'\n')
            package.build(cls.release)
        # Files physically present in the public root still require a build manifest entry.
        (cls.release / 'assets/catalog/demo/unlisted.md').write_text('excluded fixture', encoding='utf-8')
        upstream = HTTPServer(('127.0.0.1', 0), MockWorker)
        thread = Thread(target=upstream.serve_forever)
        cls.addClassCleanup(upstream.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(upstream.shutdown)
        thread.start()
        node = subprocess.Popen(
            ['node', str(PREVIEW / 'scripts/serve-online-preview.mjs'), str(cls.release)],
            env={**os.environ, 'PUBLIC_PORT': '0', 'REVIEW_PORT': '0',
                 'WORKER_URL': f'http://127.0.0.1:{upstream.server_port}'},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8',
        )
        output = Queue()

        def read_output():
            for line in node.stdout:
                output.put(line)

        reader = Thread(target=read_output, daemon=True)
        reader.start()

        def stop_node():
            if node.poll() is None:
                node.terminate()
            node.wait(timeout=10)
            reader.join(timeout=10)
            node.stdout.close()

        cls.addClassCleanup(stop_node)
        listeners = {}
        for _ in range(2):
            line = output.get(timeout=10)
            match = re.fullmatch(r'Serving (public preview|local review) on loopback port (\d+)\s*', line)
            if not match:
                raise RuntimeError(line)
            listeners[match[1]] = f'http://127.0.0.1:{match[2]}'
        cls.root = listeners['public preview']
        cls.reviewer = listeners['local review']

    def test_immutable_urls_survive_a_release_switch(self):
        status, headers, html = response(self.root, '/')
        self.assertEqual((status, headers['Cache-Control']), (200, 'no-cache'))
        old_html = (self.old_release / 'index.html').read_bytes()
        old_app, current_app = (re.search(rb'(?:src)="\.(/assets/v/[^\"]+/app\.js)"', body)[1].decode()
                                for body in (old_html, html))
        self.assertNotEqual(old_app, current_app)
        for index in (old_app, current_app):
            for name in ('app.js', 'editor-draft.js', 'map.js', 'map.css'):
                url = urljoin(index, './' + name)
                status, headers, body = response(self.root, url, headers={'Accept-Encoding': 'gzip'})
                self.assertEqual((status, headers['Content-Encoding']), (200, 'gzip'))
                self.assertIn('immutable', headers['Cache-Control'])
                self.assertEqual(headers['ETag'], f'"{sha256(body).hexdigest()}"')
        self.assertEqual(html.count(b'/map.css"'), 1)
        status, headers, manifest = response(self.root, PUBLIC, headers={'Accept-Encoding': 'gzip'})
        self.assertEqual((status, headers['Cache-Control'], headers['Content-Encoding']), (200, 'no-cache', 'gzip'))
        old_manifest = (self.old_release / package.DEMO / 'index.json').read_bytes()
        old_shard, current_shard = (json.loads(body)['years'][0]['provinces'][0]['url']
                                    for body in (old_manifest, gzip.decompress(manifest)))
        self.assertNotEqual(old_shard, current_shard)
        for ref in (old_shard, current_shard):
            status, headers, body = response(self.root, urljoin(PUBLIC, ref))
            self.assertEqual(status, 200)
            self.assertEqual(headers['Content-Type'], 'application/geo+json; charset=utf-8')
            self.assertIn('immutable', headers['Cache-Control'])
            self.assertTrue(ref.endswith(f'.{sha256(body).hexdigest()}.geojson'))

    def test_unversioned_links_redirect_only_to_registered_current_assets(self):
        _, _, manifest = response(self.root, PUBLIC)
        first = json.loads(manifest)['years'][0]['provinces'][0]['url']
        version = json.loads((self.release / package.RELEASE_MANIFEST).read_bytes())['version']
        legacy_shard = '/assets/catalog/demo/shards/2017/110000.geojson'
        redirects = {
            '/assets/app.js': f'/assets/v/{version}/app.js',
            '/assets/map.css': f'/assets/v/{version}/map.css',
            legacy_shard: urljoin(PUBLIC, first),
        }
        connection = HTTPConnection(self.root.removeprefix('http://'), timeout=10)
        try:
            for old, target in redirects.items():
                connection.request('GET', old)
                result = connection.getresponse()
                self.assertEqual((result.status, result.getheader('Location'), result.getheader('Cache-Control')),
                                 (302, target, 'no-cache'))
                self.assertEqual(result.read(), b'')
                status, _, body = response(self.root, old)
                self.assertEqual((status, body), (200, (self.release / target.lstrip('/')).read_bytes()))
        finally:
            connection.close()
        self.assertEqual(response(self.root, '/assets/catalog/demo/shards/2017/999999.geojson')[0], 404)

    def test_etag_head_and_encoding_negotiation(self):
        accepted = {'Accept-Encoding': 'gzip, identity;q=0'}
        status, compressed, body = response(self.root, '/', headers=accepted)
        self.assertEqual((status, compressed['Content-Encoding']), (200, 'gzip'))
        self.assertEqual(gzip.decompress(body), (self.release / 'index.html').read_bytes())
        status, head, body = response(self.root, '/', method='HEAD', headers=accepted)
        self.assertEqual((status, head['ETag'], head['Content-Length'], body),
                         (200, compressed['ETag'], compressed['Content-Length'], b''))
        status, unchanged, body = response(self.root, '/', headers={
            **accepted, 'If-None-Match': f'"unused", W/{compressed["ETag"]}',
        })
        self.assertEqual((status, unchanged['ETag'], unchanged['Vary'], body),
                         (304, compressed['ETag'], 'Accept-Encoding', b''))
        status, identity, _ = response(self.root, '/', headers={
            'If-None-Match': compressed['ETag'], 'Accept-Encoding': 'gzip;q=0, *;q=1',
        })
        self.assertEqual(status, 200)
        self.assertNotEqual(identity['ETag'], compressed['ETag'])
        self.assertIsNone(identity.get('Content-Encoding'))
        self.assertEqual(response(self.root, '/', headers={'Accept-Encoding': 'gzip;q=0, identity;q=0'})[0], 406)

    def test_whitelist_and_api_isolation(self):
        for name in ('/.preview-assets.json', '/index.html.gz', '/assets/map-data.js', '/assets/unlisted.js',
                     '/assets/catalog/demo/unlisted.md', '/assets/catalog/local/index.json',
                     '/.catalog-local/catalog.sqlite', '/assets/%2e%2e/index.html'):
            with self.subTest(name=name):
                self.assertEqual(response(self.root, name)[0], 404)
        route = '/api/years/2017/changes?provinceCode=110000&limit=1'
        headers = {'Authorization': 'Bearer fixture', 'If-None-Match': '*'}
        status, api_headers, body = response(self.root, route, headers=headers)
        self.assertEqual((status, api_headers['Cache-Control']), (200, 'no-store'))
        self.assertEqual(json.loads(body), {'url': route, 'authorization': 'Bearer fixture'})
        self.assertEqual(response(self.root, route, method='POST')[0], 405)
        self.assertEqual(response(self.root, '/api/proposals/example/accept', method='POST')[0], 403)
        for root, mode in ((self.root, 'disabled'), (self.reviewer, 'local-bearer')):
            status, config_headers, body = response(root, '/api/config')
            self.assertEqual((status, config_headers['Cache-Control'], json.loads(body)['reviewMode']),
                             (200, 'no-store', mode))

    def test_author_operations_reach_the_worker_through_the_public_listener(self):
        summary = '/api/proposals/example/summary'
        status, headers, body = response(self.root, summary, headers={'Authorization': 'Bearer fixture'})
        self.assertEqual((status, headers['Cache-Control']), (200, 'no-store'))
        self.assertEqual(json.loads(body), {'url': summary, 'authorization': 'Bearer fixture'})
        for action in ('void', 'withdraw'):
            # These author actions use the same origin and JSON checks as proposal updates.
            path = f'/api/proposals/example/{action}'
            self.assertEqual(response(self.root, path, method='POST')[0], 415)

    def test_home_override_is_an_escaped_https_url(self):
        html = '<a id="site-home" href="https://www.shengshixian.com/">首页</a>'
        self.assertIn('https://preview.example/?a=1&amp;b=&quot;x&quot;',
                      package.replace_site_home(html, 'https://preview.example/?a=1&b="x"'))
        for invalid in ('http://preview.example/', 'https://user@preview.example/', '//preview.example/'):
            with self.assertRaises(ValueError):
                package.replace_site_home(html, invalid)


if __name__ == '__main__':
    pin_to_one_cpu()
    unittest.main(verbosity=2)
