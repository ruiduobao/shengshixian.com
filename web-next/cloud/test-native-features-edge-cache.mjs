import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { handleNativeFeatures } from './native-features.mjs';

const BASE = 'https://example.test';
const encoder = new TextEncoder();
const sha = (value) => createHash('sha256').update(value).digest('hex');
const bytesOf = (text) => encoder.encode(text).byteLength;
const urlOf = (request) => (typeof request === 'string' ? request : request.url);

class FakeR2 {
  constructor() {
    this.entries = new Map();
    this.reads = [];
  }

  put(key, value) {
    const text = typeof value === 'string' ? value : JSON.stringify(value);
    this.entries.set(key, Buffer.from(text, 'utf8'));
  }

  reset() {
    this.reads = [];
  }

  async get(key) {
    this.reads.push(key);
    const bytes = this.entries.get(key);
    if (bytes === undefined) return null;
    return {
      size: bytes.length,
      async arrayBuffer() {
        return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
      },
      async text() {
        return bytes.toString('utf8');
      },
    };
  }
}

class FakeCache {
  constructor() {
    this.store = new Map();
    this.matches = [];
    this.puts = [];
    this.matchThrows = false;
    this.putThrows = false;
  }

  async match(request) {
    const url = urlOf(request);
    this.matches.push(url);
    if (this.matchThrows) throw new Error('cache unavailable');
    const entry = this.store.get(url);
    if (!entry) return undefined;
    return new Response(entry.bytes.slice(), {
      status: 200,
      headers: entry.headers,
    });
  }

  async put(request, response) {
    const url = urlOf(request);
    this.puts.push(url);
    if (this.putThrows) throw new Error('cache unavailable');
    const bytes = new Uint8Array(await response.arrayBuffer());
    this.store.set(url, { bytes, headers: new Headers(response.headers) });
  }
}

function makeCtx() {
  const pending = [];
  return {
    waitUntil(promise) {
      pending.push(promise);
    },
    async flush() {
      await Promise.all(pending);
      pending.length = 0;
    },
  };
}

function installCache(t, cache) {
  const original = globalThis.caches;
  globalThis.caches = { default: cache };
  t.after(() => {
    if (original === undefined) delete globalThis.caches;
    else globalThis.caches = original;
  });
  return {
    use(next) {
      globalThis.caches = { default: next };
    },
  };
}

function publicFeature({ name, level = 'county', province = '110000', year = 2020 }) {
  return {
    type: 'Feature',
    properties: {
      featureId: 'f1',
      code: '110101',
      name,
      level,
      provinceCode: province,
      provinceName: '北京市',
      year,
      kind: 'test',
    },
    geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]] },
  };
}

function normalizedFeature(raw) {
  const fields = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind'];
  const properties = {};
  for (const field of fields) {
    if (Object.hasOwn(raw.properties, field)) properties[field] = raw.properties[field];
  }
  return {
    type: 'Feature',
    properties,
    geometry: { type: raw.geometry.type, coordinates: raw.geometry.coordinates },
  };
}

