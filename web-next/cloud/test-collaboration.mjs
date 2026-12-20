import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import worker from './worker.mjs';

const origin = 'https://example.test';
const issuer = 'https://collaboration-test.cloudflareaccess.com';
const audience = 'test-audience';
const proposal = { year: 1950, level: 'county', province: '110000', featureId: 'a1', field: 'name', newValue: '新名称', reason: '私人理由', source: '私人来源' };

// Minimal legal native root fixture reused from the existing repo test-worker
// nativeFeatureFixture helper contract: root + manifest + year index + shard.
function nativeFeatureFixture({ year = 1950, level = 'county', province = '110000', feature: fx } = {}) {
  const encoder = new TextEncoder();
  const sha = (v) => createHash('sha256').update(v).digest('hex');
  const bytesOf = (t) => encoder.encode(t).byteLength;
  const f = fx || {
    type: 'Feature',
    properties: {
      featureId: 'a1', code: '110101', name: '原名称', level, provinceCode: province,
      provinceName: '北京市', year, kind: '市辖区',
    },
    geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]] },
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

// Every request traverses the actual Worker, including authentication and R2 lookup.
test('Worker 协作流程：Access、隔离、审阅、去重和来源校验', async () => {
  const sql = new DatabaseSync(':memory:');
  sql.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
  const db = { prepare(query) { return { bind(...params) { return {
    async first() { return sql.prepare(query).get(...params) ?? null; },
    async all() { return { results: sql.prepare(query).all(...params) }; },
    async run() { return sql.prepare(query).run(...params); },
  }; } }; } };
  const reads = [];
  const nativeRoot = nativeFeatureFixture({ year: 1950, level: 'county', province: '110000' });
  const objects = new Map(Object.entries(nativeRoot.entries));
  const env = {
    DB: db, DATA: { async get(key) { reads.push(key); const text = objects.get(key); return text === undefined ? null : { async text() { return text; } }; } },
    PUBLIC_ORIGIN: origin, PROPOSALS_POSTING_MODE: 'authenticated', ACCESS_ISSUER: issuer,
    ACCESS_AUD: audience, ACCESS_REVIEWER_EMAILS: 'reviewer@example.com,reviewer2@example.com',
  };
  const { publicKey, privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
  const jwk = { ...publicKey.export({ format: 'jwk' }), alg: 'RS256', use: 'sig', kid: 'test-key' };
  function token(sub, email) {
    const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');
    const input = `${encode({ alg: 'RS256', kid: 'test-key' })}.${encode({ iss: issuer, aud: audience, sub, email, exp: Math.floor(Date.now() / 1000) + 600 })}`;
    return `${input}.${sign('RSA-SHA256', Buffer.from(input), privateKey).toString('base64url')}`;
  }
  const alice = token('alice', 'alice@example.com');
  const bob = token('bob', 'bob@example.com');
  const reviewer = token('reviewer', 'reviewer@example.com');
  const reviewer2 = token('reviewer2', 'reviewer2@example.com');
  const actualFetch = globalThis.fetch;
  const unexpectedFetches = [];
  let jwksCalls = 0;
  globalThis.fetch = async (url, options) => {
    if (String(url) !== `${issuer}/cdn-cgi/access/certs`) {
      unexpectedFetches.push(String(url));
      throw new Error('Network disabled');
    }
    assert.equal(options.redirect, 'error');
    jwksCalls++;
    return Response.json({ keys: [jwk] });
  };
  async function call(path, { method = 'GET', auth, cookie = false, body, headers = {}, requestOrigin = origin } = {}) {
    const h = new Headers(headers);
    if (auth) h.set(cookie ? 'Cookie' : 'Cf-Access-Jwt-Assertion', cookie ? `CF_Authorization=${auth}` : auth);
    if (method === 'POST') {
      if (!h.has('Origin')) h.set('Origin', origin);
      h.set('Content-Type', 'application/json');
    }
    const response = await worker.fetch(new Request(`${requestOrigin}${path}`, {
      method, headers: h, body: body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body),
    }), env);
    return { status: response.status, data: await response.json() };
  }
  const post = (path, auth, body, headers) => call(path, { method: 'POST', auth, body, headers });
  const count = table => sql.prepare(`SELECT count(*) AS n FROM ${table}`).get().n;
  try {
    assert.deepEqual((await call('/api/session', { auth: alice })).data, { authenticated: true, role: 'user' });
    assert.deepEqual((await call('/api/session', { auth: reviewer, cookie: true })).data, { authenticated: true, role: 'reviewer' });
    const parts = alice.split('.');
    parts[2] = (parts[2][0] === 'A' ? 'B' : 'A') + parts[2].slice(1);
    assert.equal((await post('/api/proposals', parts.join('.'), proposal)).status, 401);
    assert.equal((await post('/api/proposals', undefined, proposal)).status, 401);
    let r = await post('/api/proposals', alice, proposal);
    assert.equal(r.status, 201);
    const id = r.data.proposal.id;
    assert.equal(r.data.proposal.oldValue, '原名称');
    assert.equal(r.data.proposal.name, '原名称');
    assert.deepEqual(reads, [
      'native-features/index.json', '.native-features-manifest.json',
      'native-features/updates/current.json', 'native-features/index/1950.json',
      'native-features/shards/1950/county/110000.json',
    ]);
    assert.equal((await post('/api/proposals', alice, proposal)).status, 409);
    assert.equal(count('web_proposals'), 1);
    assert.equal((await call('/api/proposals', { auth: alice, cookie: true })).data.proposals.length, 1);
    assert.deepEqual((await call('/api/proposals', { auth: bob })).data.proposals, []);
    assert.equal((await call('/api/reviews?status=pending', { auth: bob })).status, 403);
    assert.equal((await post('/api/reviews', bob, { id, decision: 'accept', reason: '' })).status, 403);
    assert.equal((await call('/api/reviews?status=pending', { auth: reviewer })).data.proposals.length, 1);

    const accept = { id, decision: 'accept', reason: '内部审阅意见' };
    r = await post('/api/reviews', reviewer, accept, { 'X-Request-Id': 'accept-1' });
    assert.equal(r.status, 200);
    assert.equal(r.data.proposal.status, 'accepted');
    assert.equal((await post('/api/reviews', reviewer, accept, { 'X-Request-Id': 'accept-1' })).status, 200);
    assert.equal((await post('/api/reviews', reviewer, { ...accept, reason: '不同意见' }, { 'X-Request-Id': 'accept-1' })).status, 409);
    assert.equal(count('web_review_events'), 1);
    r = await call('/api/reviews?status=accepted');
    assert.equal(r.data.proposals.length, 1);
    assert.equal(r.data.proposals[0].newValue, proposal.newValue);
    for (const key of ['reason', 'source', 'reviewReason', 'owner', 'dedupe_key']) assert.equal(Object.hasOwn(r.data.proposals[0], key), false);
    assert.equal((await post('/api/reviews', reviewer, { id, decision: 'revert', reason: '' }, { 'X-Request-Id': 'revert-1' })).status, 200);
    assert.equal((await call('/api/reviews?status=accepted')).data.proposals.length, 0);
    assert.equal((await call('/api/proposals', { auth: alice })).data.proposals[0].status, 'pending');
    assert.equal((await post('/api/reviews', reviewer, { id, decision: 'revert', reason: '' }, { 'X-Request-Id': 'revert-1' })).status, 200);
    assert.equal(count('web_review_events'), 2);

    const own = await post('/api/proposals', reviewer, { ...proposal, newValue: '审阅人自己的提案' });
    assert.equal(own.status, 201);
    const ownId = own.data.proposal.id;
    for (const decision of ['accept', 'reject']) {
      assert.equal((await post('/api/reviews', reviewer, { id: ownId, decision, reason: '意见' })).status, 403, `禁止自审 ${decision}`);
    }
    assert.equal((await post('/api/reviews', reviewer2, { id: ownId, decision: 'accept', reason: '' })).status, 200);
    assert.equal((await post('/api/reviews', reviewer, { id: ownId, decision: 'revert', reason: '' })).status, 403, '禁止撤销自己提案的审阅');
    assert.equal(sql.prepare('SELECT status FROM web_proposals WHERE id=?').get(ownId).status, 'accepted');
    assert.equal(count('web_review_events'), 3);

    const before = count('web_proposals');
    for (const headers of [
      { Origin: 'https://evil.test' },
      { Referer: 'https://evil.test/edit/' },
      { 'Sec-Fetch-Site': 'cross-site' },
    ]) assert.equal((await post('/api/proposals', alice, { ...proposal, newValue: '来源检查' }, headers)).status, 403);
    assert.equal((await call('/api/proposals', { method: 'POST', auth: alice, body: proposal, requestOrigin: 'https://evil.test' })).status, 403);
    assert.equal((await post('/api/reviews', reviewer, { id, decision: 'accept', reason: '' }, { Origin: 'https://evil.test' })).status, 403);
    assert.equal(count('web_proposals'), before);
    assert.equal(count('web_review_events'), 3);
    assert.equal((await post('/api/proposals', alice, { ...proposal, featureId: 'missing', newValue: '不存在' })).status, 404);
    assert.equal(jwksCalls, 1);
    assert.deepEqual(unexpectedFetches, []);
  } finally {
    globalThis.fetch = actualFetch;
    sql.close();
  }
});
