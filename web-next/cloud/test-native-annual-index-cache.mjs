import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { handleNativeAnnual } from './native-annual.mjs';

// Verified-index memo contract:
// 1. Every request still reads the index object from R2.
// 2. Every pinned request still recomputes and compares the raw-byte SHA-256.
// 3. Only after the exact pin matches may the previously validated structure
//    be reused for the exact (pin, indexKey) pair, skipping JSON.parse and
//    validateIndex. Mutable, unpinned, invalid-config, object-change and
//    failed-validation paths must never reuse or poison that entry.

const BASE = 'https://example.test';
const PREFIX = 'native-annual/';
const DEFAULT_KEY = `${PREFIX}index.json`;
const ALT_KEY = `${PREFIX}indexes/gen-cache.json`;
const FIELDS = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind'];
const FORMATS = ['shp', 'kml', 'geojson'];
const encoder = new TextEncoder();

const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');
const toBytes = (value) => {
  if (value instanceof Uint8Array) return value;
  return encoder.encode(typeof value === 'string' ? value : JSON.stringify(value));
};

function buildFixture({ year = 2025, salt = 'default' } = {}) {
  const objects = new Map();
  const putObject = (relativeKey, text) => {
    const bytes = toBytes(text);
    objects.set(`${PREFIX}${relativeKey}`, Uint8Array.from(bytes));
    return { key: relativeKey, bytes: bytes.byteLength, sha256: sha256(bytes) };
  };
  const gpkg = putObject(`downloads/T${year}.gpkg`, `GPKG-${year}-${salt}`);
  const formats = {};
  for (const format of FORMATS) {
    formats[format] = putObject(
      `annual-formats/${year}/${format}.zip`,
      `${format.toUpperCase()}-${year}-${salt}`,
    );
  }
  const doc = {
    schemaVersion: 1,
    version: 'native-annual',
    precision: 'native',
    fields: [...FIELDS],
    years: [{ year, gpkg, formats }],
  };
  const text = JSON.stringify(doc);
  const bytes = toBytes(text);
  return { doc, text, bytes, pin: sha256(bytes), objects };
}

class FakeR2 {
  constructor(objects = new Map()) {
    this.entries = new Map();
    this.gets = [];
    for (const [key, value] of objects) this.entries.set(key, Uint8Array.from(toBytes(value)));
  }

  set(key, value) {
    this.entries.set(key, Uint8Array.from(toBytes(value)));
  }

  async get(key) {
    this.gets.push(key);
    const bytes = this.entries.get(key);
    if (bytes === undefined) return null;
    return {
      size: bytes.byteLength,
      async arrayBuffer() {
        return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
      },
    };
  }
}

function pinnedEnv(bucket, pin, extra = {}) {
  return {
    ANNUAL_DOWNLOADS: bucket,
    ANNUAL_DOWNLOADS_INDEX_SHA256: pin,
    ...extra,
  };
}

// Count index reads, SHA-256 pin digests and JSON.parse calls for one request.
async function measured(env, path = '/api/files?year=2025', options = {}) {
  // Build the Request before installing the JSON.parse counter: undici's
  // Request constructor internally clones init data with JSON.parse.
  const request = new Request(`${BASE}${path}`, {
    method: options.method || 'GET',
    headers: options.headers || {},
  });
  const subtle = globalThis.crypto.subtle;
  const originalDigest = subtle.digest;
  const originalParse = JSON.parse;
  let digests = 0;
  let parses = 0;
  subtle.digest = function (...args) {
    digests += 1;
    return originalDigest.apply(this, args);
  };
  JSON.parse = function (...args) {
    parses += 1;
    return originalParse.apply(this, args);
  };
  try {
    const response = await handleNativeAnnual(request, env);
    const text = await response.text();
    const data = text ? originalParse(text) : null;
    return { response, text, data, parses, digests };
  } finally {
    JSON.parse = originalParse;
    subtle.digest = originalDigest;
  }
}