function buildOverlayFixture({
  name = 'original',
  versionString = 'same-self-reported-version',
  scope = 'five-prefecture-layer-overlay',
  year = 2020,
  level = 'county',
  province = '110000',
} = {}) {
  const feature = publicFeature({ name, level, province, year });
  const shard = { type: 'FeatureCollection', features: [feature] };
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
        [province]: {
          key: shardKey,
          bytes: bytesOf(shardText),
          sha256: sha(shardText),
          features: 1,
        },
      },
    },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = `native-features/index/${year}.json`;

  const overlay = {
    kind: scope,
    notNationwide: true,
    years: [year],
    levels: ['province', 'prefecture', 'county'],
  };
  const coverage = {
    mode: scope,
    complete: false,
    fullCoverage: false,
    notNationwide: true,
    years: [year],
    levels: ['province', 'prefecture', 'county'],
    provinces: [province],
  };
  const root = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: versionString,
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    years: {
      [String(year)]: {
        key: yearIndexKey,
        bytes: bytesOf(yearIndexText),
        sha256: sha(yearIndexText),
      },
    },
  };
  const rootText = JSON.stringify(root);
  const rootKey = 'native-features/index.json';
  const manifest = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: versionString,
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    entryIndex: { key: rootKey, bytes: bytesOf(rootText), sha256: sha(rootText) },
    baselineDependency: { stateSha256: 'a'.repeat(64), journalSha256: 'b'.repeat(64) },
  };
  const manifestText = JSON.stringify(manifest);
  const manifestKey = '.native-features-manifest.json';

  const r2 = new FakeR2();
  r2.put(rootKey, rootText);
  r2.put(manifestKey, manifestText);
  r2.put(yearIndexKey, yearIndexText);
  r2.put(shardKey, shardText);

  const rootSha = sha(rootText);
  const manifestSha = sha(manifestText);
  return {
    r2,
    keys: { root: rootKey, manifest: manifestKey, year: yearIndexKey, shard: shardKey },
    rootSha,
    manifestSha,
    yearSha: sha(yearIndexText),
    yearBytes: bytesOf(yearIndexText),
    versionId: sha(`manifest:${manifestSha}:root:${rootSha}`),
    root,
    manifest,
    feature,
    year,
    level,
    province,
  };
}

function buildPreviewFixture() {
  const year = 2020;
  const level = 'county';
  const province = '110000';
  const feature = publicFeature({ name: 'preview-only', level, province, year });
  const shard = { type: 'FeatureCollection', features: [feature] };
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
  const root = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'preview-draft-version',
    scope: 'narrow-preview-only',
    previewOnly: true,
    complete: false,
    coverage: {
      mode: 'narrow-preview-only',
      complete: false,
      fullCoverage: false,
      notNationwide: true,
      years: [year],
      levels: ['province', 'prefecture', 'county'],
      provinces: [province],
    },
    years: {
      [String(year)]: {
        key: yearIndexKey,
        bytes: bytesOf(yearIndexText),
        sha256: sha(yearIndexText),
      },
    },
  };
  const rootText = JSON.stringify(root);
  const r2 = new FakeR2();
  r2.put('native-features/index.json', rootText);
  r2.put(yearIndexKey, yearIndexText);
  r2.put(shardKey, shardText);
  return { r2, feature, year, level, province };
}

function buildLegacyLocalFixture() {
  const year = 2020;
  const level = 'county';
  const province = '110000';
  const feature = publicFeature({ name: 'legacy-local', level, province, year });
  const shard = { type: 'FeatureCollection', features: [feature] };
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
  const root = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'legacy-self-reported-version',
    scope: 'legacy-local-test',
    years: {
      [String(year)]: {
        key: yearIndexKey,
        bytes: bytesOf(yearIndexText),
        sha256: sha(yearIndexText),
      },
    },
  };
  const r2 = new FakeR2();
  r2.put('native-features/index.json', JSON.stringify(root));
  r2.put(yearIndexKey, yearIndexText);
  r2.put(shardKey, shardText);
  return { r2, feature, year, level, province, shardText };
}

