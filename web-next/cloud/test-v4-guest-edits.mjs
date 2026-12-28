// Guest/Agent submission contract for /api/proposals and /api/topology.
// Submissions require username/email, write ONLY the isolated pending
// contribution queue, never touch formal/overlay/base-lock tables, and keep
// every legacy review entry strongly protected.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { handleProposals } from './proposals.mjs';
import { handleTopology } from './topology.mjs';
import { featureBaselineHash, featureIdentityHash } from './topology-core.mjs';
import { DISPLAY_ONLY_PREFECTURE_BY_YEAR } from '../src/atlas/displayCarriers.js';

const ORIGIN = 'https://example.test';

function makeDb(sql) {
  const wrap = (query, params) => ({
    query, params,
    async first() { return sql.prepare(query).get(...params) ?? null; },
    async all() { return { results: sql.prepare(query).all(...params) }; },
    async run() { return sql.prepare(query).run(...params); },
  });
  return {
    prepare(query) { return { bind(...params) { return wrap(query, params); } }; },
    async batch(statements) {
      const results = [];
      sql.exec('BEGIN');
      try {
        for (const stmt of statements) {
          const prepared = sql.prepare(stmt.query);
          if (/^\s*(SELECT|PRAGMA|WITH)\b/i.test(stmt.query)) {
            results.push({ success: true, results: prepared.all(...stmt.params) });
          } else {
            const info = prepared.run(...stmt.params);
            results.push({ success: true, meta: { changes: Number(info.changes) }, results: [] });
          }
        }
        sql.exec('COMMIT');
      } catch (error) {
        sql.exec('ROLLBACK');
        throw error;
      }
      return results;
    },
  };
}

function setup() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
  sql.exec(readFileSync(new URL('./migrations/009_public_intake.sql', import.meta.url), 'utf8'));
  sql.exec(readFileSync(new URL('./migrations/010_contribution_review.sql', import.meta.url), 'utf8'));
  sql.exec(`CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, role TEXT, disabled INTEGER);
    CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY, user_id TEXT, expires_at TEXT);`);
  for (const [id, role, char] of [['alice', 'user', 'a'], ['bob', 'user', 'b'], ['reviewer', 'reviewer', 'r']]) {
    sql.prepare('INSERT INTO users VALUES(?,?,0)').run(id, role);
    sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
      createHash('sha256').update(char.repeat(43)).digest('hex'), id, '2099-01-01T00:00:00.000Z');
  }
  const db = makeDb(sql);
  const env = { DB: db, PUBLIC_ORIGIN: ORIGIN };
  const featureFor = (year, level, province, featureId) => {
    if (featureId === 'missing') return null;
    return {
      type: 'Feature',
      properties: {
        featureId, name: '原名称', code: '123', note: '原备注', level, provinceCode: province, year,
      },
      geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]] },
      __ctamapProposalLookup: {
        source: 'native', precision: 'native',
        rootVersion: 'root-live-1', baseRootVersion: 'root-base-1', activeVersion: 'active-1',
      },
    };
  };
  const lookup = async (year, level, province, featureId) => featureFor(year, level, province, featureId);
  const tokenChar = { alice: 'a', bob: 'b', reviewer: 'r' };
  async function callProposals(path, { method = 'GET', who, body, headers = {}, origin = ORIGIN } = {}) {
    const h = new Headers(headers);
    if (who) h.set('Cookie', `ctamap_session=${(tokenChar[who] || who).repeat(43)}`);
    if (method === 'POST') {
      if (!h.has('Origin') && origin !== false && origin !== null) h.set('Origin', origin);
      if (!h.has('Content-Type')) h.set('Content-Type', 'application/json');
    }
    const request = new Request(`${ORIGIN}${path}`, {
      method, headers: h,
      body: typeof body === 'string' ? body : body === undefined ? undefined : JSON.stringify(body),
    });
    const response = await handleProposals(request, env, lookup);
    return { status: response.status, data: await response.json() };
  }
  return { sql, db, env, lookup, featureFor, callProposals };
}

const attributeBody = {
  year: 1950, level: 'county', province: '110000', featureId: 'a1',
  field: 'name', newValue: '新名称', reason: '官方资料', source: '民政部公告',
  username: '普通用户', email: 'user@example.com',
};
const count = (sql, table) => sql.prepare(`SELECT count(*) AS n FROM ${table}`).get().n;

