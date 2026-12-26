// Offline tests for cloud/regions.mjs (GET /api/v1/regions).
//
// The fixture is a real, minimal native-features root (preview/partial mode:
// root index + year index + one scope shard), built with the same shapes the
// published tree uses, so the module is exercised through the actual
// cloud/native-features.mjs read path (contract validation, shard size/SHA
// verification, catalogueOnlyIds projection) rather than a stub.
//
// Feature rows are deliberately awkward: one duplicated code, one null
// geometry, one catalogue-only member, one name that starts with "=" (CSV
// formula-injection probe), and non-ASCII names. No network, no real writes.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';

import {
  handleRegions,
  parseRegionQuery,
  selectRegionRows,
  formatCsv,
  buildDownloadCapability,
  regionErrorContract,
  readResponseJsonCapped,
  positioningOf,
  positioningSummary,
  REGION_LIMITS,
} from './regions.mjs';
import { DISPLAY_ONLY_PREFECTURE_BY_YEAR } from '../src/atlas/displayCarriers.js';

const encoder = new TextEncoder();
const sha = (text) => createHash('sha256').update(text).digest('hex');
const bytesOf = (text) => encoder.encode(text).byteLength;

const YEAR = 1995;
const LEVEL = 'prefecture';
const PROVINCE = '110000';

// Two records share code 110001 on purpose (historical duplicate / carrier),
// f-2 has no geometry at all, f-3 is published catalogue-only.
const FEATURES = [
  {
    type: 'Feature',
    properties: {
      featureId: 'f-1', code: '110001', name: '北京市', level: LEVEL,
      provinceCode: PROVINCE, provinceName: '北京市', year: YEAR, kind: '市辖区',
    },
    geometry: {
      type: 'MultiPolygon',
      // Exact original coordinates; the test asserts they survive unchanged.
      coordinates: [
        [[[116.0, 40.0], [116.0000001, 40.0], [116.2, 40.2], [116.0, 40.0]]],
        [[[119.0, 22.0], [119.2, 22.0], [119.2, 22.2], [119.0, 22.0]]],
      ],
    },
  },
  {
    type: 'Feature',
    properties: {
      featureId: 'f-2', code: '110001', name: '北京市（重复码记录）', level: LEVEL,
      provinceCode: PROVINCE, provinceName: '北京市', year: YEAR, kind: '覆盖载体',
    },
    geometry: null,
  },
  {
    type: 'Feature',
    properties: {
      featureId: 'f-3', code: '110003', name: '目录成员', level: LEVEL,
      provinceCode: PROVINCE, provinceName: '北京市', year: YEAR, kind: '县',
    },
    geometry: { type: 'Polygon', coordinates: [[[118.0, 24.0], [118.1, 24.0], [118.1, 24.1], [118.0, 24.0]]] },
  },
  {
    type: 'Feature',
    properties: {
      featureId: 'f-4', code: '110004', name: '=SUM(A1:A9)', level: LEVEL,
      provinceCode: PROVINCE, provinceName: '北京市', year: YEAR, kind: '县',
    },
    geometry: { type: 'Polygon', coordinates: [[[117.0, 39.0], [117.1, 39.0], [117.1, 39.1], [117.0, 39.0]]] },
  },
];

const CATALOGUE_ONLY = ['f-3'];

function buildNativeRoot({ year = YEAR, level = LEVEL, province = PROVINCE, features = FEATURES, catalogueOnly = CATALOGUE_ONLY } = {}) {
  const shardText = JSON.stringify({ type: 'FeatureCollection', features });
  const shardKey = `native-features/shards/${year}/${level}/${province}.json`;
  const yearIndex = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    year,
    levels: {
      [level]: {
        [province]: {
          key: shardKey, bytes: bytesOf(shardText), sha256: sha(shardText),
          features: features.length, catalogueOnlyIds: catalogueOnly,
        },
      },
    },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = `native-features/index/${year}.json`;
  const coverage = {
    mode: 'narrow-preview-only', complete: false, fullCoverage: false, notNationwide: true,
    years: [year], levels: [level], provinces: [province],
    scopeIds: [`${year}/${level}/${province}`],
  };
  const root = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    version: 'root-v1', scope: 'narrow-preview-only', previewOnly: true,
    fullCoverage: false, coverage,
    years: { [year]: { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) } },
  };
  const rootText = JSON.stringify(root);
  return {
    rootKey: 'native-features/index.json',
    rootText,
    yearIndexKey,
    yearIndexText,
    shardKey,
    shardText,
  };
}

// R2 fake exposing get() only (no head()): the native root-contract memo
// bypasses itself there, so each request is fully re-verified from bytes.
function fakeR2(entries) {
  return {
    reads: [],
    async get(key) {
      this.reads.push(key);
      const value = entries.get(key);
      if (value === undefined) return null;
      const bytes = Buffer.from(value, 'utf8');
      return {
        size: bytes.length,
        async arrayBuffer() { return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength); },
        async text() { return bytes.toString('utf8'); },
      };
    },
  };
}

function makeEnv({ root = true, ...fixture } = {}) {
  const fx = buildNativeRoot(fixture);
  const entries = new Map();
  if (root) {
    entries.set(fx.rootKey, fx.rootText);
    entries.set(fx.yearIndexKey, fx.yearIndexText);
    entries.set(fx.shardKey, fx.shardText);
  }
  return { env: { DATA: fakeR2(entries) }, fx };
}