function buildChunkedFixture() {
  const year = 2020;
  const level = 'county';
  const province = '110000';
  const scope = 'five-prefecture-layer-overlay';
  const feature = publicFeature({ name: 'streamed', level, province, year });
  const chunk = { type: 'FeatureCollection', features: [feature] };
  const chunkText = JSON.stringify(chunk);
  const chunkKey = `native-features/chunks/${year}/${level}/${province}/0.json`;
  const scopeManifest = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    year,
    level,
    province,
    chunks: [{ key: chunkKey, bytes: bytesOf(chunkText), sha256: sha(chunkText), features: 1 }],
  };
  const scopeManifestText = JSON.stringify(scopeManifest);
  const scopeKey = `native-features/scopes/${year}/${level}/${province}.json`;
  const yearIndex = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    year,
    levels: {
      [level]: {
        [province]: {
          manifest: {
            key: scopeKey,
            bytes: bytesOf(scopeManifestText),
            sha256: sha(scopeManifestText),
          },
          bytes: bytesOf(chunkText),
          features: 1,
          chunks: 1,
        },
      },
    },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = `native-features/index/${year}.json`;
  const overlay = {
    kind: scope,
    notNationwide: true,
    years: [year],
    levels: ['province', 'prefecture', 'county'],
  };
  const coverage = {
    mode: scope,
    complete: false,
    fullCoverage: false,
    notNationwide: true,
    years: [year],
    levels: ['province', 'prefecture', 'county'],
    provinces: [province],
  };
  const root = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'stream-version',
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    years: {
      [String(year)]: {
        key: yearIndexKey,
        bytes: bytesOf(yearIndexText),
        sha256: sha(yearIndexText),
      },
    },
  };
  const rootText = JSON.stringify(root);
  const rootKey = 'native-features/index.json';
  const manifest = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    version: 'stream-version',
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    entryIndex: { key: rootKey, bytes: bytesOf(rootText), sha256: sha(rootText) },
    baselineDependency: { stateSha256: 'c'.repeat(64), journalSha256: 'd'.repeat(64) },
  };
  const manifestText = JSON.stringify(manifest);
  const r2 = new FakeR2();
  r2.put(rootKey, rootText);
  r2.put('.native-features-manifest.json', manifestText);
  r2.put(yearIndexKey, yearIndexText);
  r2.put(scopeKey, scopeManifestText);
  r2.put(chunkKey, chunkText);
  return { r2, feature, year, level, province };
}

function makeOverlayDb(baseFeature, mode = 'reviewed') {
  const calls = [];
  const reviewed = publicFeature({
    name: 'reviewed-name',
    level: baseFeature.properties.level,
    province: baseFeature.properties.provinceCode,
    year: baseFeature.properties.year,
  });
  const expectedBaseHash = sha(JSON.stringify({
    type: 'FeatureCollection',
    features: [normalizedFeature(baseFeature)],
  }));
  return {
    calls,
    prepare(query) {
      return {
        bind(...params) {
          return {
            async first() {
              calls.push({ query, params, method: 'first' });
              if (query.includes('topology_base_meta')) {
                if (mode === 'gray_error') {
                  return { precision: 'legacy', source: 'packages', base_hash: 'e'.repeat(64) };
                }
                return null;
              }
              if (query.includes('topology_base_locks')) {
                return { base_hash: expectedBaseHash };
              }
              return null;
            },
            async all() {
              calls.push({ query, params, method: 'all' });
              if (query.includes('topology_features')) {
                if (query.includes('feature,version')) {
                  return {
                    results: [{
                      feature_id: baseFeature.properties.featureId,
                      feature: JSON.stringify(reviewed),
                      version: 1,
                    }],
                  };
                }
                return { results: [{ feature_id: baseFeature.properties.featureId, version: 1 }] };
              }
              return { results: [] };
            },
            async run() {
              calls.push({ query, params, method: 'run' });
              return { success: true };
            },
          };
        },
      };
    },
  };
}

async function callHandler(env, ctx, query, headers = {}) {
  const request = new Request(`${BASE}/api/native-features?${query}`, { method: 'GET', headers });
  const response = await handleNativeFeatures(request, env, ctx);
  if (ctx && typeof ctx.flush === 'function') await ctx.flush();
  return response;
}

const QUERY = 'year=2020&level=county&province=110000';