test('guest attribute submission writes only the isolated pending queue', async () => {
  const { sql, callProposals } = setup();
  const r = await callProposals('/api/proposals', { method: 'POST', body: attributeBody });
  assert.equal(r.status, 201, JSON.stringify(r.data));
  const p = r.data.proposal;
  assert.equal(typeof p.id, 'string');
  assert.ok(p.id.length > 0);
  assert.equal(p.status, 'pending');
  assert.equal(p.oldValue, '原名称');
  assert.equal(p.newValue, '新名称');
  assert.equal(p.field, 'name');
  assert.equal(p.year, 1950);
  assert.equal(p.level, 'county');
  assert.equal(p.province, '110000');
  assert.equal(p.featureId, 'a1');
  assert.equal(JSON.stringify(r.data).includes('user@example.com'), false);

  for (const table of ['web_proposals', 'web_proposal_baselines', 'web_review_events',
    'reviewed_attribute_patches', 'topology_proposals', 'topology_features',
    'topology_neighbors', 'reviewed_overlay_clock']) {
    assert.equal(count(sql, table), 0, table);
  }
  assert.equal(count(sql, 'contribution_items'), 1);
  assert.equal(count(sql, 'contribution_contacts'), 1);
  const item = sql.prepare('SELECT * FROM contribution_items').get();
  assert.equal(item.id, p.id);
  assert.equal(item.kind, 'attribute');
  assert.equal(item.origin, 'editor');
  assert.equal(item.status, 'pending');
  assert.equal(item.field, 'name');
  assert.equal(item.new_value_json, JSON.stringify('新名称'));
  assert.deepEqual(JSON.parse(item.target_json), {
    year: 1950, level: 'county', province: '110000', featureId: 'a1',
  });
  assert.equal(item.idempotency_key, null);
  assert.equal(item.dedupe_key.length, 64);
  const baseline = JSON.parse(item.baseline_json);
  assert.equal(baseline.oldValue, '原名称');
  assert.equal(baseline.baseSource, 'native');
  assert.equal(baseline.basePrecision, 'native');
  assert.equal(baseline.baseRootVersion, 'root-base-1');
  assert.equal(baseline.baseActiveVersion, 'active-1');
  assert.equal(baseline.baseGeoVersion, 0);
  assert.equal(baseline.baseAttrVersion, 0);
  assert.equal(typeof baseline.baseRef, 'string');
  assert.equal(baseline.baseRef.length, 64);
  assert.deepEqual(JSON.parse(item.evidence_json), [{ title: '民政部公告', url: null, locator: null }]);
  const contact = sql.prepare('SELECT * FROM contribution_contacts').get();
  assert.equal(contact.username, '普通用户');
  assert.equal(contact.email, 'user@example.com');
  assert.equal(JSON.stringify(sql.prepare('SELECT * FROM contribution_items').all()).includes('user@example.com'), false);
});

test('guest contact fields are required and validated with status 400', async () => {
  const { callProposals, sql } = setup();
  for (const patch of [
    { username: undefined }, { email: undefined },
    { username: '' }, { username: '   ' }, { email: '' },
    { username: '官方管理员' }, { username: 'ctamap_official' }, { username: 'user@example.com' },
    { username: 'a'.repeat(61) }, { email: 'not-an-email' }, { email: 'a@b' },
    { username: 'bad\nname' },
  ]) {
    const body = { ...attributeBody, ...patch };
    if (patch.username === undefined) delete body.username;
    if (patch.email === undefined) delete body.email;
    const r = await callProposals('/api/proposals', { method: 'POST', body });
    assert.equal(r.status, 400, JSON.stringify({ patch, r }));
    assert.equal(JSON.stringify(r.data).includes('user@example.com'), false);
  }
  assert.equal(count(sql, 'contribution_items'), 0);
  assert.equal(count(sql, 'contribution_contacts'), 0);
});

test('guest body / source / field negatives never echo secrets and never queue', async () => {
  const { callProposals, sql } = setup();
  const secret = await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, password: 'secret-value' } });
  assert.equal(secret.status, 400);
  assert.equal(JSON.stringify(secret.data).includes('secret-value'), false);

  const duplicate = JSON.stringify(attributeBody).replace('"year":1950', '"year":1950,"year":1951');
  assert.equal((await callProposals('/api/proposals', { method: 'POST', body: duplicate })).status, 400);
  assert.equal((await callProposals('/api/proposals', { method: 'POST', body: '[]' })).status, 400);
  assert.equal((await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, field: 'bad' } })).status, 400);
  assert.equal((await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, field: 'code', newValue: 'bad code' } })).status, 400);
  assert.equal((await callProposals('/api/proposals', { method: 'POST', body: attributeBody, headers: { 'Content-Type': 'text/plain' } })).status, 415);

  for (const headers of [
    { Origin: 'https://evil.test' },
    { Referer: 'https://evil.test/page' },
    { 'Sec-Fetch-Site': 'cross-site' },
  ]) {
    assert.equal((await callProposals('/api/proposals', { method: 'POST', body: attributeBody, headers, origin: null })).status, 403);
  }
  // External Agents may submit without an Origin header.
  const agent = await callProposals('/api/proposals', { method: 'POST', body: attributeBody, origin: false });
  assert.equal(agent.status, 201, JSON.stringify(agent.data));
  assert.equal((await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, featureId: 'missing', newValue: '不存在' } })).status, 404);
  assert.equal(count(sql, 'contribution_items'), 1);
  assert.equal(count(sql, 'web_proposals'), 0);
});

