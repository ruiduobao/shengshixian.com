import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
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
  [['', 'home', 'readme.txt'].join('/')]: 'home',
  '/crowd/index.html': '<!doctype html><title>众包工作台</title>',
  '/pages/d35ae5/index.html': '<!doctype html><title>数据下载</title>',
  '/en/pages/d35ae5/index.html': '<!doctype html><title>Data Download</title>',
  '/blog/index.html': '<!doctype html><title>博客</title>',
  '/img/logo.png': 'PNGDATA',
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

test('years/catalog/features/search follow the local public API contract', async () => {
  const { env } = makeEnv();

  let res = await call(env, '/api/years');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { years: [2025, 2026] });
  assert.equal(res.headers.get('cache-control'), 'no-store');
  assert.match(res.headers.get('content-type'), /^application\/json/);
  assertNoCors(res);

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
  assertNoCors(res);

  res = await call(env, '/api/catalog?year=2025');
  assert.equal(res.status, 404);
  assert.deepEqual(await json(res), { error: '未找到该年份的目录' });

  for (const bad of ['/api/catalog', '/api/catalog?year=1948', '/api/catalog?year=2027',
    '/api/catalog?year=abcd', '/api/catalog?year=2026&year=2025']) {
    res = await call(env, bad);
    assert.equal(res.status, 400, bad);
    assert.equal((await json(res)).error, 'year 必须是 1949 至 2026 的四位年份');
  }

  res = await call(env, '/api/features?year=2026&level=province&province=all');
  assert.equal(res.status, 200);
  let fc = await json(res);
  assert.equal(fc.type, 'FeatureCollection');
  assert.equal(fc.features.length, 2);
  assertNoCors(res);

  res = await call(env, '/api/features?year=2026&level=prefecture&province=110000');
  assert.equal(res.status, 200);
  fc = await json(res);
  assert.equal(fc.features[0].properties.featureId, 'd-110100');

  res = await call(env, '/api/features?year=2026&level=county&province=110000');
  assert.equal(res.status, 200);
  fc = await json(res);
  assert.deepEqual(Object.keys(fc.features[0].properties), [
    'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
  ]);

  res = await call(env, '/api/features?year=2026&level=county&province=110000');
  assert.equal(res.status, 200);
  res = await call(env, '/api/features?year=2026&level=county&province=120000');
  assert.equal(res.status, 404);

  // Legal empty feature code (for example 1980) stays empty; never fabricated.
  res = await call(env, '/api/features?year=2026&level=county&province=650000');
  assert.equal(res.status, 200);
  fc = await json(res);
  assert.equal(fc.features[0].properties.code, '');
  res = await call(env, '/api/search?year=2026&q=' + encodeURIComponent('云林'));
  assert.equal(res.status, 200);
  const emptyCode = (await json(res)).results;
  assert.equal(emptyCode.length, 1);
  assert.equal(emptyCode[0].code, '');
  assert.equal(emptyCode[0].name, '云林县');

  for (const [bad, error] of [
    ['/api/features', 'year 必须是 1949 至 2026 的四位年份'],
    ['/api/features?year=2026&level=town&province=all', 'level 必须是 province、prefecture 或 county'],
    ['/api/features?year=2026&level=province&province=110000', '省级层仅支持 province=all'],
    ['/api/features?year=2026&level=province&province=12345', 'province 必须是六位省级代码，或省级层的 all'],
    ['/api/features?year=2026&level=province&province=', '缺少 province 参数'],
    ['/api/features?year=2026&level=prefecture', '缺少 province 参数'],
    ['/api/features?year=2026&level=county&province=allx', 'province 必须是六位省级代码，或省级层的 all'],
    ['/api/features?year=2026&level=county&province=all&province=all', 'province 必须是六位省级代码，或省级层的 all'],
  ]) {
    res = await call(env, bad);
    assert.equal(res.status, 400, bad);
    assert.equal((await json(res)).error, error);
  }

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

test('files/download are gated by downloads/index.json and never expose research data', async () => {
  const { env, data } = makeEnv();

  let res = await call(env, '/api/files');
  assert.equal(res.status, 200);
  assertNoCors(res);
  assert.deepEqual(await json(res), {
    files: [{
      year: 2026,
      bytes: GPKG_2026.length,
      version: 'public-simplified',
      url: '/api/download?year=2026',
      sha256: GPKG_SHA,
      formats: { kml: { size: 111 }, shp: { size: 222 }, geojson: { size: 333 } },
    }],
  });
  assert.equal(JSON.stringify(await call(env, '/api/files').then((r) => r.json())).includes('neilingding-island'), false);

  data.reset();
  res = await call(env, '/api/download?year=2026');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('content-type'), 'application/geopackage+sqlite3');
  assert.equal(res.headers.get('content-length'), String(GPKG_2026.length));
  assert.equal(res.headers.get('x-ctamap-version'), 'public-simplified');
  assert.equal(res.headers.get('x-ctamap-year'), '2026');
  assert.equal(res.headers.get('x-ctamap-revision'), null);
  assert.equal(res.headers.get('x-ctamap-layers'), 'province,prefecture,county');
  assert.equal(res.headers.get('content-disposition'), 'attachment; filename="CTAmap_2026_public-simplified.gpkg"');
  const body = new Uint8Array(await res.arrayBuffer());
  assert.deepEqual(body, GPKG_2026);
  assert.equal(createHash('sha256').update(body).digest('hex'), GPKG_SHA);
  for (const [name, value] of res.headers) {
    assert.doesNotMatch(`${name}: ${value}`, /revision|neilingding/i);
  }
  assert.ok(data.calls.includes('downloads/index.json'));
  assert.ok(data.calls.includes('downloads/T2026.gpkg'));

  // Year not listed in index: 404 even though decoy gpkg objects exist.
  data.reset();
  res = await call(env, '/api/download?year=2025');
  assert.equal(res.status, 404);
  assert.equal((await json(res)).error, '未找到 2025 年的 GPKG 文件');
  assert.equal(data.calls.includes('downloads/T2025.gpkg'), false);
  assert.equal(data.calls.includes('T2026.gpkg'), false);

  for (const bad of ['/api/download', '/api/download?year=1948', '/api/download?year=abcd']) {
    res = await call(env, bad);
    assert.equal(res.status, 400, bad);
    assert.equal((await json(res)).error, 'year 必须是 1949 至 2026 的四位年份');
  }

  // Missing index: no files, and download refuses without touching gpkg keys.
  const noIndexEntries = buildData();
  delete noIndexEntries['downloads/index.json'];
  const noIndex = new FakeR2(noIndexEntries);
  const noIndexEnv = { DATA: noIndex, ASSETS: env.ASSETS };
  res = await call(noIndexEnv, '/api/files');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { files: [] });
  noIndex.reset();
  res = await call(noIndexEnv, '/api/download?year=2026');
  assert.equal(res.status, 404);
  assert.equal(noIndex.calls.includes('downloads/T2026.gpkg'), false);

  // Indexed year whose object is missing: 404, no fallback to research keys.
  const missingObjectEntries = buildData();
  missingObjectEntries['downloads/index.json'] = {
    files: [{
      year: 2025,
      bytes: 10,
      version: 'public-simplified',
      url: '/api/download?year=2025',
      sha256: '0'.repeat(64),
    }],
  };
  delete missingObjectEntries['downloads/T2025.gpkg'];
  const missingObject = new FakeR2(missingObjectEntries);
  res = await call({ DATA: missingObject, ASSETS: env.ASSETS }, '/api/download?year=2025');
  assert.equal(res.status, 404);
  assert.equal((await json(res)).error, '未找到 2025 年的 GPKG 文件');

  // Corrupt index fails closed.
  const badIndex = new FakeR2({ 'downloads/index.json': '{broken' });
  res = await call({ DATA: badIndex, ASSETS: env.ASSETS }, '/api/files');
  assert.equal(res.status, 503);
  assert.equal((await json(res)).error, '下载索引暂不可用');

  const badRevision = new FakeR2({
    'downloads/index.json': {
      files: [{
        year: 2026,
        bytes: 1,
        version: 'public-simplified',
        url: '/api/download?year=2026',
        revision: '../escape',
      }],
    },
  });
  res = await call({ DATA: badRevision, ASSETS: env.ASSETS }, '/api/files');
  assert.equal(res.status, 503);
  assert.equal((await json(res)).error, '下载索引暂不可用');
});

