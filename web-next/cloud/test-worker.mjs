import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash, randomBytes } from 'node:crypto';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import worker from './worker.mjs';
import routeMap from '../compat/legacy-route-map.json' with { type: 'json' };

const BASE = 'https://example.test';
const encoder = new TextEncoder();

class FakeR2 {
  constructor(entries = {}) {
    this.entries = new Map();
    this.calls = [];
    for (const [key, value] of Object.entries(entries)) this.put(key, value);
  }

  put(key, value) {
    const bytes = value instanceof Uint8Array
      ? value
      : encoder.encode(typeof value === 'string' ? value : JSON.stringify(value));
    this.entries.set(key, bytes);
  }

  remove(key) {
    this.entries.delete(key);
  }

  reset() {
    this.calls = [];
  }

  async get(key) {
    this.calls.push(key);
    const bytes = this.entries.get(key);
    if (bytes === undefined) return null;
    return {
      size: bytes.length,
      body: new Blob([bytes]).stream(),
      async text() {
        return new TextDecoder().decode(bytes);
      },
      async json() {
        return JSON.parse(new TextDecoder().decode(bytes));
      },
      async arrayBuffer() {
        return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
      },
    };
  }
}

class FakeAssets {
  constructor(files = {}) {
    this.files = new Map(Object.entries(files));
    this.calls = [];
  }

  reset() {
    this.calls = [];
  }

  async fetch(request) {
    const url = new URL(request.url);
    const path = decodeURIComponent(url.pathname);
    this.calls.push({ method: request.method, path });
    // Simulate Cloudflare Pages pretty URLs: /index.html and /dir/index.html
    // are redirected 308 to the directory URL, and directory URLs serve their
    // index.html asset. This is what makes fetching /index.html from a worker
    // unsuitable for SPA routes such as /atlas/.
    if (path.endsWith('/index.html')) {
      const target = path.slice(0, -'index.html'.length) || '/';
      return new Response(null, { status: 308, headers: { Location: target + url.search } });
    }
    if (!path.endsWith('/') && this.files.has(`${path}/index.html`)) {
      return new Response(null, { status: 308, headers: { Location: `${path}/${url.search}` } });
    }
    let key = path;
    if (key.endsWith('/')) key += 'index.html';
    const body = this.files.get(key);
    if (body === undefined) {
      return new Response('missing', { status: 404, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
    }
    let type = 'text/html; charset=utf-8';
    if (path.endsWith('.js')) type = 'text/javascript; charset=utf-8';
    else if (path.endsWith('.svg')) type = 'image/svg+xml';
    else if (path.endsWith('.png')) type = 'image/png';
    else if (path.endsWith('.xml')) type = 'application/xml; charset=utf-8';
    else if (path.endsWith('.json')) type = 'application/json; charset=utf-8';
    return new Response(request.method === 'HEAD' ? null : body, {
      status: 200,
      headers: { 'Content-Type': type },
    });
  }
}

function feature(featureId, code, name, level, provinceCode, provinceName, kind = 'test') {
  return {
    type: 'Feature',
    properties: {
      featureId, code, name, level, provinceCode, provinceName, year: 2026, kind,
    },
    geometry: {
      type: 'Polygon',
      coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]],
    },
  };
}

const GPKG_2026 = encoder.encode('SQLite format 3\0fake-public-simplified-gpkg-2026');
const GPKG_SHA = createHash('sha256').update(GPKG_2026).digest('hex');

function buildData() {
  const provinceAll = [
    feature('p-110000', '110000', '北京市', 'province', '110000', '北京市', '直辖市'),
    feature('p-120000', '120000', '天津市', 'province', '120000', '天津市', '直辖市'),
  ];
  const prefecture110000 = [
    feature('d-110100', '110100', '北京市', 'prefecture', '110000', '北京市', '地级市'),
  ];
  const county110000 = [
    feature('c-110101', '110101', '东城区', 'county', '110000', '北京市', '市辖区'),
  ];
  const county650000 = [
    feature('c-empty-1980', '', '云林县', 'county', '650000', '新疆维吾尔自治区', ''),
  ];
  const searchResults = [
    ...provinceAll.map((f) => f.properties),
    ...prefecture110000.map((f) => f.properties),
    ...county110000.map((f) => f.properties),
    ...county650000.map((f) => f.properties),
    {
      featureId: 's-name-exact', code: '220000', name: '110101', level: 'province',
      provinceCode: '220000', provinceName: '吉林省', year: 2026, kind: '省',
    },
    {
      featureId: 's-substr', code: '330000', name: '110101新城', level: 'province',
      provinceCode: '330000', provinceName: '浙江省', year: 2026, kind: '省',
    },
  ];
  for (let i = 0; i < 60; i += 1) {
    searchResults.push({
      featureId: `limit-${String(i).padStart(2, '0')}`,
      code: String(500000 + i),
      name: `回龙观${String(i).padStart(2, '0')}`,
      level: 'county',
      provinceCode: '110000',
      provinceName: '北京市',
      year: 2026,
      kind: 'test',
    });
  }
  const catalog = {
    year: 2026,
    sourceYear: 2026,
    inherited: false,
    revision: 'neilingding-island',
    levels: {
      province: [{ code: '110000', name: '北京市', count: 1, bbox: [115, 39, 117, 41] }],
      prefecture: [{ code: '110000', name: '北京市', count: 1, bbox: [115, 39, 117, 41] }],
      county: [
        { code: '110000', name: '北京市', count: 1, bbox: [115, 39, 117, 41] },
        { code: '650000', name: '新疆维吾尔自治区', count: 1, bbox: [73, 35, 96, 49] },
      ],
    },
  };
  return {
    'manifest.json': {
      schemaVersion: 1,
      years: [2026, 2025],
      fileCount: 1,
      totalBytes: 1,
      files: [],
    },
    'packages/2026/catalog.json': catalog,
    'packages/2026/search.json': { results: searchResults },
    'packages/2026/features/province/all.json': { type: 'FeatureCollection', features: provinceAll },
    'packages/2026/features/prefecture/110000.json': { type: 'FeatureCollection', features: prefecture110000 },
    'packages/2026/features/county/110000.json': { type: 'FeatureCollection', features: county110000 },
    'packages/2026/features/county/650000.json': { type: 'FeatureCollection', features: county650000 },
    'downloads/index.json': {
      files: [{
        year: 2026,
        bytes: GPKG_2026.length,
        version: 'public-simplified',
        url: '/api/download?year=2026',
        sha256: GPKG_SHA,
        revision: 'neilingding-island',
      }],
    },
    'annual-formats/sizes.json': { 2026: { kml: 111, shp: 222, geojson: 333 } },
    'downloads/T2026.gpkg': GPKG_2026,
    // Decoys: not in downloads/index.json; must never be served.
    'downloads/T2025.gpkg': encoder.encode('private research gpkg 2025'),
    'T2026.gpkg': encoder.encode('private research gpkg 2026'),
    'research/2026/T2026.gpkg': encoder.encode('private research library'),
  };
}

const assetFiles = {
  '/index.html': '<!doctype html><html><body><div id="app">CTAmap</div></body></html>',
  '/favicon.svg': '<svg/>',
  '/sitemap-years.xml': '<urlset/>',
  '/years/index.html': '<!doctype html><title>年度索引</title>',
  '/years/2026/index.html': '<!doctype html><title>2026 年</title>',
  '/years/2026/data.json': '{"ok":true}',
  '/assets/app.js': 'console.log(1);',
  '/changes/index.json': '{"changes":[],"years":[1980,2026]}',
  '/changes/diffs/1950.json': '{"year":1950,"changes":[]}',
  '/changes/diffs/2026.json': '{"year":2026,"changes":[]}',
  '/changes/diffs/1949.json': '{"year":1949,"changes":[]}',
  '/relations/index.json': '{"schema":"ctamap.public-parent-relation-index.v2","years":{}}',
  '/relations/by-year/2026/110000.json': '{"schema":"ctamap.public-parent-relation.compact.v1"}',
  [['', 'home', 'readme.txt'].join('/')]: 'home',
  '/crowd/index.html': '<!doctype html><title>众包工作台</title>',
  '/pages/d35ae5/index.html': '<!doctype html><title>数据下载</title>',
  '/en/pages/d35ae5/index.html': '<!doctype html><title>Data Download</title>',
  '/blog/index.html': '<!doctype html><title>博客</title>',
  '/img/logo.png': 'PNGDATA',
  '/img/years/1949/fig-1949-partition-timeline.png': 'PNGDATA-YEAR',
};

function makeEnv() {
  const data = new FakeR2(buildData());
  const assets = new FakeAssets(assetFiles);
  return { env: { DATA: data, ASSETS: assets }, data, assets };
}

function request(path, options = {}) {
  const url = new URL(path, BASE);
  return new Request(url.toString(), {
    method: options.method || 'GET',
    headers: options.headers,
    body: options.body,
  });
}

async function call(env, path, options = {}) {
  return worker.fetch(request(path, options), env, {});
}

async function json(response) {
  return response.json();
}

function assertNoCors(response) {
  assert.equal(response.headers.get('access-control-allow-origin'), null);
}

// Anonymous public read routes now advertise a wildcard CORS surface (so
// browser/agent callers can read them) plus a short shared-cache lifetime and
// a strong ETag. Credentialed/private routes keep the no-store, no-CORS policy.
function assertPublicRead(response) {
  assert.equal(response.headers.get('access-control-allow-origin'), '*');
  assert.notEqual(response.headers.get('access-control-allow-credentials'), 'true');
  assert.match(response.headers.get('cache-control'), /^public, max-age=/);
  assert.match(response.headers.get('content-type'), /^application\/json/);
}

test('years/catalog/features/search follow the local public API contract', async () => {
  const { env } = makeEnv();

  let res = await call(env, '/api/years');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { years: [2025, 2026] });
  assertPublicRead(res);
  assert.match(res.headers.get('cache-control'), /max-age=60/);
  assert.ok(res.headers.get('etag'), 'public JSON must carry an ETag');
  assert.match(res.headers.get('content-type'), /^application\/json/);

  res = await call(env, '/api/catalog?year=2026');
  assert.equal(res.status, 200);
  const catalogText = await res.text();
  assert.equal(catalogText.includes('neilingding-island'), false);
  const catalog = JSON.parse(catalogText);
  assert.equal(catalog.year, 2026);
  assert.equal(catalog.sourceYear, 2026);
  assert.equal(catalog.inherited, false);
  assert.equal(Object.prototype.hasOwnProperty.call(catalog, 'revision'), false);
  assert.deepEqual(Object.keys(catalog.levels), ['province', 'prefecture', 'county']);
  assertPublicRead(res);

  res = await call(env, '/api/catalog?year=2025');
  assert.equal(res.status, 404);
  assert.deepEqual(await json(res), { error: '未找到该年份的目录' });

  for (const bad of ['/api/catalog', '/api/catalog?year=1948', '/api/catalog?year=2027',
    '/api/catalog?year=abcd', '/api/catalog?year=2026&year=2025']) {
    res = await call(env, bad);
    assert.equal(res.status, 400, bad);
    assert.equal((await json(res)).error, 'year 必须是 1949 至 2026 的四位年份');
  }

  // Search metadata stays on the thin public index; geometry is never served here.
  res = await call(env, '/api/search?year=2026&q=' + encodeURIComponent('云林'));
  assert.equal(res.status, 200);
  const emptyCode = (await json(res)).results;
  assert.equal(emptyCode.length, 1);
  assert.equal(emptyCode[0].code, '');
  assert.equal(emptyCode[0].name, '云林县');

  // Search ranking: exact code, then exact name, then substring; stable binary ties.
  res = await call(env, '/api/search?year=2026&q=110101');
  assert.equal(res.status, 200);
  const ranked = (await json(res)).results;
  assert.deepEqual(ranked.map((item) => item.featureId), ['c-110101', 's-name-exact', 's-substr']);
  for (const item of ranked) {
    assert.deepEqual(Object.keys(item), [
      'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
    ]);
  }

  res = await call(env, '/api/search?year=2026&q=' + encodeURIComponent(' 北京市 '));
  assert.equal(res.status, 200);
  const beijing = (await json(res)).results;
  assert.equal(beijing.length, 2);
  assert.ok(beijing.every((item) => item.name === '北京市'));
  assert.deepEqual(beijing.map((item) => item.level), ['prefecture', 'province']);

  res = await call(env, '/api/search?year=2026&q=' + encodeURIComponent('回龙观'));
  assert.equal(res.status, 200);
  const limited = (await json(res)).results;
  assert.equal(limited.length, 50);
  assert.equal(limited[0].name, '回龙观00');
  assert.equal(limited[49].name, '回龙观49');

  for (const q of ['%', "' OR 1=1 --", '_']) {
    res = await call(env, '/api/search?year=2026&q=' + encodeURIComponent(q));
    assert.equal(res.status, 200, q);
    assert.deepEqual((await json(res)).results, []);
  }

  for (const bad of ['/api/search?year=2026', '/api/search?year=2026&q=',
    '/api/search?year=2026&q=%20%20', `/api/search?year=2026&q=${'x'.repeat(65)}`,
    '/api/search?year=2026&q=a%0Ab', '/api/search?year=2026&q=a&q=b']) {
    res = await call(env, bad);
    assert.equal(res.status, 400, bad);
    assert.equal(typeof (await json(res)).error, 'string');
  }
  res = await call(env, '/api/search?year=2025&q=%E5%8C%97%E4%BA%AC');
  assert.equal(res.status, 404);

  res = await call(env, '/api/catalog?year=2026', { method: 'POST' });
  assert.equal(res.status, 405);
  assert.equal(res.headers.get('allow'), 'GET');
  assert.equal((await json(res)).error, '仅支持 GET 请求');
  res = await call(env, '/api/years', { method: 'POST' });
  assert.equal(res.status, 405);

  res = await call(env, '/api/unknown');
  assert.equal(res.status, 404);
  assert.deepEqual(await json(res), { error: '接口不存在' });
});