test('attribute geometry note variants and dedupe/idempotency', async () => {
  const { callProposals, sql } = setup();
  const code = await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, field: 'code', newValue: '110101' } });
  assert.equal(code.status, 201, JSON.stringify(code.data));
  const note = await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, field: 'note', newValue: '新备注' } });
  assert.equal(note.status, 201, JSON.stringify(note.data));
  assert.equal(count(sql, 'contribution_items'), 2);

  // Same logical content while pending -> 409.
  const duplicate = await callProposals('/api/proposals', { method: 'POST', body: attributeBody });
  assert.equal(duplicate.status, 201);
  const again = await callProposals('/api/proposals', { method: 'POST', body: attributeBody });
  assert.equal(again.status, 409);
  assert.equal(count(sql, 'contribution_items'), 3);

  const keyed = { ...attributeBody, newValue: '幂等名称' };
  const first = await callProposals('/api/proposals', { method: 'POST', body: keyed, headers: { 'Idempotency-Key': 'guest-key-1' } });
  assert.equal(first.status, 201);
  const replay = await callProposals('/api/proposals', { method: 'POST', body: keyed, headers: { 'Idempotency-Key': 'guest-key-1' } });
  assert.equal(replay.status, 201);
  assert.equal(replay.data.proposal.id, first.data.proposal.id);
  assert.equal(count(sql, 'contribution_items'), 4);
  const conflict = await callProposals('/api/proposals', { method: 'POST', body: { ...keyed, newValue: '幂等内容不同' }, headers: { 'Idempotency-Key': 'guest-key-1' } });
  assert.equal(conflict.status, 409);
  const badKey = await callProposals('/api/proposals', { method: 'POST', body: { ...keyed, newValue: '无效幂等键' }, headers: { 'Idempotency-Key': 'x'.repeat(129) } });
  assert.equal(badKey.status, 400);

  const geometry = JSON.stringify({ type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] });
  const geo = await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, field: 'geometry', newValue: geometry } });
  assert.equal(geo.status, 201, JSON.stringify(geo.data));
  assert.equal(geo.data.proposal.geometryVerified, false);
  assert.equal(geo.data.proposal.oldValue, null);
  const item = sql.prepare('SELECT * FROM contribution_items WHERE id=?').get(geo.data.proposal.id);
  assert.equal(item.kind, 'geometry');
  assert.equal(item.field, null);
  assert.deepEqual(JSON.parse(item.new_value_json), JSON.parse(geometry));

  for (const bad of [
    'not json',
    JSON.stringify({ type: 'Point', coordinates: [0, 0] }),
    JSON.stringify({ type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [1, 1]]] }),
    JSON.stringify({ type: 'Polygon', coordinates: [[[0, 0], [181, 0], [1, 1], [0, 0]]] }),
  ]) {
    assert.equal((await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, field: 'geometry', newValue: bad } })).status, 400);
  }
  const before = count(sql, 'contribution_items');
  const huge = JSON.stringify({ type: 'Polygon', coordinates: [[...Array(80000).fill([1.123456789, 2.123456789]), [1.123456789, 2.123456789]]] });
  const oversized = await callProposals('/api/proposals', { method: 'POST', body: { ...attributeBody, field: 'geometry', newValue: huge } });
  assert.equal(oversized.status, 413);
  assert.match(oversized.data.error, /几何数据过大|提案数据过大/);
  assert.equal(count(sql, 'contribution_items'), before);
});