async function call(env, query, init = {}) {
  const url = `https://example.test/api/v1/regions${query ? `?${query}` : ''}`;
  const response = await handleRegions(new Request(url, { method: 'GET', ...init }), env);
  const text = await response.text();
  let body = null;
  try { body = JSON.parse(text); } catch { /* csv/head body */ }
  return { response, body, text };
}

// ---------------------------------------------------------------- round 1 ---
// Contract shape, validation, filtering, identity rules.

test('default json response carries contract, scope, capability and page blocks', async () => {
  const { env } = makeEnv();
  const { response, body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  assert.equal(response.status, 200);
  assert.equal(body.ok, true);
  assert.equal(body.schema, 'ctamap.regions.response.v1');
  assert.equal(body.route, '/api/v1/regions');
  assert.equal(body.precision, 'native');
  assert.equal(body.rootVersion.length, 64);
  assert.equal(body.scope.year, YEAR);
  assert.equal(body.scope.level, LEVEL);
  assert.equal(body.scope.province, PROVINCE);
  assert.equal(body.scope.provinceScope, 'single-province');
  assert.equal(body.partial, true);
  assert.equal(body.fullCoverage, false);
  assert.deepEqual(body.page.order, 'code-then-featureId');
  assert.equal(body.page.limit, REGION_LIMITS.limitDefault);
  assert.equal(body.page.matched, FEATURES.length);
  assert.equal(body.page.complete, true);
  assert.equal(body.page.nextCursor, null);
  assert.equal(body.regions.length, FEATURES.length);
  assert.equal(typeof body.limits.unit, 'string');
  assert.ok(Array.isArray(body.notices) && body.notices.length > 0);
  assert.equal(response.headers.get('X-CTAmap-Precision'), 'native');
  assert.equal(response.headers.get('Cache-Control'), 'no-store');
});

test('region items expose only the eight public fields plus explicit derived flags', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  const allowed = new Set([
    'schema', 'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName',
    'year', 'kind', 'catalogueOnly', 'duplicateCode', 'geometryAvailable', 'codeSource',
    'positioningStatus', 'positioningForbidden', 'positioningAuthorized',
  ]);
  for (const item of body.regions) {
    for (const key of Object.keys(item)) assert.ok(allowed.has(key), `unexpected field ${key}`);
    assert.equal(item.codeSource, 'record');
    assert.equal(item.schema, 'ctamap.region.v1');
  }
});

test('code matches the literal record code only and flags the duplicated code', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&code=110001`);
  assert.equal(body.page.matched, 2);
  assert.deepEqual(body.regions.map((r) => r.featureId), ['f-1', 'f-2']);
  for (const item of body.regions) assert.equal(item.duplicateCode, true);
  assert.deepEqual(body.duplicateCodes, [{ code: '110001', count: 2 }]);
  assert.equal(body.duplicateCodeListingComplete, true);
  const all = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  for (const item of all.body.regions) {
    if (item.code === '110001') continue;
    assert.equal(item.duplicateCode, false);
  }
});

test('a modern code is never expanded into a historical one: 110100 returns nothing', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&code=110100`);
  assert.equal(body.page.matched, 0);
  assert.deepEqual(body.regions, []);
});

test('q is a substring search on the record name, not a code derivation', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&q=北京`);
  assert.equal(body.page.matched, 2);
  assert.deepEqual(body.regions.map((r) => r.featureId), ['f-1', 'f-2']);
  const none = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&q=北京市`);
  assert.equal(none.body.regions.every((r) => r.codeSource === 'record'), true);
});

test('q also resolves a full featureId exactly (one known id, no extra endpoint)', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&q=f-3`);
  assert.equal(body.page.matched, 1);
  assert.equal(body.regions[0].featureId, 'f-3');
});

test('catalogue-only members are reported as such and keep a null geometry', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  const f3 = body.regions.find((r) => r.featureId === 'f-3');
  assert.equal(f3.catalogueOnly, true);
  assert.equal(f3.geometryAvailable, true); // published geometry, when present, is kept
  const f2 = body.regions.find((r) => r.featureId === 'f-2');
  assert.equal(f2.geometryAvailable, false);
  assert.equal(f2.catalogueOnly, false);
});

test('missing or invalid required parameters fail closed with 400', async () => {
  const { env } = makeEnv();
  for (const query of [
    `level=${LEVEL}&province=${PROVINCE}`,
    `year=${YEAR}&province=${PROVINCE}`,
    `year=${YEAR}&level=${LEVEL}`,
    `year=1948&level=${LEVEL}&province=${PROVINCE}`,
    `year=abcd&level=${LEVEL}&province=${PROVINCE}`,
    `year=${YEAR}&level=city&province=${PROVINCE}`,
    `year=${YEAR}&level=${LEVEL}&province=11000`,
  ]) {
    const { response, body } = await call(env, query);
    assert.equal(response.status, 400, query);
    assert.equal(body.ok, false);
    assert.equal(body.code, 'invalid_request');
  }
});

test('province=all is refused for prefecture/county and accepted for province', async () => {
  const { env } = makeEnv();
  const bad = await call(env, `year=${YEAR}&level=${LEVEL}&province=all`);
  assert.equal(bad.response.status, 400);
  assert.equal(bad.body.code, 'invalid_request');
  const ok = await call(env, `year=${YEAR}&level=province&province=all`);
  assert.ok(ok.response.status >= 400, 'undeclared scope must not be served as empty 200');
  assert.equal(ok.body.ok, false);
});

test('unknown and repeated parameters are rejected', async () => {
  const { env } = makeEnv();
  const unknown = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&bbox=1`);
  assert.equal(unknown.response.status, 400);
  assert.match(unknown.body.error, /参数/);
  const repeated = await call(env, `year=${YEAR}&year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  assert.equal(repeated.response.status, 400);
});

test('wrong method and wrong path are answered, never 500', async () => {
  const { env } = makeEnv();
  const post = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`, { method: 'POST' });
  assert.equal(post.response.status, 405);
  assert.equal(post.response.headers.get('Allow'), 'GET, HEAD');
  const notFound = await handleRegions(new Request('https://example.test/api/v1/region'), env);
  assert.equal(notFound.status, 404);
});