test('files reject invalid annual size indexes', async () => {
  for (const sizes of ['{broken', {}, { 2026: { kml: 1, shp: 2 } },
    { 2026: { kml: 1, shp: -1, geojson: 3 } },
    { 2026: { kml: 1, shp: 2, geojson: '3' } }]) {
    const entries = buildData();
    entries['annual-formats/sizes.json'] = sizes;
    const res = await call({ DATA: new FakeR2(entries) }, '/api/files');
    assert.equal(res.status, 503);
  }
});

test('legacy R2 without sizes preserves files, downloads, and other APIs', async () => {
  const entries = buildData();
  delete entries['annual-formats/sizes.json'];
  entries['annual-formats/2026/kml.zip'] = encoder.encode('zip data');
  const data = new FakeR2(entries);
  const env = { DATA: data };
  let res = await call(env, '/api/files');
  assert.equal(res.status, 200);
  assert.deepEqual((await res.json()).files, [{
    year: 2026, bytes: GPKG_2026.length, version: 'public-simplified',
    url: '/api/download?year=2026', sha256: GPKG_SHA, formats: {},
  }]);
  for (const path of ['/api/years', '/api/catalog?year=2026',
    '/api/features?year=2026&level=province&province=all', '/api/search?year=2026&q=北京']) {
    data.reset();
    res = await call(env, path);
    assert.equal(res.status, 200, path);
    assert.equal(data.calls.includes('annual-formats/sizes.json'), false, path);
  }
  for (const format of ['gpkg', 'kml']) {
    const path = `/api/download?year=2026&format=${format}`;
    data.reset();
    res = await call(env, path);
    assert.equal(res.status, 200, path);
    const expected = format === 'gpkg' ? GPKG_2026 : encoder.encode('zip data');
    assert.deepEqual(new Uint8Array(await res.arrayBuffer()), expected);
    assert.equal(data.calls.includes('annual-formats/sizes.json'), false);
    res = await call(env, path, { method: 'HEAD' });
    assert.equal(res.status, 200, path);
    assert.equal(res.headers.get('content-length'), String(expected.length));
    assert.equal((await res.arrayBuffer()).byteLength, 0);
  }
  res = await call(env, '/api/download?year=2025&format=kml', { method: 'HEAD' });
  assert.equal(res.status, 404);
  assert.equal((await res.arrayBuffer()).byteLength, 0);
});