test('public GET /api/proposals?year&featureId returns de-privatized accepted records or empty set', async () => {
  const { sql, callProposals } = setup();
  const insert = sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at,reviewed_at,review_reason)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`);
  insert.run('alice', 1950, 'county', '110000', 'a1', '原名称', 'name', '旧名', '新城区', '私人理由', '联系人张某 13800000000', 'accepted', 'k1', '2020-01-01', '2020-01-02', '内部意见');
  insert.run('alice', 1950, 'county', '110000', 'a1', '原名称', 'code', '110101', '110102', '私人理由', 'https://www.gov.cn/zhengce/2020-01/01/content_1.htm', 'accepted', 'k2', '2020-01-01', '2020-01-02', null);
  insert.run('alice', 1950, 'county', '110000', 'a1', '原名称', 'geometry', null, JSON.stringify({ type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] }), '私人理由', '内部资料', 'accepted', 'k3', '2020-01-01', '2020-01-02', null);
  insert.run('alice', 1950, 'county', '110000', 'a1', '原名称', 'name', '旧名', '待审名称', '私人理由', '内部资料', 'pending', 'k4', '2020-01-01', null, null);
  insert.run('alice', 1950, 'county', '110000', 'a1', '原名称', 'name', '旧名', '驳回名称', '私人理由', '内部资料', 'rejected', 'k5', '2020-01-01', '2020-01-02', 'x');
  insert.run('alice', 1950, 'county', '110000', 'other', '原名称', 'name', '旧名', '他区名称', '私人理由', '内部资料', 'accepted', 'k6', '2020-01-01', '2020-01-02', null);

  const r = await callProposals('/api/proposals?year=1950&featureId=a1');
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.equal(r.data.proposals.length, 3);
  for (const p of r.data.proposals) {
    assert.equal(p.status, 'accepted');
    assert.equal(p.featureId, 'a1');
    for (const key of ['owner', 'reason', 'reviewReason', 'dedupe_key', 'email', 'username']) {
      assert.equal(Object.hasOwn(p, key), false, key);
    }
  }
  const geom = r.data.proposals.find(x => x.field === 'geometry');
  assert.equal(geom.oldValue, null);
  assert.equal(geom.newValue, null);
  assert.equal(geom.geometryVerified, false);
  assert.doesNotMatch(JSON.stringify(r.data), /13800000000|联系人|私人理由|内部意见|内部资料|coordinates|待审名称|驳回名称/);
  const name = r.data.proposals.find(x => x.field === 'name');
  assert.equal(name.oldValue, '旧名');
  assert.equal(name.newValue, '新城区');
  assert.equal(name.source, null);
  const code = r.data.proposals.find(x => x.field === 'code');
  assert.equal(code.newValue, '110102');
  assert.equal(code.source, 'https://www.gov.cn/zhengce/2020-01/01/content_1.htm');

  assert.deepEqual((await callProposals('/api/proposals?year=1950&featureId=none')).data.proposals, []);
  assert.deepEqual((await callProposals('/api/proposals')).data.proposals, []);
  assert.equal((await callProposals('/api/proposals?year=1800&featureId=a1')).status, 400);
  assert.equal((await callProposals('/api/proposals?status=accepted')).status, 400);
});

test('legacy review entries stay strongly protected and old accepted flow still works', async () => {
  const { sql, callProposals, featureFor } = setup();
  const feature = featureFor(1950, 'county', '110000', 'a1');
  const baseRef = await featureBaselineHash(feature);
  const identityRef = await featureIdentityHash(feature);
  const insert = (owner, key) => sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?,'2020-01-01') RETURNING id`).get(
    owner, 1950, 'county', '110000', 'a1', '原名称', 'name', '原名称', '审后名称', '依据', '来源', key).id;
  const id = insert('alice', 'legacy-1');
  sql.prepare(`INSERT INTO web_proposal_baselines(proposal_id,base_ref,base_identity_ref,base_source,base_precision,base_root_version,base_active_version,base_geo_version,base_attr_version,created_at)
    VALUES(?,?,?,?,?,?,?,?,?,?)`).run(id, baseRef, identityRef, 'native', 'native', 'root-base-1', 'active-1', 0, 0, '2020-01-01');

  const decision = { id, decision: 'accept', reason: '审阅意见' };
  assert.equal((await callProposals('/api/reviews', { method: 'POST', body: decision })).status, 403);
  assert.equal((await callProposals('/api/reviews', { method: 'POST', who: 'bob', body: decision })).status, 403);
  assert.equal((await callProposals('/api/reviews?status=pending', { who: 'bob' })).status, 403);
  const pending = await callProposals('/api/reviews?status=pending', { who: 'reviewer' });
  assert.equal(pending.status, 200, JSON.stringify(pending.data));
  const ownId = insert('reviewer', 'legacy-own');
  assert.equal((await callProposals('/api/reviews', { method: 'POST', who: 'reviewer', body: { id: ownId, decision: 'accept', reason: '自审' } })).status, 403);

  const accepted = await callProposals('/api/reviews', { method: 'POST', who: 'reviewer', body: decision, headers: { 'X-Request-Id': 'req-1' } });
  assert.equal(accepted.status, 200, JSON.stringify(accepted.data));
  assert.equal(accepted.data.proposal.status, 'accepted');
  assert.equal((await callProposals('/api/reviews', { method: 'POST', who: 'reviewer', body: decision, headers: { 'X-Request-Id': 'req-1' } })).status, 200);
  assert.equal(count(sql, 'web_review_events'), 1);
  const publicAccepted = await callProposals('/api/reviews?status=accepted');
  assert.equal(publicAccepted.status, 200);
  assert.equal(publicAccepted.data.proposals.length, 1);
  for (const key of ['reason', 'source', 'reviewReason', 'owner']) assert.equal(Object.hasOwn(publicAccepted.data.proposals[0], key), false);
  const revert = await callProposals('/api/reviews', { method: 'POST', who: 'reviewer', body: { id, decision: 'revert', reason: '' }, headers: { 'X-Request-Id': 'req-2' } });
  assert.equal(revert.status, 200, JSON.stringify(revert.data));
  assert.equal(sql.prepare('SELECT status FROM web_proposals WHERE id=?').get(id).status, 'pending');
  assert.equal(sql.prepare('SELECT status FROM web_proposals WHERE id=?').get(ownId).status, 'pending');
});