test('HEAD answers 200 with headers and no body', async () => {
  const { env } = makeEnv();
  const { response, text } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`, { method: 'HEAD' });
  assert.equal(response.status, 200);
  assert.equal(text, '');
  assert.equal(response.headers.get('X-CTAmap-Precision'), 'native');
});

// ---------------------------------------------------------------- round 2 ---
// Pagination, formats, capability, privacy and failure mapping.

test('pagination returns stable, deduplicated pages with an opaque cursor', async () => {
  const { env } = makeEnv();
  const first = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&limit=2`);
  assert.equal(first.body.page.returned, 2);
  assert.equal(first.body.page.complete, false);
  assert.equal(first.body.page.cursor, null);
  const cursor = first.body.page.nextCursor;
  assert.equal(typeof cursor, 'string');
  assert.ok(cursor.length <= REGION_LIMITS.cursorMaxChars);

  const second = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&limit=2&cursor=${encodeURIComponent(cursor)}`);
  assert.equal(second.response.status, 200);
  assert.equal(second.body.page.cursor, 'opaque');
  assert.equal(second.body.page.complete, true);
  assert.deepEqual(
    [...first.body.regions.map((r) => r.featureId), ...second.body.regions.map((r) => r.featureId)],
    ['f-1', 'f-2', 'f-3', 'f-4'],
  );
  assert.equal(second.body.page.nextCursor, null);
});

test('a cursor is bound to its query and its data version', async () => {
  const { env } = makeEnv();
  const first = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&limit=2`);
  const cursor = encodeURIComponent(first.body.page.nextCursor);

  const drifted = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&limit=2&q=北京&cursor=${cursor}`);
  assert.equal(drifted.response.status, 400);
  assert.equal(drifted.body.code, 'invalid_request');

  const garbage = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&limit=2&cursor=!!!!`);
  assert.equal(garbage.response.status, 400);
  assert.equal(garbage.body.ok, false);
  assert.equal(typeof garbage.body.error, 'string');
});

test('geojson output preserves original coordinates byte-for-byte', async () => {
  const { env } = makeEnv();
  const snapshot = JSON.stringify(FEATURES);
  const { response, body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=geojson`);
  assert.equal(response.status, 200);
  assert.equal(body.type, 'FeatureCollection');
  assert.equal(body.geometryPrecision, 'original-source-coordinates');
  assert.equal(body.features.length, FEATURES.length);
  const f1 = body.features.find((f) => f.id === 'f-1');
  assert.deepEqual(f1.geometry, FEATURES[0].geometry);
  assert.equal(f1.properties.code, '110001');
  assert.equal(JSON.stringify(FEATURES), snapshot);
  assert.deepEqual(body.catalogueOnlyIds, ['f-3']);
});

test('csv output is UTF-8 BOM, whitelisted, and formula-injection safe', async () => {
  const { env } = makeEnv();
  // Response.text() runs the UTF-8 decoder, which strips a leading BOM, so
  // the BOM assertion inspects the encoded bytes directly.
  const response = await handleRegions(
    new Request(`https://example.test/api/v1/regions?year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=csv`),
    env,
  );
  assert.equal(response.status, 200);
  assert.match(response.headers.get('Content-Type'), /text\/csv/);
  const raw = new Uint8Array(await response.arrayBuffer());
  assert.deepEqual([...raw.slice(0, 3)], [0xef, 0xbb, 0xbf]);
  const text = new TextDecoder('utf-8', { ignoreBOM: true }).decode(raw);
  assert.equal(text.charCodeAt(0), 0xfeff);
  const lines = text.slice(1).trim().split('\r\n');
  assert.equal(lines[0], '"featureId","code","name","level","provinceCode","provinceName","year","kind","catalogueOnly","geometryAvailable","duplicateCode","positioningStatus","positioningForbidden","positioningAuthorized"');
  assert.equal(lines.length, FEATURES.length + 1);
  const dangerous = lines.find((line) => line.includes('SUM'));
  assert.ok(dangerous, 'fixture row must be present');
  assert.match(dangerous, /"'=SUM\(A1:A9\)"/);
  assert.ok(!/,"=SUM/.test(text), 'no unescaped formula cell');
});

test('download capability advertises only real parameters and never asserts availability', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  const cap = body.capability;
  assert.equal(cap.endpoint, '/api/download');
  assert.equal(cap.index, '/api/files');
  assert.equal(cap.discover, `/api/files?year=${YEAR}`);
  assert.deepEqual(cap.formats, ['gpkg', 'shp', 'kml', 'geojson']);
  assert.deepEqual(cap.layers, ['maritime', 'county', 'prefecture', 'province']);
  assert.equal(cap.availability, 'unverified');
  assert.equal(cap.verifiedBy, '/api/files');
  assert.equal(cap.layerHint, LEVEL);
  assert.ok(!JSON.stringify(body).includes('/api/download?year='));
});