test('download HEAD errors have no body and Allow advertises both methods', async () => {
  const cases = [
    [{}, '/api/download?year=2026'],
    [{ DATA: new FakeR2({ 'downloads/index.json': '{broken' }) }, '/api/download?year=2026'],
    [{ DATA: { async get() { throw new Error('unavailable'); } } }, '/api/download?year=2026&format=shp'],
    [{ DATA: { async get() {}, async head() { throw new Error('unavailable'); } } }, '/api/download?year=2026&format=shp'],
  ];
  for (const [env, path] of cases) {
    const res = await call(env, path, { method: 'HEAD' });
    assert.equal(res.status, 503, path);
    assert.match(res.headers.get('content-type'), /^application\/json/);
    assert.equal(res.headers.get('cache-control'), 'no-store');
    assert.equal(res.body, null);
  }
  const res = await call(makeEnv().env, '/api/download?year=2026', { method: 'POST' });
  assert.equal(res.status, 405);
  assert.equal(res.headers.get('allow'), 'GET, HEAD');
});

test('download HEAD uses R2 metadata without reading the ZIP body', async () => {
  const calls = [];
  const data = {
    async head(key) { calls.push(['head', key]); return { size: 1234 }; },
    async get(key) { calls.push(['get', key]); throw new Error('unexpected body read'); },
  };
  const res = await call({ DATA: data }, '/api/download?year=2026&format=shp', { method: 'HEAD' });
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('content-length'), '1234');
  assert.equal((await res.arrayBuffer()).byteLength, 0);
  assert.deepEqual(calls, [['head', 'annual-formats/2026/shp.zip']]);
});