// ---- topology --------------------------------------------------------------

const point = [1, 0.5], moved = [1.1, 0.5];
const makeFeature = (id, ring, year = 1950) => ({
  type: 'Feature',
  properties: { featureId: id, name: id, code: id === 'a' ? '110101' : '110102', level: 'county', provinceCode: '110000', year },
  geometry: { type: 'Polygon', coordinates: [ring] },
});
const layerFor = (year = 1950) => [
  makeFeature('a', [[0, 0], [1, 0], point, [1, 1], [0, 1], [0, 0]], year),
  makeFeature('b', [[1, 0], [2, 0], [2, 1], [1, 1], point, [1, 0]], year),
];
const hasPoint = (feature, p) => feature.geometry.coordinates[0].some(x => x[0] === p[0] && x[1] === p[1]);
const topologyBody = {
  year: 1950, level: 'county', province: '110000', selectedId: 'a',
  ops: [{ type: 'move', from: point, to: moved }], versions: { a: 0, b: 0 },
  reason: '修正共边', source: '测试资料', username: '外部Agent', email: 'agent@example.com',
};

function topologySetup() {
  const ctx = setup();
  const { db, env } = ctx;
  async function loadBase(year, level, province) {
    assert.equal(level, 'county');
    assert.equal(province, '110000');
    const layer = layerFor(Number(year));
    if (Number(year) === 1952) for (const f of layer) f.properties.name = '大'.repeat(200000);
    return { type: 'FeatureCollection', features: layer };
  }
  async function callTopology(path, { method = 'GET', body, headers = {}, origin = ORIGIN } = {}) {
    const h = new Headers(headers);
    if (method === 'POST') {
      if (!h.has('Origin') && origin !== false && origin !== null) h.set('Origin', origin);
      if (!h.has('Content-Type')) h.set('Content-Type', 'application/json');
    }
    const request = new Request(`${ORIGIN}${path}`, {
      method, headers: h,
      body: body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body),
    });
    const response = await handleTopology(request, env, loadBase);
    return { status: response.status, data: await response.json() };
  }
  return { ...ctx, loadBase, callTopology };
}

test('guest topology submission replays and writes only the isolated pending queue', async () => {
  const { sql, callTopology } = topologySetup();
  const r = await callTopology('/api/topology', { method: 'POST', body: topologyBody, origin: false });
  assert.equal(r.status, 201, JSON.stringify(r.data));
  assert.deepEqual(Object.keys(r.data).sort(), ['id', 'status']);
  assert.equal(typeof r.data.id, 'string');
  assert.ok(r.data.id.length > 0);
  assert.equal(r.data.status, 'pending');

  for (const table of ['topology_proposals', 'topology_features', 'topology_neighbors',
    'topology_base_locks', 'web_proposals', 'reviewed_attribute_patches']) {
    assert.equal(count(sql, table), 0, table);
  }
  assert.equal(count(sql, 'contribution_items'), 1);
  const item = sql.prepare('SELECT * FROM contribution_items').get();
  assert.equal(item.id, r.data.id);
  assert.equal(item.kind, 'topology');
  assert.equal(item.origin, 'editor');
  assert.equal(item.field, null);
  assert.equal(item.status, 'pending');
  assert.deepEqual(JSON.parse(item.target_json), { year: 1950, level: 'county', province: '110000', featureId: 'a' });
  const newValue = JSON.parse(item.new_value_json);
  assert.deepEqual(Object.keys(newValue).sort(), ['changes', 'neighbors', 'ops', 'versions']);
  assert.deepEqual(newValue.ops, topologyBody.ops);
  assert.deepEqual(newValue.versions, { a: 0, b: 0 });
  assert.deepEqual(newValue.changes.map(c => c.id).sort(), ['a', 'b']);
  for (const change of newValue.changes) {
    assert.equal(change.version, 0);
    assert.equal(hasPoint(change.before, point), true);
    assert.equal(hasPoint(change.after, moved), true);
    assert.equal(change.after.properties.version, 1);
  }
  assert.deepEqual(newValue.neighbors.a, ['b']);
  assert.deepEqual(newValue.neighbors.b, ['a']);
  const baseline = JSON.parse(item.baseline_json);
  assert.equal(baseline.selectedId, 'a');
  assert.deepEqual(baseline.versions, { a: 0, b: 0 });
  assert.deepEqual(baseline.oldVersions, { a: 0, b: 0 });
  assert.deepEqual(baseline.oldNeighbors, { a: [], b: [] });
  assert.match(baseline.baseHash, /^[0-9a-f]{64}$/);
  assert.deepEqual(JSON.parse(item.evidence_json), [{ title: '测试资料', url: null, locator: null }]);
  assert.equal(JSON.stringify(sql.prepare('SELECT * FROM contribution_items').all()).includes('agent@example.com'), false);

  // Public topology GET still returns the untouched original layer.
  const get = await callTopology('/api/topology?year=1950&level=county&province=110000');
  assert.equal(get.status, 200);
  for (const f of get.data.features) assert.equal(hasPoint(f, point), true);
});