test('edge cache: cold/warm R2 read difference, verified key pins, header separation', async (t) => {
  const fx = buildOverlayFixture();
  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();
  const env = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };

  const cold = await callHandler(env, ctx, QUERY);
  assert.equal(cold.status, 200);
  const coldText = await cold.text();
  const coldReads = [...fx.r2.reads];
  assert.equal(coldReads.length, 4);
  assert.deepEqual(new Set(coldReads), new Set(Object.values(fx.keys)));

  fx.r2.reset();
  const warm = await callHandler(env, ctx, QUERY);
  assert.equal(warm.status, 200);
  const warmText = await warm.text();
  const warmReads = [...fx.r2.reads];
  assert.equal(warmReads.length, 3);
  assert.deepEqual(new Set(warmReads), new Set([fx.keys.root, fx.keys.manifest, fx.keys.year]));
  assert.equal(warmReads.includes(fx.keys.shard), false);
  assert.equal(warmText, coldText);
  assert.deepEqual(
    [...cold.headers.entries()].sort(),
    [...warm.headers.entries()].sort(),
  );
  const payload = JSON.parse(warmText);
  assert.equal(payload.precision, 'native');
  assert.equal(payload.rootVersion, fx.versionId);
  assert.equal(payload.type, 'FeatureCollection');
  assert.equal(payload.features.length, 1);
  assert.equal(payload.features[0].properties.name, 'original');

  // Browser response remains no-store and has no internal cache headers.
  assert.equal(warm.headers.get('cache-control'), 'no-store');
  assert.equal(warm.headers.has('etag'), false);
  for (const name of ['x-ctamap-edge-cache-schema', 'x-ctamap-edge-cache']) {
    assert.equal(warm.headers.has(name), false);
  }
  assert.equal(cold.headers.get('x-ctamap-root-version'), fx.versionId);

  assert.equal(cache.matches.length, 2);
  assert.equal(cache.puts.length, 1);
  const storedKey = cache.puts[0];
  const storedUrl = new URL(storedKey);
  assert.equal(storedUrl.origin, BASE);
  assert.equal(storedUrl.pathname.startsWith('/__ctamap_native_features_edge_cache/'), true);
  assert.equal(storedKey.includes('.invalid'), false);
  for (const pin of [
    'ctamap-native-feature-edge-cache-v1',
    fx.versionId,
    fx.rootSha,
    fx.manifestSha,
    String(fx.yearBytes),
    fx.yearSha,
    '2020',
    'county',
    '110000',
  ]) {
    assert.equal(storedKey.includes(pin), true, `cache key missing ${pin}`);
  }
  // Internal stored response is cacheable and separate from browser no-store.
  const stored = cache.store.get(storedKey);
  assert.equal(stored.headers.get('cache-control').includes('public'), true);
  assert.equal(stored.headers.get('cache-control').includes('no-store'), false);
  assert.equal(stored.headers.get('content-length'), String(encoder.encode(coldText).byteLength));
  console.log(`R2 reads: cold=${coldReads.length}, warm=${warmReads.length}, saved=${coldReads.length - warmReads.length}`);
});

