import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { handleProposals } from './proposals.mjs';
import { featureBaselineHash, featureIdentityHash } from './topology-core.mjs';

function setup() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER); CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);`);
  sql.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
  sql.exec(readFileSync(new URL('./migrations/009_public_intake.sql', import.meta.url), 'utf8'));
  sql.exec(readFileSync(new URL('./migrations/010_contribution_review.sql', import.meta.url), 'utf8'));
  const wrap = (query, params) => ({
    query, params,
    async first() { return sql.prepare(query).get(...params) ?? null; },
    async all() { return { results: sql.prepare(query).all(...params) }; },
    async run() { return sql.prepare(query).run(...params); },
  });
  const db = {
    prepare(query) { return { bind(...params) { return wrap(query, params); } }; },
    async batch(statements) {
      const results = [];
      sql.exec('BEGIN');
      try {
        for (const stmt of statements) {
          const prepared = sql.prepare(stmt.query);
          if (/^\s*(SELECT|PRAGMA|WITH)\b/i.test(stmt.query)) results.push({ success: true, results: prepared.all(...stmt.params) });
          else results.push({ success: true, meta: { changes: Number(prepared.run(...stmt.params).changes) }, results: [] });
        }
        sql.exec('COMMIT');
      } catch (error) { sql.exec('ROLLBACK'); throw error; }
      return results;
    },
  };
  // Session cookies use one repeated character per legacy editor account.
  for (const [id, role, char] of [['alice', 'user', 'a'], ['bob', 'user', 'b'], ['reviewer', 'reviewer', 'r']]) {
    sql.prepare('INSERT INTO users VALUES(?,?,0)').run(id, role);
    sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(createHash('sha256').update(char.repeat(43)).digest('hex'), id, '2099-01-01T00:00:00.000Z');
  }
  const featureFor = (year, level, province, featureId) => featureId === 'missing' ? null : ({
    type: 'Feature',
    properties: { featureId, name: '原名称', code: '123', note: '原备注', level, provinceCode: province, year },
    geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]] },
    __ctamapProposalLookup: { source: 'native', precision: 'native', rootVersion: 'root-live', baseRootVersion: 'root-base', activeVersion: 'active' },
  });
  const lookup = async (year, level, province, featureId) => featureFor(year, level, province, featureId);
  const env = { DB: db, PUBLIC_ORIGIN: 'https://example.test' };
  async function call(path, { method = 'GET', who, tokenChar, body, headers = {}, origin = 'https://example.test' } = {}) {
    const h = new Headers(headers);
    if (who || tokenChar) h.set('Cookie', `ctamap_session=${(tokenChar || who).repeat(43)}`);
    if (method === 'POST') {
      if (!h.has('Origin') && origin !== null) h.set('Origin', origin);
      if (!h.has('Content-Type')) h.set('Content-Type', 'application/json');
    }
    const response = await handleProposals(new Request(`https://example.test${path}`, {
      method, headers: h,
      body: typeof body === 'string' ? body : body === undefined ? undefined : JSON.stringify(body),
    }), env, lookup);
    return { status: response.status, data: await response.json() };
  }
  return { sql, db, env, featureFor, lookup, call };
}
const proposal = {
  year: 1950, level: 'county', province: '110000', featureId: 'a1', field: 'name',
  newValue: '新名称', reason: '私人理由', source: '私人来源', username: '普通用户', email: 'user@example.com',
};
const count = (sql, table) => sql.prepare(`SELECT count(*) AS n FROM ${table}`).get().n;