test('warm pinned hit still reads R2 and verifies the pin, but skips parse/validate', async () => {
  const fx = buildFixture({ year: 2025, salt: 'warm-hit' });
  const bucket = new FakeR2(fx.objects);
  bucket.set(DEFAULT_KEY, fx.bytes);
  const env = pinnedEnv(bucket, fx.pin);

  const cold = await measured(env, '/api/files?year=2025');
  assert.equal(cold.response.status, 200);
  assert.deepEqual(cold.data.files.map((file) => file.year), [2025]);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(cold.digests, 1);
  assert.equal(cold.parses, 1);

  bucket.gets.length = 0;
  const warm = await measured(env, '/api/files?year=2025');
  assert.equal(warm.response.status, 200);
  assert.equal(warm.text, cold.text);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(warm.digests, 1);
  assert.equal(warm.parses, 0);

  bucket.gets.length = 0;
  const head = await measured(env, '/api/files?year=2025', { method: 'HEAD' });
  assert.equal(head.response.status, 200);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(head.digests, 1);
  assert.equal(head.parses, 0);
});

test('mutable object change fails old pin; exact new pin misses the cached index', async () => {
  const a = buildFixture({ year: 2025, salt: 'mutable-a' });
  const b = buildFixture({ year: 2026, salt: 'mutable-b' });
  const bucket = new FakeR2(a.objects);
  bucket.set(DEFAULT_KEY, a.bytes);
  const envA = pinnedEnv(bucket, a.pin);
  const envB = pinnedEnv(bucket, b.pin);

  const coldA = await measured(envA, '/api/files?year=2025');
  assert.equal(coldA.response.status, 200);
  assert.equal(coldA.parses, 1);
  assert.equal(coldA.digests, 1);

  // The default index key is mutable: new bytes under the old pin must be
  // rejected before the cached index could be returned.
  bucket.set(DEFAULT_KEY, b.bytes);
  bucket.gets.length = 0;
  const mismatch = await measured(envA, '/api/files?year=2025');
  assert.equal(mismatch.response.status, 503);
  assert.equal(mismatch.data.code, 'index_pin_mismatch');
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(mismatch.digests, 1);
  assert.equal(mismatch.parses, 0);

  // New pin matches new bytes: the old cached validated index is not reused.
  bucket.gets.length = 0;
  const freshB = await measured(envB, '/api/files?year=2026');
  assert.equal(freshB.response.status, 200);
  assert.deepEqual(freshB.data.files.map((file) => file.year), [2026]);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(freshB.digests, 1);
  assert.equal(freshB.parses, 1);

  // Same exact pin/key now hits despite the R2 read and digest still running.
  bucket.gets.length = 0;
  const warmB = await measured(envB, '/api/files?year=2026');
  assert.equal(warmB.response.status, 200);
  assert.equal(warmB.text, freshB.text);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(warmB.digests, 1);
  assert.equal(warmB.parses, 0);

  // Rolling back config and bytes must never return B's cached data for A.
  bucket.set(DEFAULT_KEY, a.bytes);
  const rollback = await measured(envA, '/api/files?year=2025');
  assert.equal(rollback.response.status, 200);
  assert.deepEqual(rollback.data.files.map((file) => file.year), [2025]);
  assert.equal(rollback.digests, 1);
  assert.ok(rollback.parses <= 1);

  // Removing the object after a warm cache must still fail closed.
  bucket.entries.delete(DEFAULT_KEY);
  bucket.gets.length = 0;
  const missing = await measured(envA, '/api/files?year=2025');
  assert.equal(missing.response.status, 503);
  assert.equal(missing.data.code, 'index_missing');
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(missing.digests, 0);
  assert.equal(missing.parses, 0);

  bucket.set(DEFAULT_KEY, a.bytes);
  const restored = await measured(envA, '/api/files?year=2025');
  assert.equal(restored.response.status, 200);
  assert.deepEqual(restored.data.files.map((file) => file.year), [2025]);
  assert.equal(restored.digests, 1);
});