test('new site routes use env.ASSETS, legacy aliases preserve query, unknown paths 404', async () => {
  const { env, assets } = makeEnv();

  let res = await call(env, '/');
  assert.equal(res.status, 200);
  assert.match(await res.text(), /id="app"/);
  assert.equal(res.headers.get('x-ctamap-site'), 'next');

  for (const path of ['/atlas', '/atlas/', '/download/', '/edit/', '/review/', '/guide', '/compare?year=2026', '/changes', '/changes/']) {
    res = await call(env, path);
    assert.equal(res.status, 200, path);
    assert.match(await res.text(), /id="app"/, path);
    assert.equal(res.headers.get('x-ctamap-site'), 'next', path);
  }

  res = await call(env, '/atlas/index.html?x=1');
  assert.equal(res.status, 308);
  assert.equal(res.headers.get('location'), '/atlas/?x=1');
  res = await call(env, '/changes/index.html?x=1');
  assert.equal(res.status, 308);
  assert.equal(res.headers.get('location'), '/changes/?x=1');
  res = await call(env, '/changes/index.json');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { changes: [], years: [1980, 2026] });
  assert.match(res.headers.get('content-type'), /^application\/json/);
  assert.equal(res.headers.get('location'), null);
  res = await call(env, '/changes/diffs/1950.json');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { year: 1950, changes: [] });
  assert.equal(res.headers.get('x-ctamap-site'), 'next');
  res = await call(env, '/changes/diffs/2026.json');
  assert.equal(res.status, 200);
  res = await call(env, '/changes/diffs/2026.json', { method: 'HEAD' });
  assert.equal(res.status, 200);
  for (const path of ['/changes/diffs/1949.json', '/changes/diffs/2027.json',
    '/changes/diffs/1980.json', '/changes/diffs/foo.json', '/changes/diffs/1950.JSON',
    '/changes/unknown', '/changes/index.json/']) {
    res = await call(env, path);
    assert.equal(res.status, 404, path);
  }
  assets.reset();
  res = await call(env, '/changes/diffs/1949.json');
  assert.equal(res.status, 404);
  assert.equal(assets.calls.length, 0);
  res = await call(env, '/index.html?x=1');
  assert.equal(res.status, 308);
  assert.equal(res.headers.get('location'), '/?x=1');

  res = await call(env, '/years');
  assert.equal(res.status, 200);
  assert.match(await res.text(), /年度索引/);
  res = await call(env, '/years/2026?a=1');
  assert.equal(res.status, 308);
  assert.equal(res.headers.get('location'), '/years/2026/?a=1');
  res = await call(env, '/years/2026/');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('x-ctamap-year'), '2026');
  res = await call(env, '/years/2026/index.html?q=1');
  assert.equal(res.status, 308);
  assert.equal(res.headers.get('location'), '/years/2026/?q=1');
  res = await call(env, '/years/2026/data.json');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { ok: true });
  res = await call(env, '/years/9999/');
  assert.equal(res.status, 404);

  res = await call(env, '/favicon.svg');
  assert.equal(res.status, 200);
  res = await call(env, '/sitemap-years.xml');
  assert.equal(res.status, 200);

  // All 208 compatibility aliases redirect with original query preserved.
  assert.equal(routeMap.aliases.length, 208);
  for (const alias of routeMap.aliases) {
    const encodedFrom = encodeURI(alias.from);
    const response = await call(env, `${encodedFrom}?x=1&y=${encodeURIComponent('中')}`);
    assert.equal(response.status, alias.status, alias.from);
    assert.equal(response.headers.get('location'), `${encodeURI(alias.to)}?x=1&y=${encodeURIComponent('中')}`, alias.from);
  }

  // Legacy canonical pages/static assets pass through to ASSETS; no-slash normalizes.
  res = await call(env, '/pages/d35ae5?x=1');
  assert.equal(res.status, 308);
  assert.equal(res.headers.get('location'), '/pages/d35ae5/?x=1');
  res = await call(env, '/pages/d35ae5/');
  assert.equal(res.status, 200);
  assert.match(await res.text(), /数据下载/);
  res = await call(env, '/crowd?x=1');
  assert.equal(res.status, 308);
  assert.equal(res.headers.get('location'), '/crowd/?x=1');
  res = await call(env, '/crowd/');
  assert.equal(res.status, 200);
  res = await call(env, '/img/logo.png');
  assert.equal(res.status, 200);
  res = await call(env, '/assets/app.js');
  assert.equal(res.status, 200);

  // Public parent relations are allowlisted static assets; missing/invalid
  // paths stay 404 and never fall back to the homepage or legacy mirror.
  res = await call(env, '/relations/index.json');
  assert.equal(res.status, 200);
  assert.equal((await json(res)).schema, 'ctamap.public-parent-relation-index.v2');
  assert.equal(res.headers.get('x-ctamap-site'), 'next');
  res = await call(env, '/relations/by-year/2026/110000.json', { method: 'HEAD' });
  assert.equal(res.status, 200);
  res = await call(env, '/relations/by-year/2026/110000.json');
  assert.equal(res.status, 200);
  assert.equal((await json(res)).schema, 'ctamap.public-parent-relation.compact.v1');
  for (const path of ['/relations', '/relations/', '/relations/index.json/',
    '/relations/by-year/2026/999999.json', '/relations/by-year/2026/110000.JSON']) {
    res = await call(env, path);
    assert.equal(res.status, 404, path);
  }

  // Simulated Cloudflare Pages ASSETS returns 308 for /index.html and
  // /dir/index.html. SPA entry points must still return 200 at their own URL
  // with no redirect, because the worker fetches the root directory asset.
  assets.reset();
  for (const path of ['/', '/atlas/', '/edit/', '/review/', '/changes/', '/download',
    '/compare/', '/years/', '/years/2026/', '/pages/d35ae5/']) {
    res = await call(env, path);
    assert.equal(res.status, 200, path);
    assert.equal(res.headers.get('location'), null, path);
    if (!path.startsWith('/pages/')) assert.equal(res.headers.get('x-ctamap-site'), 'next', path);
  }
  assert.ok(assets.calls.some((call) => call.path === '/'));
  assert.equal(assets.calls.some((call) => call.path.endsWith('/index.html')), false);
  assert.ok(assets.calls.some((call) => call.path === '/years/'));
  assert.ok(assets.calls.some((call) => call.path === '/years/2026/'));

  // Unknown paths must not SPA-fallback to the homepage and return a styled, linked 404 page.
  for (const path of ['/__ctamap_compat_missing__/', '/archives/', '/nope', '/some/deep/path']) {
    res = await call(env, path);
    assert.equal(res.status, 404, path);
    const html404 = await res.text();
    assert.equal(html404.includes('id="app"'), false, path);
    assert.match(html404, /<meta name="robots" content="noindex,nofollow">/);
    assert.match(html404, /<meta name="viewport"/);
    assert.match(html404, /<a href="\/">返回首页<\/a>/);
    assert.equal(res.headers.get('x-robots-tag'), 'noindex, nofollow');
  }
  for (const path of ['/server/secret', '/legacy/index.html', '/dist/index.html', '/.env', '/src/main.js']) {
    assets.reset();
    res = await call(env, path);
    assert.equal(res.status, 404, path);
    assert.equal(assets.calls.length, 0, path);
  }
  res = await call(env, '/%E0%A4%A');
  assert.equal(res.status, 400);
  res = await call(env, '/atlas/', { method: 'POST' });
  assert.equal(res.status, 404);
  res = await call(env, '/api/nope');
  assert.equal(res.status, 404);
  assert.equal((await json(res)).error, '接口不存在');
});

test('discovery documents, static cache policy and public CORS/preflight', async () => {
  const { env } = makeEnv();
  // EXTEND the shared fixture with the new static/doc surfaces.
  const docs = {
    '/api/index.json': JSON.stringify({ name: 'CTAmap API' }),
    '/api/openapi.json': JSON.stringify({ openapi: '3.1.0', info: { title: 'T', version: '1' }, paths: { '/api/years': {} } }),
    '/api/schemas/v1/index.json': JSON.stringify({ schemas: [{ name: 'years', file: 'years.schema.json' }] }),
    '/api/schemas/v1/years.schema.json': JSON.stringify({ $schema: 'https://json-schema.org/draft/2020-12/schema', type: 'object' }),
    '/llms.txt': '# CTAmap\n',
    '/robots.txt': 'User-agent: *\nAllow: /\n',
    '/sitemap.xml': '<urlset/>',
    '/sitemap-pages.xml': '<urlset/>',
    '/sitemap-data.xml': '<urlset/>',
    '/overview/1949/province.json': '{"schema":"ctamap.overview.v1"}',
    '/home/map/1949.json': '{"year":1949}',
  };
  for (const [key, body] of Object.entries(docs)) env.ASSETS.files.set(key, body);

  // GET /api maps to the static index and self-describes machine docs.
  let res = await call(env, '/api');
  assert.equal(res.status, 200);
  const index = await json(res);
  assert.equal(index.name, 'CTAmap API');
  assert.equal(index.openapi, '/api/openapi.json');
  assert.equal(index.schemaIndex, '/api/schemas/v1/index.json');
  assertPublicRead(res);
  assert.equal(res.headers.get('cache-control'), 'public, max-age=300');

  // /api/index.json is the same authored index and is listed in sitemap-data.xml.
  res = await call(env, '/api/index.json');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { name: 'CTAmap API' });
  assertPublicRead(res);

  for (const path of ['/api/openapi.json', '/api/schemas/v1/index.json',
    '/api/schemas/v1/years.schema.json']) {
    res = await call(env, path);
    assert.equal(res.status, 200, path);
    assertPublicRead(res);
    assert.match(res.headers.get('content-type'), /^application\/json/, path);
  }
  // Unknown schema/id stays a JSON 404 (never HTML, never 500).
  res = await call(env, '/api/schemas/v1/nope.schema.json');
  assert.equal(res.status, 404);
  assert.equal((await json(res)).error, '接口文档不存在');
  // POST to a doc path is rejected.
  res = await call(env, '/api/openapi.json', { method: 'POST' });
  assert.equal(res.status, 405);
  assert.equal(res.headers.get('allow'), 'GET, HEAD, OPTIONS');

  // New root files are served.
  for (const path of ['/llms.txt', '/sitemap-pages.xml', '/sitemap-data.xml',
    '/sitemap.xml', '/robots.txt']) {
    res = await call(env, path);
    assert.equal(res.status, 200, path);
    assert.equal(res.headers.get('x-ctamap-site'), 'next', path);
  }

  // Generated data trees carry a long shared cache; hashed assets are immutable.
  res = await call(env, '/home/map/1949.json');
  assert.equal(res.status, 200);
  assert.match(res.headers.get('cache-control'), /max-age=86400/);
  res = await call(env, '/overview/1949/province.json');
  assert.equal(res.status, 200);
  assert.match(res.headers.get('cache-control'), /max-age=86400/);
  res = await call(env, '/assets/app.js');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('cache-control'), 'public, max-age=31536000, immutable');
  // Non-hashed static (legacy cache) is left to Pages: no forced immutable.
  res = await call(env, '/img/logo.png');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('cache-control'), null);
  // /img/years/* is immutable and identical for GET and HEAD (never duplicated).
  const imgGet = await call(env, '/img/years/1949/fig-1949-partition-timeline.png');
  const imgHead = await call(env, '/img/years/1949/fig-1949-partition-timeline.png', { method: 'HEAD' });
  assert.equal(imgGet.status, 200);
  assert.equal(imgHead.status, 200);
  assert.equal(imgHead.body, null);
  assert.equal(imgGet.headers.get('cache-control'), 'public, max-age=31536000, immutable');
  assert.equal(imgHead.headers.get('cache-control'), imgGet.headers.get('cache-control'));

  // OPTIONS preflight on a public route -> 204 + wildcard CORS, no auth.
  res = await call(env, '/api/years', { method: 'OPTIONS', headers: { Origin: 'https://agent.example' } });
  assert.equal(res.status, 204);
  assert.equal(res.headers.get('access-control-allow-origin'), '*');
  assert.equal(res.headers.get('access-control-allow-methods'), 'GET, HEAD, OPTIONS');
  assert.equal(res.headers.get('access-control-allow-credentials'), null);
  // Public read endpoints that fall through to dedicated handlers preflight 204, not 405.
  for (const path of ['/api/download', '/api/topology', '/api/index.json']) {
    res = await call(env, path, { method: 'OPTIONS', headers: { Origin: 'https://agent.example' } });
    assert.equal(res.status, 204, `${path} OPTIONS status`);
    assert.equal(res.headers.get('access-control-allow-origin'), '*', path);
    assert.equal(res.headers.get('access-control-allow-methods'), 'GET, HEAD, OPTIONS', path);
  }
  // Anonymous contributions POST preflight advertises POST and the write headers.
  res = await call(env, '/api/v1/contributions', {
    method: 'OPTIONS',
    headers: { Origin: 'https://agent.example', 'Access-Control-Request-Method': 'POST' },
  });
  assert.equal(res.status, 204);
  assert.equal(res.headers.get('access-control-allow-origin'), '*');
  assert.equal(res.headers.get('access-control-allow-methods'), 'GET, HEAD, POST, OPTIONS');
  assert.equal(res.headers.get('access-control-allow-headers'), 'Content-Type, Idempotency-Key');
  // Private auth path keeps no CORS surface.
  res = await call(env, '/api/auth/login', { method: 'OPTIONS', headers: { Origin: 'https://agent.example' } });
  assert.equal(res.headers.get('access-control-allow-origin'), null);

  // Credentialed request to a public route is never shared-cached and loses CORS.
  res = await call(env, '/api/years', { headers: { Cookie: 'ctamap_session=x' } });
  assert.equal(res.headers.get('access-control-allow-origin'), null);
  assert.equal(res.headers.get('cache-control'), 'no-store');
});

test('HEAD on public GET-only endpoints mirrors GET headers and drops the body', async () => {
  const { env, data } = makeEnv();
  // Public read routes that only implement GET must answer HEAD instead of
  // 405, with the same status/CORS/cache/ETag surface and an empty body.
  const routes = [
    '/api/years', '/api/catalog?year=2026', '/api/search?year=2026&q=110101',
    '/api/native-features-meta', '/api/clues/public',
  ];
  for (const path of routes) {
    data.reset();
    const get = await call(env, path);
    const head = await call(env, path, { method: 'HEAD' });
    assert.equal(head.status, get.status, `${path} HEAD status parity`);
    assert.notEqual(head.status, 405, `${path} HEAD must not be 405`);
    assert.equal(head.body, null, `${path} HEAD body`);
    assert.equal(
      head.headers.get('access-control-allow-origin'),
      get.headers.get('access-control-allow-origin'),
      `${path} HEAD CORS parity`,
    );
    assert.equal(
      head.headers.get('cache-control'),
      get.headers.get('cache-control'),
      `${path} HEAD cache parity`,
    );
    assert.equal(head.headers.get('etag'), get.headers.get('etag'), `${path} HEAD ETag parity`);
  }

  // POST on a GET-only public read stays rejected.
  let res = await call(env, '/api/years', { method: 'POST' });
  assert.equal(res.status, 405, 'POST /api/years stays 405');
  // Private routes are not HEAD-rewritten.
  res = await call(env, '/api/auth/session', { method: 'HEAD' });
  assert.equal(res.headers.get('access-control-allow-origin'), null);
});

test('/api/download and /api/topology allow anonymous cross-origin reads but stay no-store', async () => {
  const { data, assets } = makeEnv();
  const fx = nativeAnnualFixture();
  for (const [key, bytes] of Object.entries(fx.bytesMap)) data.put(key, bytes);
  data.put('native-annual/index.json', fx.index);
  const env = { DATA: data, ASSETS: assets, NATIVE_ANNUAL_ENABLED: 'true' };

  const get = await call(env, '/api/download?year=2026');
  assert.equal(get.status, 200);
  assert.equal(get.headers.get('access-control-allow-origin'), '*');
  assert.equal(get.headers.get('cache-control'), 'no-store');
  assert.equal(get.headers.get('access-control-allow-credentials'), null);

  const head = await call(env, '/api/download?year=2026', { method: 'HEAD' });
  assert.equal(head.status, 200);
  assert.equal(head.headers.get('access-control-allow-origin'), '*');
  assert.equal(head.headers.get('cache-control'), 'no-store');

  // Credentialed download keeps the private treatment (no wildcard CORS).
  const credentialed = await call(env, '/api/download?year=2026', {
    headers: { Cookie: 'ctamap_session=x' },
  });
  assert.equal(credentialed.status, 200);
  assert.equal(credentialed.headers.get('access-control-allow-origin'), null);
  assert.equal(credentialed.headers.get('cache-control'), 'no-store');
});