test('topology guest negatives: contact, replay, versions, origin, oversize', async () => {
  const { sql, callTopology, loadBase } = topologySetup();
  for (const patch of [{ username: undefined }, { email: undefined }, { username: '官方' }, { email: 'bad' }]) {
    const body = { ...topologyBody, ...patch };
    if (patch.username === undefined) delete body.username;
    if (patch.email === undefined) delete body.email;
    const r = await callTopology('/api/topology', { method: 'POST', body });
    assert.equal(r.status, 400, JSON.stringify({ patch, r }));
  }
  const conflict = await callTopology('/api/topology', { method: 'POST', body: { ...topologyBody, versions: { a: 1, b: 1 } } });
  assert.equal(conflict.status, 409);
  assert.match(conflict.data.error, /版本冲突/);
  const invalid = await callTopology('/api/topology', { method: 'POST', body: { ...topologyBody, ops: [{ type: 'move', from: [9, 9], to: [1, 1] }] } });
  assert.equal(invalid.status, 400);
  const badOp = await callTopology('/api/topology', { method: 'POST', body: { ...topologyBody, ops: [{ type: 'unknown' }] } });
  assert.equal(badOp.status, 400);
  const missingVersion = await callTopology('/api/topology', { method: 'POST', body: { ...topologyBody, versions: { a: 0 } } });
  assert.equal(missingVersion.status, 409);

  for (const headers of [{ Origin: 'https://evil.test' }, { Referer: 'https://evil.test/' }, { 'Sec-Fetch-Site': 'cross-site' }]) {
    assert.equal((await callTopology('/api/topology', { method: 'POST', body: topologyBody, headers, origin: null })).status, 403);
  }
  assert.equal(count(sql, 'contribution_items'), 0);
  assert.equal(count(sql, 'topology_proposals'), 0);

  // Oversize payload (> D1 2MB practical row limit) is 413 and writes nothing.
  const oversized = await callTopology('/api/topology', { method: 'POST', body: { ...topologyBody, year: 1952 } });
  assert.equal(oversized.status, 413, JSON.stringify(oversized.data));
  assert.match(oversized.data.error, /过大/);
  assert.equal(count(sql, 'contribution_items'), 0);
  for (const table of ['topology_proposals', 'topology_base_locks', 'topology_features']) assert.equal(count(sql, table), 0, table);

  // Accepted published overlay bumps versions: stale submission conflicts.
  const base = await loadBase(1950, 'county', '110000');
  const baseHash = createHash('sha256').update(JSON.stringify(base)).digest('hex');
  sql.prepare('INSERT INTO topology_base_locks(year,level,province,base_hash) VALUES(?,?,?,?)').run(1950, 'county', '110000', baseHash);
  const movedLayer = [
    makeFeature('a', [[0, 0], [1, 0], moved, [1, 1], [0, 1], [0, 0]], 1950),
    makeFeature('b', [[1, 0], [2, 0], [2, 1], [1, 1], moved, [1, 0]], 1950),
  ];
  for (const f of movedLayer) {
    f.properties.version = 1;
    sql.prepare('INSERT INTO topology_features(year,level,province,feature_id,feature,version) VALUES(?,?,?,?,?,?)')
      .run(1950, 'county', '110000', f.properties.featureId, JSON.stringify(f), 1);
  }
  for (const [featureId, neighborId] of [['a', 'b'], ['b', 'a']]) {
    sql.prepare('INSERT INTO topology_neighbors(year,level,province,feature_id,neighbor_id) VALUES(?,?,?,?,?)')
      .run(1950, 'county', '110000', featureId, neighborId);
  }
  sql.prepare('INSERT INTO reviewed_overlay_clock(year,level,province,data_version,review_version) VALUES(?,?,?,?,?)')
    .run(1950, 'county', '110000', 1, 1);
  const stale = await callTopology('/api/topology', { method: 'POST', body: topologyBody });
  assert.equal(stale.status, 409, JSON.stringify(stale.data));
  assert.match(stale.data.error, /版本冲突/);
  assert.equal(count(sql, 'contribution_items'), 0);
});