test('indexKey participates in the cache key even when pin and bytes match', async () => {
  const fx = buildFixture({ year: 2025, salt: 'key-switch' });
  const bucket = new FakeR2(fx.objects);
  bucket.set(DEFAULT_KEY, fx.bytes);
  bucket.set(ALT_KEY, fx.bytes);
  const envDefault = pinnedEnv(bucket, fx.pin);
  const envAlt = pinnedEnv(bucket, fx.pin, { ANNUAL_DOWNLOADS_INDEX_KEY: ALT_KEY });

  const first = await measured(envDefault, '/api/files?year=2025');
  assert.equal(first.response.status, 200);
  assert.equal(first.parses, 1);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);

  bucket.gets.length = 0;
  const switched = await measured(envAlt, '/api/files?year=2025');
  assert.equal(switched.response.status, 200);
  assert.deepEqual(bucket.gets, [ALT_KEY]);
  assert.equal(switched.digests, 1);
  assert.equal(switched.parses, 1);

  bucket.gets.length = 0;
  const warmAlt = await measured(envAlt, '/api/files?year=2025');
  assert.equal(warmAlt.response.status, 200);
  assert.deepEqual(bucket.gets, [ALT_KEY]);
  assert.equal(warmAlt.digests, 1);
  assert.equal(warmAlt.parses, 0);
});

test('no-pin legacy reads stay uncached, follow mutable bytes, and miss pinned cache', async () => {
  const a = buildFixture({ year: 2025, salt: 'legacy-a' });
  const b = buildFixture({ year: 2026, salt: 'legacy-b' });
  const bucket = new FakeR2(a.objects);
  bucket.set(DEFAULT_KEY, a.bytes);
  const legacyEnv = { DATA: bucket };

  const first = await measured(legacyEnv, '/api/files?year=2025');
  assert.equal(first.response.status, 200);
  assert.equal(first.parses, 1);
  assert.equal(first.digests, 0);

  bucket.gets.length = 0;
  const second = await measured(legacyEnv, '/api/files?year=2025');
  assert.equal(second.response.status, 200);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(second.parses, 1);
  assert.equal(second.digests, 0);

  // Mutable no-pin object changes are picked up because nothing is cached.
  bucket.set(DEFAULT_KEY, b.bytes);
  const changed = await measured(legacyEnv, '/api/files?year=2026');
  assert.equal(changed.response.status, 200);
  assert.deepEqual(changed.data.files.map((file) => file.year), [2026]);
  assert.equal(changed.parses, 1);
  assert.equal(changed.digests, 0);

  // Pinned cache is warmed for the same bytes, then a no-pin request with
  // identical bytes still parses fresh and never gets served from that cache.
  const pinned = pinnedEnv(bucket, b.pin);
  const pinnedCold = await measured(pinned, '/api/files?year=2026');
  assert.equal(pinnedCold.response.status, 200);
  assert.equal(pinnedCold.parses, 1);
  assert.equal(pinnedCold.digests, 1);

  const legacyAgain = await measured(legacyEnv, '/api/files?year=2026');
  assert.equal(legacyAgain.response.status, 200);
  assert.equal(legacyAgain.parses, 1);
  assert.equal(legacyAgain.digests, 0);

  // The unpinned read neither overwrote nor poisoned the verified entry.
  const pinnedWarm = await measured(pinned, '/api/files?year=2026');
  assert.equal(pinnedWarm.response.status, 200);
  assert.equal(pinnedWarm.digests, 1);
  assert.equal(pinnedWarm.parses, 0);
});

