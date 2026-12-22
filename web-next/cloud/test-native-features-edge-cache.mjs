import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { handleNativeFeatures, handleNativeFeaturesMeta, loadNativeRootContract } from './native-features.mjs';
import { featureSha256 } from './native-feature-updates.mjs';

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
  return {
    r2, feature, year, level, province,
    keys: {
      root: 'native-features/index.json',
      manifest: '.native-features-manifest.json',
      year: yearIndexKey,
      shard: shardKey,
    },
  };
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
  return {
    r2, feature, year, level, province, shardText,
    keys: {
      root: 'native-features/index.json',
      manifest: '.native-features-manifest.json',
      year: yearIndexKey,
      shard: shardKey,
    },
  };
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
  return {
    r2, feature, year, level, province,
    keys: {
      root: rootKey,
      manifest: '.native-features-manifest.json',
      year: yearIndexKey,
      scope: scopeKey,
      chunk: chunkKey,
    },
  };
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
const UPDATE_CURRENT_KEY = 'native-features/updates/current.json';

// The incremental read layer probes current.json once per logical request so
// a publish or rollback takes effect on the very next request. It must never
// add duplicate probes inside one request, and it must not cache a pointer
// across requests.
function assertCurrentProbeCount(reads, expected) {
  assert.equal(
    reads.filter((key) => key === UPDATE_CURRENT_KEY).length,
    expected,
    `expected ${expected} current.json probe(s), got reads ${JSON.stringify(reads)}`,
  );
}

function assertExactReads(reads, expected) {
  assert.deepEqual([...reads].sort(), [...expected].sort());
}