test('topology review entries remain protected and cannot be written by guests', async () => {
  const { sql, callTopology } = topologySetup();
  assert.equal((await callTopology('/api/topology/reviews?status=pending')).status, 401);
  assert.equal((await callTopology('/api/topology/reviews', { method: 'POST', body: { id: 1, decision: 'accept', reason: '' } })).status, 401);
  assert.equal((await callTopology('/api/topology', { method: 'POST', body: { ...topologyBody, username: '审阅人', email: 'r@example.com' } })).status, 201);
  const queued = sql.prepare('SELECT id,status FROM contribution_items').get();
  assert.equal(queued.status, 'pending');
  // Queue ids are strings and cannot be driven through the old numeric review API.
  assert.equal((await callTopology('/api/topology/reviews', { method: 'POST', body: { id: queued.id, decision: 'accept', reason: '' } })).status, 401);
  assert.equal(sql.prepare('SELECT status FROM contribution_items').get().status, 'pending');
  assert.equal(count(sql, 'topology_proposals'), 0);
  assert.equal(count(sql, 'topology_review_events'), 0);
  assert.equal(count(sql, 'topology_features'), 0);
});

// ---- display-only prefecture carriers (212 verified) ------------------------

const AUX_1980 = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0];
const AUX_1997 = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1997][0];

test('editor attribute/geometry submissions reject display-only prefecture targets precisely', async () => {
  const { sql, callProposals } = setup();
  const blockedBodies = [
    { ...attributeBody, year: 1980, level: 'prefecture', province: '110000', featureId: AUX_1980, field: 'name', newValue: '辅助面改名' },
    { ...attributeBody, year: 1980, level: 'prefecture', province: '110000', featureId: AUX_1980, field: 'code', newValue: '110101' },
    { ...attributeBody, year: 1980, level: 'prefecture', province: '110000', featureId: AUX_1980, field: 'note', newValue: '辅助面备注' },
    { ...attributeBody, year: 1997, level: 'prefecture', province: '110000', featureId: AUX_1997, field: 'name', newValue: '辅助面改名1997' },
    {
      ...attributeBody, year: 1980, level: 'prefecture', province: '110000', featureId: AUX_1980,
      field: 'geometry', newValue: JSON.stringify({ type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] }),
    },
  ];
  for (const body of blockedBodies) {
    const r = await callProposals('/api/proposals', { method: 'POST', body });
    assert.equal(r.status, 400, JSON.stringify(r.data));
    assert.match(r.data.error, /辅助面仅用于展示/);
    assert.match(r.data.error, /公开留言/);
    assert.match(r.data.error, /\/api\/v1\/contributions/);
  }
  assert.equal(count(sql, 'contribution_items'), 0);
  assert.equal(count(sql, 'web_proposals'), 0);

  // Ordinary prefecture with the same code/name (different featureId) is allowed.
  const ordinary = await callProposals('/api/proposals', {
    method: 'POST',
    body: {
      ...attributeBody, year: 1980, level: 'prefecture', province: '110000',
      featureId: 'ordinary-same-code-name', field: 'name', newValue: '普通地级新名',
    },
  });
  assert.equal(ordinary.status, 201, JSON.stringify(ordinary.data));
  // Same featureId in an unregistered year or another level never matches.
  const otherYear = await callProposals('/api/proposals', {
    method: 'POST',
    body: {
      ...attributeBody, year: 1990, level: 'prefecture', province: '110000',
      featureId: AUX_1980, field: 'name', newValue: '其他年份同名ID',
    },
  });
  assert.equal(otherYear.status, 201, JSON.stringify(otherYear.data));
  const otherLevel = await callProposals('/api/proposals', {
    method: 'POST',
    body: {
      ...attributeBody, year: 1980, level: 'county', province: '110000',
      featureId: AUX_1980, field: 'name', newValue: '其他层级同名ID',
    },
  });
  assert.equal(otherLevel.status, 201, JSON.stringify(otherLevel.data));
  assert.equal(count(sql, 'contribution_items'), 3);
});

