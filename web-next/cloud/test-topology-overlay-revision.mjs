import { test } from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';

// Isolate topology.mjs from auth/database/review modules for the public GET
// contract check. The authorization guard itself is still exercised: it must
// call authenticate and fail closed with 401 when it returns null.
const STUB_SOURCES = {
  'stub:topology-session': 'export async function authenticate() { return null; }\n',
  'stub:topology-review-identity': 'export async function independentReviewer() { return false; }\n',
  'stub:topology-core': `
    export async function featureBaselineHash() { return 'stub-baseline'; }
    export async function featureIdentityHash() { return 'stub-identity'; }
    export function replay() { throw new Error('replay stub not expected'); }
    export class VersionConflictError extends Error {}
  `,
  'stub:guest-access': 'export function readContact() { throw Object.assign(new Error("invalid contact"), { status: 400 }); }\n',
  'stub:contribution-review': 'export async function enqueueContribution() { throw Object.assign(new Error("review unavailable"), { status: 503 }); }\n',
};
const STUB_BY_SPECIFIER = new Map([
  ['./session.mjs', 'stub:topology-session'],
  ['./review-identity.mjs', 'stub:topology-review-identity'],
  ['./topology-core.mjs', 'stub:topology-core'],
  ['./guest-access.mjs', 'stub:guest-access'],
  ['./contribution-review.mjs', 'stub:contribution-review'],
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL && context.parentURL.endsWith('/cloud/topology.mjs')) {
      const stubUrl = STUB_BY_SPECIFIER.get(specifier);
      if (stubUrl) return { url: stubUrl, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (Object.hasOwn(STUB_SOURCES, url)) {
      return { format: 'module', source: STUB_SOURCES[url], shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});

const topology = await import('./topology.mjs');

function fixtureFeature() {
  return {
    type: 'Feature',
    properties: {
      featureId: 'a',
      code: '110101',
      name: '测试区',
      level: 'county',
      provinceCode: '110000',
      provinceName: '北京市',
      year: 1950,
      kind: '市辖区',
    },
    geometry: {
      type: 'Polygon',
      coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
    },
  };
}

function fixtureCollection() {
  return {
    type: 'FeatureCollection',
    features: [fixtureFeature()],
    bbox: [0, 0, 1, 1],
    fixtureNote: 'preserve-me',
  };
}

function expectedPublicPayload() {
  const feature = fixtureFeature();
  feature.properties.version = 0;
  return {
    type: 'FeatureCollection',
    features: [feature],
    bbox: [0, 0, 1, 1],
    fixtureNote: 'preserve-me',
    reviewedOverlay: { applied: false, status: 'none', count: 0, scopeCount: 0 },
  };
}

function snapshotDb(clockRows = [{ province: '110000', data: 7, review: 3 }]) {
  return {
    prepare(sql) {
      return {
        bind(..._params) {
          return {
            async first() {
              if (sql.includes('AS topology_json')) {
                return {
                  topology_json: '[]',
                  attributes_json: '[]',
                  clock_json: JSON.stringify(clockRows),
                };
              }
              return null;
            },
            async all() { return { results: [] }; },
            async run() { return {}; },
          };
        },
      };
    },
  };
}

async function callTopology(path, { env = {}, loadBase = fixtureCollection(), method = 'GET', body = undefined } = {}) {
  const init = { method };
  if (body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' };
    init.body = body;
  }
  const response = await topology.handleTopology(
    new Request(`https://example.test${path}`, init),
    env,
    async () => loadBase,
  );
  return response;
}

test('public topology GET omits internal overlayRevision but keeps every business field', async () => {
  const response = await callTopology(
    '/api/topology?year=1950&level=county&province=110000',
    { env: { DB: snapshotDb() } },
  );
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.equal(response.headers.get('x-content-type-options'), 'nosniff');
  assert.match(response.headers.get('content-type') || '', /^application\/json/i);
  assert.equal(response.headers.get('access-control-allow-origin'), null);

  const text = await response.text();
  assert.equal(text.includes('overlayRevision'), false);
  assert.equal(text.includes('d7.r3'), false);
  const data = JSON.parse(text);
  assert.equal(Object.hasOwn(data, 'overlayRevision'), false);
  assert.deepEqual(data, expectedPublicPayload());

  // Editor topologyApi.js contract: only FeatureCollection + features array,
  // and the original feature geometry/identity must remain intact.
  assert.equal(data.type, 'FeatureCollection');
  assert.ok(Array.isArray(data.features));
  assert.equal(data.features.length, 1);
  assert.equal(data.features[0].properties.featureId, 'a');
  assert.equal(data.features[0].properties.name, '测试区');
  assert.deepEqual(data.features[0].geometry, fixtureFeature().geometry);
});

test('no-database public response also omits overlayRevision and keeps cache policy', async () => {
  const response = await callTopology('/api/topology?year=1950&level=county&province=110000');
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.equal(response.headers.get('x-content-type-options'), 'nosniff');
  const text = await response.text();
  assert.equal(text.includes('overlayRevision'), false);
  assert.equal(text.includes('d0.r0'), false);
  const data = JSON.parse(text);
  assert.equal(Object.hasOwn(data, 'overlayRevision'), false);
  assert.deepEqual(data, expectedPublicPayload());
});

test('authorization guards on review routes stay protected; guest writes no longer require login', async () => {
  const db = snapshotDb();
  const post = await callTopology('/api/topology', {
    env: { DB: db, PUBLIC_ORIGIN: 'https://example.test' }, method: 'POST', body: '{}',
  });
  assert.equal(post.status, 400);
  assert.notEqual(post.status, 401);

  const reviews = await callTopology('/api/topology/reviews?status=pending', { env: { DB: db } });
  assert.equal(reviews.status, 401);
  assert.deepEqual(await reviews.json(), { error: '请先登录' });

  const reviewPost = await callTopology('/api/topology/reviews', { env: { DB: db }, method: 'POST', body: '{}' });
  assert.equal(reviewPost.status, 401);
  assert.deepEqual(await reviewPost.json(), { error: '请先登录' });
});

test('internal overlay revision helper and internal overlay result remain available', async () => {
  assert.equal(topology.overlayRevisionString({ data: 7, review: 3 }), 'd7.r3');
  assert.equal(topology.overlayRevisionString({ data: 0, review: 0 }), 'd0.r0');
  assert.equal(topology.overlayRevisionString({ data: -1, review: 'x' }), 'd0.r0');

  const applied = await topology.applyReviewedOverlay(
    snapshotDb([{ province: '110000', data: 7, review: 3 }]),
    { year: 1950, level: 'county', province: '110000' },
    fixtureCollection(),
    { includeAttributes: false },
  );
  assert.equal(applied.overlayRevision, 'd7.r3');
  assert.deepEqual(applied.report, { applied: false, status: 'none', count: 0, scopeCount: 0 });
  assert.equal(applied.collection.features.length, 1);
});