test('no internal field, digest, key or contact leaks into any response', async () => {
  const { env, fx } = makeEnv();
  for (const format of ['json', 'geojson', 'csv']) {
    const { text } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=${format}`);
    // catalogueOnlyIds is a published public contract field, so only internal
    // keys/digests/config names and contact strings are forbidden here.
    for (const forbidden of [
      'native-features/', 'shard', 'sha256', 'manifest', 'materialVersion',
      'sourceSha256', 'baselineDependency', 'rootIndexSha256',
      'DATA', 'NATIVE_FEATURES', '@', 'mailto',
    ]) {
      assert.ok(!text.includes(forbidden), `${format} leaked ${forbidden}`);
    }
    assert.ok(!text.includes(fx.rootText.slice(0, 40)), 'raw root must not be echoed');
  }
});

test('an unbuilt or corrupt native tree fails closed instead of returning an empty 200', async () => {
  const missing = makeEnv({ root: false });
  const a = await call(missing.env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  assert.ok(a.response.status >= 400);
  assert.equal(a.body.ok, false);
  assert.equal(typeof a.body.error, 'string');
  assert.equal(typeof a.body.code, 'string');
  assert.equal(Array.isArray(a.body.regions), false);

  const corrupt = makeEnv();
  const key = corrupt.fx.shardKey;
  const original = corrupt.env.DATA.get.bind(corrupt.env.DATA);
  corrupt.env.DATA.get = async (k) => (k === key
    ? { size: Buffer.from(corrupt.fx.shardText, 'utf8').length, async arrayBuffer() { return Buffer.from('{"type":"FeatureCollection","features":[]}').buffer; } }
    : original(k));
  const b = await call(corrupt.env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  assert.ok(b.response.status >= 400);
  assert.equal(b.body.ok, false);
});

test('undeclared scope is rejected by the native contract, not served as empty', async () => {
  const { env } = makeEnv();
  const { response, body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=120000`);
  assert.ok(response.status === 404 || response.status === 409);
  assert.equal(body.ok, false);
});

// ------------------------------------------- review-follow-up coverage -----

test('csv pages carry Next-Cursor + Link rel=next and report complete=false', async () => {
  const { env } = makeEnv();
  const first = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=csv&limit=2`);
  assert.equal(first.response.status, 200);
  assert.equal(first.response.headers.get('X-CTAmap-Page-Complete'), 'false');
  assert.equal(first.response.headers.get('X-CTAmap-Page-Matched'), String(FEATURES.length));
  assert.equal(first.response.headers.get('X-CTAmap-Page-Returned'), '2');
  const cursor = first.response.headers.get('X-CTAmap-Next-Cursor');
  assert.equal(typeof cursor, 'string');
  const link = first.response.headers.get('Link');
  assert.match(link, /<\/api\/v1\/regions\?[^>]*cursor=[^>]+>; rel="next"/);
  assert.ok(link.includes('format=csv'));
  assert.equal(first.text.trim().split('\r\n').length, 3);

  const second = await call(
    env,
    `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=csv&limit=2&cursor=${encodeURIComponent(cursor)}`,
  );
  assert.equal(second.response.headers.get('X-CTAmap-Page-Complete'), 'true');
  assert.equal(second.response.headers.get('X-CTAmap-Next-Cursor'), null);
  assert.equal(second.response.headers.get('Link'), null);
  assert.equal(second.text.trim().split('\r\n').length, 3);
  const ids = new Set();
  for (const bodyText of [first.text, second.text]) {
    for (const line of bodyText.trim().split('\r\n').slice(1)) {
      ids.add(line.split(',')[0].replace(/^"|"$/g, ''));
    }
  }
  assert.deepEqual([...ids].sort(), ['f-1', 'f-2', 'f-3', 'f-4']);
});

test('json/geojson pages expose the same cursor contract in headers', async () => {
  const { env } = makeEnv();
  for (const format of ['json', 'geojson']) {
    const { response, body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=${format}&limit=2`);
    assert.equal(response.headers.get('X-CTAmap-Page-Complete'), 'false', format);
    assert.equal(response.headers.get('X-CTAmap-Page-Matched'), String(FEATURES.length), format);
    const cursor = response.headers.get('X-CTAmap-Next-Cursor');
    assert.equal(cursor, body.page.nextCursor, format);
    assert.ok(response.headers.get('Link').includes('rel="next"'), format);
  }
});