test('topology ops reject display-only carriers only when actually involved', async () => {
  const { sql, db } = setup();
  const env = { DB: db, PUBLIC_ORIGIN: ORIGIN };
  // Aux face shares edge x=1 with ordinary ord-a; ordinary ord-b/ord-c share
  // edge x=11 far away. All share the same code/name to prove no name/code hit.
  const makeScopeFeature = (id, ring) => ({
    type: 'Feature',
    properties: {
      featureId: id, name: '同码同名地级', code: '110101', level: 'prefecture',
      provinceCode: '110000', provinceName: '北京市', year: 1980, kind: '地级市',
    },
    geometry: { type: 'Polygon', coordinates: [ring] },
  });
  const displayLayer = [
    makeScopeFeature(AUX_1980, [[0, 0], [1, 0], [1, 0.5], [1, 1], [0, 1], [0, 0]]),
    makeScopeFeature('ord-a', [[1, 0], [2, 0], [2, 1], [1, 1], [1, 0.5], [1, 0]]),
    makeScopeFeature('ord-b', [[10, 0], [11, 0], [11, 0.5], [11, 1], [10, 1], [10, 0]]),
    makeScopeFeature('ord-c', [[11, 0], [12, 0], [12, 1], [11, 1], [11, 0.5], [11, 0]]),
  ];
  const loadBase = async (year, level, province) => {
    assert.equal(year, 1980); assert.equal(level, 'prefecture'); assert.equal(province, '110000');
    return { type: 'FeatureCollection', features: JSON.parse(JSON.stringify(displayLayer)) };
  };
  async function post(body) {
    const res = await handleTopology(new Request(`${ORIGIN}/api/topology`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    }), env, loadBase);
    return { status: res.status, data: await res.json() };
  }
  const versions = { [AUX_1980]: 0, 'ord-a': 0, 'ord-b': 0, 'ord-c': 0 };
  const baseBody = {
    year: 1980, level: 'prefecture', province: '110000', selectedId: 'ord-b',
    ops: [{ type: 'move', from: [11, 0.5], to: [11.1, 0.5] }], versions,
    reason: '修正共边', source: '测试资料', username: '外部Agent', email: 'agent@example.com',
  };

  // 1. Direct target is a display-only carrier -> 400.
  const targetAux = await post({ ...baseBody, selectedId: AUX_1980, ops: [{ type: 'move', from: [1, 0.5], to: [0.9, 0.5] }] });
  assert.equal(targetAux.status, 400, JSON.stringify(targetAux.data));
  assert.match(targetAux.data.error, /辅助面仅用于展示/);

  // 2. Ordinary selected feature but op actually changes the display carrier -> 400.
  const touchesAux = await post({ ...baseBody, selectedId: 'ord-a', ops: [{ type: 'move', from: [1, 0.5], to: [1.1, 0.5] }] });
  assert.equal(touchesAux.status, 400, JSON.stringify(touchesAux.data));
  assert.match(touchesAux.data.error, /辅助面仅用于展示/);
  assert.equal(count(sql, 'contribution_items'), 0);

  // 3. Ordinary edit not involving aux is allowed even though the full layer
  // and the versions map both include the display-only carrier.
  const allowed = await post(baseBody);
  assert.equal(allowed.status, 201, JSON.stringify(allowed.data));
  assert.equal(typeof allowed.data.id, 'string');
  assert.equal(allowed.data.status, 'pending');
  const item = sql.prepare('SELECT * FROM contribution_items WHERE id=?').get(allowed.data.id);
  const newValue = JSON.parse(item.new_value_json);
  assert.deepEqual(newValue.changes.map(c => c.id).sort(), ['ord-b', 'ord-c']);
  assert.equal(newValue.changes.some(c => c.id === AUX_1980), false);
  assert.equal(count(sql, 'contribution_items'), 1);
  for (const table of ['topology_proposals', 'topology_features', 'topology_neighbors', 'topology_base_locks']) {
    assert.equal(count(sql, table), 0, table);
  }
});

for (const kind of ['proposals', 'topology']) {
  test(`${kind} 访客写入只接受规范域，允许不带 Origin 的代理提交`, async () => {
    const alias = 'https://www.example.test';
    for (const [host, origin, auth, expected] of [
      [ORIGIN, ORIGIN, ORIGIN, 201], [ORIGIN, null, ORIGIN, 201],
      [alias, alias, ORIGIN, 403], [alias, null, ORIGIN, 403], [ORIGIN, alias, ORIGIN, 403],
      [ORIGIN, ORIGIN, undefined, 403], [alias, alias, undefined, 201],
      [alias, alias, 'http://example.test', 503], [alias, null, `${ORIGIN}/login`, 503],
    ]) {
      const ctx = topologySetup();
      const headers = { 'Content-Type': 'application/json' };
      if (origin) headers.Origin = origin;
      const request = new Request(`${host}/api/${kind}`, {
        method: 'POST', headers, body: JSON.stringify(kind === 'topology' ? topologyBody : attributeBody),
      });
      const env = { ...ctx.env, PUBLIC_ORIGIN: alias, AUTH_ORIGIN: auth };
      const response = kind === 'topology'
        ? await handleTopology(request, env, ctx.loadBase)
        : await handleProposals(request, env, ctx.lookup);
      assert.equal(response.status, expected);
      assert.equal(count(ctx.sql, 'contribution_items'), expected === 201 ? 1 : 0);
      ctx.sql.close();
    }
  });
}