test('访客提交仅写独立待审库，旧审阅授权全程保留', async () => {
  const { sql, call } = setup();
  const created = await call('/api/proposals', { method: 'POST', body: proposal });
  assert.equal(created.status, 201, JSON.stringify(created.data));
  assert.equal(typeof created.data.proposal.id, 'string');
  assert.equal(created.data.proposal.status, 'pending');
  assert.equal(count(sql, 'web_proposals'), 0);
  assert.equal(count(sql, 'contribution_items'), 1);

  // Legacy review entries still require login + reviewer role + independence.
  const row = sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at)
    VALUES('alice',1950,'county','110000','a1','原名称','name','原名称','审后名称','依据','来源','pending','legacy-1','2020-01-01') RETURNING id`).get();
  const id = row.id;
  assert.equal((await call('/api/reviews?status=pending')).status, 403);
  assert.equal((await call('/api/reviews?status=pending', { who: 'bob' })).status, 403);
  assert.equal((await call('/api/reviews', { method: 'POST', body: { id, decision: 'accept', reason: '' } })).status, 403);
  assert.equal((await call('/api/reviews', { method: 'POST', who: 'bob', body: { id, decision: 'accept', reason: '' } })).status, 403);
  assert.equal((await call('/api/reviews?status=pending', { tokenChar: 'r' })).status, 200);
  assert.equal((await call('/api/proposals?history=1', { tokenChar: 'a' })).status, 400);
  assert.equal(count(sql, 'web_proposals'), 1);
});

test('访客字段、来源和重复提交负例，且不回显敏感输入', async () => {
  const { sql, call } = setup();
  assert.equal((await call('/api/proposals', { method: 'POST', body: proposal, headers: { Origin: 'https://evil.test' }, origin: null })).status, 403);
  const bad = await call('/api/proposals', { method: 'POST', body: { ...proposal, password: 'secret-value' } });
  assert.equal(bad.status, 400);
  assert.equal(JSON.stringify(bad).includes('secret-value'), false);
  const duplicate = JSON.stringify(proposal).replace('"year":1950', '"year":1950,"year":1951');
  assert.equal((await call('/api/proposals', { method: 'POST', body: duplicate })).status, 400);
  assert.equal((await call('/api/proposals', { method: 'POST', body: { ...proposal, username: '官方管理员' } })).status, 400);
  assert.equal((await call('/api/proposals', { method: 'POST', body: { ...proposal, email: 'bad' } })).status, 400);
  const missing = { ...proposal }; delete missing.username;
  assert.equal((await call('/api/proposals', { method: 'POST', body: missing })).status, 400);
  const ok = await call('/api/proposals', { method: 'POST', body: proposal });
  assert.equal(ok.status, 201);
  assert.equal((await call('/api/proposals', { method: 'POST', body: proposal })).status, 409);
  assert.equal((await call('/api/proposals', { method: 'POST', body: { ...proposal, featureId: 'missing', newValue: '不存在' } })).status, 404);
  assert.equal(count(sql, 'contribution_items'), 1);
  assert.equal(count(sql, 'web_proposals'), 0);
  // No new public rate limit: distinct submissions are never 429.
  for (let i = 0; i < 12; i += 1) {
    const r = await call('/api/proposals', { method: 'POST', body: { ...proposal, newValue: `名称${i}` } });
    assert.equal(r.status, 201, JSON.stringify(r.data));
  }
  assert.equal(count(sql, 'contribution_items'), 13);
});

test('提案整行按 UTF-8 字节限制，超限时不写待审库且 413', async () => {
  const { sql, call } = setup();
  const point = [1.123456789, 2.123456789];
  const countPoints = Math.floor(1960000 / (JSON.stringify(point).length + 1));
  const geometry = JSON.stringify({ type: 'Polygon', coordinates: [[...Array(countPoints).fill(point), point]] });
  const base = { ...proposal, field: 'geometry', newValue: geometry, reason: 'x' };
  const tooBig = await call('/api/proposals', { method: 'POST', body: base });
  assert.equal(tooBig.status, 413, JSON.stringify(tooBig.data));
  assert.match(tooBig.data.error, /提案数据过大|几何数据过大/);
  assert.equal(count(sql, 'contribution_items'), 0);
  const point2 = [1.23456789, 2.23456789];
  const count2 = Math.floor(2100000 / (JSON.stringify(point2).length + 1));
  const geometry2 = JSON.stringify({ type: 'Polygon', coordinates: [[...Array(count2).fill(point2), point2]] });
  const oversized = await call('/api/proposals', { method: 'POST', body: { ...base, newValue: geometry2 } });
  assert.equal(oversized.status, 413);
  assert.equal(count(sql, 'contribution_items'), 0);
});

test('公开历史按状态和目标过滤，并隐藏敏感来源及几何坐标', async () => {
  const { call, sql } = setup();
  const insert = sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at,reviewed_at)
    VALUES('a',1950,'county','110000',?,'原名称',?,?,?, '私人理由', ?, 'accepted', ?, '2020-01-01','2020-01-02')`);
  insert.run('a1', 'code', 'old', 'abc_123', 'secret@example.com?token=secret', 'd1');
  insert.run('a2', 'name', '原城区', '新城区', '内部资料', 'd2');
  insert.run('a3', 'geometry', null, JSON.stringify({ type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] }), '内部资料', 'd3');
  insert.run('pending', 'code', 'old', 'pending', '内部资料', 'd4');
  sql.prepare("UPDATE web_proposals SET status='pending', reviewed_at=NULL WHERE feature_id='pending'").run();
  const r = await call('/api/reviews?status=accepted&history=1');
  assert.equal(r.status, 200);
  assert.deepEqual(r.data.history.map(x => x.featureId).sort(), ['a1', 'a2', 'a3']);
  assert.equal(r.data.nextCursor, null);
  const geom = r.data.history.find(x => x.featureId === 'a3');
  assert.equal(geom.status, 'accepted'); assert.equal(geom.geometryVerified, false);
  assert.equal(geom.oldValue, null); assert.equal(geom.newValue, null);
  const code = r.data.history.find(x => x.featureId === 'a1');
  assert.deepEqual(Object.keys(code), ['id', 'year', 'level', 'province', 'featureId', 'name', 'field', 'oldValue', 'newValue', 'source', 'createdAt', 'reviewedAt']);
  assert.equal(code.newValue, 'abc_123'); assert.equal(code.source, null); assert.equal(code.name, '原名称');
  const name = r.data.history.find(x => x.featureId === 'a2');
  assert.equal(name.newValue, '新城区'); assert.equal(name.oldValue, '原城区');
  assert.doesNotMatch(JSON.stringify(r.data), /secret|私人|coordinates|\[\[\[/);
  const filtered = await call('/api/reviews?status=accepted&history=1&year=1950&featureId=a1');
  assert.deepEqual(filtered.data.history.map(x => x.featureId), ['a1']);
  assert.deepEqual((await call('/api/reviews?status=accepted&history=1&year=1951')).data.history, []);
  assert.equal((await call('/api/reviews?history=1')).status, 400);
  assert.equal((await call('/api/reviews?status=accepted&history=0')).status, 400);
  assert.equal((await call('/api/reviews?status=accepted&history=1&history=1')).status, 400);
});

test('历史来源和名称只公开符合规则的值', async () => {
  const { call, sql } = setup();
  const insert = sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at,reviewed_at) VALUES('a',1950,'county','110000',?,'基线名','name','原城区',?,'私人',?,'accepted',?,'2020-01-01','2020-01-02')`);
  const sources = [
    ['https://www.gov.cn/zhengce/2020-01/01/content_123.htm', true],
    ['https://x.gov.cn/', true], ['国发〔2020〕12号', true],
    ['https://gov.cn/notice', false], ['http://www.gov.cn/a', false],
    ['https://www.gov.cn.evil.test/a', false], ['https://user@www.gov.cn/a', false],
    ['https://www.gov.cn/a?token=abc', false], ['https://www.gov.cn/a#private', false],
    ['https://www.gov.cn/a?', false], ['https://www.gov.cn/%61', false],
    ['联系人张某 13800000000', false], ['国发〔2020〕12号 联系人张某', false],
  ];
  sources.forEach(([source], i) => insert.run(`f${i}`, i === 0 ? '<script>alert(1)</script>' : '新城区', source, `d${i}`));
  const r = await call('/api/reviews?status=accepted&history=1');
  assert.equal(r.status, 200);
  for (let i = 0; i < sources.length; i += 1) {
    const item = r.data.history.find(x => x.featureId === `f${i}`);
    assert.equal(item.name, '基线名'); assert.equal(item.oldValue, '原城区');
    assert.equal(item.source, sources[i][1] ? sources[i][0] : null);
    assert.equal(item.newValue, i === 0 ? null : '新城区');
  }
  assert.doesNotMatch(JSON.stringify(r.data), /<script>|联系人|token=abc/);
});

test('历史游标翻页超过一千条且不重复或遗漏', async () => {
  const { call, sql } = setup();
  sql.exec(`WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<1005)
    INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at,reviewed_at)
    SELECT 'a',1950,'county','110000','f'||x,'基线','code','old','new','private','private','accepted','key'||x,'2020','2021' FROM n`);
  const first = await call('/api/reviews?status=accepted&history=1&year=1950');
  assert.equal(first.status, 200); assert.equal(first.data.history.length, 1000);
  assert.equal(first.data.nextCursor, first.data.history.at(-1).id);
  const second = await call(`/api/reviews?status=accepted&history=1&year=1950&cursor=${first.data.nextCursor}`);
  assert.equal(second.data.history.length, 5); assert.equal(second.data.nextCursor, null);
  assert.equal(new Set([...first.data.history, ...second.data.history].map(x => x.id)).size, 1005);
  assert.equal((await call('/api/reviews?status=accepted&history=1&cursor=0')).status, 400);
  assert.equal((await call('/api/reviews?status=accepted&history=1&cursor=9007199254740992')).status, 400);
  assert.equal((await call('/api/reviews?status=accepted&cursor=1')).status, 400);
  assert.deepEqual((await call('/api/reviews?status=accepted&history=1&cursor=1')).data.history, []);
});

test('审阅人不能采纳、驳回或撤回自己的提案', async () => {
  const { sql, call, featureFor } = setup();
  const feature = featureFor(1950, 'county', '110000', 'a1');
  const baseRef = await featureBaselineHash(feature);
  const identityRef = await featureIdentityHash(feature);
  const id = sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at)
    VALUES('reviewer',1950,'county','110000','a1','原名称','name','原名称','新名称','理由','来源','pending','own-key','2020') RETURNING id`).get().id;
  sql.prepare(`INSERT INTO web_proposal_baselines(proposal_id,base_ref,base_identity_ref,base_source,base_precision,base_root_version,base_active_version,base_geo_version,base_attr_version,created_at)
    VALUES(?,?,?,'native','native','root-base','active',0,0,'2020')`).run(id, baseRef, identityRef);
  for (const decision of ['accept', 'reject', 'revert']) {
    const r = await call('/api/reviews', { method: 'POST', tokenChar: 'r', body: { id, decision, reason: '理由' }, headers: { 'X-Request-Id': `own-${decision}` } });
    assert.equal(r.status, 403);
  }
  assert.equal(sql.prepare('SELECT status FROM web_proposals WHERE id=?').get(id).status, 'pending');
  assert.equal(count(sql, 'web_review_events'), 0);
});

test('提案 POST 不再依赖旧登录/旧提交模式/旧客户端凭据', async () => {
  const { env, call, sql } = setup();
  delete env.PROPOSALS_POSTING_MODE;
  delete env.ACCESS_ISSUER;
  // A stale/broken legacy cookie cannot block a guest submission.
  const r = await call('/api/proposals', {
    method: 'POST', body: proposal,
    headers: { Cookie: `ctamap_session=${'z'.repeat(43)}`, Origin: 'https://example.test' },
  });
  assert.equal(r.status, 201, JSON.stringify(r.data));
  assert.equal(count(sql, 'contribution_items'), 1);
});