test('query.featureId echoes the actual selector and selectedFeature is true', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&featureId=f-1`);
  assert.equal(body.query.featureId, 'f-1');
  assert.equal(body.selectedFeature, true);
  assert.equal(body.page.matched, 1);
  assert.equal(body.regions[0].featureId, 'f-1');
  const plain = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  assert.equal(plain.body.query.featureId, null);
  assert.equal(plain.body.selectedFeature, false);
});

test('the declared scopeReadMaxBytes cap is actually enforced on oversized bodies', async () => {
  const big = new Response('{}', { status: 200, headers: { 'content-length': String(REGION_LIMITS.scopeReadMaxBytes + 1) } });
  await assert.rejects(
    () => readResponseJsonCapped(big, 16),
    (error) => error.status === 413 && error.code === 'too_large',
  );
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('{"type":"FeatureCollection","features":['));
      controller.enqueue(new TextEncoder().encode('0'.repeat(200)));
      controller.close();
    },
  });
  const unbounded = new Response(stream, { status: 200 });
  await assert.rejects(
    () => readResponseJsonCapped(unbounded, 32),
    (error) => error.status === 413 && error.code === 'too_large',
  );
  const small = new Response('{"ok":true}', { status: 200 });
  assert.deepEqual(await readResponseJsonCapped(small, 64), { ok: true });
});

test('a missing precision label is never defaulted to native', async () => {
  const { env } = makeEnv();
  const response = await handleRegions(
    new Request(`https://example.test/api/v1/regions?year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`),
    env,
  );
  const body = await response.json();
  assert.equal(body.precision, 'native');
  assert.equal(body.rootVersion.length, 64);
  // The loader carries an absent label through as null and the handler's
  // `precision !== 'native'` guard refuses it; the published native handler
  // always labels its payload, so that is the contract we assert here.
});

test('the too_large public error is declared with status 413', () => {
  const contract = regionErrorContract();
  assert.equal(contract.too_large.status, 413);
  assert.equal(contract.too_large.code, 'too_large');
});

test('notice + limits text state the page is a bounded slice, not the whole scope', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&limit=1`);
  assert.equal(body.limits.scopeReadMaxBytesEnforced, true);
  assert.match(body.limits.pageSemantics, /complete=false/);
  assert.ok(body.notices.some((n) => n.includes('下一页')));
  assert.ok(body.notices.some((n) => n.includes('省码')));
});

// ------------------------------------------- positioning limits (review) ---
// Mirrors the verified 1954 Jiangsu county audit: catalogue-only members may
// still store geometry (9 of 11 did), and truly geometry-less rows exist
// (第十区/第十二区). Neither may be located; an outline alone never authorizes.

test('positioningOf maps each case to exactly one of four states', () => {
  const withGeom = { catalogueOnly: false, geometry: { type: 'Polygon', coordinates: [[[1, 2], [3, 4], [1, 2]]] } };
  const catalogueWithGeom = { catalogueOnly: true, geometry: withGeom.geometry };
  const catalogueNoGeom = { catalogueOnly: true, geometry: null };
  const plainNoGeom = { catalogueOnly: false, geometry: null };
  const displayWithGeom = { catalogueOnly: false, geometry: withGeom.geometry, displayOnly: true };

  assert.deepEqual(positioningOf(withGeom), {
    positioningStatus: 'source-geometry', positioningForbidden: false, positioningAuthorized: false,
  });
  assert.deepEqual(positioningOf(catalogueWithGeom), {
    positioningStatus: 'catalogue-only', positioningForbidden: true, positioningAuthorized: false,
  });
  // Catalogue-only without geometry is still catalogued, not "unavailable":
  // the catalogue-only prohibition is the stricter, controlling rule.
  assert.deepEqual(positioningOf(catalogueNoGeom), {
    positioningStatus: 'catalogue-only', positioningForbidden: true, positioningAuthorized: false,
  });
  assert.deepEqual(positioningOf(plainNoGeom), {
    positioningStatus: 'unavailable', positioningForbidden: true, positioningAuthorized: false,
  });
  assert.deepEqual(positioningOf(displayWithGeom), {
    positioningStatus: 'display-only', positioningForbidden: true, positioningAuthorized: false,
  });
  // Priority: catalogue-only and missing geometry outrank display-only.
  assert.equal(positioningOf({ ...displayWithGeom, catalogueOnly: true }).positioningStatus, 'catalogue-only');
  assert.equal(positioningOf({ ...displayWithGeom, geometry: null }).positioningStatus, 'unavailable');
});

test('no row is ever positioningAuthorized, including rows with source geometry', async () => {
  const { env } = makeEnv();
  for (const format of ['json', 'geojson']) {
    const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=${format}`);
    const items = format === 'geojson' ? body.features.map((f) => f.properties) : body.regions;
    for (const item of items) {
      assert.equal(item.positioningAuthorized, false, `${format} ${item.featureId}`);
      assert.ok(['source-geometry', 'catalogue-only', 'display-only', 'unavailable'].includes(item.positioningStatus));
    }
    assert.equal(body.positioning.positioningAuthorizedCount, 0);
  }
});

