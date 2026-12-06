"""Serve the preview and its restricted annual catalog on local loopback."""

import argparse
from contextlib import closing
from functools import lru_cache
import gzip
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import socket
import sqlite3
import sys
from urllib.parse import urlsplit


# The documented launcher uses Python isolated mode, which omits the script directory.
if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_local_catalog import V2_POOL, YEARS, compact, pin_to_one_cpu
from build_public_preview import COMPRESSIBLE, PUBLIC_ASSETS

PREVIEW = Path(__file__).resolve().parents[1]
POOL = PREVIEW / '.catalog-local' / 'catalog.sqlite'
LOCAL_BASE = '/assets/catalog/local/'
LOCAL_SHARD = re.compile(r'/assets/catalog/local/shards/([0-9]{4})/(?:(province|prefecture|county)/)?([0-9]{6})\.geojson')
DEMO_SHARD = re.compile(r'/assets/catalog/demo/shards/[0-9]{4}/[0-9]{6}\.geojson')
LEGACY = '/assets/map-data.js'
ASSETS = frozenset('/assets/' + name for name in PUBLIC_ASSETS)


def proxy_properties(year, fid, body):
    props = json.loads(body)
    proxy_id = f'{year}:{fid}'
    props.update(featureId=proxy_id, sourceFeatureId=fid, sourceEntityId=props.pop('entityId'),
                 year=year, inherited=True, identity={
                     'status': 'proxy', 'isCarrier': props['identity']['isCarrier'],
                 })
    return proxy_id, compact(props)


def local_shard(db, year, province, level=None):
    source_year = max(year, YEARS.start) if level else year
    inherited = source_year != year
    condition = 'year = ? AND province = ?'
    params = (source_year, province)
    metadata = {'type': 'FeatureCollection'}
    if level:
        condition += ' AND level = ?'
        params += (level,)
        metadata.update(year=year, sourceYear=source_year, inherited=inherited,
                        level=level, provinceCode=province)
    shard = db.execute(f'SELECT bbox FROM shard WHERE {condition}', params).fetchone()
    if shard is None:
        return None
    features = db.execute(f'''
        SELECT feature_id, properties, body
        FROM feature JOIN geometry USING (geometry_id)
        WHERE {condition} ORDER BY fid
    ''', params)
    metadata['bbox'] = json.loads(shard[0])
    parts = [compact(metadata)[:-1] + ',"features":[']
    for fid, props, geometry in features:
        if inherited:
            fid, props = proxy_properties(year, fid, props)
        parts.append(f'{{"type":"Feature","id":{json.dumps(fid)},"properties":{props},"geometry":{geometry}}}')
    return parts[0] + ','.join(parts[1:]) + ']}'


def revision(file):
    info = file.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=24)
def local_body(pool, _revision, year, province, level=None):
    # build_local_catalog publishes the read-only pool by atomically replacing this file.
    with closing(sqlite3.connect(pool.as_uri() + '?mode=ro', uri=True)) as db:
        body = (local_shard(db, year, province, level) if year is not None
                else db.execute('SELECT body FROM manifest').fetchone()[0])
    return None if body is None else representations(body.encode('utf-8'), True)


@lru_cache(maxsize=24)
def file_body(file, _revision):
    return representations(file.read_bytes(), file.suffix in COMPRESSIBLE)


def representations(body, compressible):
    variants = {'identity': (body, f'"{sha256(body).hexdigest()}"')}
    if compressible:
        compressed = gzip.compress(body, compresslevel=4, mtime=0)
        variants['gzip'] = compressed, f'"{sha256(compressed).hexdigest()}"'
    return variants


def select_encoding(value, has_gzip):
    qualities = {}
    for entry in (value or '').lower().split(','):
        coding, *params = entry.split(';')
        declared = next((param for param in params if re.match(r'\s*q\s*=', param)), None)
        try:
            quality = 1 if declared is None else float(declared.partition('=')[2])
        except ValueError:
            quality = 0
        qualities[coding.strip()] = quality if 0 <= quality <= 1 else 0
    gzip_quality = qualities.get('gzip', qualities.get('*', 0)) if has_gzip else 0
    identity = qualities.get('identity', 0 if qualities.get('*') == 0 else 1)
    if gzip_quality > 0 and (gzip_quality >= identity or 'identity' not in qualities):
        return 'gzip'
    return 'identity' if identity > 0 else None


class PreviewHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        host = self.headers.get('Host', '').lower()
        port = self.server.server_port
        if host not in ('localhost', '127.0.0.1', f'localhost:{port}', f'127.0.0.1:{port}'):
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        private = path.startswith(LOCAL_BASE) or path == LEGACY
        if private and self.headers.get('Sec-Fetch-Site') == 'cross-site':
            self.send_error(403)
        elif path.startswith(LOCAL_BASE):
            self.serve_local(path)
        elif (path in ('/', '/index.html', '/assets/catalog/demo/index.json', LEGACY)
              or DEMO_SHARD.fullmatch(path) or path in ASSETS):
            self.serve_file('/index.html' if path == '/' else path, private=private)
        else:
            self.send_error(404)

    def serve_local(self, path):
        match = LOCAL_SHARD.fullmatch(path)
        if path != LOCAL_BASE + 'index.json' and match is None:
            self.send_error(404)
            return
        pool = getattr(self.server, 'catalog_pool', POOL)
        versioned = pool == V2_POOL
        if match:
            year = int(match[1])
            level = (match[2] or 'county') if versioned else None
            if (versioned and not 1949 <= year < YEARS.stop) or (not versioned and match[2]):
                self.send_error(404)
                return
        if not pool.is_file() or pool.resolve() != pool:
            self.send_error(503, 'Run scripts/build_local_catalog.py first')
            return
        try:
            generation = revision(pool)
            if match:
                variants = local_body(pool, generation, year, match[3], level)
                content_type = 'application/geo+json; charset=utf-8'
            else:
                variants = local_body(pool, generation, None, None)
                content_type = 'application/json; charset=utf-8'
            if generation != revision(pool):
                self.send_error(503, 'Catalog was updated during the request')
                return
        except (OSError, sqlite3.Error):
            self.send_error(503, 'Restricted catalog is temporarily unavailable')
            return
        if variants is None:
            self.send_error(404)
            return
        self.send_body(variants, content_type, private=True)

    def serve_file(self, path, *, private):
        file = PREVIEW / path.lstrip('/')
        if not file.is_file() or file.resolve() != file:
            self.send_error(404)
            return
        mime = 'application/geo+json' if file.suffix == '.geojson' else mimetypes.guess_type(file.name)[0]
        if mime is None:
            self.send_error(404)
            return
        try:
            generation = revision(file)
            variants = file_body(file, generation)
            if generation != revision(file):
                self.send_error(503, 'Asset was updated during the request')
                return
        except OSError:
            self.send_error(404)
            return
        self.send_body(variants, mime, private=private)

    def send_body(self, variants, content_type, *, private):
        encoding = select_encoding(self.headers.get('Accept-Encoding'), 'gzip' in variants)
        if encoding is None:
            self.send_error(406)
            return
        body, etag = variants[encoding]
        tags = (tag.strip() for tag in ','.join(self.headers.get_all('If-None-Match', [])).split(','))
        unchanged = any(tag == '*' or tag.removeprefix('W/') == etag for tag in tags)
        self.send_response(304 if unchanged else 200)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'private, no-cache' if private else 'no-cache')
        self.send_header('Vary', 'Accept-Encoding, Sec-Fetch-Site' if private else 'Accept-Encoding')
        self.send_header('ETag', etag)
        if private:
            self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        if not unchanged:
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            if encoding == 'gzip':
                self.send_header('Content-Encoding', 'gzip')
        self.end_headers()
        if not unchanged and self.command != 'HEAD':
            self.wfile.write(body)


class CatalogServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != 'win32'

    def server_bind(self):
        if sys.platform == 'win32':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--catalog-version', choices=('1', '2'), default='2')
    args = parser.parse_args()
    pin_to_one_cpu()
    with CatalogServer(('127.0.0.1', args.port), PreviewHandler) as server:
        server.catalog_pool = V2_POOL if args.catalog_version == '2' else POOL
        print(f'Local catalog preview: http://127.0.0.1:{server.server_port}/?catalog=local', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
