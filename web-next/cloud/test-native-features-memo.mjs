import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { loadNativeRootContract } from './native-features.mjs';

// Isolate-level root-contract memo: warm requests must not re-read or re-parse
// the (multi-MB) manifest/registry, and any root/metadata change must force a
// fresh, fully verified load. A corrupt root must never be served from cache.
const encoder = new TextEncoder();
const sha = (value) => createHash('sha256').update(value).digest('hex');
const bytesOf = (text) => encoder.encode(text).byteLength;

// R2 fake with head() so the memo's metadata signature is available.
class FakeR2Head {
  constructor() {
    this.entries = new Map();
    this.reads = [];
    this.heads = [];
    this.epoch = 0;
  }

  put(key, value) {
    const text = typeof value === 'string' ? value : JSON.stringify(value);
    this.entries.set(key, Buffer.from(text, 'utf8'));
    this.epoch += 1;
  }

  reset() { this.reads = []; this.heads = []; }

  async head(key) {
    this.heads.push(key);
    const bytes = this.entries.get(key);
    if (bytes === undefined) return null;
    return {
      size: bytes.length,
      etag: `"${sha(bytes)}"`,
      version: `v${this.epoch}`,
      uploaded: new Date(1700000000000 + this.epoch),
    };
  }

  async get(key) {
    this.reads.push(key);
    const bytes = this.entries.get(key);
    if (bytes === undefined) return null;
    return {
      size: bytes.length,
      async arrayBuffer() { return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength); },
      async text() { return bytes.toString('utf8'); },
    };
  }
}

const FEATURE = {
  type: 'Feature',
  properties: {
    featureId: 'c-110101', code: '110101', name: 'original', level: 'county',
    provinceCode: '110000', provinceName: '北京市', year: 2020, kind: '市辖区',
  },
  geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] },
};

const YEAR = 2020;
const LEVEL = 'county';
const PROVINCE = '110000';
const SCOPE = 'five-prefecture-layer-overlay';

// Overlay-mode root + manifest (no full-scope registry needed).
function buildOverlayRoot({ versionString = 'root-v1' } = {}) {
  const shardText = JSON.stringify({ type: 'FeatureCollection', features: [FEATURE] });
  const shardKey = `native-features/shards/${YEAR}/${LEVEL}/${PROVINCE}.json`;
  const yearIndex = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    year: YEAR,
    levels: { [LEVEL]: { [PROVINCE]: { key: shardKey, bytes: bytesOf(shardText), sha256: sha(shardText), features: 1 } } },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = `native-features/index/${YEAR}.json`;
  const overlay = { kind: SCOPE, notNationwide: true, years: [YEAR], levels: ['province', 'prefecture', 'county'] };
  const coverage = {
    mode: SCOPE, complete: false, fullCoverage: false, notNationwide: true,
    years: [YEAR], levels: ['province', 'prefecture', 'county'], provinces: [PROVINCE],
  };
  const root = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    version: versionString, scope: SCOPE, fullCoverage: false, overlay, coverage,
    years: { [YEAR]: { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) } },
  };
  const rootText = JSON.stringify(root);
  const rootKey = 'native-features/index.json';
  const manifest = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    version: versionString, scope: SCOPE, fullCoverage: false, overlay, coverage,
    entryIndex: { key: rootKey, bytes: bytesOf(rootText), sha256: sha(rootText) },
    baselineDependency: { stateSha256: 'a'.repeat(64), journalSha256: 'b'.repeat(64) },
  };
  // A large-ish padded note keeps the manifest comfortably bigger than the root.
  manifest.note = 'x'.repeat(2000);
  return {
    rootKey,
    rootText,
    manifest: JSON.stringify(manifest),
    yearIndexKey,
    yearIndexText,
    shardKey,
    shardText,
  };
}

function envOf(r2) {
  return { DATA: r2, DB: undefined, NATIVE_OBJECT_CACHE: new Map() };
}

async function loadVersionId(env) {
  const payload = await loadNativeRootContract(env, { includePins: true });
  return payload;
}