test('site security headers apply to HTML/JSON and HSTS only on the production domain', async () => {
  const { env } = makeEnv();
  // The public SPA shell carries exactly the documented hardening headers.
  const res = await call(env, '/atlas/');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('x-content-type-options'), 'nosniff');
  assert.equal(res.headers.get('referrer-policy'), 'strict-origin-when-cross-origin');
  assert.equal(res.headers.get('x-frame-options'), 'SAMEORIGIN');
  assert.equal(res.headers.get('permissions-policy'), 'camera=(), microphone=(), geolocation=()');
  // Preview/pages.dev and test origins must not be pinned by HSTS.
  assert.equal(res.headers.get('strict-transport-security'), null, 'no HSTS on a non-prod host');

  // A public JSON read keeps the same hardening set.
  const api = await call(env, '/api/years');
  assert.equal(api.headers.get('x-frame-options'), 'SAMEORIGIN');
  assert.equal(api.headers.get('permissions-policy'), 'camera=(), microphone=(), geolocation=()');

  // Public account auth is retired: /api/auth/* answers a JSON 404 (no login
  // page, no session), so the shell hardening set applies unchanged.
  const auth = await call(env, '/api/auth/session');
  assert.equal(auth.status, 404, '/api/auth/session must be retired');
  assert.equal(auth.headers.get('referrer-policy'), 'strict-origin-when-cross-origin');

  // HSTS applies on the canonical apex/www hosts only.
  const apex = await worker.fetch(new Request('https://shengshixian.com/atlas/'), env, {});
  const www = await worker.fetch(new Request('https://www.shengshixian.com/atlas/'), env, {});
  const ceshi = await worker.fetch(new Request('https://ceshi.shengshixian.com/atlas/'), env, {});
  const pages = await worker.fetch(new Request('https://abc123.shengshixian-ceshi.pages.dev/atlas/'), env, {});
  for (const prod of [apex, www]) {
    assert.equal(prod.headers.get('strict-transport-security'), 'max-age=31536000');
  }
  for (const preview of [ceshi, pages]) {
    assert.equal(preview.headers.get('strict-transport-security'), null, preview.url);
  }
});

test('public JSON ETag/304 short-circuits without changing small-route bodies', async () => {
  const { env } = makeEnv();
  const cold = await call(env, '/api/years');
  assert.equal(cold.status, 200);
  const etag = cold.headers.get('etag');
  assert.match(etag, /^"[0-9a-f]{64}"$/);
  const warm = await call(env, '/api/years', { headers: { 'If-None-Match': etag } });
  assert.equal(warm.status, 304);
  assert.equal(await warm.text(), '');
  assert.equal(warm.headers.get('etag'), etag);
  // Weak validators (W/"..") also match, per RFC 9110.
  const weak = await call(env, '/api/years', { headers: { 'If-None-Match': `W/${etag}` } });
  assert.equal(weak.status, 304);
  // A stale validator still returns the full body.
  const stale = await call(env, '/api/years', { headers: { 'If-None-Match': '"deadbeef"' } });
  assert.equal(stale.status, 200);
  assert.deepEqual(await json(stale), { years: [2025, 2026] });
});

