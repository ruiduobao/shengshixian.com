import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import worker from './worker.mjs';

const origin = 'https://example.test';
const issuer = 'https://topology-test.cloudflareaccess.com';
const audience = 'test-audience';
const point = [1, 0.5];
const moved = [1.1, 0.5];
const makeFeature = (id, ring, year = 1950) => ({
  type: 'Feature',
  properties: { featureId: id, name: id, code: id === 'a' ? '110101' : '110102', level: 'county', provinceCode: '110000', year },
  geometry: { type: 'Polygon', coordinates: [ring] },
});
const features = year => [
  makeFeature('a', [[0,0], [1,0], point, [1,1], [0,1], [0,0]], year),
  makeFeature('b', [[1,0], [2,0], [2,1], [1,1], point, [1,0]], year),
];
const hasPoint = (feature, p) => feature.geometry.coordinates[0].some(x => x[0] === p[0] && x[1] === p[1]);

test('Worker 拓扑共边、独立审阅、版本冲突、撤销和授权', async () => {
  const sql = new DatabaseSync(':memory:');
  sql.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
  const db = { prepare(query) { return { bind(...params) { return {
    async first() { return sql.prepare(query).get(...params) ?? null; },
    async all() { return { results: sql.prepare(query).all(...params) }; },
    async run() { return sql.prepare(query).run(...params); },
  }; } }; } };
  const reads = [];
  const sha = (value) => createHash('sha256').update(value).digest('hex');
  const encoder = new TextEncoder();
  const nativeEntries = new Map();
  {
    const yearKeys = {};
    const shards = new Map();
    for (const year of [1950, 1951, 1952]) {
      const layer = features(year);
      if (year === 1952) for (const f of layer) f.properties.name = '大'.repeat(200000);
      const shardText = JSON.stringify({ type: 'FeatureCollection', features: layer });
      const shardKey = `native-features/shards/${year}/county/110000.json`;
      shards.set(shardKey, shardText);
      const yearIndex = {
        schemaVersion: 1,
        format: 'ctamap-native-features',
        precision: 'native',
        simplified: false,
        year,
        levels: {
          county: {
            110000: { key: shardKey, bytes: encoder.encode(shardText).byteLength, sha256: sha(shardText), features: layer.length },
          },
        },
      };
      const yearIndexText = JSON.stringify(yearIndex);
      const yearIndexKey = `native-features/index/${year}.json`;
      nativeEntries.set(yearIndexKey, yearIndexText);
      yearKeys[String(year)] = { key: yearIndexKey, bytes: encoder.encode(yearIndexText).byteLength, sha256: sha(yearIndexText) };
    }
    const scope = 'five-prefecture-layer-overlay';
    const overlay = { kind: scope, notNationwide: true, years: [1950, 1951, 1952], levels: ['province', 'prefecture', 'county'] };
    const coverage = {
      mode: scope, complete: false, fullCoverage: false, notNationwide: true,
      years: [1950, 1951, 1952], levels: ['province', 'prefecture', 'county'], provinces: ['110000'],
    };
    const root = {
      schemaVersion: 1,
      format: 'ctamap-native-features',
      precision: 'native',
      simplified: false,
      version: 'topology-native-test',
      scope,
      fullCoverage: false,
      overlay,
      coverage,
      years: yearKeys,
    };
    const rootText = JSON.stringify(root);
    const rootKey = 'native-features/index.json';
    nativeEntries.set(rootKey, rootText);
    const manifest = {
      schemaVersion: 1,
      format: 'ctamap-native-features',
      precision: 'native',
      simplified: false,
      version: 'topology-native-test',
      scope,
      fullCoverage: false,
      overlay,
      coverage,
      entryIndex: { key: rootKey, bytes: encoder.encode(rootText).byteLength, sha256: sha(rootText) },
      baselineDependency: { stateSha256: 'a'.repeat(64), journalSha256: 'b'.repeat(64) },
    };
    nativeEntries.set('.native-features-manifest.json', JSON.stringify(manifest));
    for (const [key, text] of shards) nativeEntries.set(key, text);
  }
  const env = {
    DB: db,
    DATA: { async get(key) {
      reads.push(key);
      const text = nativeEntries.get(key);
      if (text === undefined) return null;
      const bytes = encoder.encode(text);
      return {
        size: bytes.byteLength,
        async arrayBuffer() { return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength); },
        async text() { return text; },
      };
    } },
    PUBLIC_ORIGIN: origin, PROPOSALS_POSTING_MODE: 'authenticated', ACCESS_ISSUER: issuer,
    ACCESS_AUD: audience, ACCESS_REVIEWER_EMAILS: 'reviewer@example.com,reviewer2@example.com',
  };
  const { publicKey, privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
  const jwk = { ...publicKey.export({ format: 'jwk' }), alg: 'RS256', use: 'sig', kid: 'test-key' };
  const token = (sub, email) => {
    const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');
    const input = `${encode({ alg: 'RS256', kid: 'test-key' })}.${encode({ iss: issuer, aud: audience, sub, email, exp: Math.floor(Date.now() / 1000) + 600 })}`;
    return `${input}.${sign('RSA-SHA256', Buffer.from(input), privateKey).toString('base64url')}`;
  };
  const alice = token('alice', 'alice@example.com');
  const reviewer = token('reviewer', 'reviewer@example.com');
  const reviewer2 = token('reviewer2', 'reviewer2@example.com');
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    assert.equal(String(url), `${issuer}/cdn-cgi/access/certs`);
    assert.equal(options.redirect, 'error');
    return Response.json({ keys: [jwk] });
  };
  async function call(path, { auth, body, headers = {} } = {}) {
    const h = new Headers(headers);
    if (auth) h.set('Cf-Access-Jwt-Assertion', auth);
    if (body !== undefined) { h.set('Origin', origin); h.set('Content-Type', 'application/json'); }
    const response = await worker.fetch(new Request(`${origin}${path}`, {
      method: body === undefined ? 'GET' : 'POST', headers: h,
      body: body === undefined ? undefined : JSON.stringify(body),
    }), env);
    return { status: response.status, data: await response.json() };
  }
  const post = (path, auth, body) => call(path, { auth, body });
  const getYear = year => call(`/api/topology?year=${year}&level=county&province=110000`);
  const proposal = { year: 1950, level: 'county', province: '110000', selectedId: 'a',
    ops: [{ type: 'move', from: point, to: moved }], versions: { a: 0, b: 0 }, reason: '修正共边', source: '测试资料' };
  const review = (auth, id, decision) => post('/api/topology/reviews', auth, { id, decision, reason: '' });
  const expectGeometry = (collection, p, version) => {
    assert.equal(collection.features.length, 2);
    for (const f of collection.features) {
      assert.equal(hasPoint(f, p), true, f.properties.featureId);
      assert.equal(f.properties.version, version, f.properties.featureId);
    }
  };
  try {
    const initial = await getYear(1950);
    assert.equal(initial.status, 200, JSON.stringify(initial.data));
    expectGeometry(initial.data, point, 0);
    assert.equal((await post('/api/topology', undefined, proposal)).status, 401);
    assert.equal((await call('/api/topology/reviews?status=pending')).status, 401);
    assert.equal((await call('/api/topology/reviews?status=pending', { auth: alice })).status, 403);
    assert.equal((await review(alice, 1, 'accept')).status, 403);

    const first = await post('/api/topology', alice, proposal);
    const stale = await post('/api/topology', alice, { ...proposal, ops: [{ type: 'move', from: point, to: [0.9, 0.5] }] });
    assert.equal(first.status, 201, JSON.stringify(first.data));
    assert.equal(stale.status, 201, JSON.stringify(stale.data));
    assert.equal(first.data.status, 'pending');
    expectGeometry((await getYear(1950)).data, point, 0);
    const pending = await call('/api/topology/reviews?status=pending', { auth: reviewer });
    assert.equal(pending.status, 200);
    const item = pending.data.items.find(x => x.id === first.data.id);
    assert.ok(item);
    assert.deepEqual(item.changes.map(c => c.id).sort(), ['a', 'b']);

    const own = await post('/api/topology', reviewer, proposal);
    assert.equal(own.status, 201);
    assert.equal((await review(reviewer, own.data.id, 'accept')).status, 403);
    assert.equal((await review(reviewer2, own.data.id, 'reject')).status, 400); // rejection requires a reason
    const reject = await post('/api/topology/reviews', reviewer2, { id: own.data.id, decision: 'reject', reason: '不采纳' });
    assert.equal(reject.status, 200);
    assert.equal(reject.data.status, 'rejected');

    const accepted = await review(reviewer, first.data.id, 'accept');
    assert.equal(accepted.status, 200, JSON.stringify(accepted.data));
    assert.equal(accepted.data.status, 'accepted');
    expectGeometry((await getYear(1950)).data, moved, 1);
    expectGeometry((await getYear(1951)).data, point, 0);
    const map = await call('/api/features?year=1950&level=county&province=110000');
    assert.equal(map.status, 200);
    for (const f of map.data.features) assert.equal(hasPoint(f, moved), true);
    assert.equal((await review(reviewer2, stale.data.id, 'accept')).status, 409);
    expectGeometry((await getYear(1950)).data, moved, 1);
    const conflict = await post('/api/topology', alice, proposal);
    assert.equal(conflict.status, 409);
    assert.match(conflict.data.error, /版本冲突/);
    const missingVersion = await post('/api/topology', alice, { ...proposal, ops: [{ type: 'move', from: moved, to: point }], versions: { a: 1 } });
    assert.equal(missingVersion.status, 409);
    assert.equal((await post('/api/topology', alice, { ...proposal, versions: { a: '1' } })).status, 400);

    const beforeOversize = sql.prepare('SELECT COUNT(*) AS count FROM topology_proposals').get().count;
    const oversized = await post('/api/topology', alice, { ...proposal, year: 1952 });
    assert.equal(oversized.status, 413, JSON.stringify(oversized.data));
    assert.match(oversized.data.error, /过大/);
    assert.equal(sql.prepare('SELECT COUNT(*) AS count FROM topology_proposals').get().count, beforeOversize);
    assert.equal(sql.prepare('SELECT COUNT(*) AS count FROM topology_base_locks WHERE year=1952').get().count, 0);

    assert.equal(sql.prepare("SELECT count(*) AS n FROM topology_features WHERE year=1950 AND level='county' AND province='110000'").get().n, 2);
    assert.equal(sql.prepare("SELECT count(*) AS n FROM topology_neighbors WHERE year=1950 AND level='county' AND province='110000'").get().n, 2);
    assert.equal((await review(reviewer, first.data.id, 'revert')).status, 200);
    expectGeometry((await getYear(1950)).data, point, 0);
    expectGeometry((await getYear(1951)).data, point, 0);
    assert.equal(sql.prepare("SELECT count(*) AS n FROM topology_features WHERE year=1950 AND level='county' AND province='110000'").get().n, 0);
    assert.equal(sql.prepare("SELECT count(*) AS n FROM topology_neighbors WHERE year=1950 AND level='county' AND province='110000'").get().n, 0);
    assert.equal((await review(reviewer, first.data.id, 'revert')).status, 409);
    const reaccepted = await review(reviewer2, first.data.id, 'accept');
    assert.equal(reaccepted.status, 200, JSON.stringify(reaccepted.data));
    assert.equal(reaccepted.data.status, 'accepted');
    expectGeometry((await getYear(1950)).data, moved, 1);
    expectGeometry((await getYear(1951)).data, point, 0);
    assert.equal(sql.prepare("SELECT version FROM topology_features WHERE year=1950 AND level='county' AND province='110000' AND feature_id='a'").get().version, 1);
    assert.deepEqual(sql.prepare("SELECT feature_id,neighbor_id FROM topology_neighbors WHERE year=1950 AND level='county' AND province='110000' ORDER BY feature_id").all().map(r => ({ ...r })),
      [{ feature_id: 'a', neighbor_id: 'b' }, { feature_id: 'b', neighbor_id: 'a' }]);
    assert.equal((await review(reviewer2, stale.data.id, 'accept')).status, 409);
    assert.ok(reads.includes('native-features/shards/1950/county/110000.json'));
    assert.equal(reads.some((key) => key.startsWith('packages/')), false);
  } finally {
    globalThis.fetch = originalFetch;
    sql.close();
  }
});