test('memo: warm load re-reads neither root nor manifest and yields the same contract', async () => {
  const fx = buildOverlayRoot();
  const r2 = new FakeR2Head();
  r2.put(fx.rootKey, fx.rootText);
  r2.put('.native-features-manifest.json', fx.manifest);
  r2.put(fx.yearIndexKey, fx.yearIndexText);
  r2.put(fx.shardKey, fx.shardText);
  const env = envOf(r2);

  const cold0 = Date.now();
  const cold = await loadVersionId(env);
  const coldMs = Date.now() - cold0;
  assert.equal(cold.rootVersion.length, 64);
  const UPDATE_KEY = 'native-features/updates/current.json';
  const coldReads = [...r2.reads].sort();
  // Root + manifest (contract load) plus the per-request update pointer probe.
  assert.deepEqual(coldReads, ['.native-features-manifest.json', 'native-features/index.json', UPDATE_KEY]);
  assert.equal(r2.heads.length, 3);

  r2.reset();
  const warm0 = Date.now();
  const warm = await loadVersionId(env);
  const warmMs = Date.now() - warm0;
  // No root/manifest body read remains; only the update pointer probe.
  assert.deepEqual(r2.reads, [UPDATE_KEY]);
  assert.equal(r2.heads.length, 3);
  assert.equal(warm.rootVersion, cold.rootVersion);
  assert.deepEqual(warm.coverage, cold.coverage);
  assert.equal(warm.rootIndexSha256, cold.rootIndexSha256);
  // Warm must be materially cheaper than the cold parse (guard against regressions).
  assert.ok(warmMs <= coldMs, `warm ${warmMs}ms should not exceed cold ${coldMs}ms`);
});

test('memo: republished manifest invalidates and is fully re-verified', async () => {
  const fx = buildOverlayRoot({ versionString: 'root-v1' });
  const r2 = new FakeR2Head();
  r2.put(fx.rootKey, fx.rootText);
  r2.put('.native-features-manifest.json', fx.manifest);
  r2.put(fx.yearIndexKey, fx.yearIndexText);
  const env = envOf(r2);

  const first = await loadVersionId(env);
  r2.reset();
  // Same root bytes, different manifest bytes -> new metadata signature -> miss.
  const fx2 = buildOverlayRoot({ versionString: 'root-v2' });
  // Keep the entryIndex pin consistent with the *new* root so the load is valid.
  r2.put(fx2.rootKey, fx2.rootText);
  r2.put('.native-features-manifest.json', fx2.manifest);
  const second = await loadVersionId(env);
  assert.notEqual(second.rootVersion, first.rootVersion);
  assert.equal(second.rootIndexSha256, sha(fx2.rootText));
  // A miss re-reads both objects rather than serving the stale snapshot.
  assert.deepEqual(r2.reads.sort(), ['.native-features-manifest.json', 'native-features/index.json', 'native-features/updates/current.json']);
});

test('memo: corrupt root after a warm cache is never served (fail-closed)', async () => {
  const fx = buildOverlayRoot();
  const r2 = new FakeR2Head();
  r2.put(fx.rootKey, fx.rootText);
  r2.put('.native-features-manifest.json', fx.manifest);
  const env = envOf(r2);

  const ok = await loadVersionId(env);
  assert.equal(ok.rootVersion.length, 64);

  // Republish a root whose bytes no longer match the manifest double lock.
  const brokenRoot = fx.rootText.replace('root-v1', 'root-v1-tampered');
  r2.put(fx.rootKey, brokenRoot);
  r2.reset();
  await assert.rejects(loadVersionId(env), (error) => {
    assert.equal(error.status, 503);
    assert.equal(error.code, 'corrupt');
    return true;
  });

  // Restoring the exact original bytes must succeed again (no sticky failure
  // and no stale cached snapshot served in between).
  r2.put(fx.rootKey, fx.rootText);
  r2.reset();
  const restored = await loadVersionId(env);
  assert.equal(restored.rootVersion, ok.rootVersion);
  assert.ok(r2.reads.includes('native-features/index.json'), 'restore re-reads the root');
});

test('memo: changed approved full-scope registry env invalidates the cache key', async () => {
  const fx = buildOverlayRoot();
  const r2 = new FakeR2Head();
  r2.put(fx.rootKey, fx.rootText);
  r2.put('.native-features-manifest.json', fx.manifest);
  const baseEnv = envOf(r2);

  const a = await loadVersionId(baseEnv);
  r2.reset();
  const b = await loadVersionId({ ...baseEnv, NATIVE_FULL_SCOPE_REGISTRY_SHA256: 'c'.repeat(64) });
  assert.equal(b.rootVersion, a.rootVersion);
  // Signature includes the approval set, so changing it forces a fresh load.
  assert.deepEqual(r2.reads.sort(), ['.native-features-manifest.json', 'native-features/index.json', 'native-features/updates/current.json']);
});