function setupDatabase() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY, role TEXT, disabled INTEGER);
    CREATE TABLE sessions(hash TEXT PRIMARY KEY, user_id TEXT, expires_at TEXT);`);
  sql.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
  // 010/011 add the unified guest contribution queue and guest messages; the
  // guest-only proposal path writes through contribution-review.mjs.
  for (const migration of ['010_contribution_review.sql', '011_guest_messages.sql']) {
    sql.exec(readFileSync(new URL(`./migrations/${migration}`, import.meta.url), 'utf8'));
  }
  const db = {
    prepare(query) {
      return {
        bind(...params) {
          return {
            async first() { return sql.prepare(query).get(...params) ?? null; },
            async all() { return { results: sql.prepare(query).all(...params) }; },
            async run() { return sql.prepare(query).run(...params); },
          };
        },
      };
    },
    // D1 batch: run every bound statement in one transaction, mirroring the
    // provider. Contribution enqueue requires this binding to exist.
    async batch(statements) {
      sql.exec('BEGIN');
      try {
        const results = [];
        for (const statement of statements) {
          const bound = statement && typeof statement.run === 'function' ? statement : null;
          results.push(bound ? await bound.run() : { success: true });
        }
        sql.exec('COMMIT');
        return results;
      } catch (error) {
        sql.exec('ROLLBACK');
        throw error;
      }
    },
  };
  const token = randomBytes(32).toString('base64url');
  sql.prepare('INSERT INTO users VALUES(?,?,0)').run('alice', 'user');
  sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
    createHash('sha256').update(token).digest('hex'), 'alice', '2099-01-01T00:00:00.000Z',
  );
  return { sql, db, token };
}

test('session.mjs and proposals.mjs are integrated via dynamic import with R2 feature lookup', async () => {
  const { env, data } = makeEnv();
  const native = nativeFeatureBulkFixture();
  for (const [key, value] of Object.entries(native.entries)) data.put(key, value);
  const { sql, db, token } = setupDatabase();
  const authEnv = {
    ...env,
    DB: db,
    PUBLIC_ORIGIN: BASE,
    PROPOSALS_POSTING_MODE: 'authenticated',
  };
  const cookie = { Cookie: `ctamap_session=${token}` };

  // The public session probe is retired too: /api/session is a plain 404 in
  // the public worker (no anonymous role, no legacy cookie identity).
  let res = await call(authEnv, '/api/session');
  assert.equal(res.status, 404);
  res = await call(authEnv, '/api/session', { headers: cookie });
  assert.equal(res.status, 404);
  res = await call(authEnv, '/api/session', { method: 'POST' });
  assert.equal(res.status, 404);

  // Public login is retired: no auth routes exist any more.
  for (const path of ['/api/auth/session', '/api/auth/email/start', '/api/auth/github']) {
    res = await call(authEnv, path, { headers: cookie });
    assert.equal(res.status, 404, `${path} must be retired`);
  }

  // Proposal reads: anonymous gets the accepted public projection, an old
  // account session never gains owner/write scope.
  res = await call(authEnv, '/api/proposals');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { proposals: [] });
  res = await call(authEnv, '/api/proposals?year=2026');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { proposals: [] });

  // Submissions are guest-only: username + email are required, an old session
  // cookie is ignored and never authorizes a write.
  const postProposal = (body, headers = {}) => call(authEnv, '/api/proposals', {
    method: 'POST',
    headers: { Origin: BASE, 'Content-Type': 'application/json', ...cookie, ...headers },
    body: JSON.stringify(body),
  });
  const proposal = {
    year: 2026,
    level: 'county',
    province: '110000',
    featureId: 'c-110101',
    field: 'name',
    newValue: '新东城',
    reason: '公开资料核对',
    source: '民政部公报',
    username: '研究者甲',
    email: 'guest@example.com',
  };
  data.reset();
  res = await postProposal(proposal);
  assert.equal(res.status, 201);
  let payload = await json(res);
  assert.equal(payload.proposal.oldValue, '团队原精度东城');
  assert.equal(payload.proposal.name, '团队原精度东城');
  assert.equal(payload.proposal.newValue, '新东城');
  assert.equal(payload.proposal.status, 'pending');

  res = await postProposal({
    ...proposal, level: 'province', province: '110000', featureId: 'p-110000',
    field: 'code', newValue: '110099',
  });
  assert.equal(res.status, 201);
  payload = await json(res);
  assert.equal(payload.proposal.oldValue, '110000');

  res = await postProposal({
    ...proposal, level: 'prefecture', province: '110000', featureId: 'd-110100',
    field: 'note', newValue: '备注测试',
  });
  assert.equal(res.status, 201);

  // Unknown feature (or wrong province shard) is a 404 from proposals via lookupFeature.
  res = await postProposal({ ...proposal, featureId: 'does-not-exist' });
  assert.equal(res.status, 404);
  assert.equal((await json(res)).error, '目标要素不存在');
  res = await postProposal({ ...proposal, province: '120000' });
  assert.equal(res.status, 404);

  res = await call(authEnv, '/api/reviews?status=accepted');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { proposals: [] });
  res = await call(authEnv, '/api/reviews?status=pending', { headers: cookie });
  assert.equal(res.status, 403);
  // Guest submissions go to the unified queue, not web_proposals; an old
  // account session never becomes an owner-scoped writer.
  assert.equal(sql.prepare('SELECT count(*) n FROM web_proposals').get().n, 0);
  assert.ok(sql.prepare('SELECT count(*) n FROM contribution_items').get().n >= 3);
  const contacts = sql.prepare('SELECT username, email FROM contribution_contacts').all();
  assert.ok(contacts.length >= 1 && contacts.every((c) => c.username && c.email));
  assert.ok(data.calls.includes(native.keys.county));
  assert.ok(data.calls.includes(native.keys.province));
  assert.equal(data.calls.some((key) => key.startsWith('packages/')), false);
});

test('proposal lookup rejects old package-only DATA without reading packages', async () => {
  const { env, data } = makeEnv();
  const { sql, db, token } = setupDatabase();
  const authEnv = {
    ...env,
    DB: db,
    PUBLIC_ORIGIN: BASE,
    PROPOSALS_POSTING_MODE: 'authenticated',
  };
  const cookie = { Cookie: `ctamap_session=${token}` };
  data.reset();
  // Guest submission (username + email) so validation reaches the catalog
  // lookup instead of stopping at contact validation.
  const res = await call(authEnv, '/api/proposals', {
    method: 'POST',
    headers: { Origin: BASE, 'Content-Type': 'application/json', ...cookie },
    body: JSON.stringify({
      year: 2026, level: 'county', province: '110000', featureId: 'c-110101',
      field: 'name', newValue: '新东城', reason: '公开资料核对', source: '民政部公报',
      username: '研究者乙', email: 'guest2@example.com',
    }),
  });
  assert.equal(res.status, 503);
  assert.equal((await json(res)).error, '目录暂不可用');
  assert.deepEqual(data.calls, ['native-features/index.json']);
  assert.equal(data.calls.some((key) => key.startsWith('packages/')), false);
  sql.close();
});


test('public account login is fully retired in the worker', async () => {
  const { env } = makeEnv();
  // Every legacy auth entry point answers a JSON 404, keeps no login page and
  // no CORS surface.
  for (const path of [
    '/api/auth', '/api/auth/session', '/api/auth/email/start', '/api/auth/email/verify',
    '/api/auth/logout', '/api/auth/github', '/api/auth/github/callback', '/api/auth/login',
  ]) {
    for (const method of ['GET', 'POST', 'OPTIONS']) {
      const res = await call(env, path, {
        method,
        headers: { Origin: 'https://agent.example' },
      });
      assert.equal(res.status, 404, `${method} ${path} must be 404`);
      assert.equal(res.headers.get('access-control-allow-origin'), null, `${method} ${path} CORS`);
      assert.equal(
        (res.headers.get('content-type') || '').startsWith('text/html'),
        false,
        `${method} ${path} must never answer a login page`,
      );
    }
  }
  // /login/ is no longer an SPA page: it 404s instead of rendering the shell.
  const loginPage = await call(env, '/login/');
  assert.equal(loginPage.status, 404, '/login/ must not serve the SPA shell');
  assert.equal(loginPage.headers.get('x-ctamap-site'), null, '/login/ must not be a next page');
  // The other SPA private pages still serve the shell with no-store.
  for (const page of ['/review/', '/edit/', '/clues/']) {
    const res = await call(env, page);
    assert.equal(res.status, 200, `${page} shell`);
    assert.equal(res.headers.get('cache-control'), 'no-store', `${page} no-store`);
    assert.equal(res.headers.get('x-robots-tag'), 'noindex, nofollow', `${page} robots`);
  }
  // /admin/ stays behind the legacy owner guard (fail-closed without config).
  const adminPage = await call(env, '/admin/');
  assert.equal(adminPage.status, 503, '发布后台缺少配置时必须拒绝');
  assert.equal(adminPage.headers.get('cache-control'), 'no-store');
});

test('protected review/admin mounts require their own dedicated bearer token', async () => {
  const { env } = makeEnv();
  const { db, sql } = setupDatabase();
  const adminToken = randomBytes(32).toString('base64url');
  const agentToken = randomBytes(32).toString('base64url');
  const base = { ...env, DB: db, CTA_ADMIN_TOKEN: adminToken, CTA_REVIEW_AGENT_TOKEN: agentToken };
  const admin = { Authorization: `Bearer ${adminToken}` };
  const agent = { Authorization: `Bearer ${agentToken}` };

  // Anonymous and cookie/old-session attempts never reach the queue.
  for (const headers of [{}, { Cookie: 'ctamap_session=x' }, { 'X-Review-Token': adminToken }]) {
    for (const path of ['/api/admin/contributions', '/api/admin/messages', '/api/v1/review-queue']) {
      const res = await call(base, path, { headers });
      assert.equal(res.status, 403, `${path} without bearer got ${res.status}`);
      assert.equal(res.headers.get('access-control-allow-origin'), null, `${path} CORS`);
      assert.equal(res.headers.get('cache-control'), 'no-store', `${path} no-store`);
    }
  }

  // Admin token opens admin review routes; the agent token does not.
  const adminOk = await call(base, '/api/admin/contributions', { headers: admin });
  assert.equal(adminOk.status, 200, 'admin token opens the contribution queue');
  assert.equal(adminOk.headers.get('cache-control'), 'no-store');
  assert.equal(adminOk.headers.get('access-control-allow-origin'), null, 'review mounts keep no CORS');
  const agentDenied = await call(base, '/api/admin/contributions', { headers: agent });
  assert.equal(agentDenied.status, 403, 'agent token must not open the admin queue');
  assert.equal(agentDenied.headers.get('access-control-allow-origin'), null);

  // A misconfigured deployment fails closed for both roles.
  const bare = { ...env, DB: db };
  assert.equal((await call(bare, '/api/admin/contributions', { headers: admin })).status, 403);
  assert.equal((await call(bare, '/api/v1/review-queue', { headers: agent })).status, 403);
  assert.equal((await call(base, '/api/v1/review-queue', { headers: agent })).status, 200);
  assert.equal((await call(base, '/api/v1/review-queue', { headers: admin })).status, 403);
  const ownerEnv = { ...base, AUTH_ORIGIN: BASE, PUBLIC_ORIGIN: BASE,
    OWNER_ADMIN_GITHUB_ID: '910000001', OWNER_ADMIN_PASSWORD: randomBytes(32).toString('base64url') };
  for (const headers of [admin, agent]) {
    for (const path of ['/admin/', '/api/admin/publish?status=all']) {
      const denied = await call(ownerEnv, path, { headers });
      assert.equal(denied.status, 401, `${path} requires separate owner authorization`);
      assert.equal(denied.headers.get('access-control-allow-origin'), null);
    }
  }
  sql.close();
});

test('guest submissions accept username+email and reject missing contact', async () => {
  const { env, data } = makeEnv();
  const { db, sql } = setupDatabase();
  for (const [key, value] of Object.entries(nativeFeatureBulkFixture().entries)) data.put(key, value);
  // Guest submissions enforce the configured site origin (PUBLIC_ORIGIN).
  const guestEnv = { ...env, DB: db, PUBLIC_ORIGIN: BASE };
  const origin = { Origin: BASE, 'Content-Type': 'application/json' };
  const valid = {
    year: 2026, level: 'county', province: '110000', featureId: 'c-110101',
    field: 'name', newValue: '新东城', reason: '公开资料核对', source: '民政部公报',
  };
  // Missing username/email is 400. A `name` field is never an alias: a clue's
  // `name` is a place name, so it must not become a person's handle.
  for (const extra of [
    {},
    { email: 'g@example.com' },
    { name: '北京市', email: 'g@example.com' },
    { username: 'admin', email: 'g@example.com' },
  ]) {
    const res = await call(guestEnv, '/api/proposals', {
      method: 'POST', headers: origin, body: JSON.stringify({ ...valid, ...extra }),
    });
    assert.equal(res.status, 400, `contact ${JSON.stringify(extra)} must be 400, got ${res.status}`);
    assert.equal(res.headers.get('cache-control'), 'no-store', 'rejected guest POST must be no-store');
  }
  // A valid guest contact reaches the queue without a session.
  const okContact = await call(guestEnv, '/api/proposals', {
    method: 'POST', headers: origin,
    body: JSON.stringify({ ...valid, username: '研究者丙', email: 'guest@example.com' }),
  });
  assert.equal(okContact.status, 201, `valid contact status ${okContact.status}`);
  assert.equal(okContact.headers.get('cache-control'), 'no-store', 'guest POST must be no-store');
  assert.equal(okContact.headers.get('access-control-allow-origin'), null);

  // Public guest messages keep GET shared-cacheable and POST uncacheable.
  const list = await call(guestEnv, '/api/clues/public');
  assert.notEqual(list.headers.get('access-control-allow-origin'), null, 'public list keeps CORS');
  const msgPost = await call(guestEnv, '/api/clues/public', {
    method: 'POST', headers: origin,
    body: JSON.stringify({ body: '留言内容', username: '留言者', email: 'm@example.com' }),
  });
  assert.equal(msgPost.status, 201);
  assert.equal(msgPost.headers.get('cache-control'), 'no-store');
  assert.equal(msgPost.headers.get('etag'), null);
  assert.equal((await msgPost.text()).includes('m@example.com'), false);
  sql.close();
});

test('regions keeps the public read contract and exposes paging headers cross-origin', async () => {
  const { env, data } = makeEnv();
  const native = nativeFeatureBulkFixture();
  for (const [key, value] of Object.entries(native.entries)) data.put(key, value);
  const res = await call(env, '/api/v1/regions?year=2026&level=county&province=110000', {
    headers: { Origin: 'https://agent.example' },
  });
  assert.equal(res.status, 200, `regions status ${res.status}: ${await res.clone().text()}`);
  assert.equal(res.headers.get('access-control-allow-origin'), '*');
  assert.equal(res.headers.get('access-control-allow-credentials'), null);
  assert.match(res.headers.get('cache-control') || '', /^public, max-age=/);
  const expose = res.headers.get('access-control-expose-headers') || '';
  for (const name of [
    'X-CTAmap-Page-Complete', 'X-CTAmap-Page-Limit', 'X-CTAmap-Page-Matched',
    'X-CTAmap-Page-Returned', 'X-CTAmap-Next-Cursor', 'Link',
  ]) {
    assert.ok(expose.includes(name), `regions must expose ${name}, got ${expose}`);
  }
  const pre = await call(env, '/api/v1/regions', { method: 'OPTIONS', headers: { Origin: 'https://agent.example' } });
  assert.equal(pre.status, 204, 'regions OPTIONS');
  assert.equal(pre.headers.get('access-control-allow-origin'), '*');
  // HEAD is answered as GET with the same headers and no body.
  const head = await call(env, '/api/v1/regions?year=2026&level=county&province=110000', { method: 'HEAD' });
  assert.equal(head.status, 200);
  assert.equal(head.body, null);
  assert.equal(head.headers.get('access-control-allow-origin'), '*');
  // A credentialed request keeps the private no-store/no-CORS path.
  const credentialed = await call(env, '/api/v1/regions?year=2026&level=county&province=110000', {
    headers: { Cookie: 'ctamap_session=x' },
  });
  assert.equal(credentialed.headers.get('access-control-allow-origin'), null);
  assert.equal(credentialed.headers.get('cache-control'), 'no-store');
});

test('events stays fail-closed and never leaks CORS on an error', async () => {
  const { env } = makeEnv();
  // No event fixtures in this harness: the handler must fail closed (503)
  // rather than claim "no events", and errors carry no CORS surface.
  const res = await call(env, '/api/v1/events?year=2026');
  assert.equal(res.status, 503);
  assert.equal(res.headers.get('access-control-allow-origin'), null);
  assert.equal(res.headers.get('cache-control'), 'no-store');
  // HEAD-as-GET parity for the public route.
  const head = await call(env, '/api/v1/events?year=2026', { method: 'HEAD' });
  assert.equal(head.status, 503);
});

test('public CORS expose list advertises regions paging and event version headers', () => {
  const source = readFileSync(new URL('./worker.mjs', import.meta.url), 'utf8');
  const exposeMatch = /const PUBLIC_CORS_EXPOSE = \[([\s\S]*?)\]\.join/.exec(source);
  assert.ok(exposeMatch, 'PUBLIC_CORS_EXPOSE must be declared');
  const block = exposeMatch[1];
  for (const name of [
    'X-CTAmap-Page-Complete', 'X-CTAmap-Page-Matched', 'X-CTAmap-Page-Returned',
    'X-CTAmap-Next-Cursor', 'Link', 'X-CTAmap-Event-Mode', 'X-CTAmap-Event-Index-Version',
  ]) {
    assert.ok(block.includes(`'${name}'`), `PUBLIC_CORS_EXPOSE must include ${name}`);
  }
});

function nativeFeatureBulkFixture() {
  const sha = (v) => createHash('sha256').update(v).digest('hex');
  const bytesOf = (t) => encoder.encode(t).byteLength;
  const year = 2026;
  const makeFeature = (featureId, code, name, level, kind) => ({
    type: 'Feature',
    properties: {
      featureId, code, name, level, provinceCode: '110000', provinceName: '北京市', year, kind,
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  });
  const makeShard = (level, province, feature) => {
    const text = JSON.stringify({ type: 'FeatureCollection', features: [feature] });
    const key = `native-features/shards/${year}/${level}/${province}.json`;
    return {
      key,
      text,
      entry: { key, bytes: bytesOf(text), sha256: sha(text), features: 1 },
    };
  };
  const provinceShard = makeShard('province', 'all', makeFeature('p-110000', '110000', '北京市', 'province', '直辖市'));
  const prefectureShard = makeShard('prefecture', '110000', makeFeature('d-110100', '110100', '北京市', 'prefecture', '地级市'));
  const countyShard = makeShard('county', '110000', makeFeature('c-110101', '110101', '团队原精度东城', 'county', '市辖区'));
  const yearIndex = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    year,
    levels: {
      province: { all: provinceShard.entry },
      prefecture: { '110000': prefectureShard.entry },
      county: { '110000': countyShard.entry },
    },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = `native-features/index/${year}.json`;
  const scope = 'five-prefecture-layer-overlay';
  const overlay = { kind: scope, notNationwide: true, years: [year], levels: ['province', 'prefecture', 'county'] };
  const coverage = {
    mode: scope, complete: false, fullCoverage: false, notNationwide: true,
    years: [year], levels: ['province', 'prefecture', 'county'], provinces: ['110000'],
  };
  const root = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'native-proposals-test',
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    years: { [String(year)]: { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) } },
  };
  const rootText = JSON.stringify(root);
  const rootKey = 'native-features/index.json';
  const manifest = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'native-proposals-test',
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    entryIndex: { key: rootKey, bytes: bytesOf(rootText), sha256: sha(rootText) },
    baselineDependency: { stateSha256: 'a'.repeat(64), journalSha256: 'b'.repeat(64) },
  };
  const entries = {
    [rootKey]: rootText,
    '.native-features-manifest.json': JSON.stringify(manifest),
    [yearIndexKey]: yearIndexText,
    [provinceShard.key]: provinceShard.text,
    [prefectureShard.key]: prefectureShard.text,
    [countyShard.key]: countyShard.text,
  };
  return { entries, keys: { province: provinceShard.key, prefecture: prefectureShard.key, county: countyShard.key } };
}

function nativeAnnualFixture() {
  const fields = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind'];
  const md = (key, bytes, sha) => ({ key, bytes, sha256: sha });
  const bytesMap = {};
  const addObj = (key, text) => {
    const bytes = encoder.encode(text);
    bytesMap['native-annual/' + key] = bytes;
    return md(key, bytes.length, createHash('sha256').update(bytes).digest('hex'));
  };
  // Reuse the real locked v1 maritime identity contract from test-native-annual:
  // source pin, four wire-object pins, and canonical shared object keys.
  const MARITIME_VERSION = 'maritime-v1-df79084baadc';
  const MARITIME_SOURCE = 'df79084baadcca17b61d5424b3b69f0d98c7182b2f3976f90b264fdcb20ab084';
  const MARITIME_PINS = {
    gpkg: { bytes: 106496, sha256: 'bea2930ef9e37b2485b213fa60375c30290d9d7c86bede4944fce917bd745ec5' },
    shp: { bytes: 8122, sha256: '8e43d7b71977d0889b0577ac5545adc9802c35e953b41c1eb575a6021bc308f8' },
    kml: { bytes: 9164, sha256: 'ac983640213caaf8db590cf927fc7743e70398b3f9e7dfb4ba7b50e59b08d766' },
    geojson: { bytes: 9444, sha256: '04b74fc2d3fe2771df0e6e9e07568dbc070b6f1306c05067d617a039d52bd5a5' },
  };
  const addMaritimeObj = (format, text) => {
    const pin = MARITIME_PINS[format];
    const key = `layers/maritime/${MARITIME_VERSION}/${format}/maritime.${format === 'gpkg' ? 'gpkg' : `${format}.zip`}`;
    const prefix = encoder.encode(text);
    if (prefix.length > pin.bytes) throw new Error(`maritime fixture prefix too long: ${format}`);
    // Size-faithful small fixture bytes only; Worker validates real pinned hashes.
    const bytes = new Uint8Array(pin.bytes);
    bytes.set(prefix, 0);
    bytes.fill(0x78, prefix.length);
    bytesMap['native-annual/' + key] = bytes;
    return md(key, pin.bytes, pin.sha256);
  };
  const layerObjects = {
    gpkg: addMaritimeObj('gpkg', 'SQLite format 3\0maritime-native-gpkg'),
    shp: addMaritimeObj('shp', 'maritime-native-shp'),
    kml: addMaritimeObj('kml', 'maritime-native-kml'),
    geojson: addMaritimeObj('geojson', 'maritime-native-geojson'),
  };
  const layer = {
    materialVersion: MARITIME_VERSION,
    sourceSha256: MARITIME_SOURCE,
    sourceVersion: 'R1',
    shared: true,
    temporal: 'shared-modern-reference',
    historicalUse: false,
    label: '十段线',
    geometryType: 'LineString',
    objects: layerObjects,
  };
  const yearsEntries = [];
  for (let year = 1949; year <= 2026; year += 1) {
    const gpkg = year === 2026 ? addObj(`downloads/T${year}.gpkg`, 'SQLite format 3\0native-whole-2026') : md(`downloads/T${year}.gpkg`, 16, '1'.repeat(64));
    const formats = {};
    for (const fmt of ['shp', 'kml', 'geojson']) {
      formats[fmt] = year === 2026
        ? addObj(`annual-formats/${year}/${fmt}.zip`, `native-${fmt}-2026`)
        : md(`annual-formats/${year}/${fmt}.zip`, 12, '2'.repeat(64));
    }
    yearsEntries.push({ year, gpkg, formats, layers: { maritime: layer } });
  }
  const index = {
    schemaVersion: 1,
    version: 'native-annual',
    precision: 'native',
    fields,
    years: yearsEntries,
  };
  return { index, bytesMap };
}

function nativeFeatureFixture({ year = 2026, level = 'county', province = '110000', feature: fx } = {}) {
  const sha = (v) => createHash('sha256').update(v).digest('hex');
  const bytesOf = (t) => encoder.encode(t).byteLength;
  const f = fx || {
    type: 'Feature',
    properties: {
      featureId: 'c-110101', code: '110101', name: '团队修订原名', level, provinceCode: province,
      provinceName: '北京市', year, kind: '市辖区',
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  };
  const shard = { type: 'FeatureCollection', features: [f] };
  const shardText = JSON.stringify(shard);
  const shardKey = `native-features/shards/${year}/${level}/${province}.json`;
  const yearIndex = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    year,
    levels: {
      [level]: {
        [province]: { key: shardKey, bytes: bytesOf(shardText), sha256: sha(shardText), features: 1 },
      },
    },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = `native-features/index/${year}.json`;
  const scope = 'five-prefecture-layer-overlay';
  const overlay = { kind: scope, notNationwide: true, years: [year], levels: ['province', 'prefecture', 'county'] };
  const coverage = {
    mode: scope, complete: false, fullCoverage: false, notNationwide: true,
    years: [year], levels: ['province', 'prefecture', 'county'], provinces: [province],
  };
  const root = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'native-test-version',
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    years: { [String(year)]: { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) } },
  };
  const rootText = JSON.stringify(root);
  const rootKey = 'native-features/index.json';
  const manifest = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'native-test-version',
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    entryIndex: { key: rootKey, bytes: bytesOf(rootText), sha256: sha(rootText) },
    baselineDependency: { stateSha256: 'a'.repeat(64), journalSha256: 'b'.repeat(64) },
  };
  const entries = {
    [rootKey]: rootText,
    '.native-features-manifest.json': JSON.stringify(manifest),
    [yearIndexKey]: yearIndexText,
    [shardKey]: shardText,
  };
  return { entries, feature: f, keys: { root: rootKey, year: yearIndexKey, shard: shardKey } };
}

test('legacy simplified downloads are never read or served, with or without the flag', async () => {
  const { data, assets } = makeEnv();
  const env = { DATA: data, ASSETS: assets };

  for (const [path, method] of [
    ['/api/files', 'GET'], ['/api/files?year=2026', 'GET'],
    ['/api/download?year=2026', 'GET'], ['/api/download?year=2026&format=shp', 'GET'],
    ['/api/download?year=2026&layer=maritime', 'GET'], ['/api/download?year=2026', 'HEAD'],
  ]) {
    data.reset();
    const res = await call(env, path, { method });
    assert.equal(res.status, 503, path);
    if (method === 'HEAD') assert.equal(res.body, null);
    else assert.equal((await json(res)).error, '下载服务暂不可用', path);
    assert.deepEqual(data.calls, [], path);
  }

  // Enabled but index missing: explicit not-built 404, no fallback to simplified roots.
  data.reset();
  let res = await call({ ...env, NATIVE_ANNUAL_ENABLED: 'true' }, '/api/files');
  assert.equal(res.status, 404);
  assert.equal((await json(res)).error, '原生年度数据尚未构建');
  assert.equal((await json(await call({ ...env, NATIVE_ANNUAL_ENABLED: 'true' }, '/api/files'))).code, 'not_built');
  assert.deepEqual(data.calls, ['native-annual/index.json', 'native-annual/index.json']);

  // Even corrupt native index fails closed and never reads legacy objects.
  data.put('native-annual/index.json', '{broken');
  data.reset();
  res = await call({ ...env, NATIVE_ANNUAL_ENABLED: 'true' }, '/api/download?year=2026');
  assert.equal(res.status, 503);
  assert.deepEqual(data.calls, ['native-annual/index.json']);
});

test('native annual owns /api/files and /api/download including legacy no-layer URL and shared maritime', async () => {
  const { data, assets } = makeEnv();
  const fx = nativeAnnualFixture();
  for (const [key, bytes] of Object.entries(fx.bytesMap)) data.put(key, bytes);
  data.put('native-annual/index.json', fx.index);
  const env = { DATA: data, ASSETS: assets, NATIVE_ANNUAL_ENABLED: 'true' };

  data.reset();
  let res = await call(env, '/api/files?year=2026');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('x-ctamap-precision'), 'native');
  assert.equal(res.headers.get('x-ctamap-version'), 'native-annual');
  const payload = await json(res);
  assert.equal(payload.precision, 'native');
  assert.equal(payload.files.length, 1);
  const file = payload.files[0];
  assert.equal(file.version, 'native-annual');
  assert.equal(file.url, '/api/download?year=2026');
  assert.equal(file.formats.shp.size > 0, true);
  assert.equal(file.layers.maritime.shared, true);
  assert.equal(file.layers.maritime.temporal, 'shared-modern-reference');
  assert.equal(file.layers.maritime.historicalUse, false);
  assert.equal(JSON.stringify(payload).includes('public-simplified'), false);
  assert.deepEqual(data.calls, ['native-annual/index.json']);

  // Legacy no-layer whole-year URL remains valid and resolves to native R2.
  data.reset();
  res = await call(env, '/api/download?year=2026');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('x-ctamap-precision'), 'native');
  assert.equal(res.headers.get('x-ctamap-version'), 'native-annual');
  assert.equal(res.headers.get('content-disposition'), 'attachment; filename="CTAmap_2026_native-annual.gpkg"');
  assert.deepEqual(data.calls, ['native-annual/index.json', 'native-annual/downloads/T2026.gpkg']);

  // Shared maritime layer is identical for 1949 and 2026 and uses its fixed key.
  for (const year of [1949, 2026]) {
    data.reset();
    res = await call(env, `/api/download?year=${year}&format=gpkg&layer=maritime`);
    assert.equal(res.status, 200, String(year));
    assert.equal(res.headers.get('x-ctamap-layer'), 'maritime');
    assert.equal(res.headers.get('x-ctamap-material-version'), 'maritime-v1-df79084baadc');
    assert.equal(res.headers.get('x-ctamap-precision'), 'native');
    assert.deepEqual(data.calls, [
      'native-annual/index.json',
      'native-annual/layers/maritime/maritime-v1-df79084baadc/gpkg/maritime.gpkg',
    ]);
  }

  data.reset();
  res = await call(env, '/api/download?year=2026&format=shp');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('content-type'), 'application/zip');
  assert.equal(res.headers.get('content-disposition'), 'attachment; filename="CTAmap_2026_SHP.zip"');
  assert.deepEqual(data.calls, ['native-annual/index.json', 'native-annual/annual-formats/2026/shp.zip']);

  data.reset();
  res = await call(env, '/api/download?year=2026', { method: 'HEAD' });
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('x-ctamap-precision'), 'native');
  assert.equal((await res.arrayBuffer()).byteLength, 0);
});

test('/api/features and /api/topology use native-features, never packaged simplified geometry', async () => {
  const fx = nativeFeatureFixture();
  const oldGeometry = { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] };
  const entries = {
    ...fx.entries,
    'packages/2026/features/county/110000.json': {
      type: 'FeatureCollection',
      features: [{
        type: 'Feature',
        properties: {
          featureId: 'c-110101', code: '110101', name: '旧简化几何', level: 'county', provinceCode: '110000',
          provinceName: '北京市', year: 2026, kind: '市辖区',
        },
        geometry: oldGeometry,
      }],
    },
  };
  const data = new FakeR2(entries);
  const env = { DATA: data };

  data.reset();
  let res = await call(env, '/api/features?year=2026&level=county&province=110000');
  assert.equal(res.status, 200);
  const fc = await json(res);
  assert.equal(fc.precision, 'native');
  assert.equal(fc.features.length, 1);
  assert.equal(fc.features[0].properties.name, '团队修订原名');
  assert.deepEqual(fc.features[0].geometry, fx.feature.geometry);
  assert.deepEqual(Object.keys(fc.features[0].properties), [
    'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
  ]);
  assert.equal(data.calls.some((key) => key.startsWith('packages/')), false);
  assert.ok(data.calls.includes(fx.keys.shard));
  assertPublicRead(res);
  assert.equal(res.headers.get('cache-control'), 'public, max-age=30, stale-while-revalidate=120');
  const featuresEtag = res.headers.get('etag');
  assert.match(featuresEtag, /^"[^"]+"$/);
  const featuresWarm = await call(env, '/api/features?year=2026&level=county&province=110000', {
    headers: { 'If-None-Match': featuresEtag },
  });
  assert.equal(featuresWarm.status, 304);
  assert.equal(await featuresWarm.text(), '');
  assert.equal(featuresWarm.headers.get('etag'), featuresEtag);
  const featuresPrivate = await call(env, '/api/features?year=2026&level=county&province=110000', {
    headers: { Cookie: 'ctamap_session=x' },
  });
  assert.equal(featuresPrivate.status, 200);
  assert.equal(featuresPrivate.headers.get('access-control-allow-origin'), null);
  assert.equal(featuresPrivate.headers.get('cache-control'), 'no-store');

  // Without native root: explicit 404 not_built, never fall back to packages.
  const oldOnly = new FakeR2({
    'packages/2026/features/county/110000.json': entries['packages/2026/features/county/110000.json'],
  });
  res = await call({ DATA: oldOnly }, '/api/features?year=2026&level=county&province=110000');
  assert.equal(res.status, 404);
  assert.deepEqual(oldOnly.calls, ['native-features/index.json']);

  // Parameter validation keeps the unambiguous native contract.
  for (const [path, status, error] of [
    ['/api/features?year=2026&level=town&province=110000', 400, 'level 必须是 province、prefecture 或 county'],
    ['/api/features?year=2026&level=county&province=allx', 400, 'province 必须是六位省级代码，或 all'],
    ['/api/features?year=2026&level=county', 400, '缺少 province 参数'],
  ]) {
    res = await call(env, path);
    assert.equal(res.status, status, path);
    assert.equal((await json(res)).error, error, path);
  }

  // Topology base loader now reads native features; packages shards are untouched.
  data.reset();
  res = await call(env, '/api/topology?year=2026&level=county&province=110000');
  assert.equal(res.status, 200);
  const topo = await json(res);
  assert.equal(topo.type, 'FeatureCollection');
  assert.equal(topo.features[0].properties.featureId, 'c-110101');
  assert.deepEqual(topo.features[0].geometry, fx.feature.geometry);
  assert.equal(data.calls.some((key) => key.startsWith('packages/')), false);
  assert.ok(data.calls.includes(fx.keys.shard));
});

test('static 304 asset responses pass through without SPA fallback', async () => {
  const assets304 = {
    async fetch() {
      return new Response(null, { status: 304, headers: { ETag: '"v1"' } });
    },
  };
  const env = { ASSETS: assets304 };
  for (const path of ['/', '/atlas/', '/assets/app.js']) {
    const res = await call(env, path);
    assert.equal(res.status, 304, path);
    assert.equal(res.body, null, path);
  }
  const res = await call(env, '/years/2026/');
  assert.equal(res.status, 304);
  assert.equal(res.headers.get('x-ctamap-year'), '2026');
});


// ---- Progressive stream worker-route regression (synthetic fixture only) ----

function progressiveWorkerFixture() {
  const year = 2026;
  const sha = (value) => createHash('sha256').update(value).digest('hex');
  const bytesOf = (text) => encoder.encode(text).byteLength;
  const makeFeature = (featureId, code, name) => ({
    type: 'Feature',
    properties: {
      featureId, code, name, level: 'province', provinceCode: code, provinceName: name, year, kind: '省',
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  });
  const features = [
    makeFeature('p-110000', '110000', '甲省'),
    makeFeature('p-120000', '120000', '乙省'),
  ];
  const chunkTexts = [
    JSON.stringify({ type: 'FeatureCollection', features: [features[0]] }),
    JSON.stringify({ type: 'FeatureCollection', features: [features[1]] }),
  ];
  const chunkKeys = [0, 1].map((i) => `native-features/chunks/${year}/province/all/${i}.json`);
  const scopeManifest = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    year, level: 'province', province: 'all',
    chunks: chunkTexts.map((text, i) => ({ key: chunkKeys[i], bytes: bytesOf(text), sha256: sha(text), features: 1 })),
    featureChunks: { 'p-110000': 0, 'p-120000': 1 },
    catalogueOnlyIds: ['p-110000'],
  };
  const scopeManifestText = JSON.stringify(scopeManifest);
  const scopeKey = `native-features/scopes/${year}/province/all.json`;
  const yearIndex = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false, year,
    levels: {
      province: {
        all: {
          manifest: { key: scopeKey, bytes: bytesOf(scopeManifestText), sha256: sha(scopeManifestText) },
          bytes: chunkTexts.reduce((sum, text) => sum + bytesOf(text), 0),
          features: 2,
          chunks: 2,
        },
      },
    },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = `native-features/index/${year}.json`;
  const phaseDoc = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    schema: 'ctamap-native-features-phase-v1', phase: 'worker-stream-regression', scope: 'native-preview-test', year,
    yearIndex: { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) },
    coverage: {
      years: [year], levels: ['province'], provinces: ['110000', '120000'],
      scopeIds: [`${year}/province/all`],
    },
    completeScopeIds: [`${year}/province/all`],
  };
  const phaseText = JSON.stringify(phaseDoc);
  const phaseKey = 'native-features/phase.json';
  const entries = {
    [phaseKey]: phaseText,
    [yearIndexKey]: yearIndexText,
    [scopeKey]: scopeManifestText,
  };
  chunkKeys.forEach((key, i) => { entries[key] = chunkTexts[i]; });
  const data = new FakeR2(entries);
  const db = {
    prepare(sql) {
      return {
        bind() { return this; },
        async first() {
          if (/MAX\(id\)\s+AS\s+watermark/i.test(sql)) return { watermark: 0 };
          return null;
        },
        async all() { return { results: [] }; },
        async run() { return {}; },
      };
    },
  };
  return {
    data,
    chunkKeys,
    env: {
      DATA: data,
      DB: db,
      NATIVE_FEATURES_PHASE_ROOT_KEY: phaseKey,
      NATIVE_FEATURES_PHASE_ROOT_SHA256: sha(phaseText),
    },
  };
}

test('progressive native stream route keeps ETag/304/cancel contract', async () => {
  const fx = progressiveWorkerFixture();
  const path = '/api/native-features?year=2026&level=province&province=all';
  const cold = await call(fx.env, path);
  assert.equal(cold.status, 200);
  const revision = cold.headers.get('x-ctamap-immutable-revision');
  const rootVersion = cold.headers.get('x-ctamap-root-version');
  assert.match(rootVersion || '', /^[0-9a-f]{64}$/);
  assert.ok(revision && new RegExp(`^${rootVersion}\\.[0-9a-f]{64}$`).test(revision));
  assert.equal(revision.includes('2026'), false, 'opaque revision must not expose scope/pins');
  assert.equal(cold.headers.get('etag'), `"${revision}"`);
  const text = await cold.text();
  assert.match(text, /"catalogueOnlyIds":\["p-110000"\].*"features":\[\n/s);
  const parsed = JSON.parse(text);
  assert.equal(parsed.features.length, 2);
  assert.deepEqual(parsed.catalogueOnlyIds, ['p-110000']);
  for (const key of ['rootIndexSha256', 'manifestSha256', 'fullScopeRegistrySha256', 'baselineDependency']) {
    assert.equal(Object.prototype.hasOwnProperty.call(parsed, key), false, `public body leaked ${key}`);
    assert.equal(text.includes(`"${key}"`), false, `public body leaked ${key}`);
  }

  fx.data.reset();
  const warm = await call(fx.env, path, { headers: { 'If-None-Match': `"${revision}"` } });
  assert.equal(warm.status, 304);
  assert.equal(await warm.text(), '');
  assert.equal(warm.headers.get('etag'), `"${revision}"`);
  assert.equal(fx.data.calls.some((key) => key.includes('/chunks/') || key.includes('/scopes/')), false);

  fx.data.reset();
  const streamed = await call(fx.env, path);
  const reader = streamed.body.getReader();
  const decoder = new TextDecoder();
  let seen = '';
  for (let i = 0; i < 80; i += 1) {
    const { value, done } = await reader.read();
    if (done) break;
    seen += decoder.decode(value, { stream: true });
    if (seen.includes('p-110000')) break;
  }
  assert.equal(seen.includes('p-110000'), true);
  assert.equal(fx.data.calls.includes(fx.chunkKeys[1]), false);
  await reader.cancel();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(fx.data.calls.includes(fx.chunkKeys[1]), false);
});


test('worker native meta: scoped route exposes year-index counts without geometry; legacy and unavailable years stay exact', async () => {
  const fx = progressiveWorkerFixture();
  fx.data.reset();
  const scoped = await call(fx.env, '/api/native-features-meta?year=2026&level=province');
  assert.equal(scoped.status, 200);
  assertPublicRead(scoped);
  const scopedEtag = scoped.headers.get('etag');
  assert.match(scopedEtag, /^"[^"]+"$/);
  const scopedWarm = await call(fx.env, '/api/native-features-meta?year=2026&level=province', {
    headers: { 'If-None-Match': scopedEtag },
  });
  assert.equal(scopedWarm.status, 304);
  assert.equal(await scopedWarm.text(), '');
  assert.equal(scopedWarm.headers.get('access-control-allow-origin'), '*');
  const body = await scoped.json();
  assert.equal(body.levelCounts.year, 2026);
  assert.equal(body.levelCounts.province, 2);
  assert.equal(body.scope000000.province, 0);
  assert.deepEqual(body.catalogueOnly, { province: 0, prefecture: null, county: null, total: 0 });
  assert.equal(body.bboxScopes.level, 'province');
  assert.equal(fx.data.calls.some((key) => key.includes('/chunks/') || key.includes('/scopes/') || key.includes('/shards/')), false);

  const legacy = await call(fx.env, '/api/native-features-meta');
  assert.equal(legacy.status, 200);
  const legacyBody = await legacy.json();
  assert.equal(Object.hasOwn(legacyBody, 'bboxScopes'), false);
  assert.equal(Object.hasOwn(legacyBody, 'levelCounts'), false);
  assert.equal(Object.hasOwn(legacyBody, 'catalogueOnly'), false);
  assert.equal(Object.hasOwn(legacyBody, 'scope000000'), false);

  const unavailable = await call(fx.env, '/api/native-features-meta?year=1999&level=province');
  assert.equal(unavailable.status, 404);
  const unavailableBody = await unavailable.json();
  assert.equal(unavailableBody.ok, false);
  assert.equal(Object.hasOwn(unavailableBody, 'levelCounts'), false);
});

// --- Full-history omitted-year normal Worker entry regression (clean-checkout synthetic R2/ASSETS fixture) ---
// The only fixed metadata is the public 11.5KB full-root index pin required by the production release map.
// Everything else (manifest, scope registry, 78-year thin history index, overlays, versions/current) is synthetic.
const FULL_HISTORY_ROOT_INDEX_B64 = [
  'eyJjb3ZlcmFnZSI6eyJjb21wbGV0ZSI6dHJ1ZSwiZnVsbENvdmVyYWdlIjp0cnVlLCJsZXZlbHMiOlsicHJvdmluY2UiLCJwcmVmZWN0dXJlIiwiY291bnR5',
  'Il0sIm1vZGUiOiJmdWxsIiwibm90TmF0aW9ud2lkZSI6ZmFsc2UsInllYXJzIjpbMTk0OSwxOTUwLDE5NTEsMTk1MiwxOTUzLDE5NTQsMTk1NSwxOTU2LDE5',
  'NTcsMTk1OCwxOTU5LDE5NjAsMTk2MSwxOTYyLDE5NjMsMTk2NCwxOTY1LDE5NjYsMTk2NywxOTY4LDE5NjksMTk3MCwxOTcxLDE5NzIsMTk3MywxOTc0LDE5',
  'NzUsMTk3NiwxOTc3LDE5NzgsMTk3OSwxOTgwLDE5ODEsMTk4MiwxOTgzLDE5ODQsMTk4NSwxOTg2LDE5ODcsMTk4OCwxOTg5LDE5OTAsMTk5MSwxOTkyLDE5',
  'OTMsMTk5NCwxOTk1LDE5OTYsMTk5NywxOTk4LDE5OTksMjAwMCwyMDAxLDIwMDIsMjAwMywyMDA0LDIwMDUsMjAwNiwyMDA3LDIwMDgsMjAwOSwyMDEwLDIw',
  'MTEsMjAxMiwyMDEzLDIwMTQsMjAxNSwyMDE2LDIwMTcsMjAxOCwyMDE5LDIwMjAsMjAyMSwyMDIyLDIwMjMsMjAyNCwyMDI1LDIwMjZdfSwiZm9ybWF0Ijoi',
  'Y3RhbWFwLW5hdGl2ZS1mZWF0dXJlcyIsImZ1bGxDb3ZlcmFnZSI6dHJ1ZSwib3ZlcmxheSI6bnVsbCwicHJlY2lzaW9uIjoibmF0aXZlIiwicHJldmlld09u',
  'bHkiOmZhbHNlLCJzY2hlbWFWZXJzaW9uIjoxLCJzY29wZSI6ImZ1bGwtbmF0aW9uYWwiLCJzaW1wbGlmaWVkIjpmYWxzZSwieWVhcnMiOnsiMTk0OSI6eyJi',
  'eXRlcyI6NTY3ODksImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTQ5Lmpzb24iLCJzaGEyNTYiOiJiYzU1MGNhODUxM2QzNzU2OTRlZmUxMDI2NGNm',
  'NjBjYTBjOWU1OGVmNjZkNzA3YmJjYzc2ODY3YjFmOTBkMDllIn0sIjE5NTAiOnsiYnl0ZXMiOjcxOTM2LCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgv',
  'MTk1MC5qc29uIiwic2hhMjU2IjoiYzU1YTgzOGEwYzkxYTgyNjA3ZWM4MDRmM2JjNWNlOGMwMDk0MjQ2M2QwMDQ3ODUxMTZmN2RjYzgzMjliNGVjZCJ9LCIx',
  'OTUxIjp7ImJ5dGVzIjo2ODk1OSwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5NTEuanNvbiIsInNoYTI1NiI6IjcxNjM3NmRhYTBiYjk3NzgzZDYz',
  'YWY5NjY2ZWI0M2JiZGNhZDYzZGIwNWYxYjk5MTEyMjdhNTZmY2E3NjEyYWYifSwiMTk1MiI6eyJieXRlcyI6NzUyNjMsImtleSI6Im5hdGl2ZS1mZWF0dXJl',
  'cy9pbmRleC8xOTUyLmpzb24iLCJzaGEyNTYiOiJhOTYzZWUwZGM1NmExNzQ0MjQxYTU1YTdjN2NhN2FlZmE1ZDhjOTA3YjIzZjA3NGZlMDc4ZTA3ZGVhNzQ3',
  'YmFkIn0sIjE5NTMiOnsiYnl0ZXMiOjUyMzgwLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk1My5qc29uIiwic2hhMjU2IjoiNjk0NDQzMzVjYjZm',
  'YTZkOWNjYWY5MjM1YmY2YTNhODdjOWExODUxYWM1ZWVhOWM4OTRlZTAzNzIxMDU3ZGM0MyJ9LCIxOTU0Ijp7ImJ5dGVzIjo0ODkyNSwia2V5IjoibmF0aXZl',
  'LWZlYXR1cmVzL2luZGV4LzE5NTQuanNvbiIsInNoYTI1NiI6IjkzNDBlZTYzMDI4NjhmNzlhMWRiYTY5MjAzM2MxZDU5ZmE3MWRjNzY1MTdkY2M1OWJiMjY1',
  'NzE0NzA0NWI1ZGIifSwiMTk1NSI6eyJieXRlcyI6Njg4OTQsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTU1Lmpzb24iLCJzaGEyNTYiOiJjYjhj',
  'MTU3MzU1NTdmYmU5MTgyOTQyZDA4Nzg3M2E4MDcxY2Y4NjFmYjQyNDhlMjEwOTgxNzhkMjM5ZjVhZjk1In0sIjE5NTYiOnsiYnl0ZXMiOjM0MzQ4LCJrZXki',
  'OiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk1Ni5qc29uIiwic2hhMjU2IjoiODdlY2U2NzJhYWU3ZjNjNGMwOTNmNDY3OTUwNGUyY2I4NDg4YTM4ZTg0NDNh',
  'OWE1YmU2YWJiNGJjYmM0MGFjYSJ9LCIxOTU3Ijp7ImJ5dGVzIjoyOTcyMiwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5NTcuanNvbiIsInNoYTI1',
  'NiI6IjJhMGVjMjNjYTg2ZjAyNjExOGEwZDc1MTljNTE1YzliZGI4NWM0MDFkYjViN2MzNGZlNzc3Mzg2NGNjYTUyOTEifSwiMTk1OCI6eyJieXRlcyI6MzM1',
  'MzksImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTU4Lmpzb24iLCJzaGEyNTYiOiJiNGQxYTMwZTk5MDc0ZmJjNmI1ZmQ2NjAyZDEyNDZiMTU1M2Uz',
  'MDU4YWI5OWI0MzIxNGRmZDA5MDRmNGJhMzllIn0sIjE5NTkiOnsiYnl0ZXMiOjI1MTkxLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk1OS5qc29u',
  'Iiwic2hhMjU2IjoiN2NmYzA1OWRkMGY0NjE2MzVhNDI1ZjE4MTQ0ODA0NDY4MTJkZTU5MTcwMzExNDg1ZjdmNjA2NGZlOTQ4ZWUxMCJ9LCIxOTYwIjp7ImJ5',
  'dGVzIjozMzMzMiwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5NjAuanNvbiIsInNoYTI1NiI6IjYxNTdkNjMyYzFlNDA3ZWRjYzYzOTdhOWRlNmJh',
  'NjE1ODU5ZjE3ZDI1Zjk1YmZiYWZkYmNjYjUwOGRjOTAzYTYifSwiMTk2MSI6eyJieXRlcyI6NDcyOTMsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8x',
  'OTYxLmpzb24iLCJzaGEyNTYiOiJiZjJlMWMwMzhlMTVmN2ZhMzk5MzhkM2IwOGI0MDQ5ZThkZDJjMjZkNjUwYzNjYWVlNGQzMjdlZDEyYmRmOGNmIn0sIjE5',
  'NjIiOnsiYnl0ZXMiOjQxMjE2LCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk2Mi5qc29uIiwic2hhMjU2IjoiM2MzZjU3NTE1NTYyNTRmZWJkZGM5',
  'YzMwMWM0MTY5MjZlNWU5YzI1NzZlMDQyODkwM2M1MGMxY2Y1Mjg5ZDVmNCJ9LCIxOTYzIjp7ImJ5dGVzIjozMzg3NSwia2V5IjoibmF0aXZlLWZlYXR1cmVz',
  'L2luZGV4LzE5NjMuanNvbiIsInNoYTI1NiI6IjVhMjk5YmFkMGE1NjY0ZmM1YTUxMTA2MGFlZGE2MjAxZWE0MGY5NGUzMjBhYzI0NTYxMmNlNWQzY2U1OTI4',
  'OWIifSwiMTk2NCI6eyJieXRlcyI6MjgwMDksImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTY0Lmpzb24iLCJzaGEyNTYiOiJjZDU1OTM0MWMxNzA2',
  'ZDA3OThiY2M5ZjU0NDY4NDRhZjFiYmZlOWFmNGU0NjZjM2U3NmFiNmZkN2E4NjY3MWE3In0sIjE5NjUiOnsiYnl0ZXMiOjI4MjQzLCJrZXkiOiJuYXRpdmUt',
  'ZmVhdHVyZXMvaW5kZXgvMTk2NS5qc29uIiwic2hhMjU2IjoiOGY3NjJjYzFiMzE2YmU1MTc3MzZkYmFmN2U0ZDFiOTU2ZThjMWFjY2E1ZWZhZGYwZjRjYmZj',
  'ZDI2MWExMGUxMSJ9LCIxOTY2Ijp7ImJ5dGVzIjoyNDg2Nywia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5NjYuanNvbiIsInNoYTI1NiI6IjZkZjhm',
  'Nzc3ODc2YjA1Y2MzZjFmNjdmM2E0OTJjOTliZTY4MzBjYmY3ZGU5YmQyNDZkNjg2OTNhNWU1ZGQ3NzkifSwiMTk2NyI6eyJieXRlcyI6MjQ3MDQsImtleSI6',
  'Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTY3Lmpzb24iLCJzaGEyNTYiOiJhNzhlMzk5OTM2ZTBiMGViNWYzYjI0MGQ1OTdjMDkxNmJiYjU4ZGNjMzVmZTI3',
  'NmY5YTVlNDRiOTRhZjM2N2M1In0sIjE5NjgiOnsiYnl0ZXMiOjI0ODg1LCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk2OC5qc29uIiwic2hhMjU2',
  'IjoiZDhjNGQzMjQ3NTkxZjgyNThlMzc5MWI1OTRhNDA1YmQxMjgwNjRhMzhmMDEzOWUxYTI4NmRiZTdmYWYwN2FhNyJ9LCIxOTY5Ijp7ImJ5dGVzIjoyODk3',
  'MCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5NjkuanNvbiIsInNoYTI1NiI6IjNlNWNhZGI4NzEwNmZmMDkwZjMxM2I0MDRmOGNlYTllMzAxZTlm',
  'MmIzYzljYThkMjA0M2U0N2I4OGFhNDY4MjIifSwiMTk3MCI6eyJieXRlcyI6MzAzNDEsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTcwLmpzb24i',
  'LCJzaGEyNTYiOiIzZDQwMWY3OWQ4OTM0ZjE0OTFlNzgwY2Y5MzljNmNlMjdmODBmMjM2NTRkNWJiNzNhNWVjNzFkNzE1YmNiMzY5In0sIjE5NzEiOnsiYnl0',
  'ZXMiOjI1NjIwLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk3MS5qc29uIiwic2hhMjU2IjoiMDY2ODJmNWVjY2I3MjYwMjllMTMyOTVkZjQyNDAx',
  'NWIwMGMwODRmYzM0MTU3ZjI1M2IyMTExMzk0MjgwNGU1MiJ9LCIxOTcyIjp7ImJ5dGVzIjoyNjA4OCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5',
  'NzIuanNvbiIsInNoYTI1NiI6IjcyMzhhMzg0MmRmZGQ3MmNiODZlYzY2NTBlYmI0OTk1OTU2YjMzYzkwYTA2NDI0YTBhODU1YzYyNGMwM2E4NDcifSwiMTk3',
  'MyI6eyJieXRlcyI6MjU2ODYsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTczLmpzb24iLCJzaGEyNTYiOiI0MDM4ZTI0MTE4MTg2ODc4NjU5Y2Fi',
  'YzNmMzc3MTZjOWUzZGY0ZTcxMWE5YTFjMzBiZDNhMTliMTQwN2RjMzYyIn0sIjE5NzQiOnsiYnl0ZXMiOjI1MTUyLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMv',
  'aW5kZXgvMTk3NC5qc29uIiwic2hhMjU2IjoiMGJlMjE1NjExMWVmYzNlN2U5NWQxOGNjNTBjYTI5YjZmNzY0NzRmYzg3MDE3Y2I2ZGZlMmU3ZDdhYzgwMjky',
  'MyJ9LCIxOTc1Ijp7ImJ5dGVzIjoyODIzMywia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5NzUuanNvbiIsInNoYTI1NiI6IjAzNTE5MmRjYzUwNTBm',
  'NzlkZDkwZGExY2QyZGNiNDNmYjU1MTFhNmU2NGVlYmNhYjVmY2E5NDljODkwOTU0MGIifSwiMTk3NiI6eyJieXRlcyI6MjUzNTQsImtleSI6Im5hdGl2ZS1m',
  'ZWF0dXJlcy9pbmRleC8xOTc2Lmpzb24iLCJzaGEyNTYiOiI3OWUyOGQxNDk0YmZjYTRkOGU2OGJhNDQ1YTI2OGExNGM0N2Q4OGM4MjlkMzU5MGM4NDlkM2Nl',
  'MGMxMWQxYmRhIn0sIjE5NzciOnsiYnl0ZXMiOjI1MzU0LCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk3Ny5qc29uIiwic2hhMjU2IjoiNWZiZTEz',
  'OGIyMjY4MDA4ZGY3YmM3MzEyMTE1NmQ0OWVkZjE5NDlmNDM1Njg3NDIwYmJkMTBlYmVkYjViNzg1YyJ9LCIxOTc4Ijp7ImJ5dGVzIjoyNTU1NCwia2V5Ijoi',
  'bmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5NzguanNvbiIsInNoYTI1NiI6IjI1MjU1YzUyNjQyNDRjNjUxM2I4NDFjYWU3OTMwMTMwZjA4Yjg5Y2U1NmU3Yjlj',
  'ZDY4ODY2NjM4OTExMDkxYWEifSwiMTk3OSI6eyJieXRlcyI6MjgzMDIsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTc5Lmpzb24iLCJzaGEyNTYi',
  'OiJmYThjZGNiOWY5N2RjOGIwYjE5YWZiY2M0ODAyZTkxNjgzZmY0ZjFlNDIzMWNkY2JjZDY2ZGJkNjM2ZDMyOGMzIn0sIjE5ODAiOnsiYnl0ZXMiOjE3NjE4',
  'LCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk4MC5qc29uIiwic2hhMjU2IjoiYTg5NDIyMjZiZjc5NjJkMjQxNTNiNzkzYTQzZGFhOTE3NWZlNDVh',
  'NDBiNTdmNTMzYzI2ODZkOWYzYzVkNTUwOSJ9LCIxOTgxIjp7ImJ5dGVzIjoxNzYyMSwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5ODEuanNvbiIs',
  'InNoYTI1NiI6ImFlNmI0Nzc3Y2E3OGQ2ODQ5OWQ4OWVhODU5OTk5M2UwMjU0NGZlODk5OGE0ZjM1MzZkNTJjNDJmODU0ODI1MDQifSwiMTk4MiI6eyJieXRl',
  'cyI6MTc2MTksImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTgyLmpzb24iLCJzaGEyNTYiOiJjN2M4NTUxYjJlMjRjOGIyN2NmZDAwOGNlZjc2ZDVl',
  'Y2Q2ZjQyNGQ3NjgxMTcyMmY2ZmFkNDMwNTk1YjIxYTExIn0sIjE5ODMiOnsiYnl0ZXMiOjE3NjIyLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk4',
  'My5qc29uIiwic2hhMjU2IjoiNTg2ZGI0OGE4ZmQyMGFkNzYxNDVmNjdlYzM4NjdiNGJjMGMyNzJjOTlhMzZkZjQ4YTlmZDMxNmY2YjlkOTAwZiJ9LCIxOTg0',
  'Ijp7ImJ5dGVzIjoxNzYyMCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5ODQuanNvbiIsInNoYTI1NiI6Ijg2MTFkZmI4MzY0YTA5OWIzYjA3NzUw',
  'MjllNzIxNDdiMjQyMDhmZjZhM2I2YzE1YzA1NDVhODM1ZDRlMGNmNGIifSwiMTk4NSI6eyJieXRlcyI6MTc2MjIsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9p',
  'bmRleC8xOTg1Lmpzb24iLCJzaGEyNTYiOiJkY2IwMWYyN2E3YTIzYTEwNjAxNzU3OWY4NDMxMDJjNWMwZjJhN2I5NzYxM2RjODlmYTljMDA1NDk2NDU4M2Jk',
  'In0sIjE5ODYiOnsiYnl0ZXMiOjE3NjIxLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk4Ni5qc29uIiwic2hhMjU2IjoiZGNlODBlZjNiNjc3ZTVj',
  'MGI1MDE1NDljZTM2OTk3MzE3ZDk1YzFlYzQ3NzAzOWRkNjJmYjIyMGQwZDdlZmQwNyJ9LCIxOTg3Ijp7ImJ5dGVzIjoxNzYyMywia2V5IjoibmF0aXZlLWZl',
  'YXR1cmVzL2luZGV4LzE5ODcuanNvbiIsInNoYTI1NiI6ImViNDYwZmIxMGIzZGVmMzk3YmM4NTcwMTc4NGYxNjg0YmYyOWJkMzZkMWE3NTc0YzAwMDQwMTA0',
  'YWEzMTRkNmMifSwiMTk4OCI6eyJieXRlcyI6MTc2MjQsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTg4Lmpzb24iLCJzaGEyNTYiOiI5MTZjN2U0',
  'YTkzYTg2NDk3Y2FjOTNlZWM3OTk5MDcyMzliMjQ3YjFhMzIxMTA4ZmIyODg5ZDBlNWYzNGRhNzhiIn0sIjE5ODkiOnsiYnl0ZXMiOjE4MjA1LCJrZXkiOiJu',
  'YXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk4OS5qc29uIiwic2hhMjU2IjoiMTgzNTZhNDdlNTQxYTEzMWRmZDc3ZmIxOTA4MjcwMzY3ZWVhNzkyM2ZjNGRlMDNj',
  'NjQxYjRkNzYxYmY4MGZhNSJ9LCIxOTkwIjp7ImJ5dGVzIjoyMDg4NCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5OTAuanNvbiIsInNoYTI1NiI6',
  'ImJhYWY0MGZkMzIxY2ZlMDQxMWY1MTViMjFjNTI3ZGI4ZjAzMDVmMmQxNDY2MDMxMzYzZDVjNGZkZGM5Mjg2MWEifSwiMTk5MSI6eyJieXRlcyI6MjA4ODQs',
  'ImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTkxLmpzb24iLCJzaGEyNTYiOiIwNjYzZTM4OGJhNjA4MGM5NTkyZWY4N2RkYzQ2YjU2OWJkZWNjOTNm',
  'OWI5YWNlZDhkNGQzNTEwZmFlMTgzMjhkIn0sIjE5OTIiOnsiYnl0ZXMiOjIwODg0LCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk5Mi5qc29uIiwi',
  'c2hhMjU2IjoiOGY0OTY2OWI0YWM3ZjFiNGJkN2Y1NGQwYzYwN2I0YzkwZjFkMWQyNDg5NWNhMDE5MjcxMjM4MWI5OGEzNzM1YSJ9LCIxOTkzIjp7ImJ5dGVz',
  'IjoyMDg4NCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5OTMuanNvbiIsInNoYTI1NiI6IjI2MDc5YTljOWQwNmM4OGUyMDRlMzgyYzMyZWJkOThi',
  'MTExYjZlMjZmNGM5Y2E2OTg1NTA2YWFjYjM4NWRhZGUifSwiMTk5NCI6eyJieXRlcyI6MjA5MjEsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTk0',
  'Lmpzb24iLCJzaGEyNTYiOiI3NWRhODJlOTExY2IzMTYzZWQ3MzljZjIyZjJmNjdlZjk3ZmNlZWViM2YyOTZlNTMxZDEzZjUwZDIyZDAxZmUzIn0sIjE5OTUi',
  'OnsiYnl0ZXMiOjE5MTMzLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMTk5NS5qc29uIiwic2hhMjU2IjoiZTk5MjYxODkzYTg0ZDU2MDA2NjEzZDFl',
  'NDk2ZTI5Y2RlN2U1NTUxZjRhYjliODM3ZjM4NDc3YTg4NWFkMDVkYiJ9LCIxOTk2Ijp7ImJ5dGVzIjoxOTEzNCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2lu',
  'ZGV4LzE5OTYuanNvbiIsInNoYTI1NiI6ImFkYzM2OGI4NmJhNDA2YWY1ZGEwZTI5Y2NhOGNmZjk0NzA4NjVhNWFjMWIxYmNhN2Q5NTM0YTRhZDQwNzVhYzUi',
  'fSwiMTk5NyI6eyJieXRlcyI6MjA1MjcsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8xOTk3Lmpzb24iLCJzaGEyNTYiOiJlOWZhNjE3MmRjYjA4YjQ3',
  'OGE2ZGQwZTYzZDQ4ZTBkMjU4NDQxNDMyNjI5MDMwMjFkZDBlNDNmZjBiOGIwNmQ1In0sIjE5OTgiOnsiYnl0ZXMiOjE5OTQxLCJrZXkiOiJuYXRpdmUtZmVh',
  'dHVyZXMvaW5kZXgvMTk5OC5qc29uIiwic2hhMjU2IjoiNDRjZDFhNjFkY2ExODljYjIzZjkyNTFhMjkwMTA2NWI3MDU0YmI1MDYwYWZhMGU3NGFkNmY1MWZi',
  'MzdmNjg3MiJ9LCIxOTk5Ijp7ImJ5dGVzIjoyMTY2MCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzE5OTkuanNvbiIsInNoYTI1NiI6ImE0ZjNmMjFi',
  'YmNkOTE5YmE4ZWE2MmE2MjIzZGMzZmE4OGRmN2QxNDA4MjdlMmJkZGEzZGNhNTAxMTBlNjNjNmQifSwiMjAwMCI6eyJieXRlcyI6MjEzMDcsImtleSI6Im5h',
  'dGl2ZS1mZWF0dXJlcy9pbmRleC8yMDAwLmpzb24iLCJzaGEyNTYiOiIyYjc4MzJkZGRjNzAwZDg3YmI5Y2ZkMjY4ODQ1NDIyNTZjNmFjM2NlZGY4NTdhY2I1',
  'ZWFjNTFlZTZiNjBkYWZhIn0sIjIwMDEiOnsiYnl0ZXMiOjIxMjMzLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMjAwMS5qc29uIiwic2hhMjU2Ijoi',
  'M2I1MmNjMjc2MTg0MmJkMDY1MjE4Njc0MjcxOTdhNjQwYWE2NzBjZjdhNjgyYTA1OGY3ZTAzNWIxNGUwMTgyNCJ9LCIyMDAyIjp7ImJ5dGVzIjoyMTIzMywi',
  'a2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzIwMDIuanNvbiIsInNoYTI1NiI6ImU3NzNhNzY5MGU5NDRjMGNhOThkMTMwZDkwY2UyOWJkOGIzM2UwZDFj',
  'NWYxYzNjMzQ3YmZiOTg5ODNjZThiZGMifSwiMjAwMyI6eyJieXRlcyI6MjEyMzMsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8yMDAzLmpzb24iLCJz',
  'aGEyNTYiOiIyMWU5NDYzY2VlMDMwOTk5YTQ3NjNmYWRmM2ZiYTQzZDA2OWI3Zjk0ZTdkYjc5NTc4MjNlOTU1OWZkZTQwNTAyIn0sIjIwMDQiOnsiYnl0ZXMi',
  'OjIxMjMzLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMjAwNC5qc29uIiwic2hhMjU2IjoiYjYzZTU2NTY1ZDI1MWM4MzQwM2U0NDIxOGZmMDYwZWFm',
  'YjJhMDI2NTY2MzU5YWE0Nzc5NTE1MDg0NWUyMjdjNCJ9LCIyMDA1Ijp7ImJ5dGVzIjoyMTIzMiwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzIwMDUu',
  'anNvbiIsInNoYTI1NiI6IjZlNmE4Mjk2MDk4MmVhZTY4ZmE0YzMzOTEwOGJlYTQ3MmYzZWM2ZTQwYTRkMWJkYjhlZWJiNmIzZmM2ODFhZWMifSwiMjAwNiI6',
  'eyJieXRlcyI6MjEyMzEsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8yMDA2Lmpzb24iLCJzaGEyNTYiOiJhMDBjNTQzNGU1NWI3ZGE0N2Q3YmQyYTVh',
  'NjJkOWRlZDk3MzAwOTE5NTEwNmE3OTdjYWVkNzQxZGNkMGJlYjM5In0sIjIwMDciOnsiYnl0ZXMiOjIxMjMxLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5k',
  'ZXgvMjAwNy5qc29uIiwic2hhMjU2IjoiMjRmMTQ4OGY5OGI5Y2FmM2M4OGU4NGEyMzg3MDRmOWJjOGZjMzdmOTUyZjExNThkZWZjNDJiNmM0YzczNDY5YSJ9',
  'LCIyMDA4Ijp7ImJ5dGVzIjoyMTIzMSwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzIwMDguanNvbiIsInNoYTI1NiI6ImJjNWQ5NDc5MTVkOGZlYjk0',
  'MWI4YzUxZDJkM2FmNTVhMzIxNTI0NmY1YzZiNzkyMGM0ODlhYWIyNzdmODhmMGEifSwiMjAwOSI6eyJieXRlcyI6MjEyMzEsImtleSI6Im5hdGl2ZS1mZWF0',
  'dXJlcy9pbmRleC8yMDA5Lmpzb24iLCJzaGEyNTYiOiI2ZmE4ZWIzY2FlNzcwMDQzYTE4NDBlNmU4YjhkMzg2MjNmNDEyNmU2YWM3NDRiZGMxN2FlNjA4YzQ0',
  'OTMwYWY3In0sIjIwMTAiOnsiYnl0ZXMiOjIxMjMxLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMjAxMC5qc29uIiwic2hhMjU2IjoiZGY1ZDE1N2U3',
  'NTFmMTI5Y2FiN2ZkMDRmNzQzNmM3NjNmMDM2MWZlNzYyNzQzNWZlYTBiM2ZlZmM2YzFhNjAwMCJ9LCIyMDExIjp7ImJ5dGVzIjoyMTIzMywia2V5IjoibmF0',
  'aXZlLWZlYXR1cmVzL2luZGV4LzIwMTEuanNvbiIsInNoYTI1NiI6ImI0YzNkZjdmYWEyOTU2YzdiMTM4MGNhYzA0ZGRkMzY5NTBjM2MyZTczOTcxOTViOWVk',
  'NDIzNzc0ZjI4MTI4OGMifSwiMjAxMiI6eyJieXRlcyI6MjEyMzMsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8yMDEyLmpzb24iLCJzaGEyNTYiOiI4',
  'ZDE4MGUxNWYzMWU5ZWZiMzViYTY3ZjBkMTljNWQ2ODYxNzRjNmVmZDU3NzVkYmQxMWVhY2Q2MGYxYzI4MzNmIn0sIjIwMTMiOnsiYnl0ZXMiOjIxMjM1LCJr',
  'ZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMjAxMy5qc29uIiwic2hhMjU2IjoiZTI5MjUwMGNlZWQ5MDg4NjBjODkwOWRhN2ZjZDIwYjMxNzcyNmIyNGU3',
  'NTkyOTI3NDYwYWJmNTA3MWFmMzA1MiJ9LCIyMDE0Ijp7ImJ5dGVzIjoyMTIzNCwia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzIwMTQuanNvbiIsInNo',
  'YTI1NiI6ImQ3ZTM2ZWZhNjIzY2NiZDgzNDQ1NTdhMDVlMGYzYTVkMjFlZmNjNDg1OGE0OGQ1OTI5MTljMWU4MGJmZGZjMWYifSwiMjAxNSI6eyJieXRlcyI6',
  'MjEyMzIsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8yMDE1Lmpzb24iLCJzaGEyNTYiOiI2MDk0ZjVlMTg0NWMwZTA4YjAxMmI4N2Y1NTg2YTdlNGFh',
  'NDQ4MWYyNGU0MmExY2JiNGIwNDc2NjZlMTY1YjNmIn0sIjIwMTYiOnsiYnl0ZXMiOjIxMjMzLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMjAxNi5q',
  'c29uIiwic2hhMjU2IjoiYzc4MTViN2YyM2E0NDQyOGM2YTZiMDQ5YmI0MTYxNjNlNjcxNzk3NjA5NDkwZDRjMjBiZmE1YmM0MGViNzdjNSJ9LCIyMDE3Ijp7',
  'ImJ5dGVzIjoyMTIzMywia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzIwMTcuanNvbiIsInNoYTI1NiI6IjRmNzczMzZjODMzNWEzNDRmNDczMTlhODZj',
  'OTFkMTkxZTg5NGVmNTkyOTBhYzY2YTQyNDVhYjAyZWE5ZTk0ODEifSwiMjAxOCI6eyJieXRlcyI6MjEyMzMsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRl',
  'eC8yMDE4Lmpzb24iLCJzaGEyNTYiOiJiZjhlYjE5ZmY1YTFjNGQxYTZiM2MyMzRlOGM0Mjk5ZmQwMjNhNmY2MjE2ZDdlNTNlMjIyYjhjMjA1ODhjMDM3In0s',
  'IjIwMTkiOnsiYnl0ZXMiOjIxMjMzLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMjAxOS5qc29uIiwic2hhMjU2IjoiODk0MGUyNTUxMDg0ZjFiN2Zm',
  'OWUyZjA0MDM4YzFmNzcxNzYyZmYyODQ0NGY5YmQzYzRjOTU1MDM4YTJlOWU3NyJ9LCIyMDIwIjp7ImJ5dGVzIjoyMTIzMywia2V5IjoibmF0aXZlLWZlYXR1',
  'cmVzL2luZGV4LzIwMjAuanNvbiIsInNoYTI1NiI6IjU4NmRmZDNhYmQxNWQ2NmEzM2Y5MDAwMGUyOGI1ZjQ2MTcwZTA2ODQyNmU0NjgxM2NiNmU3MGEwMDJm',
  'NGVmM2EifSwiMjAyMSI6eyJieXRlcyI6MjEyMzMsImtleSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8yMDIxLmpzb24iLCJzaGEyNTYiOiI2YzkyYTRkNjk4',
  'ZDdlZDYyODBiMjhkYjVkNmI5ZWYwYTJkZTVjMzZlMDMzNzU4NDAyNjc1MWY5YmQwNjMzMzhmIn0sIjIwMjIiOnsiYnl0ZXMiOjIxMjMzLCJrZXkiOiJuYXRp',
  'dmUtZmVhdHVyZXMvaW5kZXgvMjAyMi5qc29uIiwic2hhMjU2IjoiY2YwZjhmMWM0ZThiMjdhMDkzNzRlZmM3ZDkzN2E5ZTRlMmE1Y2M5Nzg5NmEwODUwOTI4',
  'NTkxYzYzMzAzNjBlNCJ9LCIyMDIzIjp7ImJ5dGVzIjoyMTIzMywia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzIwMjMuanNvbiIsInNoYTI1NiI6IjBi',
  'ZTc2OTAzNjhlYmEzNzFmZmU1OThmMGQyYjMxYjE2NDM1ZWM2MDQzYjgwZjM5NjIxN2VjYmVlNjQxNjA1NjAifSwiMjAyNCI6eyJieXRlcyI6MjEyMzMsImtl',
  'eSI6Im5hdGl2ZS1mZWF0dXJlcy9pbmRleC8yMDI0Lmpzb24iLCJzaGEyNTYiOiI4OTMzMzg0ZGQwMjlhNGUwMjRmMjBmMTYyZDRlNzg4ODRiZTljMmY1OTQ0',
  'Mjk4YTgzZDA0OGU1ZGI4YWNkZWNiIn0sIjIwMjUiOnsiYnl0ZXMiOjIxMjMzLCJrZXkiOiJuYXRpdmUtZmVhdHVyZXMvaW5kZXgvMjAyNS5qc29uIiwic2hh',
  'MjU2IjoiY2VmMmJiZjU0NzJlOTE1YTg3ZWRkYWYzYjBhNzcyODhmMTZjY2JlMzkwNzBlOWNiNmMxOTczMjBiNWQ0ODM0ZSJ9LCIyMDI2Ijp7ImJ5dGVzIjoy',
  'MTIzMywia2V5IjoibmF0aXZlLWZlYXR1cmVzL2luZGV4LzIwMjYuanNvbiIsInNoYTI1NiI6IjQwZjM3OTFlMDJkY2JjOGVmNjlmZmVmMDMyNTc5NjNmNzNi',
  'OTdhZTJkMzQ4ZDg0MGU5MDQ0NDc2ZThhZTZlYWYifX19'
].join('');
const FULL_HISTORY_VERSION = 'full-1949-2026-macau-composed-v1';
const FULL_HISTORY_SOURCE_MANIFEST_SHA = '6b237566265a666fb61a779185c14d5bef7ee3fcc6431e5cc46329a8d382fa68';
const FULL_HISTORY_OVERLAY_PREFIX = 'search-history/v1/';

function buildFullHistoryEnv() {
  const shaLocal = (value) => createHash('sha256').update(value).digest('hex');
  const rootBytes = Buffer.from(FULL_HISTORY_ROOT_INDEX_B64, 'base64');
  const root = JSON.parse(rootBytes.toString('utf8'));
  const rootSha = shaLocal(rootBytes);
  const yearsList = Array.from({ length: 78 }, (_, i) => 1949 + i);
  const registryYears = {};
  for (const year of yearsList) {
    registryYears[String(year)] = {
      province: { provinceCodes: ['110000'], scopeKeys: ['110000', 'all'], allScope: 'all' },
      prefecture: { provinceCodes: ['110000'], scopeKeys: ['110000'] },
      county: { provinceCodes: ['110000'], scopeKeys: ['110000'] },
    };
  }
  const registry = {
    schema: 'ctamap-native-full-scope-registry-v1',
    firstYear: 1949,
    lastYear: 2026,
    levels: ['province', 'prefecture', 'county'],
    rootIndex: { key: 'native-features/index.json', bytes: rootBytes.length, sha256: rootSha },
    years: registryYears,
  };
  const registryText = JSON.stringify(registry);
  const registrySha = shaLocal(registryText);
  const files = [{ key: 'native-features/index.json', bytes: rootBytes.length, sha256: rootSha }];
  for (const year of yearsList) {
    const yearRecord = root.years[String(year)];
    files.push({ key: yearRecord.key, bytes: yearRecord.bytes, sha256: yearRecord.sha256 });
    for (const [level, scope] of [['province', 'all'], ['province', '110000'], ['prefecture', '110000'], ['county', '110000']]) {
      files.push({ key: `native-features/scopes/${year}/${level}/${scope}.json`, bytes: 1, sha256: '0'.repeat(64) });
    }
  }
  const totalBytes = files.reduce((sum, item) => sum + item.bytes, 0);
  const scopeCount = files.filter((item) => item.key.includes('/scopes/')).length;
  const manifest = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    entryIndex: { key: 'native-features/index.json', bytes: rootBytes.length, sha256: rootSha },
    scope: root.scope,
    fullCoverage: true,
    overlay: null,
    coverage: root.coverage,
    years: yearsList.map(String),
    levels: ['province', 'prefecture', 'county'],
    files,
    shardCount: 0,
    scopeCount,
    totalBytes,
    fullScopeRegistry: {
      key: '.native-features-full-scope-registry.json',
      bytes: encoder.encode(registryText).byteLength,
      sha256: registrySha,
    },
  };
  const manifestText = JSON.stringify(manifest);

  // Synthetic single-row 78-year thin history index (public 8 fields only, no geometry).
  const mask = Buffer.alloc(10);
  const bit = 2026 - 1949;
  mask[Math.floor(bit / 8)] |= 1 << (bit % 8);
  const shardRows = [[0, '110000', 0, 0, 0, 2026, 'f-2026', mask.toString('base64')]];
  const shardText = JSON.stringify({ rows: shardRows });
  const shardSha = shaLocal(shardText);
  const shardKey = `objects/${shardSha}.json`;
  const directory = {
    schema: 'ctamap.search-history-index.v1',
    format: 'synthetic-flat-v1',
    firstYear: 1949,
    lastYear: 2026,
    years: yearsList,
    names: ['北京市'],
    nameStart: [0],
    nameCount: [1],
    codes: { 110000: [0] },
    provinces: [['110000', '北京市']],
    kinds: ['直辖市'],
    shards: [{
      index: 0, start: 0, end: 1, count: 1, key: shardKey,
      sha256: shardSha, bytes: encoder.encode(shardText).byteLength,
    }],
    recordCount: 1,
    identityGroupCount: 1,
    sameYearRepresentativeRecords: 0,
  };
  const directoryText = JSON.stringify(directory);
  const directorySha = shaLocal(directoryText);
  const directoryKey = `objects/${directorySha}.json`;
  const historyManifest = {
    schema: 'ctamap.search-history-index-manifest.v1',
    indexVersion: 'synthetic-v1',
    version: FULL_HISTORY_VERSION,
    pins: {
      version: FULL_HISTORY_VERSION,
      sourceManifestSha256: FULL_HISTORY_SOURCE_MANIFEST_SHA,
      rootIndexSha256: rootSha,
    },
    layout: {
      contentAddressed: true,
      directory: {
        key: directoryKey, sha256: directorySha,
        bytes: encoder.encode(directoryText).byteLength,
      },
      shards: [{
        index: 0, start: 0, end: 1, count: 1, key: shardKey,
        sha256: shardSha, bytes: encoder.encode(shardText).byteLength,
      }],
      overlaySchema: 'ctamap.search-history-overlay.v1',
      overlayKeyPattern: 'overlays/{activeVersion}.json',
    },
  };
  const historyManifestText = JSON.stringify(historyManifest);
  const historyManifestSha = shaLocal(historyManifestText);

  const data = new FakeR2();
  data.put('native-features/index.json', rootBytes);
  data.put('.native-features-manifest.json', manifestText);
  data.put('.native-features-full-scope-registry.json', registryText);
  const assets = new FakeAssets();
  const assetPrefix = `/search-history/${rootSha}/`;
  assets.files.set(`${assetPrefix}manifest.json`, historyManifestText);
  assets.files.set(`${assetPrefix}${directoryKey}`, directoryText);
  assets.files.set(`${assetPrefix}${shardKey}`, shardText);
  const env = {
    DATA: data,
    ASSETS: assets,
    NATIVE_FULL_SCOPE_REGISTRY_SHA256: registrySha,
    SEARCH_HISTORY_MANIFEST_SHA256: historyManifestSha,
  };
  return {
    env, data, assets, shaLocal, rootSha, baseVersion: shaLocal(`manifest:${shaLocal(manifestText)}:root:${rootSha}`),
  };
}

function putFullHistoryVersion(fx, { scopes = {}, parentVersion = null } = {}) {
  const version = {
    schema: 'ctamap-native-feature-updates-v1',
    baseVersion: fx.baseVersion,
    parentVersion,
    scopes,
  };
  const text = JSON.stringify(version);
  const versionSha = fx.shaLocal(text);
  fx.data.put(`native-features/updates/versions/${versionSha}.json`, text);
  return versionSha;
}

function putFullHistoryCurrent(fx, { generation, version, activatedVersions }) {
  fx.data.put('native-features/updates/current.json', JSON.stringify({
    schema: 'ctamap-native-feature-updates-v1',
    generation,
    version,
    activatedVersions: activatedVersions ?? [version],
  }));
}

function fullHistoryScopeRefs(fx) {
  const manifest = {
    schema: 'ctamap-native-feature-update-manifest-v1',
    year: 2026,
    level: 'province',
    base: { baseVersion: fx.baseVersion, rootIndexSha256: fx.rootSha, manifestSha256: null },
    patches: [],
  };
  const text = JSON.stringify(manifest);
  const digest = fx.shaLocal(text);
  const key = `native-features/updates/manifests/2026/province/${digest}.json`;
  fx.data.put(key, text);
  return { '2026/province': { key, bytes: encoder.encode(text).byteLength, sha256: digest } };
}

function fullHistoryEmptyOverlay(fx, activeVersion) {
  return {
    schema: 'ctamap.search-history-overlay.v1',
    format: 'reprojected-from-prior-image-v1',
    version: FULL_HISTORY_VERSION,
    sourceManifestSha256: FULL_HISTORY_SOURCE_MANIFEST_SHA,
    baseRootIndexSha256: fx.rootSha,
    baseVersion: fx.baseVersion,
    activeVersion,
    changesSha256: fx.shaLocal(`empty:${activeVersion}`),
    suppressIdentities: [],
    rows: [],
  };
}

async function fullHistorySearch(env, term = '110000') {
  const response = await call(env, `/api/search?q=${encodeURIComponent(term)}`);
  return { status: response.status, body: await json(response) };
}

test('full-history omitted-year: current absent serves original base history without overlay read', async () => {
  const fx = buildFullHistoryEnv();
  const result = await fullHistorySearch(fx.env);
  assert.equal(result.status, 200);
  const beijing = result.body.results.find((item) => item.name === '北京市' && item.level === 'province');
  assert.ok(beijing);
  assert.equal(beijing.code, '110000');
  assert.equal(beijing.year, 2026);
  assert.deepEqual(Object.keys(beijing).sort(), [
    'code', 'featureId', 'kind', 'level', 'name', 'provinceCode', 'provinceName', 'year',
  ]);
  assert.equal(fx.data.calls.some((key) => key.includes('/overlays/')), false);
});

test('full-history omitted-year: empty-scopes base current serves original base history without overlay read', async () => {
  const fx = buildFullHistoryEnv();
  const baseVersionSha = putFullHistoryVersion(fx, { scopes: {} });
  putFullHistoryCurrent(fx, { generation: 1, version: baseVersionSha });
  const result = await fullHistorySearch(fx.env);
  assert.equal(result.status, 200);
  const beijing = result.body.results.find((item) => item.name === '北京市' && item.level === 'province');
  assert.ok(beijing);
  assert.equal(beijing.code, '110000');
  assert.equal(beijing.year, 2026);
  assert.equal(fx.data.calls.some((key) => key.includes('/overlays/')), false);
});

test('full-history omitted-year: non-empty active version without overlay stays 503 (fail closed)', async () => {
  const fx = buildFullHistoryEnv();
  const nonEmptySha = putFullHistoryVersion(fx, { scopes: fullHistoryScopeRefs(fx) });
  putFullHistoryCurrent(fx, { generation: 1, version: nonEmptySha });
  const result = await fullHistorySearch(fx.env);
  assert.equal(result.status, 503);
  assert.match(JSON.stringify(result.body), /全历史搜索索引暂不可用|history_index_unavailable/);
  assert.equal(fx.data.calls.some((key) => key.includes(`/overlays/${nonEmptySha}.json`)), true);
});

test('full-history omitted-year: rollback current to empty-scopes base restores base history and retains old overlay', async () => {
  const fx = buildFullHistoryEnv();
  const baseVersionSha = putFullHistoryVersion(fx, { scopes: {} });
  const nonEmptySha = putFullHistoryVersion(fx, {
    scopes: fullHistoryScopeRefs(fx), parentVersion: baseVersionSha,
  });
  const overlayKey = `${FULL_HISTORY_OVERLAY_PREFIX}${fx.rootSha}/overlays/${nonEmptySha}.json`;
  fx.data.put(overlayKey, JSON.stringify(fullHistoryEmptyOverlay(fx, nonEmptySha)));
  putFullHistoryCurrent(fx, {
    generation: 2, version: nonEmptySha, activatedVersions: [baseVersionSha, nonEmptySha],
  });
  let result = await fullHistorySearch(fx.env);
  assert.equal(result.status, 200);
  assert.equal(fx.data.calls.includes(overlayKey), true);
  putFullHistoryCurrent(fx, {
    generation: 3, version: baseVersionSha, activatedVersions: [nonEmptySha, baseVersionSha],
  });
  fx.data.calls = [];
  fx.assets.calls = [];
  result = await fullHistorySearch(fx.env);
  assert.equal(result.status, 200);
  const beijing = result.body.results.find((item) => item.name === '北京市' && item.level === 'province');
  assert.ok(beijing);
  assert.equal(beijing.year, 2026);
  assert.equal(fx.data.calls.some((key) => key.includes('/overlays/')), false);
  assert.equal(fx.data.entries.has(overlayKey), true, 'old non-empty overlay must remain retained');
});