test('files report the actual ZIP sizes for all 78 release years', async (t) => {
  const release = new URL('../runtime/cloud-release/', import.meta.url);
  if (!existsSync(new URL('downloads/index.json', release)) || !existsSync(new URL('annual-formats/sizes.json', release))) {
    t.skip('local release data is not available');
    return;
  }
  const index = JSON.parse(readFileSync(new URL('downloads/index.json', release), 'utf8'));
  const sizes = JSON.parse(readFileSync(new URL('annual-formats/sizes.json', release), 'utf8'));
  const data = new FakeR2({ 'downloads/index.json': index, 'annual-formats/sizes.json': sizes });
  const res = await call({ DATA: data }, '/api/files');
  assert.equal(res.status, 200);
  const { files } = await res.json();
  assert.equal(files.length, 78);
  assert.deepEqual(data.calls, ['downloads/index.json', 'annual-formats/sizes.json']);
  for (let year = 1949; year <= 2026; year++) {
    const file = files[year - 1949];
    assert.equal(file.year, year);
    for (const format of ['kml', 'shp', 'geojson']) {
      assert.equal(file.formats[format].size, statSync(new URL(`annual-formats/${year}/${format}.zip`, release)).size);
    }
    const original = index.files.find((item) => item.year === year);
    assert.equal(file.bytes, original.bytes);
    assert.equal(file.version, original.version);
    assert.equal(file.sha256, original.sha256);
  }
});

test('download serves only the requested annual format and rejects invalid requests', async () => {
  const { env, data } = makeEnv();
  for (const format of ['shp', 'kml', 'geojson']) {
    const bytes = encoder.encode(`zip content ${format}`);
    data.put(`annual-formats/2025/${format}.zip`, bytes);
    data.reset();
    const res = await call(env, `/api/download?year=2025&format=${format}`);
    assert.equal(res.status, 200);
    assert.equal(res.headers.get('content-type'), 'application/zip');
    assert.equal(res.headers.get('content-length'), String(bytes.length));
    assert.equal(res.headers.get('content-disposition'), `attachment; filename="CTAmap_2025_${format.toUpperCase()}.zip"`);
    assert.equal(res.headers.get('x-content-type-options'), 'nosniff');
    assert.deepEqual(new Uint8Array(await res.arrayBuffer()), bytes);
    assert.deepEqual(data.calls, [`annual-formats/2025/${format}.zip`]);
  }
  data.reset();
  let res = await call(env, '/api/download?year=2026&format=gpkg');
  assert.equal(res.status, 200);
  assert.deepEqual(new Uint8Array(await res.arrayBuffer()), GPKG_2026);
  assert.deepEqual(data.calls, ['downloads/index.json', 'downloads/T2026.gpkg']);

  for (const query of ['format=', 'format=GPKG', 'format=pdf', 'format=../gpkg',
    'format=shp&format=gpkg', 'format=gpkg&format=gpkg']) {
    data.reset();
    res = await call(env, `/api/download?year=2026&${query}`);
    assert.equal(res.status, 400, query);
    assert.deepEqual(data.calls, []);
  }
  for (const query of ['format=shp', 'format=kml', 'format=geojson']) {
    data.reset();
    res = await call(env, `/api/download?year=2026&${query}`);
    assert.equal(res.status, 404, query);
    assert.match(res.headers.get('content-type'), /^application\/json/);
    assert.deepEqual(data.calls, [`annual-formats/2026/${query.slice(7)}.zip`]);
  }
  data.reset();
  res = await call(env, '/api/download?year=2026&year=2025&format=shp');
  assert.equal(res.status, 400);
  assert.deepEqual(data.calls, []);
  res = await call({}, '/api/download?year=2026&format=shp');
  assert.equal(res.status, 503);
  res = await call({ DATA: { async get() { throw new Error('secret'); } } }, '/api/download?year=2026&format=kml');
  assert.equal(res.status, 503);
  assert.doesNotMatch(JSON.stringify(await json(res)), /secret/);
});