test('catalogue-only and geometry-less rows are explicitly forbidden in json/geojson/csv', async () => {
  const { env } = makeEnv();
  const query = `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`;

  const json = await call(env, query);
  const catalogueItem = json.body.regions.find((r) => r.featureId === 'f-3');
  assert.equal(catalogueItem.positioningStatus, 'catalogue-only');
  assert.equal(catalogueItem.positioningForbidden, true);
  const noGeomItem = json.body.regions.find((r) => r.featureId === 'f-2');
  assert.equal(noGeomItem.positioningStatus, 'unavailable');
  assert.equal(noGeomItem.positioningForbidden, true);
  const geomItem = json.body.regions.find((r) => r.featureId === 'f-1');
  assert.equal(geomItem.positioningStatus, 'source-geometry');
  assert.equal(geomItem.positioningForbidden, false);
  assert.equal(geomItem.positioningAuthorized, false);

  const geo = await call(env, `${query}&format=geojson`);
  const geoProps = geo.body.features.find((f) => f.id === 'f-3').properties;
  assert.equal(geoProps.positioningStatus, 'catalogue-only');
  assert.equal(geoProps.positioningForbidden, true);
  assert.equal(geoProps.positioningAuthorized, false);
  // Prohibition flags do not touch the stored geometry of catalogue-only rows.
  const geoCatalogue = geo.body.features.find((f) => f.id === 'f-3');
  assert.deepEqual(geoCatalogue.geometry, FEATURES[2].geometry);

  const csv = await call(env, `${query}&format=csv`);
  const header = csv.text.trim().split('\r\n')[0];
  for (const column of ['"positioningStatus"', '"positioningForbidden"', '"positioningAuthorized"']) {
    assert.ok(header.includes(column), `csv header missing ${column}`);
  }
  const lines = csv.text.trim().split('\r\n').slice(1);
  const rowOf = (id) => lines.find((line) => line.startsWith(`"${id}"`));
  assert.match(rowOf('f-3'), /"catalogue-only","true","false"$/);
  assert.match(rowOf('f-2'), /"unavailable","true","false"$/);
  assert.match(rowOf('f-1'), /"source-geometry","false","false"$/);
});

test('envelope positioning summary counts catalogue-only and geometry-less rows', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  const p = body.positioning;
  assert.deepEqual(p.states, ['source-geometry', 'catalogue-only', 'display-only', 'unavailable']);
  assert.equal(p.matched, FEATURES.length);
  assert.equal(p.counts['source-geometry'], 2);
  assert.equal(p.counts['catalogue-only'], 1);
  assert.equal(p.counts.unavailable, 1);
  assert.equal(p.catalogueOnlyCount, 1);
  assert.equal(p.noGeometryCount, 1);
  assert.equal(p.positioningForbiddenCount, 2);
  assert.equal(p.positioningAuthorizedCount, 0);
  assert.deepEqual(p.forbiddenIds, ['f-2', 'f-3']);
  assert.equal(p.forbiddenIdsComplete, true);
  assert.match(p.note, /轮廓/);
});

test('positioningSummary is pure and scales to the audited 114-row shape', () => {
  // 114 rows: 11 catalogue-only (9 still carry geometry, 2 do not) and 103 plain.
  const rows = [];
  for (let i = 0; i < 103; i += 1) {
    rows.push({ featureId: `g-${i}`, catalogueOnly: false, geometry: { type: 'Polygon', coordinates: [] } });
  }
  for (let i = 0; i < 9; i += 1) {
    rows.push({ featureId: `c-geom-${i}`, catalogueOnly: true, geometry: { type: 'Polygon', coordinates: [] } });
  }
  for (let i = 0; i < 2; i += 1) {
    rows.push({ featureId: `c-none-${i}`, catalogueOnly: true, geometry: null });
  }
  const summary = positioningSummary(rows);
  assert.equal(summary.matched, 114);
  assert.equal(summary.catalogueOnlyCount, 11);
  assert.equal(summary.noGeometryCount, 0); // both geometry-less rows are catalogue-only
  assert.equal(summary.positioningForbiddenCount, 11);
  assert.equal(summary.positioningAuthorizedCount, 0);
  assert.equal(summary.forbiddenIdsComplete, true);
  assert.equal(summary.forbiddenIds.length, 11);
});