test('edge cache: same scope and self-reported version string with different root data never collides', async (t) => {
  const fxA = buildOverlayFixture({ name: 'root-A', versionString: 'identical-string' });
  const fxB = buildOverlayFixture({ name: 'root-B', versionString: 'identical-string' });
  assert.equal(fxA.root.version, fxB.root.version);
  assert.equal(fxA.root.scope, fxB.root.scope);
  assert.notEqual(fxA.rootSha, fxB.rootSha);
  assert.notEqual(fxA.versionId, fxB.versionId);

  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();
  const envA = { DATA: fxA.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const envB = { DATA: fxB.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };

  const a1 = await callHandler(envA, ctx, QUERY);
  assert.equal(a1.status, 200);
  const a1Data = await a1.json();
  assert.equal(a1Data.features[0].properties.name, 'root-A');
  assert.equal(a1Data.rootVersion, fxA.versionId);
  assert.equal(fxA.r2.reads.length, 4);

  fxA.r2.reset();
  const a2 = await callHandler(envA, ctx, QUERY);
  assert.equal(a2.status, 200);
  assert.equal(fxA.r2.reads.length, 3);

  const b1 = await callHandler(envB, ctx, QUERY);
  assert.equal(b1.status, 200);
  const b1Data = await b1.json();
  assert.equal(b1Data.features[0].properties.name, 'root-B');
  assert.equal(b1Data.rootVersion, fxB.versionId);
  assert.notEqual(b1Data.rootVersion, fxA.versionId);
  assert.equal(fxB.r2.reads.length, 4);

  assert.equal(cache.puts.length, 2);
  assert.notEqual(cache.puts[0], cache.puts[1]);
  assert.equal(cache.matches.length, 3);
  assert.equal(cache.puts[0].includes(fxA.versionId), true);
  assert.equal(cache.puts[1].includes(fxB.versionId), true);

  fxB.r2.reset();
  const b2 = await callHandler(envB, ctx, QUERY);
  assert.equal(b2.status, 200);
  assert.equal(fxB.r2.reads.length, 3);
  assert.equal((await b2.json()).features[0].properties.name, 'root-B');
});

test('edge cache: hit after warm respects reviewed overlay and conflict error state', async (t) => {
  const fx = buildOverlayFixture();
  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();

  // Warm with no topology revisions.
  const envNoReview = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const warm = await callHandler(envNoReview, ctx, QUERY);
  assert.equal(warm.status, 200);
  const warmData = await warm.json();
  assert.equal(warmData.reviewedOverlay, undefined);
  assert.equal(warmData.features[0].properties.name, 'original');
  assert.equal(cache.puts.length, 1);
  assert.equal(cache.matches.length, 1);

  // Same root/version/scope: reviewed overlay becomes applicable.
  const dbReviewed = makeOverlayDb(fx.feature, 'reviewed');
  const envReviewed = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true', DB: dbReviewed };
  const reviewed = await callHandler(envReviewed, ctx, QUERY);
  assert.equal(reviewed.status, 200);
  const reviewedData = await reviewed.json();
  assert.equal(reviewedData.reviewedOverlay, true);
  assert.equal(reviewedData.reviewedOverlayFeatures, 1);
  assert.equal(reviewedData.features[0].properties.name, 'reviewed-name');
  assert.equal(dbReviewed.calls.length > 0, true);
  // Applicable overlay path skips cache lookup/store so it cannot serve stale hit.
  assert.equal(cache.matches.length, 1);
  assert.equal(cache.puts.length, 1);

  // Same version: gray/legacy overlay base error must surface, not cached 200.
  const dbGray = makeOverlayDb(fx.feature, 'gray_error');
  const envGray = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true', DB: dbGray };
  const gray = await callHandler(envGray, ctx, QUERY);
  assert.equal(gray.status, 409);
  const grayData = await gray.json();
  assert.equal(grayData.code, 'conflict');
  assert.equal(grayData.error.includes('旧简化修订'), true);
  assert.equal(dbGray.calls.some((entry) => entry.query.includes('topology_base_meta')), true);
  assert.equal(cache.matches.length, 1);
  assert.equal(cache.puts.length, 1);
});

test('edge cache: partial nationwide, preview draft, credential, featureId and bbox bypass', async (t) => {
  const fx = buildOverlayFixture();
  const cache = new FakeCache();
  const cacheControl = installCache(t, cache);
  const ctx = makeCtx();
  const env = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };

  // Partial/overlay root must keep rejecting province=all and never cache it.
  const all = await callHandler(env, ctx, 'year=2020&level=county&province=all');
  assert.equal(all.status, 409);
  assert.equal((await all.json()).code, 'partial_coverage_nationwide_unavailable');
  assert.equal(cache.matches.length, 0);
  assert.equal(cache.puts.length, 0);

  // Preview/draft roots are not cached.
  const preview = buildPreviewFixture();
  const previewCache = new FakeCache();
  cacheControl.use(previewCache);
  const previewCtx = makeCtx();
  const previewEnv = { DATA: preview.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const p1 = await callHandler(previewEnv, previewCtx, QUERY);
  assert.equal(p1.status, 200);
  const p1Data = await p1.json();
  assert.equal(p1Data.previewOnly, true);
  preview.r2.reset();
  const p2 = await callHandler(previewEnv, previewCtx, QUERY);
  assert.equal(p2.status, 200);
  assert.equal(preview.r2.reads.length, 4);
  assert.equal(previewCache.matches.length, 0);
  assert.equal(previewCache.puts.length, 0);

  // Credentialed/private requests bypass the shared cache.
  cacheControl.use(cache);
  const clean = await callHandler(env, ctx, QUERY);
  assert.equal(clean.status, 200);
  assert.equal(cache.puts.length, 1);
  fx.r2.reset();
  const authed = await callHandler(env, ctx, QUERY, { Authorization: 'Bearer secret' });
  assert.equal(authed.status, 200);
  assert.equal(fx.r2.reads.length, 4);
  assert.equal(cache.matches.length, 1);
  assert.equal(cache.puts.length, 1);
  fx.r2.reset();
  const cookie = await callHandler(env, ctx, QUERY, { Cookie: 'sid=private' });
  assert.equal(cookie.status, 200);
  assert.equal(fx.r2.reads.length, 4);
  assert.equal(cache.matches.length, 1);

  // Single featureId request: no match against broad entry and no cache write.
  const featureOnlyCache = new FakeCache();
  cacheControl.use(featureOnlyCache);
  const featureOnlyCtx = makeCtx();
  const featureEnv = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const f1 = await callHandler(featureEnv, featureOnlyCtx, `${QUERY}&featureId=f1`);
  assert.equal(f1.status, 200);
  assert.equal((await f1.json()).features.length, 1);
  assert.equal(featureOnlyCache.matches.length, 0);
  assert.equal(featureOnlyCache.puts.length, 0);

  // Arbitrary bbox/unknown query param bypasses cache entirely.
  const bboxCache = new FakeCache();
  cacheControl.use(bboxCache);
  const bboxCtx = makeCtx();
  const bboxEnv = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const b1 = await callHandler(bboxEnv, bboxCtx, `${QUERY}&bbox=0,0,1,1`);
  assert.equal(b1.status, 200);
  fx.r2.reset();
  const b2 = await callHandler(bboxEnv, bboxCtx, `${QUERY}&bbox=0,0,1,1`);
  assert.equal(b2.status, 200);
  assert.equal(fx.r2.reads.length, 4);
  assert.equal(bboxCache.matches.length, 0);
  assert.equal(bboxCache.puts.length, 0);
});

test('edge cache: disabled flag, unavailable cache fallback, and errors are never cached', async (t) => {
  const fx = buildOverlayFixture();
  const offCache = new FakeCache();
  const cacheControl = installCache(t, offCache);

  // Flag off: no cache API calls, normal reads each time.
  const offCtx = makeCtx();
  const offEnv = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'false' };
  await callHandler(offEnv, offCtx, QUERY);
  await callHandler(offEnv, offCtx, QUERY);
  assert.equal(offCache.matches.length, 0);
  assert.equal(offCache.puts.length, 0);
  assert.equal(fx.r2.reads.length, 8);

  // Cache API throws on both match and put: normal fetch still succeeds.
  const brokenCache = new FakeCache();
  brokenCache.matchThrows = true;
  brokenCache.putThrows = true;
  cacheControl.use(brokenCache);
  const brokenCtx = makeCtx();
  const brokenEnv = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const broken1 = await callHandler(brokenEnv, brokenCtx, QUERY);
  assert.equal(broken1.status, 200);
  assert.equal((await broken1.json()).precision, 'native');
  const broken2 = await callHandler(brokenEnv, brokenCtx, QUERY);
  assert.equal(broken2.status, 200);
  assert.equal(brokenCache.matchThrows, true);

  // No global Cache API at all: flag on still serves normal data.
  const savedCaches = globalThis.caches;
  delete globalThis.caches;
  try {
    const noCache = await callHandler(
      { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' }, undefined, QUERY,
    );
    assert.equal(noCache.status, 200);
    assert.equal((await noCache.json()).precision, 'native');
  } finally {
    globalThis.caches = savedCaches;
  }

  // Missing shard error is returned and not written; once fixed a later request caches.
  const errFx = buildOverlayFixture();
  errFx.r2.entries.delete(errFx.keys.shard);
  const errCache = new FakeCache();
  cacheControl.use(errCache);
  const errCtx = makeCtx();
  const errEnv = { DATA: errFx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const failed = await callHandler(errEnv, errCtx, QUERY);
  assert.equal(failed.status, 404);
  assert.equal((await failed.json()).code, 'not_found');
  assert.equal(errCache.puts.length, 0);
  assert.equal(errCache.store.size, 0);

  const shardText = JSON.stringify({ type: 'FeatureCollection', features: [errFx.feature] });
  errFx.r2.put(errFx.keys.shard, shardText);
  const ok = await callHandler(errEnv, errCtx, QUERY);
  assert.equal(ok.status, 200);
  assert.equal((await ok.json()).features[0].properties.name, 'original');
  assert.equal(errCache.puts.length, 1);
});

test('edge cache: key uses the request origin and internal path, not a fixed cross-domain origin', async (t) => {
  const fx = buildOverlayFixture();
  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();
  const env = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const previewOrigin = 'https://preview.example.test';

  const previewResponse = await handleNativeFeatures(
    new Request(`${previewOrigin}/api/native-features?${QUERY}`, { method: 'GET' }),
    env,
    ctx,
  );
  await ctx.flush();
  assert.equal(previewResponse.status, 200);
  const previewKey = cache.puts[0];
  assert.equal(new URL(previewKey).origin, previewOrigin);
  assert.equal(new URL(previewKey).pathname.startsWith('/__ctamap_native_features_edge_cache/'), true);

  // A different request origin does not share the preview-origin cached key.
  fx.r2.reset();
  const baseResponse = await handleNativeFeatures(
    new Request(`${BASE}/api/native-features?${QUERY}`, { method: 'GET' }),
    env,
    ctx,
  );
  await ctx.flush();
  assert.equal(baseResponse.status, 200);
  const baseKey = cache.puts[1];
  assert.notEqual(baseKey, previewKey);
  assert.equal(new URL(baseKey).origin, BASE);
  assert.equal(fx.r2.reads.length, 4);
  assert.equal(cache.matches.length, 2);
});

test('edge cache: unpublished legacy-local old root is never cached', async (t) => {
  const fx = buildLegacyLocalFixture();
  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();
  const env = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };

  const first = await callHandler(env, ctx, QUERY);
  assert.equal(first.status, 200);
  const data = await first.json();
  assert.equal(data.precision, 'native');
  assert.equal(data.scope, 'legacy-local-only');
  assert.equal(data.partial, true);
  const legacyRootText = fx.r2.entries.get('native-features/index.json').toString('utf8');
  assert.equal(data.rootVersion, sha(`root:${sha(legacyRootText)}`));
  assert.equal(cache.matches.length, 0);
  assert.equal(cache.puts.length, 0);

  fx.r2.reset();
  const second = await callHandler(env, ctx, QUERY);
  assert.equal(second.status, 200);
  await second.text();
  assert.equal(fx.r2.reads.length, 4);
  assert.equal(cache.matches.length, 0);
  assert.equal(cache.puts.length, 0);
});

test('edge cache: 2MiB cache-specific limit rejects oversized writes and cache hits', async (t) => {
  const limit = 2 * 1024 * 1024;
  const cacheControl = installCache(t, new FakeCache());
  const env = { NATIVE_FEATURE_EDGE_CACHE: 'true' };

  // Oversized cached body is rejected on hit without parsing; normal fetch wins.
  const fx = buildOverlayFixture();
  const smallCache = new FakeCache();
  cacheControl.use(smallCache);
  const ctx = makeCtx();
  const smallEnv = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const warm = await callHandler(smallEnv, ctx, QUERY);
  assert.equal(warm.status, 200);
  const warmText = await warm.text();
  const key = smallCache.puts[0];
  smallCache.store.set(key, {
    bytes: new Uint8Array(limit + 1),
    headers: new Headers({ 'Content-Type': 'application/json; charset=utf-8' }),
  });
  fx.r2.reset();
  const fallback = await callHandler(smallEnv, ctx, QUERY);
  assert.equal(fallback.status, 200);
  assert.equal(await fallback.text(), warmText);
  assert.equal(fx.r2.reads.length, 4);
  assert.equal(smallCache.matches.length, 2);

  // Verified entry bytes over the cache limit: skip cache lookup/store entirely.
  const entryCache = new FakeCache();
  cacheControl.use(entryCache);
  const entryCtx = makeCtx();
  const bigName = 'x'.repeat(limit);
  const bigFx = buildOverlayFixture({ name: bigName });
  const bigEnv = { ...env, DATA: bigFx.r2 };
  const big = await callHandler(bigEnv, entryCtx, QUERY);
  assert.equal(big.status, 200);
  const bigData = await big.json();
  assert.equal(bigData.precision, 'native');
  assert.equal(bigData.features[0].properties.name.length, bigName.length);
  assert.equal(entryCache.matches.length, 0);
  assert.equal(entryCache.puts.length, 0);
  bigFx.r2.reset();
  const bigAgain = await callHandler(bigEnv, entryCtx, QUERY);
  assert.equal(bigAgain.status, 200);
  await bigAgain.text();
  assert.equal(bigFx.r2.reads.length, 4);
  assert.equal(entryCache.matches.length, 0);
  assert.equal(entryCache.puts.length, 0);

  // Verified entry bytes under the limit, but real response body over it: miss
  // is attempted, then the write is skipped and the 32 MiB direct cap stays intact.
  const probe = buildOverlayFixture({ name: '' });
  const probeEntryBytes = probe.r2.entries.get(probe.keys.shard).length;
  const edgeNameLength = (limit - 100) - probeEntryBytes;
  assert.equal(edgeNameLength > 0, true);
  const edgeFx = buildOverlayFixture({ name: 'a'.repeat(edgeNameLength) });
  const edgeEntryBytes = edgeFx.r2.entries.get(edgeFx.keys.shard).length;
  assert.equal(edgeEntryBytes, limit - 100);
  const edgeCache = new FakeCache();
  cacheControl.use(edgeCache);
  const edgeCtx = makeCtx();
  const edgeEnv = { ...env, DATA: edgeFx.r2 };
  const edge = await callHandler(edgeEnv, edgeCtx, QUERY);
  assert.equal(edge.status, 200);
  const edgeText = await edge.text();
  assert.equal(encoder.encode(edgeText).byteLength > limit, true);
  assert.equal(edgeCache.matches.length, 1);
  assert.equal(edgeCache.puts.length, 0);
  edgeFx.r2.reset();
  const edgeAgain = await callHandler(edgeEnv, edgeCtx, QUERY);
  assert.equal(edgeAgain.status, 200);
  await edgeAgain.text();
  assert.equal(edgeFx.r2.reads.length, 4);
  assert.equal(edgeCache.matches.length, 2);
  assert.equal(edgeCache.puts.length, 0);
});

test('edge cache: streaming chunked scope is never buffered, matched, or stored', async (t) => {
  const fx = buildChunkedFixture();
  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();
  const env = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };
  const q = 'year=2020&level=county&province=110000';

  const first = await callHandler(env, ctx, q);
  assert.equal(first.status, 200);
  const firstText = await first.text();
  const firstReads = fx.r2.reads.length;
  assert.equal(firstReads, 5);
  assert.equal(JSON.parse(firstText).precision, 'native');
  assert.equal(JSON.parse(firstText).features[0].properties.name, 'streamed');
  assert.equal(cache.matches.length, 0);
  assert.equal(cache.puts.length, 0);

  fx.r2.reset();
  const second = await callHandler(env, ctx, q);
  assert.equal(second.status, 200);
  const secondText = await second.text();
  assert.equal(JSON.parse(secondText).features[0].properties.name, 'streamed');
  assert.equal(fx.r2.reads.length, 5);
  assert.equal(cache.matches.length, 0);
  assert.equal(cache.puts.length, 0);
});