test('island revision metadata is accepted internally but never exposed by API', async () => {
  const { env } = makeEnv();

  let res = await call(env, '/api/files');
  assert.equal(res.status, 200);
  const filesPayload = await json(res);
  assert.equal(JSON.stringify(filesPayload).includes('neilingding-island'), false);
  assert.deepEqual(Object.keys(filesPayload.files[0]), [
    'year', 'bytes', 'version', 'url', 'sha256', 'formats',
  ]);

  res = await call(env, '/api/catalog?year=2026');
  assert.equal(res.status, 200);
  const catalog = await json(res);
  assert.equal(Object.prototype.hasOwnProperty.call(catalog, 'revision'), false);

  res = await call(env, '/api/download?year=2026');
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('x-ctamap-revision'), null);
  assert.equal(res.headers.get('content-disposition'),
    'attachment; filename="CTAmap_2026_public-simplified.gpkg"');
  assert.deepEqual(new Uint8Array(await res.arrayBuffer()), GPKG_2026);
});

test('missing or malformed R2 data fails closed without leaking details', async () => {
  const { env, assets } = makeEnv();
  const empty = { DATA: new FakeR2({}), ASSETS: assets };
  let res = await call(empty, '/api/years');
  assert.equal(res.status, 503);
  assert.deepEqual(Object.keys(await json(res)), ['error']);
  res = await call(empty, '/api/catalog?year=2026');
  assert.equal(res.status, 404);
  res = await call(empty, '/api/files');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { files: [] });
  res = await call(empty, '/api/download?year=2026');
  assert.equal(res.status, 404);

  const broken = new FakeR2({
    'manifest.json': '{not json',
    'packages/2026/catalog.json': '[]',
    'packages/2026/features/province/all.json': '{"type":"FeatureCollection"}',
    'packages/2026/search.json': '{"results":{}}',
  });
  const brokenEnv = { DATA: broken, ASSETS: assets };
  for (const path of ['/api/years', '/api/catalog?year=2026',
    '/api/features?year=2026&level=province&province=all', '/api/search?year=2026&q=a']) {
    const response = await call(brokenEnv, path);
    assert.equal(response.status, 503, path);
    const payload = await json(response);
    assert.deepEqual(Object.keys(payload), ['error']);
  }

  res = await call({ ASSETS: assets }, '/api/years');
  assert.equal(res.status, 503);
  res = await call(env, '/api/catalog?year=2026');
  assert.equal(res.status, 200);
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

  // Unknown paths must not SPA-fallback to the homepage.
  for (const path of ['/__ctamap_compat_missing__/', '/archives/', '/nope', '/some/deep/path']) {
    res = await call(env, path);
    assert.equal(res.status, 404, path);
    assert.equal((await res.text()).includes('id="app"'), false, path);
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

function setupDatabase() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY, role TEXT, disabled INTEGER);
    CREATE TABLE sessions(hash TEXT PRIMARY KEY, user_id TEXT, expires_at TEXT);`);
  sql.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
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
  };
  const token = 'a'.repeat(43);
  sql.prepare('INSERT INTO users VALUES(?,?,0)').run('alice', 'user');
  sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
    createHash('sha256').update(token).digest('hex'), 'alice', '2099-01-01T00:00:00.000Z',
  );
  return { sql, db, token };
}

test('session.mjs and proposals.mjs are integrated via dynamic import with R2 feature lookup', async () => {
  const { env } = makeEnv();
  const { sql, db, token } = setupDatabase();
  const authEnv = {
    ...env,
    DB: db,
    PUBLIC_ORIGIN: BASE,
    PROPOSALS_POSTING_MODE: 'authenticated',
  };
  const cookie = { Cookie: `ctamap_session=${token}` };

  let res = await call(authEnv, '/api/session');
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { authenticated: false, role: null });
  res = await call(authEnv, '/api/session', { headers: cookie });
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { authenticated: true, role: 'user' });
  res = await call(authEnv, '/api/session', { method: 'POST' });
  assert.equal(res.status, 405);

  res = await call(authEnv, '/api/proposals');
  assert.equal(res.status, 401);
  res = await call(authEnv, '/api/proposals', { headers: cookie });
  assert.equal(res.status, 200);
  assert.deepEqual(await json(res), { proposals: [] });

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
  };
  res = await postProposal(proposal);
  assert.equal(res.status, 201);
  let payload = await json(res);
  assert.equal(payload.proposal.oldValue, '东城区');
  assert.equal(payload.proposal.name, '东城区');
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
  assert.ok(sql.prepare('SELECT count(*) n FROM web_proposals').get().n >= 3);
});

test('nationwide prefecture/county features merge catalog shards in deterministic order', async () => {
  const entries = {
    'packages/2026/catalog.json': {
      year: 2026,
      levels: {
        province: [{ code: '110000' }],
        prefecture: [{ code: '650000' }, { code: '110000' }],
        county: [{ code: '650000' }, { code: '110000' }],
      },
    },
    'packages/2026/features/county/110000.json': {
      type: 'FeatureCollection',
      features: [feature('c-110101', '110101', '东城区', 'county', '110000', '北京市', '市辖区')],
    },
    'packages/2026/features/county/650000.json': {
      type: 'FeatureCollection',
      features: [feature('c-650000', '', '云林县', 'county', '650000', '新疆维吾尔自治区', '')],
    },
    'packages/2026/features/prefecture/110000.json': {
      type: 'FeatureCollection',
      features: [feature('d-110100', '110100', '北京市', 'prefecture', '110000', '北京市', '地级市')],
    },
    'packages/2026/features/prefecture/650000.json': {
      type: 'FeatureCollection',
      features: [feature('d-650000', '650100', '乌鲁木齐市', 'prefecture', '650000', '新疆维吾尔自治区', '地级市')],
    },
  };
  const data = new FakeR2(entries);
  const env = { DATA: data };
  let res = await call(env, '/api/features?year=2026&level=county&province=all');
  assert.equal(res.status, 200);
  assert.match(res.headers.get('content-type'), /^application\/json/);
  assert.equal(res.headers.get('cache-control'), 'no-store');
  assertNoCors(res);
  let fc = await json(res);
  assert.deepEqual(Object.keys(fc), ['type', 'features']);
  assert.equal(fc.type, 'FeatureCollection');
  assert.deepEqual(fc.features.map((f) => f.properties.featureId), ['c-110101', 'c-650000']);
  assert.ok(fc.features.every((f) => f.type === 'Feature'
    && f.properties.level === 'county' && f.properties.year === 2026));
  assert.deepEqual(data.calls, [
    'packages/2026/features/county/all.json',
    'packages/2026/catalog.json',
    'packages/2026/features/county/110000.json',
    'packages/2026/features/county/650000.json',
  ]);
  data.reset();
  res = await call(env, '/api/features?year=2026&level=prefecture&province=all');
  assert.equal(res.status, 200);
  fc = await json(res);
  assert.deepEqual(fc.features.map((f) => f.properties.featureId), ['d-110100', 'd-650000']);
  assert.deepEqual(data.calls, [
    'packages/2026/features/prefecture/all.json',
    'packages/2026/catalog.json',
    'packages/2026/features/prefecture/110000.json',
    'packages/2026/features/prefecture/650000.json',
  ]);
});

test('nationwide features prefer all.json and preserve response shape/order', async () => {
  const collection = {
    type: 'FeatureCollection',
    features: [
      feature('all-650000', '', '云林县', 'county', '650000', '新疆维吾尔自治区', ''),
      feature('all-110101', '110101', '东城区', 'county', '110000', '北京市', '市辖区'),
    ],
  };
  const data = new FakeR2({
    'packages/2026/features/county/all.json': JSON.stringify(collection),
    'packages/2026/catalog.json': '{broken',
  });
  let res = await call({ DATA: data }, '/api/features?year=2026&level=county&province=all');
  assert.equal(res.status, 200);
  const text = await res.text();
  assert.equal(text, JSON.stringify(collection));
  assert.deepEqual(JSON.parse(text).features.map((f) => f.properties.featureId), ['all-650000', 'all-110101']);
  assert.deepEqual(data.calls, ['packages/2026/features/county/all.json']);

  for (const badAll of ['{broken', '{"type":"FeatureCollection"}', '[]']) {
    const bad = new FakeR2({
      'packages/2026/features/county/all.json': badAll,
      'packages/2026/catalog.json': { year: 2026, levels: { county: [{ code: '110000' }] } },
    });
    res = await call({ DATA: bad }, '/api/features?year=2026&level=county&province=all');
    assert.equal(res.status, 503, badAll);
    assert.deepEqual(await json(res), { error: '目录暂不可用' });
    assert.deepEqual(bad.calls, ['packages/2026/features/county/all.json']);
  }
});

test('nationwide features fail closed on missing or invalid catalog and shards', async () => {
  let res = await call({ DATA: new FakeR2({}) }, '/api/features?year=2026&level=county&province=all');
  assert.equal(res.status, 404);
  assert.deepEqual(await json(res), { error: '未找到对应要素数据' });

  res = await call({}, '/api/features?year=2026&level=county&province=all');
  assert.equal(res.status, 503);
  assert.deepEqual(await json(res), { error: '目录暂不可用' });

  for (const catalog of ['{broken', '[]', { year: 2026 }, { levels: { county: {} } },
    { year: 2025, levels: { county: [] } },
    { year: 2026, levels: { county: [{ code: '11000' }] } },
    { year: 2026, levels: { county: [{ code: '110000' }, { code: '110000' }] } }]) {
    const data = new FakeR2({ 'packages/2026/catalog.json': catalog });
    res = await call({ DATA: data }, '/api/features?year=2026&level=county&province=all');
    assert.equal(res.status, 503, JSON.stringify(catalog));
    assert.deepEqual(await json(res), { error: '目录暂不可用' });
  }

  let data = new FakeR2({
    'packages/2026/catalog.json': {
      year: 2026,
      levels: { county: [{ code: '110000' }, { code: '120000' }] },
    },
    'packages/2026/features/county/110000.json': {
      type: 'FeatureCollection',
      features: [feature('c-110101', '110101', '东城区', 'county', '110000', '北京市', '市辖区')],
    },
  });
  res = await call({ DATA: data }, '/api/features?year=2026&level=county&province=all');
  assert.equal(res.status, 404);
  assert.deepEqual(await json(res), { error: '未找到对应要素数据' });

  for (const shard of ['{broken', { type: 'FeatureCollection' }, []]) {
    data = new FakeR2({
      'packages/2026/catalog.json': { year: 2026, levels: { county: [{ code: '110000' }] } },
      'packages/2026/features/county/110000.json': shard,
    });
    res = await call({ DATA: data }, '/api/features?year=2026&level=county&province=all');
    assert.equal(res.status, 503, JSON.stringify(shard));
    assert.deepEqual(await json(res), { error: '目录暂不可用' });
  }
});

test('EDIT_LAYERS_ENABLED overlays edits per province nationwide and preserves single-province behavior', async () => {
  const entries = buildData();
  const editedGeometry = {
    type: 'Polygon',
    coordinates: [[[118, 30], [119, 30], [119, 31], [118, 31], [118, 30]]],
  };
  entries['edit-layers/2026/features/county/110000.json'] = {
    type: 'FeatureCollection',
    features: [{
      type: 'Feature',
      properties: { featureId: 'c-110101', year: 2026, level: 'county' },
      geometry: editedGeometry,
    }],
  };
  const data = new FakeR2(entries);
  const env = { DATA: data, EDIT_LAYERS_ENABLED: 'true' };

  data.reset();
  let res = await call(env, '/api/features?year=2026&level=county&province=all');
  assert.equal(res.status, 200);
  let fc = await json(res);
  assert.deepEqual(fc.features.map((f) => f.properties.featureId), ['c-110101', 'c-empty-1980']);
  assert.deepEqual(fc.features[0].geometry, editedGeometry);
  assert.notDeepEqual(fc.features[1].geometry, editedGeometry);
  assert.equal(data.calls[0], 'packages/2026/features/county/all.json');
  assert.ok(data.calls.includes('edit-layers/2026/features/county/110000.json'));
  assert.ok(data.calls.includes('edit-layers/2026/features/county/650000.json'));

  data.reset();
  res = await call(env, '/api/features?year=2026&level=county&province=110000');
  assert.equal(res.status, 200);
  fc = await json(res);
  assert.deepEqual(fc.features[0].geometry, editedGeometry);
  assert.deepEqual(data.calls, [
    'packages/2026/features/county/110000.json',
    'edit-layers/2026/features/county/110000.json',
  ]);

  data.remove('edit-layers/2026/features/county/110000.json');
  data.reset();
  res = await call(env, '/api/features?year=2026&level=county&province=110000');
  assert.equal(res.status, 200);
  fc = await json(res);
  assert.notDeepEqual(fc.features[0].geometry, editedGeometry);

  entries['edit-layers/2026/features/county/110000.json'] = {
    type: 'FeatureCollection',
    features: [{
      type: 'Feature',
      properties: { featureId: 'c-110101', year: 2026, level: 'county' },
      geometry: null,
    }],
  };
  const invalidEnv = { DATA: new FakeR2(entries), EDIT_LAYERS_ENABLED: 'true' };
  for (const path of ['/api/features?year=2026&level=county&province=all',
    '/api/features?year=2026&level=county&province=110000']) {
    res = await call(invalidEnv, path);
    assert.equal(res.status, 503, path);
    assert.deepEqual(await json(res), { error: '编辑底图无效' });
  }

  const disabled = new FakeR2(entries);
  res = await call({ DATA: disabled, EDIT_LAYERS_ENABLED: 'false' }, '/api/features?year=2026&level=county&province=all');
  assert.equal(res.status, 200);
  assert.equal(disabled.calls.some((key) => key.startsWith('edit-layers/')), false);
});

test('nationwide topology overlay applies per-province revisions without leaking versions', async () => {
  const { sql, db } = setupDatabase();
  try {
    const entries = buildData();
    const baseGroup = {
      type: 'FeatureCollection',
      features: [feature('c-110101', '110101', '东城区', 'county', '110000', '北京市', '市辖区')],
    };
    const hash = createHash('sha256').update(JSON.stringify(baseGroup)).digest('hex');
    sql.prepare('INSERT INTO topology_base_locks(year,level,province,base_hash) VALUES(?,?,?,?)')
      .run(2026, 'county', '110000', hash);
    const revised = feature('c-110101', '110101', '东城区', 'county', '110000', '北京市', '市辖区');
    revised.geometry = {
      type: 'Polygon',
      coordinates: [[[118, 30], [119, 30], [119, 31], [118, 31], [118, 30]]],
    };
    sql.prepare('INSERT INTO topology_features(year,level,province,feature_id,feature,version) VALUES(?,?,?,?,?,?)')
      .run(2026, 'county', '110000', 'c-110101', JSON.stringify(revised), 1);
    const env = { DATA: new FakeR2(entries), DB: db };

    let res = await call(env, '/api/features?year=2026&level=county&province=all');
    assert.equal(res.status, 200);
    let fc = await json(res);
    assert.deepEqual(fc.features.map((f) => f.properties.featureId), ['c-110101', 'c-empty-1980']);
    assert.deepEqual(fc.features[0].geometry, revised.geometry);
    assert.equal(Object.prototype.hasOwnProperty.call(fc.features[0].properties, 'version'), false);
    assert.notDeepEqual(fc.features[1].geometry, revised.geometry);
    for (const item of fc.features) {
      assert.deepEqual(Object.keys(item.properties), [
        'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
      ]);
    }

    res = await call(env, '/api/features?year=2026&level=county&province=110000');
    assert.equal(res.status, 200);
    fc = await json(res);
    assert.deepEqual(fc.features[0].geometry, revised.geometry);
    assert.equal(Object.prototype.hasOwnProperty.call(fc.features[0].properties, 'version'), false);
  } finally {
    sql.close();
  }
});