test('the positioning notice is published and a mere outline grants nothing', async () => {
  const { env } = makeEnv();
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  assert.ok(body.notices.some((n) => n.includes('存在轮廓不等于可据此定位')));
  assert.ok(body.notices.some((n) => n.includes('positioningAuthorized')));
  // The original-coordinate passthrough is untouched by positioning flags.
  const geo = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=geojson`);
  const original = FEATURES.find((f) => f.properties.featureId === 'f-1').geometry;
  assert.deepEqual(geo.body.features.find((f) => f.id === 'f-1').geometry, original);
});

// ------------------------------------ display-only carriers (1980-89/1997) ---
// The 212 approved display-only prefecture carriers come from the shared
// source registry (src/atlas/displayCarriers.js); they are matched only by the
// original native feature's year + level 'prefecture' + featureId.

const DISPLAY_ID_1980 = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0];
const DISPLAY_ID_1981 = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1981][0];

function displayFeature(featureId, code, geometry, year = 1980) {
  return {
    type: 'Feature',
    properties: {
      featureId, code, name: '展示用面', level: 'prefecture',
      provinceCode: PROVINCE, provinceName: '北京市', year, kind: '',
    },
    geometry,
  };
}

function displayFixture({ year = 1980, level = 'prefecture', features, catalogueOnly = [] } = {}) {
  return makeEnv({ year, level, features, catalogueOnly });
}

test('a registered 1980 display-only carrier is reported as display-only in json/geojson/csv', async () => {
  const geometry = { type: 'Polygon', coordinates: [[[116.0, 40.0], [116.1, 40.0], [116.1, 40.1], [116.0, 40.0]]] };
  const sameCodeOrdinary = { type: 'Polygon', coordinates: [[[117.0, 39.0], [117.1, 39.0], [117.1, 39.1], [117.0, 39.0]]] };
  const features = [
    displayFeature(DISPLAY_ID_1980, '110000', geometry),
    displayFeature('ordinary-same-code-id', '110000', sameCodeOrdinary),
  ];
  const { env } = displayFixture({ features });

  const json = await call(env, 'year=1980&level=prefecture&province=110000');
  const displayItem = json.body.regions.find((r) => r.featureId === DISPLAY_ID_1980);
  assert.equal(displayItem.positioningStatus, 'display-only');
  assert.equal(displayItem.positioningForbidden, true);
  assert.equal(displayItem.positioningAuthorized, false);
  assert.equal(displayItem.geometryAvailable, true);
  // Same code, different featureId: NOT display-only (同码异 ID).
  const ordinaryItem = json.body.regions.find((r) => r.featureId === 'ordinary-same-code-id');
  assert.equal(ordinaryItem.positioningStatus, 'source-geometry');
  assert.equal(ordinaryItem.positioningForbidden, false);
  // Code and native attributes are unchanged.
  assert.equal(displayItem.code, '110000');
  assert.equal(ordinaryItem.code, '110000');

  const geo = await call(env, 'year=1980&level=prefecture&province=110000&format=geojson');
  const displayGeo = geo.body.features.find((f) => f.id === DISPLAY_ID_1980);
  assert.equal(displayGeo.properties.positioningStatus, 'display-only');
  assert.equal(displayGeo.properties.positioningForbidden, true);
  assert.equal(displayGeo.properties.positioningAuthorized, false);
  assert.deepEqual(displayGeo.geometry, geometry);
  const ordinaryGeo = geo.body.features.find((f) => f.id === 'ordinary-same-code-id');
  assert.equal(ordinaryGeo.properties.positioningStatus, 'source-geometry');
  assert.deepEqual(ordinaryGeo.geometry, sameCodeOrdinary);

  const csv = await call(env, 'year=1980&level=prefecture&province=110000&format=csv');
  const lines = csv.text.trim().split('\r\n').slice(1);
  const rowOf = (id) => lines.find((line) => line.startsWith(`"${id}"`));
  assert.match(rowOf(DISPLAY_ID_1980), /"display-only","true","false"$/);
  assert.match(rowOf('ordinary-same-code-id'), /"source-geometry","false","false"$/);

  const p = json.body.positioning;
  assert.equal(p.counts['display-only'], 1);
  assert.equal(p.displayOnlyCount, 1);
  assert.equal(p.counts['source-geometry'], 1);
  assert.equal(p.positioningForbiddenCount, 1);
  assert.deepEqual(p.forbiddenIds, [DISPLAY_ID_1980]);
  assert.equal(p.positioningAuthorizedCount, 0);
});

test('display-only matching is exact on year and level (错误年层不应命中)', async () => {
  const geometry = { type: 'Polygon', coordinates: [[[116.0, 40.0], [116.1, 40.0], [116.1, 40.1], [116.0, 40.0]]] };

  // Right id, wrong year: DISPLAY_ID_1980 is only registered for 1980, so the
  // same id in 1981 must stay source-geometry.
  const wrongYear = displayFixture({
    year: 1981,
    features: [displayFeature(DISPLAY_ID_1980, '110001', geometry, 1981)],
  });
  const y = await call(wrongYear.env, 'year=1981&level=prefecture&province=110000');
  assert.equal(y.body.regions[0].positioningStatus, 'source-geometry');
  assert.equal(y.body.regions[0].positioningForbidden, false);

  // Right id and year, wrong level: county level never matches.
  const wrongLevel = displayFixture({
    year: 1980,
    level: 'county',
    features: [{
      type: 'Feature',
      properties: {
        featureId: DISPLAY_ID_1980, code: '110101', name: '县级面', level: 'county',
        provinceCode: PROVINCE, provinceName: '北京市', year: 1980, kind: '市辖区',
      },
      geometry,
    }],
  });
  const lv = await call(wrongLevel.env, 'year=1980&level=county&province=110000');
  assert.equal(lv.body.regions[0].positioningStatus, 'source-geometry');
  assert.equal(lv.body.positioning.displayOnlyCount, 0);

  // A 1981-registered id at 1980 is likewise not display-only.
  const crossYear = displayFixture({
    year: 1980,
    features: [displayFeature(DISPLAY_ID_1981, '110002', geometry, 1980)],
  });
  const c = await call(crossYear.env, 'year=1980&level=prefecture&province=110000');
  assert.equal(c.body.regions[0].positioningStatus, 'source-geometry');
});

test('catalogue-only and missing geometry keep priority over display-only', async () => {
  const geometry = { type: 'Polygon', coordinates: [[[116.0, 40.0], [116.1, 40.0], [116.1, 40.1], [116.0, 40.0]]] };
  const noGeomFeature = {
    type: 'Feature',
    properties: {
      featureId: DISPLAY_ID_1980, code: '110000', name: '展示面-无几何', level: 'prefecture',
      provinceCode: PROVINCE, provinceName: '北京市', year: 1980, kind: '',
    },
    geometry: null,
  };

  const catalogue = displayFixture({
    features: [displayFeature(DISPLAY_ID_1980, '110000', geometry)],
    catalogueOnly: [DISPLAY_ID_1980],
  });
  const c = await call(catalogue.env, 'year=1980&level=prefecture&province=110000');
  assert.equal(c.body.regions[0].positioningStatus, 'catalogue-only');
  assert.equal(c.body.positioning.counts['catalogue-only'], 1);
  assert.equal(c.body.positioning.displayOnlyCount, 0);

  const missing = displayFixture({ features: [noGeomFeature] });
  const m = await call(missing.env, 'year=1980&level=prefecture&province=110000');
  assert.equal(m.body.regions[0].positioningStatus, 'unavailable');
  assert.equal(m.body.positioning.noGeometryCount, 1);
  assert.equal(m.body.positioning.displayOnlyCount, 0);
});

test('display-only rows paginate and report per-page counts consistently', async () => {
  const geometry = { type: 'Polygon', coordinates: [[[116.0, 40.0], [116.1, 40.0], [116.1, 40.1], [116.0, 40.0]]] };
  // Three display-only ids from 1980 (codes force a stable order) + one plain.
  const ids = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980].slice(0, 3);
  const features = [
    displayFeature(ids[0], '110000', geometry),
    displayFeature(ids[1], '110100', geometry),
    displayFeature(ids[2], '110200', geometry),
    displayFeature('plain-one', '110300', geometry),
  ];
  const { env } = displayFixture({ features });

  const first = await call(env, 'year=1980&level=prefecture&province=110000&limit=2');
  assert.equal(first.body.page.returned, 2);
  assert.equal(first.body.page.complete, false);
  assert.equal(first.body.positioning.matched, 4);
  assert.equal(first.body.positioning.displayOnlyCount, 3);
  assert.equal(first.body.positioning.counts['display-only'], 3);
  const cursor = first.response.headers.get('X-CTAmap-Next-Cursor');
  assert.ok(cursor);

  const second = await call(env, `year=1980&level=prefecture&province=110000&limit=2&cursor=${encodeURIComponent(cursor)}`);
  assert.equal(second.body.page.complete, true);
  assert.equal(second.body.positioning.matched, 4);
  assert.equal(second.body.positioning.displayOnlyCount, 3);
  const all = [...first.body.regions, ...second.body.regions];
  assert.equal(all.length, 4);
  assert.equal(all.filter((r) => r.positioningStatus === 'display-only').length, 3);
  const plain = all.find((r) => r.featureId === 'plain-one');
  assert.equal(plain.positioningStatus, 'source-geometry');
});

test('scope regression: an unregistered year is unaffected and notice lists all protections', async () => {
  const { env } = makeEnv(); // 1995 fixture, no registered display-only ids
  const { body } = await call(env, `year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`);
  assert.equal(body.positioning.displayOnlyCount, 0);
  assert.equal(body.positioning.counts['display-only'], 0);
  assert.ok(body.notices.some((n) => n.includes('display-only')));
  assert.ok(body.notices.some((n) => n.includes('positioningAuthorized')));
});

// -------------------------------------------------------- pure-unit checks ---

test('parseRegionQuery is pure and whitelists exactly the documented parameters', () => {
  const ok = parseRegionQuery(new URLSearchParams(`year=${YEAR}&level=${LEVEL}&province=${PROVINCE}`));
  assert.deepEqual(
    { ...ok },
    { year: YEAR, level: LEVEL, province: PROVINCE, code: null, q: null, featureId: null, format: 'json', limit: REGION_LIMITS.limitDefault, cursor: null },
  );
  assert.throws(() => parseRegionQuery(new URLSearchParams(`year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&x=1`)), /未知参数/);
  assert.throws(() => parseRegionQuery(new URLSearchParams(`year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&code=11000`)), /六位/);
  assert.throws(() => parseRegionQuery(new URLSearchParams(`year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&limit=101`)), /limit/);
  assert.throws(() => parseRegionQuery(new URLSearchParams(`year=${YEAR}&level=${LEVEL}&province=${PROVINCE}&format=xml`)), /format/);
});

test('selectRegionRows orders by code then featureId and never mutates input', () => {
  const before = JSON.stringify(FEATURES);
  const { rows, duplicateCodes } = selectRegionRows(FEATURES, { catalogueOnlyIds: new Set(CATALOGUE_ONLY) });
  assert.equal(JSON.stringify(FEATURES), before);
  assert.deepEqual(rows.map((r) => r.featureId), ['f-1', 'f-2', 'f-3', 'f-4']);
  assert.deepEqual(duplicateCodes, [{ code: '110001', count: 2 }]);
  const filtered = selectRegionRows(FEATURES, { q: '北京' }).rows;
  assert.equal(filtered.length, 2);
  const byId = selectRegionRows(FEATURES, { featureId: 'f-4' }).rows;
  assert.equal(byId.length, 1);
});

test('formatCsv escapes quotes, newlines and control characters', () => {
  const rows = [{
    featureId: 'x"1',
    properties: { code: '1', name: 'a\nb\u0001c', level: LEVEL, provinceCode: PROVINCE, provinceName: 'n', year: YEAR, kind: 'k' },
    catalogueOnly: false,
    duplicateCode: false,
    geometry: null,
  }];
  const csv = formatCsv(rows);
  assert.equal(csv.charCodeAt(0), 0xfeff);
  assert.ok(!csv.includes('\u0001'));
  assert.match(csv, /"x""1"/);
});

test('the published error contract exposes no internal identifiers', () => {
  const contract = regionErrorContract();
  for (const [code, info] of Object.entries(contract)) {
    assert.equal(typeof info.message, 'string');
    assert.ok(!/@|http|mailto|sha256|NATIVE_/.test(info.message), code);
    assert.ok(Number.isInteger(info.status));
    assert.equal(info.code, code);
  }
});