// Add one immutable update version that renames the single base feature.
async function addUpdateVersion(fx, name) {
  const nextFeature = publicFeature({
    name, level: fx.level, province: fx.province, year: fx.year,
  });
  const bbox = [0, 0, 1, 1];
  const featureId = fx.feature.properties.featureId;
  const baseSha = await featureSha256(fx.feature);
  const nextSha = await featureSha256(nextFeature);
  const patch = {
    schema: 'ctamap-native-feature-patch-v1',
    sourceTable: `T${fx.year}_${fx.level}`,
    year: fx.year,
    level: fx.level,
    featureId,
    sourceFid: { base: 1, next: 1 },
    baseFeatureSha256: baseSha,
    from: { provinceCode: fx.province, bbox, featureSha256: baseSha },
    to: { provinceCode: fx.province, bbox, featureSha256: nextSha, feature: nextFeature },
  };
  const patchText = JSON.stringify(patch);
  const patchSha = sha(patchText);
  const patchKey = `native-features/patches/${fx.year}/${fx.level}/${patchSha}.json`;
  const item = {
    patchId: patchSha,
    key: patchKey,
    bytes: bytesOf(patchText),
    sha256: patchSha,
    featureId,
    sourceTable: patch.sourceTable,
    sourceFid: patch.sourceFid,
    fromProvince: fx.province,
    toProvince: fx.province,
    oldBBox: bbox,
    newBBox: bbox,
    op: 'update',
    baseFeatureSha256: baseSha,
    review: { fixture: true },
  };
  const manifest = {
    schema: 'ctamap-native-feature-update-manifest-v1',
    year: fx.year,
    level: fx.level,
    base: {
      baseVersion: fx.versionId,
      rootIndexSha256: fx.rootSha,
      manifestSha256: fx.manifestSha,
    },
    patches: [item],
  };
  const manifestText = JSON.stringify(manifest);
  const updateManifestSha = sha(manifestText);
  const manifestKey = `native-features/updates/manifests/${fx.year}/${fx.level}/${updateManifestSha}.json`;
  const version = {
    schema: 'ctamap-native-feature-updates-v1',
    baseVersion: fx.versionId,
    parentVersion: null,
    scopes: {
      [`${fx.year}/${fx.level}`]: {
        key: manifestKey,
        bytes: bytesOf(manifestText),
        sha256: updateManifestSha,
      },
    },
  };
  const versionText = JSON.stringify(version);
  const versionSha = sha(versionText);
  const versionKey = `native-features/updates/versions/${versionSha}.json`;
  fx.r2.put(patchKey, patchText);
  fx.r2.put(manifestKey, manifestText);
  fx.r2.put(versionKey, versionText);
  return {
    versionSha,
    versionKey,
    manifestKey,
    patchKey,
    rootVersion: sha(`updates:${versionSha}:manifest:${fx.manifestSha}:root:${fx.rootSha}`),
  };
}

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
  assertExactReads(coldReads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(coldReads.length, 5);
  assertCurrentProbeCount(coldReads, 1);

  fx.r2.reset();
  const warm = await callHandler(env, ctx, QUERY);
  assert.equal(warm.status, 200);
  const warmText = await warm.text();
  const warmReads = [...fx.r2.reads];
  assertExactReads(warmReads, [fx.keys.root, fx.keys.manifest, fx.keys.year, UPDATE_CURRENT_KEY]);
  assert.equal(warmReads.length, 4);
  assertCurrentProbeCount(warmReads, 1);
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
  assertExactReads(fxA.r2.reads, [...Object.values(fxA.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fxA.r2.reads.length, 5);
  assertCurrentProbeCount(fxA.r2.reads, 1);

  fxA.r2.reset();
  const a2 = await callHandler(envA, ctx, QUERY);
  assert.equal(a2.status, 200);
  assertExactReads(fxA.r2.reads, [fxA.keys.root, fxA.keys.manifest, fxA.keys.year, UPDATE_CURRENT_KEY]);
  assert.equal(fxA.r2.reads.length, 4);
  assertCurrentProbeCount(fxA.r2.reads, 1);

  const b1 = await callHandler(envB, ctx, QUERY);
  assert.equal(b1.status, 200);
  const b1Data = await b1.json();
  assert.equal(b1Data.features[0].properties.name, 'root-B');
  assert.equal(b1Data.rootVersion, fxB.versionId);
  assert.notEqual(b1Data.rootVersion, fxA.versionId);
  assertExactReads(fxB.r2.reads, [...Object.values(fxB.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fxB.r2.reads.length, 5);
  assertCurrentProbeCount(fxB.r2.reads, 1);

  assert.equal(cache.puts.length, 2);
  assert.notEqual(cache.puts[0], cache.puts[1]);
  assert.equal(cache.matches.length, 3);
  assert.equal(cache.puts[0].includes(fxA.versionId), true);
  assert.equal(cache.puts[1].includes(fxB.versionId), true);

  fxB.r2.reset();
  const b2 = await callHandler(envB, ctx, QUERY);
  assert.equal(b2.status, 200);
  assertExactReads(fxB.r2.reads, [fxB.keys.root, fxB.keys.manifest, fxB.keys.year, UPDATE_CURRENT_KEY]);
  assert.equal(fxB.r2.reads.length, 4);
  assertCurrentProbeCount(fxB.r2.reads, 1);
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
  assertExactReads(preview.r2.reads, [...Object.values(preview.keys), UPDATE_CURRENT_KEY]);
  assert.equal(preview.r2.reads.length, 5);
  assertCurrentProbeCount(preview.r2.reads, 1);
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
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fx.r2.reads.length, 5);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(cache.matches.length, 1);
  assert.equal(cache.puts.length, 1);
  fx.r2.reset();
  const cookie = await callHandler(env, ctx, QUERY, { Cookie: 'sid=private' });
  assert.equal(cookie.status, 200);
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fx.r2.reads.length, 5);
  assertCurrentProbeCount(fx.r2.reads, 1);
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
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fx.r2.reads.length, 5);
  assertCurrentProbeCount(fx.r2.reads, 1);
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
  assert.equal(fx.r2.reads.length, 10);
  assertCurrentProbeCount(fx.r2.reads, 2);
  assertExactReads(fx.r2.reads, [
    ...Object.values(fx.keys), UPDATE_CURRENT_KEY,
    ...Object.values(fx.keys), UPDATE_CURRENT_KEY,
  ]);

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
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fx.r2.reads.length, 5);
  assertCurrentProbeCount(fx.r2.reads, 1);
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
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fx.r2.reads.length, 5);
  assertCurrentProbeCount(fx.r2.reads, 1);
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
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fx.r2.reads.length, 5);
  assertCurrentProbeCount(fx.r2.reads, 1);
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
  assertExactReads(bigFx.r2.reads, [...Object.values(bigFx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(bigFx.r2.reads.length, 5);
  assertCurrentProbeCount(bigFx.r2.reads, 1);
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
  assertExactReads(edgeFx.r2.reads, [...Object.values(edgeFx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(edgeFx.r2.reads.length, 5);
  assertCurrentProbeCount(edgeFx.r2.reads, 1);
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
  assert.equal(firstReads, 6);
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(JSON.parse(firstText).precision, 'native');
  assert.equal(JSON.parse(firstText).features[0].properties.name, 'streamed');
  assert.equal(cache.matches.length, 0);
  assert.equal(cache.puts.length, 0);

  fx.r2.reset();
  const second = await callHandler(env, ctx, q);
  assert.equal(second.status, 200);
  const secondText = await second.text();
  assert.equal(JSON.parse(secondText).features[0].properties.name, 'streamed');
  assertExactReads(fx.r2.reads, [...Object.values(fx.keys), UPDATE_CURRENT_KEY]);
  assert.equal(fx.r2.reads.length, 6);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(cache.matches.length, 0);
  assert.equal(cache.puts.length, 0);
});


test('edge cache: one update current probe per logical request across feature, warm hit, overlay and meta', async (t) => {
  const fx = buildOverlayFixture();
  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();
  const env = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };

  fx.r2.reset();
  const cold = await callHandler(env, ctx, QUERY);
  assert.equal(cold.status, 200);
  await cold.text();
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(fx.r2.reads.includes(fx.keys.shard), true);

  fx.r2.reset();
  const warm = await callHandler(env, ctx, QUERY);
  assert.equal(warm.status, 200);
  await warm.text();
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(fx.r2.reads.includes(fx.keys.shard), false);

  const db = makeOverlayDb(fx.feature, 'reviewed');
  fx.r2.reset();
  const reviewed = await callHandler(
    { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true', DB: db }, ctx, QUERY,
  );
  assert.equal(reviewed.status, 200);
  await reviewed.text();
  assertCurrentProbeCount(fx.r2.reads, 1);

  fx.r2.reset();
  const metaResp = await handleNativeFeaturesMeta(
    new Request(`${BASE}/api/native-features-meta?year=2020&level=county`, { method: 'GET' }),
    { DATA: fx.r2 },
    ctx,
  );
  assert.equal(metaResp.status, 200);
  await metaResp.text();
  assertCurrentProbeCount(fx.r2.reads, 1);

  // Two logical requests in a row keep probing once each; there is no
  // cross-request pointer cache delaying a publish or rollback.
  fx.r2.reset();
  await (await callHandler(env, ctx, QUERY)).text();
  await (await callHandler(env, ctx, QUERY)).text();
  assertCurrentProbeCount(fx.r2.reads, 2);
});

test('edge cache: updates publish, rollback and explicit history keep new graphs isolated from old cache entries', async (t) => {
  const fx = buildOverlayFixture();
  const v1 = await addUpdateVersion(fx, 'update-one');
  const v2 = await addUpdateVersion(fx, 'update-two');
  assert.notEqual(v1.versionSha, v2.versionSha);
  assert.notEqual(v1.rootVersion, v2.rootVersion);

  const setCurrent = (version, generation, activatedVersions) => {
    const current = {
      schema: 'ctamap-native-feature-updates-v1',
      generation,
      version,
    };
    if (activatedVersions !== undefined) current.activatedVersions = activatedVersions;
    fx.r2.put(UPDATE_CURRENT_KEY, JSON.stringify(current));
  };

  const cache = new FakeCache();
  installCache(t, cache);
  const ctx = makeCtx();
  const env = { DATA: fx.r2, NATIVE_FEATURE_EDGE_CACHE: 'true' };

  // Publish v1: cold request serves the patched graph and caches it under the
  // update-derived rootVersion.
  setCurrent(v1.versionSha, 1, undefined);
  fx.r2.reset();
  const r1 = await callHandler(env, ctx, QUERY);
  assert.equal(r1.status, 200);
  const d1 = await r1.json();
  assert.equal(d1.features[0].properties.name, 'update-one');
  assert.equal(d1.rootVersion, v1.rootVersion);
  assert.notEqual(d1.rootVersion, fx.versionId);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(fx.r2.reads.includes(v1.versionKey), true);
  assert.equal(fx.r2.reads.includes(v1.patchKey), true);
  assert.equal(cache.puts.length, 1);
  const key1 = cache.puts[0];
  assert.equal(key1.includes(v1.rootVersion), true);

  // Warm hit re-probes current/version once, performs no shard/patch read and
  // returns the same patched body.
  fx.r2.reset();
  const r1b = await callHandler(env, ctx, QUERY);
  assert.equal(r1b.status, 200);
  const r1bText = await r1b.text();
  assert.equal(JSON.parse(r1bText).features[0].properties.name, 'update-one');
  assert.equal(JSON.parse(r1bText).rootVersion, v1.rootVersion);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(fx.r2.reads.includes(v1.versionKey), true);
  assert.equal(fx.r2.reads.some((key) => key.includes('/shards/')), false);
  assert.equal(fx.r2.reads.some((key) => key.includes('/patches/')), false);
  assert.equal(cache.matches.length, 2);
  assert.equal(cache.puts.length, 1);

  // Publish v2: the very next request sees the new graph; old cache entry is
  // not reused because the version-derived key changed.
  setCurrent(v2.versionSha, 2, [v1.versionSha]);
  fx.r2.reset();
  const r2 = await callHandler(env, ctx, QUERY);
  assert.equal(r2.status, 200);
  const d2 = await r2.json();
  assert.equal(d2.features[0].properties.name, 'update-two');
  assert.equal(d2.rootVersion, v2.rootVersion);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(fx.r2.reads.includes(v2.versionKey), true);
  assert.equal(fx.r2.reads.includes(v2.patchKey), true);
  assert.equal(cache.puts.length, 2);
  assert.notEqual(cache.puts[1], key1);
  assert.equal(cache.puts[1].includes(v2.rootVersion), true);
  assert.equal(cache.store.has(key1), true);
  assert.equal(cache.store.has(cache.puts[1]), true);

  // Rollback to v1 takes effect on the next request without waiting for any TTL.
  // It resolves the v1 key (never the v2 body), and can reuse the correct v1
  // cached entry without reading a shard or patch.
  setCurrent(v1.versionSha, 3, [v2.versionSha]);
  fx.r2.reset();
  const rollback = await callHandler(env, ctx, QUERY);
  assert.equal(rollback.status, 200);
  const rollbackData = await rollback.json();
  assert.equal(rollbackData.features[0].properties.name, 'update-one');
  assert.equal(rollbackData.rootVersion, v1.rootVersion);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(fx.r2.reads.includes(v1.versionKey), true);
  assert.equal(fx.r2.reads.some((key) => key.includes('/shards/')), false);
  assert.equal(cache.puts.length, 2);
  assert.equal(cache.matches.length, 4);

  // Explicit activated history remains independent of the current version and
  // bypasses the shared edge cache (version query parameter is not cacheable).
  setCurrent(v2.versionSha, 4, [v1.versionSha]);
  const matchesBefore = cache.matches.length;
  const putsBefore = cache.puts.length;
  fx.r2.reset();
  const historic = await callHandler(env, ctx, `${QUERY}&version=${v1.versionSha}`);
  assert.equal(historic.status, 200);
  const historicData = await historic.json();
  assert.equal(historicData.features[0].properties.name, 'update-one');
  assert.equal(historicData.rootVersion, v1.rootVersion);
  assert.notEqual(historicData.rootVersion, v2.rootVersion);
  assertCurrentProbeCount(fx.r2.reads, 1);
  assert.equal(fx.r2.reads.includes(v1.versionKey), true);
  assert.equal(cache.matches.length, matchesBefore);
  assert.equal(cache.puts.length, putsBefore);

  // Latest still serves v2 after the explicit historical read.
  const latest = await callHandler(env, ctx, QUERY);
  assert.equal(latest.status, 200);
  const latestData = await latest.json();
  assert.equal(latestData.features[0].properties.name, 'update-two');
  assert.equal(latestData.rootVersion, v2.rootVersion);
});


// ---- Progressive stream contract regressions (synthetic fixtures only) ----

function buildProgressivePhaseFixture({ catalogueOnlyIds = [], allowProvince110000 = false } = {}) {
  const year = 2020;
  const makeFeature = (featureId, code, name) => ({
    type: 'Feature',
    properties: {
      featureId,
      code,
      name,
      level: 'province',
      provinceCode: code,
      provinceName: name,
      year,
      kind: '省',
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
    catalogueOnlyIds,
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
  const scopeIds = [`${year}/province/all`];
  if (allowProvince110000) scopeIds.push(`${year}/province/110000`);
  const phaseDoc = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    schema: 'ctamap-native-features-phase-v1', phase: 'edge-stream-regression', scope: 'native-preview-test', year,
    yearIndex: { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) },
    coverage: {
      years: [year], levels: ['province'], provinces: ['110000', '120000'],
      scopeIds,
    },
    completeScopeIds: [`${year}/province/all`],
  };
  const phaseText = JSON.stringify(phaseDoc);
  const phaseKey = 'native-features/phase.json';
  const r2 = new FakeR2();
  r2.put(phaseKey, phaseText);
  r2.put(yearIndexKey, yearIndexText);
  r2.put(scopeKey, scopeManifestText);
  chunkKeys.forEach((key, i) => r2.put(key, chunkTexts[i]));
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
    r2, features, chunkKeys,
    env: {
      DATA: r2,
      DB: db,
      NATIVE_FEATURES_PHASE_ROOT_KEY: phaseKey,
      NATIVE_FEATURES_PHASE_ROOT_SHA256: sha(phaseText),
    },
  };
}

test('edge cache: progressive stream prefix carries complete catalogueOnlyIds before features', async () => {
  const fx = buildProgressivePhaseFixture({ catalogueOnlyIds: ['p-110000'] });
  const res = await callHandler(fx.env, makeCtx(), 'year=2020&level=province&province=all');
  assert.equal(res.status, 200);
  const text = await res.text();
  const firstLine = text.slice(0, text.indexOf('\n'));
  assert.match(firstLine, /"catalogueOnlyIds":\["p-110000"\].*"features":\[$/);
  assert.equal((text.match(/"catalogueOnlyIds"/g) || []).length, 1);
  const data = JSON.parse(text);
  assert.equal(data.precision, 'native');
  assert.equal(data.features.length, 2);
  assert.deepEqual(data.catalogueOnlyIds, ['p-110000']);
});

test('edge cache: filtered fallback omits untrusted prefix catalogue and keeps exact tail', async () => {
  const fx = buildProgressivePhaseFixture({ catalogueOnlyIds: ['p-110000'], allowProvince110000: true });
  const res = await callHandler(fx.env, makeCtx(), 'year=2020&level=province&province=110000');
  assert.equal(res.status, 200);
  const text = await res.text();
  const firstLine = text.slice(0, text.indexOf('\n'));
  assert.equal(Object.prototype.hasOwnProperty.call(JSON.parse(firstLine.replace(/,"features":\s*\[\s*$/, '}')), 'catalogueOnlyIds'), false);
  assert.equal((text.match(/"catalogueOnlyIds"/g) || []).length, 1);
  const data = JSON.parse(text);
  assert.deepEqual(data.features.map((f) => f.properties.featureId), ['p-110000']);
  assert.deepEqual(data.catalogueOnlyIds, ['p-110000']);
});

function progressiveWatermarkDb({ topology = 0, attribute = 0, missingAttributeTable = false } = {}) {
  const queries = [];
  return {
    queries,
    prepare(sql) {
      return {
        bind() { return this; },
        async first() {
          queries.push(sql);
          if (/topology_review_events/i.test(sql)) return { watermark: topology };
          if (/web_review_events/i.test(sql)) {
            if (missingAttributeTable) throw new Error('no such table: web_review_events');
            return { watermark: attribute };
          }
          return null;
        },
        async all() { return { results: [] }; },
        async run() { return {}; },
      };
    },
  };
}

test('immutable revision: opaque digest binds topology and attribute review watermarks with legacy DB tolerance', async () => {
  const fx = buildProgressivePhaseFixture();
  const query = 'year=2020&level=province&province=all';
  const request = async (db, ifNoneMatch) => {
    const headers = ifNoneMatch ? { 'If-None-Match': `"${ifNoneMatch}"` } : {};
    const response = await handleNativeFeatures(
      new Request(`${BASE}/api/native-features?${query}`, { headers }), { ...fx.env, DB: db }, makeCtx());
    if (response.status === 200) await response.text();
    return response;
  };

  const baseDb = progressiveWatermarkDb({ topology: 5, attribute: 7 });
  const first = await request(baseDb);
  assert.equal(first.status, 200);
  const revision = first.headers.get('x-ctamap-immutable-revision');
  const rootVersion = first.headers.get('x-ctamap-root-version');
  assert.match(revision || '', new RegExp(`^${rootVersion}\\.[0-9a-f]{64}$`));
  assert.equal(baseDb.queries.filter((sql) => /web_review_events/i.test(sql)).length, 1);

  // Attribute table absent behaves like watermark 0: 5 + 7 == 12 + 0.
  const legacyDb = progressiveWatermarkDb({ topology: 12, missingAttributeTable: true });
  const legacyRevision = (await request(legacyDb)).headers.get('x-ctamap-immutable-revision');
  assert.equal(legacyRevision, revision);
  assert.equal((await request(legacyDb, revision)).status, 304);

  // New attribute review event advances watermark and invalidates prior 304.
  const reviewedDb = progressiveWatermarkDb({ topology: 5, attribute: 8 });
  const nextRevision = (await request(reviewedDb)).headers.get('x-ctamap-immutable-revision');
  assert.notEqual(nextRevision, revision);
  assert.equal((await request(reviewedDb, revision)).status, 200);
});

test('root contract: public payload omits internal pins while includePins restores server-only fields', async () => {
  const fx = buildProgressivePhaseFixture();
  const publicContract = await loadNativeRootContract(fx.env);
  for (const key of ['rootIndexSha256', 'manifestSha256', 'fullScopeRegistrySha256', 'baselineDependency']) {
    assert.equal(Object.prototype.hasOwnProperty.call(publicContract, key), false, `public contract leaked ${key}`);
  }
  const internal = await loadNativeRootContract(fx.env, { includePins: true });
  assert.match(internal.rootIndexSha256, /^[0-9a-f]{64}$/);
  assert.equal(internal.manifestSha256, null);
  assert.equal(internal.fullScopeRegistrySha256, null);
  assert.equal(internal.baselineDependency, null);
});

test('edge cache: progressive stream immutable 304 skips chunks and reader cancel stops later chunks', async () => {
  const fx = buildProgressivePhaseFixture();
  const query = 'year=2020&level=province&province=all';
  const cold = await callHandler(fx.env, makeCtx(), query);
  assert.equal(cold.status, 200);
  const revision = cold.headers.get('x-ctamap-immutable-revision');
  const rootVersion = cold.headers.get('x-ctamap-root-version');
  assert.ok(revision && new RegExp(`^${rootVersion}\\.[0-9a-f]{64}$`).test(revision));
  assert.equal(revision.includes('2020'), false, 'opaque revision must not expose scope/pins');
  assert.equal(cold.headers.get('etag'), `"${revision}"`);
  const emptyTail = await cold.text();
  const coldData = JSON.parse(emptyTail);
  assert.equal(coldData.features.length, 2);
  for (const key of ['rootIndexSha256', 'manifestSha256', 'fullScopeRegistrySha256', 'baselineDependency']) {
    assert.equal(Object.prototype.hasOwnProperty.call(coldData, key), false, `public body leaked ${key}`);
    assert.equal(emptyTail.includes(`"${key}"`), false, `public body leaked ${key}`);
  }

  fx.r2.reset();
  const warm = await callHandler(fx.env, makeCtx(), query, { 'If-None-Match': `"${revision}"` });
  assert.equal(warm.status, 304);
  assert.equal(await warm.text(), '');
  assert.equal(warm.headers.get('etag'), `"${revision}"`);
  assert.equal(fx.r2.reads.some((key) => key.includes('/chunks/') || key.includes('/scopes/')), false);

  fx.r2.reset();
  const streamed = await callHandler(fx.env, makeCtx(), query);
  const reader = streamed.body.getReader();
  const decoder = new TextDecoder();
  let text = '';
  for (let i = 0; i < 50; i += 1) {
    const { value, done } = await reader.read();
    if (done) break;
    text += decoder.decode(value, { stream: true });
    if (text.includes('p-110000')) break;
  }
  assert.equal(text.includes('p-110000'), true);
  assert.equal(fx.r2.reads.includes(fx.chunkKeys[1]), false);
  await reader.cancel();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(fx.r2.reads.includes(fx.chunkKeys[1]), false);
});


// ---- Native year-index record counts (synthetic fixtures only) ----
function countIds(prefix, count) {
  return Array.from({ length: count }, (_, i) => `${prefix}-${i}`);
}

function buildCountsFixture({ year = 2020, province, prefecture, county, catalogueOnly = {}, scope000000 = {} } = {}) {
  const fx = buildOverlayFixture({ year, level: 'county', province: '110000' });
  const carrier = {
    province: Number(scope000000.province || 0),
    prefecture: Number(scope000000.prefecture || 0),
    county: Number(scope000000.county || 0),
  };
  const cat = {
    province: Number(catalogueOnly.province || 0),
    prefecture: Number(catalogueOnly.prefecture || 0),
    county: Number(catalogueOnly.county || 0),
  };
  const shaValue = 'd'.repeat(64);
  const entry = (level, scope, features, ids = []) => ({
    key: `native-features/shards/${year}/${level}/${scope}.json`,
    bytes: 128,
    sha256: shaValue,
    features,
    catalogueOnlyIds: ids,
  });
  const levels = {
    province: {
      all: entry('province', 'all', province, countIds('all-prov', 2)),
      '110000': entry('province', '110000', 0, countIds('prov', cat.province)),
      '000000': entry('province', '000000', carrier.province, []),
    },
    prefecture: {
      all: entry('prefecture', 'all', 999, countIds('all-pref', 3)),
      '110000': entry('prefecture', '110000', prefecture - carrier.prefecture, countIds('pref', cat.prefecture)),
      '000000': entry('prefecture', '000000', carrier.prefecture, []),
    },
    county: {
      all: entry('county', 'all', 999, countIds('all-cnty', 4)),
      '110000': entry('county', '110000', Math.floor((county - carrier.county) / 2), countIds('cnty-a', cat.county)),
      '120000': entry('county', '120000', county - carrier.county - Math.floor((county - carrier.county) / 2), []),
      '000000': entry('county', '000000', carrier.county, []),
    },
  };
  const yearIndex = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    year,
    levels,
  };
  const yearIndexText = JSON.stringify(yearIndex);
  fx.r2.put(fx.keys.year, yearIndexText);
  fx.root.years[String(year)] = {
    key: fx.keys.year,
    bytes: bytesOf(yearIndexText),
    sha256: sha(yearIndexText),
  };
  fx.root.coverage.provinces = ['110000', '120000', '000000'];
  const rootText = JSON.stringify(fx.root);
  fx.r2.put(fx.keys.root, rootText);
  fx.manifest.entryIndex = {
    key: fx.keys.root,
    bytes: bytesOf(rootText),
    sha256: sha(rootText),
  };
  const manifestText = JSON.stringify(fx.manifest);
  fx.r2.put(fx.keys.manifest, manifestText);
  fx.rootSha = sha(rootText);
  fx.manifestSha = sha(manifestText);
  fx.yearIndexText = yearIndexText;
  return fx;
}

async function callMeta(env, query) {
  const response = await handleNativeFeaturesMeta(
    new Request(`${BASE}/api/native-features-meta?${query}`, { method: 'GET' }),
    env,
    makeCtx(),
  );
  return response;
}

test('native counts: scoped meta adds year-index counts with no geometry reads; legacy unscoped stays additive-free', async () => {
  const fx = buildCountsFixture({
    year: 1999,
    province: 35,
    prefecture: 347,
    county: 2871,
    catalogueOnly: {},
    scope000000: { province: 1, prefecture: 1, county: 1 },
  });
  fx.r2.reset();
  const scoped = await callMeta({ DATA: fx.r2 }, 'year=1999&level=province');
  assert.equal(scoped.status, 200);
  const data = await scoped.json();
  assert.deepEqual(data.levelCounts, {
    year: 1999, province: 35, prefecture: 347, county: 2871, total: 3253,
  });
  assert.deepEqual(data.catalogueOnly, { province: 0, prefecture: 0, county: 0, total: 0 });
  assert.deepEqual(data.scope000000, { province: 1, prefecture: 1, county: 1, total: 3 });
  assert.equal(fx.r2.reads.some((key) => key.includes('/shards/') || key.includes('/chunks/') || key.includes('/scopes/')), false);
  assert.equal(fx.r2.reads.includes(fx.keys.year), true);
  const metaIndexReads = fx.r2.reads.filter((key) => key === fx.keys.year).length;
  assert.equal(metaIndexReads, 1);

  // Two scope levels share the same year-index count, still no geometry read.
  for (const level of ['prefecture', 'county']) {
    fx.r2.reset();
    const response = await callMeta({ DATA: fx.r2 }, `year=1999&level=${level}`);
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.equal(body.levelCounts.province, 35);
    assert.equal(body.levelCounts.prefecture, 347);
    assert.equal(body.levelCounts.county, 2871);
    assert.equal(fx.r2.reads.some((key) => key.includes('/shards/') || key.includes('/chunks/') || key.includes('/scopes/')), false);
  }

  // Legacy unscoped meta keeps the exact old shape and exposes no additive fields.
  const legacy = await callMeta({ DATA: fx.r2 }, '');
  assert.equal(legacy.status, 200);
  const legacyText = await legacy.text();
  const legacyData = JSON.parse(legacyText);
  assert.equal(Object.hasOwn(legacyData, 'bboxScopes'), false);
  assert.equal(Object.hasOwn(legacyData, 'levelCounts'), false);
  assert.equal(Object.hasOwn(legacyData, 'catalogueOnly'), false);
  assert.equal(Object.hasOwn(legacyData, 'scope000000'), false);
});

test('native counts: official 1949/1960/1999/2026 totals separate catalogueOnly and 000000 carriers', async () => {
  const official = [
    { year: 1949, province: 51, prefecture: 523, county: 2632, catalogueOnly: { province: 0, prefecture: 0, county: 384 }, scope000000: { province: 0, prefecture: 1, county: 1 } },
    { year: 1960, province: 31, prefecture: 283, county: 2238, catalogueOnly: { province: 0, prefecture: 0, county: 205 }, scope000000: { province: 0, prefecture: 1, county: 1 } },
    { year: 1999, province: 35, prefecture: 347, county: 2871, catalogueOnly: { province: 0, prefecture: 0, county: 0 }, scope000000: { province: 1, prefecture: 1, county: 1 } },
    { year: 2026, province: 34, prefecture: 345, county: 2854, catalogueOnly: { province: 0, prefecture: 0, county: 0 }, scope000000: { province: 0, prefecture: 0, county: 1 } },
  ];
  for (const expected of official) {
    const fx = buildCountsFixture(expected);
    const response = await callMeta({ DATA: fx.r2 }, `year=${expected.year}&level=province`);
    assert.equal(response.status, 200);
    const data = await response.json();
    assert.deepEqual(data.levelCounts, {
      year: expected.year,
      province: expected.province,
      prefecture: expected.prefecture,
      county: expected.county,
      total: expected.province + expected.prefecture + expected.county,
    });
    assert.deepEqual(data.catalogueOnly, {
      ...expected.catalogueOnly,
      total: expected.catalogueOnly.province + expected.catalogueOnly.prefecture + expected.catalogueOnly.county,
    });
    assert.deepEqual(data.scope000000, {
      ...expected.scope000000,
      total: expected.scope000000.province + expected.scope000000.prefecture + expected.scope000000.county,
    });
  }
});

test('native counts: malformed scoped year index fails closed with 503 corrupt', async () => {
  const fx = buildCountsFixture({
    year: 2020, province: 2, prefecture: 2, county: 2,
    catalogueOnly: {}, scope000000: {},
  });
  const badKey = ['native-features', 'shards', '2020', 'province', '110000.json'].join('/');
  const badText = JSON.stringify({
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    year: 2020,
    levels: {
      province: {
        '110000': { key: badKey, bytes: 128, sha256: 'd'.repeat(64), features: -1, catalogueOnlyIds: [], bbox: [73, 18, 135, 54] },
      },
    },
  });
  fx.r2.put(fx.keys.year, badText);
  fx.root.years['2020'] = { key: fx.keys.year, bytes: bytesOf(badText), sha256: sha(badText) };
  const rootText = JSON.stringify(fx.root);
  fx.r2.put(fx.keys.root, rootText);
  fx.manifest.entryIndex = { key: fx.keys.root, bytes: bytesOf(rootText), sha256: sha(rootText) };
  fx.r2.put(fx.keys.manifest, JSON.stringify(fx.manifest));
  const response = await callMeta({ DATA: fx.r2 }, 'year=2020&level=province');
  assert.equal(response.status, 503);
  const body = await response.json();
  assert.equal(body.ok, false);
  assert.equal(body.code, 'corrupt');
  assert.equal(fx.r2.reads.some((key) => key.includes('/shards/')), false);
});


test('native counts: synthetic phase 1999 scoped meta returns exact 35/347/2871 with no shard reads', async () => {
  const fx = buildCountsFixture({
    year: 1999,
    province: 35,
    prefecture: 347,
    county: 2871,
    catalogueOnly: {},
    scope000000: { province: 1, prefecture: 1, county: 1 },
  });
  const phaseDoc = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    schema: 'ctamap-native-features-phase-v1',
    phase: 'edge-counts-phase-1999',
    scope: 'native-preview-test',
    year: 1999,
    yearIndex: {
      key: fx.keys.year,
      bytes: bytesOf(fx.yearIndexText),
      sha256: sha(fx.yearIndexText),
    },
    coverage: {
      years: [1999],
      levels: ['province', 'prefecture', 'county'],
      provinces: ['110000', '120000', '000000'],
      scopeIds: ['1999/province/all'],
    },
    completeScopeIds: ['1999/province/all'],
  };
  const phaseText = JSON.stringify(phaseDoc);
  const phaseKey = 'native-features/phase.json';
  fx.r2.put(phaseKey, phaseText);
  const env = {
    DATA: fx.r2,
    NATIVE_FEATURES_PHASE_ROOT_KEY: phaseKey,
    NATIVE_FEATURES_PHASE_ROOT_SHA256: sha(phaseText),
  };
  fx.r2.reset();
  const response = await callMeta(env, 'year=1999&level=province');
  assert.equal(response.status, 200);
  const data = await response.json();
  assert.equal(data.levelCounts.province, 35);
  assert.equal(data.levelCounts.prefecture, 347);
  assert.equal(data.levelCounts.county, 2871);
  assert.deepEqual(data.catalogueOnly, { province: 0, prefecture: 0, county: 0, total: 0 });
  assert.deepEqual(data.scope000000, { province: 1, prefecture: 1, county: 1, total: 3 });
  assert.equal(data.fullCoverage, false);
  assert.equal(data.partial, true);
  assert.equal(fx.r2.reads.some((key) => key.includes('/shards/') || key.includes('/chunks/') || key.includes('/scopes/')), false);
});


test('native counts: legacy scoped bbox with missing levels and optional features stays 200 with unavailable counts', async () => {
  const fx = buildCountsFixture({
    year: 2020,
    province: 1,
    prefecture: 1,
    county: 1,
    catalogueOnly: {},
    scope000000: {},
  });
  const legacyKey = 'native-features/shards/2020/prefecture/110000.json';
  const legacyIndex = {
    schemaVersion: 1,
    format: 'ctamap-native-features',
    precision: 'native',
    simplified: false,
    year: 2020,
    levels: {
      prefecture: {
        '110000': {
          key: legacyKey,
          bytes: 128,
          sha256: 'd'.repeat(64),
          bbox: [73, 18, 135, 54],
        },
      },
    },
  };
  const legacyText = JSON.stringify(legacyIndex);
  fx.r2.put(fx.keys.year, legacyText);
  fx.root.years['2020'] = {
    key: fx.keys.year,
    bytes: bytesOf(legacyText),
    sha256: sha(legacyText),
  };
  const rootText = JSON.stringify(fx.root);
  fx.r2.put(fx.keys.root, rootText);
  fx.manifest.entryIndex = {
    key: fx.keys.root,
    bytes: bytesOf(rootText),
    sha256: sha(rootText),
  };
  fx.r2.put(fx.keys.manifest, JSON.stringify(fx.manifest));

  const response = await callMeta({ DATA: fx.r2 }, 'year=2020&level=prefecture');
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.ok, true);
  assert.equal(body.bboxScopes.level, 'prefecture');
  assert.equal(body.bboxScopes.provinces.some((entry) => entry.code === '110000'), true);
  assert.equal(body.levelCounts.province, null);
  assert.equal(body.levelCounts.prefecture, null);
  assert.equal(body.levelCounts.county, null);
  assert.equal(fx.r2.reads.some((key) => key.includes('/shards/') || key.includes('/chunks/') || key.includes('/scopes/')), false);
});
