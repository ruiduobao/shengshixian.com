"""Assemble a versioned online build from allowlisted assets and the open catalog."""

import argparse
import gzip
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_ASSETS = ('ui.css', 'map.css', 'app.js', 'basemap.js', 'catalog.js', 'editor-draft.js',
                 'feature-exchange.js', 'feature-panel.js', 'icons.js', 'map.js', 'remote-review.js', 'review.js')
FRONTEND_ASSET = re.compile(r'(?:[\w-]+/)*[\w-][\w.-]*\.(?:m?js|css|png|svg|jpg|webp|woff2)', re.ASCII)
DEMO = Path('assets/catalog/demo')
DEMO_SHARD = re.compile(r'shards/[0-9]{4}/[0-9]{6}\.geojson')
RELEASE_MANIFEST = '.preview-assets.json'
COMPRESSIBLE = {'.html', '.js', '.mjs', '.css', '.json', '.geojson'}


def compact_json(value):
    return (json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')


def read_source(source):
    original = ROOT / source
    if not original.is_file() or original.resolve() != original:
        raise ValueError(f'Unexpected public file {source}')
    return original.read_bytes()


def describe(body):
    return {'size': len(body), 'sha256': sha256(body).hexdigest()}


def write_asset(destination, name, body):
    target = destination / name
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_bytes(body)
    info = {'identity': describe(body)}
    if target.suffix in COMPRESSIBLE:
        compressed = gzip.compress(body, compresslevel=6, mtime=0)
        target.with_name(target.name + '.gz').write_bytes(compressed)
        info['gzip'] = describe(compressed)
    return info


def replace_site_home(html, value):
    url = urlsplit(value)
    if (url.scheme != 'https' or not url.hostname or url.username is not None
            or url.port == 0 or re.search(r'[\s\\\x00-\x1f\x7f]', value)):
        raise ValueError('CTAMAP_SITE_URL must be an HTTPS homepage URL')
    links = [match for match in re.finditer(r'<a\b[^>]*>', html, re.IGNORECASE)
             if re.search(r'''\sid\s*=\s*(['"])site-home\1''', match[0])]
    if len(links) != 1:
        raise ValueError('Expected one site-home link in index.html')
    link = links[0]
    target, count = re.subn(r'''(\shref\s*=\s*)(['"])[^'"]*\2''',
                            lambda match: f'{match[1]}"{escape(value, quote=True)}"', link[0])
    if count != 1:
        raise ValueError('Expected one href on the site-home link')
    return html[:link.start()] + target + html[link.end():]


def build(destination):
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise ValueError('Choose an empty output directory for this build')

    frontend = {}
    for name in PUBLIC_ASSETS:
        if (not FRONTEND_ASSET.fullmatch(name) or name.lower().startswith('catalog/')
                or Path(name).name.lower() == 'map-data.js'):
            raise ValueError(f'Unexpected public frontend asset {name}')
        frontend[name] = read_source(Path('assets') / name)
    version = sha256(compact_json({name: sha256(frontend[name]).hexdigest() for name in sorted(frontend)})).hexdigest()
    prefix = f'assets/v/{version}/'
    files = {prefix + name: body for name, body in frontend.items()}

    manifest = json.loads(read_source(DEMO / 'index.json'))
    if (manifest['mode'] != 'demo' or manifest.get('distribution') != 'public-open'
            or manifest.get('schemaVersion') != 1 or not manifest['years']):
        raise ValueError('An open-data catalog is required')
    for row in manifest['years']:
        for province in row['provinces']:
            ref = province['url']
            if not DEMO_SHARD.fullmatch(ref) or ref != f'shards/{row["year"]}/{province["code"]}.geojson':
                raise ValueError(f'Unexpected open-data shard reference: {ref}')
            body = read_source(DEMO / ref)
            shard = Path(ref)
            hashed = shard.with_name(f'{shard.stem}.{sha256(body).hexdigest()}{shard.suffix}')
            province['url'] = hashed.as_posix()
            files[(DEMO / hashed).as_posix()] = body
    files[(DEMO / 'index.json').as_posix()] = compact_json(manifest)

    html = read_source(Path('index.html')).decode('utf-8')
    old = 'name="ctamap-mode" content="local"'
    if html.count(old) != 1:
        raise ValueError('Missing explicit local mode marker')

    def version_html_asset(match):
        attribute, quote, name, suffix = match.groups()
        if name not in frontend:
            raise ValueError(f'HTML asset is absent from PUBLIC_ASSETS: {name}')
        return f'{attribute}{quote}./{prefix}{name}{suffix or ""}{quote}'

    if not re.search(r'''\bhref\s*=\s*(['"])(?:\./|/)?assets/map\.css\1''', html):
        html = html.replace('</head>', '  <link rel="stylesheet" href="./assets/map.css" />\n  </head>', 1)
    html = re.sub(r'''(\s(?:src|href)\s*=\s*)(['"])(?:\./|/)?assets/([^'"?#]+)([?#][^'"]*)?\2''',
                  version_html_asset, html)
    if site_url := os.environ.get('CTAMAP_SITE_URL'):
        html = replace_site_home(html, site_url)
    files['index.html'] = html.replace(old, 'name="ctamap-mode" content="online"').encode('utf-8')

    entries = {name: write_asset(destination, name, body) for name, body in sorted(files.items())}
    (destination / RELEASE_MANIFEST).write_bytes(compact_json({'version': version, 'files': entries}))
    print(f'Packaged {len(entries)} public files in {destination}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    build(parser.parse_args().destination.resolve())