test('invalid config fails closed before R2/cache and leaves verified cache intact', async () => {
  const fx = buildFixture({ year: 2025, salt: 'invalid-config' });
  const bucket = new FakeR2(fx.objects);
  bucket.set(DEFAULT_KEY, fx.bytes);
  const validEnv = pinnedEnv(bucket, fx.pin);
  const cold = await measured(validEnv, '/api/files?year=2025');
  assert.equal(cold.response.status, 200);
  assert.equal(cold.parses, 1);

  const decoy = new FakeR2(fx.objects);
  decoy.set(DEFAULT_KEY, fx.bytes);
  const cases = [
    ['missing pin', { ANNUAL_DOWNLOADS: bucket }, 'index_pin_required'],
    ['invalid pin', {
      ANNUAL_DOWNLOADS: bucket,
      ANNUAL_DOWNLOADS_INDEX_SHA256: 'not-a-pin',
    }, 'index_pin_invalid'],
    ['invalid key', {
      ANNUAL_DOWNLOADS: bucket,
      ANNUAL_DOWNLOADS_INDEX_SHA256: fx.pin,
      ANNUAL_DOWNLOADS_INDEX_KEY: `${PREFIX}indexes/../escape.json`,
    }, 'index_key_invalid'],
    ['invalid binding', {
      ANNUAL_DOWNLOADS: { get: 'not-a-function' },
      ANNUAL_DOWNLOADS_INDEX_SHA256: fx.pin,
    }, 'annual_binding_invalid'],
    ['orphan pin without binding', {
      DATA: decoy,
      ANNUAL_DOWNLOADS_INDEX_SHA256: fx.pin,
    }, 'annual_binding_required'],
  ];
  const bucketReadsBefore = bucket.gets.length;
  for (const [label, badEnv, code] of cases) {
    const res = await measured(badEnv, '/api/files?year=2025');
    assert.equal(res.response.status, 503, label);
    assert.equal(res.data.code, code, label);
    assert.equal(res.parses, 0, label);
    assert.equal(res.digests, 0, label);
    assert.equal(res.text.includes('"files"'), false, label);
  }
  assert.equal(bucket.gets.length, bucketReadsBefore);
  assert.equal(decoy.gets.length, 0);

  bucket.gets.length = 0;
  const after = await measured(validEnv, '/api/files?year=2025');
  assert.equal(after.response.status, 200);
  assert.deepEqual(bucket.gets, [DEFAULT_KEY]);
  assert.equal(after.digests, 1);
  assert.equal(after.parses, 0);
});

test('corrupt or structurally invalid pinned indexes fail closed and are never cached', async () => {
  const good = buildFixture({ year: 2025, salt: 'corrupt-good' });
  const malformed = toBytes('{"years":');
  const malformedPin = sha256(malformed);
  const brokenDoc = JSON.parse(good.text);
  brokenDoc.version = 'wrong-version';
  const brokenBytes = toBytes(JSON.stringify(brokenDoc));
  const brokenPin = sha256(brokenBytes);

  const bucket = new FakeR2(good.objects);
  bucket.set(DEFAULT_KEY, malformed);
  const malformedEnv = pinnedEnv(bucket, malformedPin);
  for (let index = 0; index < 2; index += 1) {
    const res = await measured(malformedEnv, '/api/files?year=2025');
    assert.equal(res.response.status, 503);
    assert.equal(res.data.code, 'corrupt');
    assert.equal(res.digests, 1);
    assert.equal(res.parses, 1);
  }

  bucket.set(DEFAULT_KEY, brokenBytes);
  const brokenEnv = pinnedEnv(bucket, brokenPin);
  for (let index = 0; index < 2; index += 1) {
    const res = await measured(brokenEnv, '/api/files?year=2025');
    assert.equal(res.response.status, 503);
    assert.equal(res.data.code, 'corrupt');
    assert.equal(res.digests, 1);
    assert.equal(res.parses, 1);
  }

  // A valid index still caches and is reusable after the failed attempts.
  bucket.set(DEFAULT_KEY, good.bytes);
  const goodEnv = pinnedEnv(bucket, good.pin);
  const cold = await measured(goodEnv, '/api/files?year=2025');
  assert.equal(cold.response.status, 200);
  assert.equal(cold.parses, 1);
  const warm = await measured(goodEnv, '/api/files?year=2025');
  assert.equal(warm.response.status, 200);
  assert.equal(warm.parses, 0);
  assert.equal(warm.digests, 1);

  // Matching a corrupt object's own pin must not reuse the previously
  // validated index stored under the other pin.
  bucket.set(DEFAULT_KEY, malformed);
  const poisoned = await measured(malformedEnv, '/api/files?year=2025');
  assert.equal(poisoned.response.status, 503);
  assert.equal(poisoned.data.code, 'corrupt');
  assert.equal(poisoned.parses, 1);
  assert.equal(poisoned.digests, 1);

  // Restoring the valid bytes/pin still yields the right data.
  bucket.set(DEFAULT_KEY, good.bytes);
  const restored = await measured(goodEnv, '/api/files?year=2025');
  assert.equal(restored.response.status, 200);
  assert.deepEqual(restored.data.files.map((file) => file.year), [2025]);
  assert.equal(restored.digests, 1);
  assert.ok(restored.parses <= 1);
});
