import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import { handleSession } from './session.mjs';
import { handleProposals } from './proposals.mjs';

const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; });

const { publicKey, privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
const baseJwk = { ...publicKey.export({ format: 'jwk' }), alg: 'RS256', use: 'sig', kid: 'key-1' };

function jwt({ iss, aud = ['aud-main'], email = 'person@example.com', sub = 'sub-1', exp, nbf, iat, extra = {} }, { kid = 'key-1', alg = 'RS256', headerExtra = {} } = {}) {
  const now = Math.floor(Date.now() / 1000);
  const claims = { iss, aud, email, sub, exp: exp ?? now + 600, iat: iat ?? now - 5, ...extra };
  if (nbf !== undefined) claims.nbf = nbf;
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString('base64url');
  const input = `${encode({ alg, kid, typ: 'JWT', ...headerExtra })}.${encode(claims)}`;
  return `${input}.${sign('RSA-SHA256', Buffer.from(input), privateKey).toString('base64url')}`;
}

function stubJwks(issuer, keys = [baseJwk]) {
  let calls = 0;
  globalThis.fetch = async (url, options) => {
    assert.equal(String(url), `${issuer}/cdn-cgi/access/certs`);
    assert.equal(options.redirect, 'error');
    calls += 1;
    return Response.json({ keys });
  };
  return () => calls;
}

function envFor(issuer, extra = {}) {
  return {
    ACCESS_ISSUER: issuer,
    ACCESS_AUD: 'aud-main',
    ACCESS_REVIEWER_EMAILS: 'Reviewer@Example.com, second@example.com',
    ACCESS_ADMIN_EMAILS: 'admin@example.com',
    ...extra,
  };
}

function request(path, { method = 'GET', jwtToken, cookie, accessCookie: signedCookie, headers = {} } = {}) {
  const h = new Headers(headers);
  if (jwtToken !== undefined) h.set('Cf-Access-Jwt-Assertion', jwtToken);
  const cookies = [];
  if (cookie) cookies.push(`ctamap_session=${cookie}`);
  if (signedCookie !== undefined) cookies.push(`CF_Authorization=${signedCookie}`);
  if (cookies.length) h.set('Cookie', cookies.join('; '));
  return new Request(`https://example.test${path}`, { method, headers: h });
}

async function session(path, env, options) {
  const response = await handleSession(request(path, options), env);
  return response ? { status: response.status, data: await response.json(), headers: response.headers } : null;
}

test('session 独立返回 Access 角色，按配置白名单分配 reviewer/admin', async () => {
  const issuer = 'https://team-session-one.cloudflareaccess.com';
  const env = envFor(issuer);
  const calls = stubJwks(issuer);

  let r = await session('/api/session', env, { jwtToken: jwt({ iss: issuer, email: 'REVIEWER@example.com' }) });
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { authenticated: true, role: 'reviewer' });
  assert.equal(JSON.stringify(r.data).includes('example.com'), false);

  r = await session('/api/session', env, { jwtToken: jwt({ iss: issuer, email: 'admin@example.com', sub: 'sub-admin' }) });
  assert.deepEqual(r.data, { authenticated: true, role: 'admin' });

  r = await session('/api/session', env, { jwtToken: jwt({ iss: issuer, email: 'visitor@example.com', sub: 'sub-2', aud: 'aud-main' }) });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });

  r = await session('/api/session', env);
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { authenticated: false, role: null });

  r = await session('/api/session', env, { accessCookie: jwt({ iss: issuer, email: 'second@example.com' }) });
  assert.deepEqual(r.data, { authenticated: true, role: 'reviewer' });

  assert.equal(calls(), 1, 'JWKS should be cached per issuer');
  assert.equal(await session('/api/other', env), null);
  r = await session('/api/session', env, { method: 'POST' });
  assert.equal(r.status, 405);
  assert.equal(r.headers.get('Allow'), 'GET');
  assert.equal((await session('/api/session/', env, { jwtToken: jwt({ iss: issuer }) })).data.authenticated, true);
});

test('无效 JWT 默认不认证：签名、issuer、audience、时效和算法', async () => {
  const issuer = 'https://team-session-two.cloudflareaccess.com';
  const env = envFor(issuer);
  stubJwks(issuer);
  const now = Math.floor(Date.now() / 1000);
  const valid = jwt({ iss: issuer });
  assert.deepEqual((await session('/api/session', env, { jwtToken: valid })).data, { authenticated: true, role: 'user' });

  const tamperedParts = valid.split('.');
  tamperedParts[2] = (tamperedParts[2][0] === 'A' ? 'B' : 'A') + tamperedParts[2].slice(1);
  const tampered = tamperedParts.join('.');
  const cases = [
    tampered,
    jwt({ iss: 'https://other-team.cloudflareaccess.com' }),
    jwt({ iss: issuer, aud: 'another-aud' }),
    jwt({ iss: issuer, exp: now - 1 }),
    jwt({ iss: issuer, nbf: now + 60 }),
    jwt({ iss: issuer, iat: 'not-a-number' }),
    jwt({ iss: issuer, email: '' }),
    jwt({ iss: issuer }, { alg: 'none' }),
    jwt({ iss: issuer }, { kid: 'unknown-key' }),
    'not.a.jwt',
    'a.b',
  ];
  for (const token of cases) {
    const r = await session('/api/session', env, { jwtToken: token });
    assert.equal(r.status, 200, token);
    assert.deepEqual(r.data, { authenticated: false, role: null }, token);
  }
  const stringAud = jwt({ iss: issuer, aud: 'aud-main', email: 'second@example.com' });
  assert.equal((await session('/api/session', env, { jwtToken: stringAud })).data.role, 'reviewer');

  const validCookie = jwt({ iss: issuer, email: 'second@example.com' });
  assert.equal((await session('/api/session', env, { accessCookie: validCookie })).data.role, 'reviewer');
  const badCookieCases = [
    tampered,
    jwt({ iss: issuer, exp: now - 1 }),
    jwt({ iss: issuer, nbf: now + 60 }),
    jwt({ iss: issuer, aud: 'another-aud' }),
    jwt({ iss: 'https://other-team.cloudflareaccess.com' }),
  ];
  for (const cookie of badCookieCases) {
    const r = await session('/api/session', env, { accessCookie: cookie });
    assert.equal(r.status, 200, cookie);
    assert.deepEqual(r.data, { authenticated: false, role: null }, cookie);
  }
  const duplicateCookies = new Request('https://example.test/api/session', {
    headers: { Cookie: `CF_Authorization=${validCookie}; CF_Authorization=${validCookie}` },
  });
  const duplicateResponse = await handleSession(duplicateCookies, env);
  assert.deepEqual(await duplicateResponse.json(), { authenticated: false, role: null });
});

test('Access 配置缺失或 JWKS 不可用时默认拒绝并返回 503', async () => {
  const issuer = 'https://team-session-three.cloudflareaccess.com';
  const token = jwt({ iss: issuer });

  let r = await session('/api/session', { ACCESS_ISSUER: issuer }, { jwtToken: token });
  assert.equal(r.status, 503);
  assert.equal('authenticated' in r.data, false);

  r = await session('/api/session', envFor(issuer, { ACCESS_REVIEWER_EMAILS: 'not-an-email' }), { jwtToken: token });
  assert.equal(r.status, 503);

  globalThis.fetch = async () => new Response('down', { status: 500 });
  r = await session('/api/session', envFor(issuer), { jwtToken: token });
  assert.equal(r.status, 503);
  assert.equal(JSON.stringify(r.data).includes('team-session-three'), false);

  r = await session('/api/session', {}, {});
  assert.deepEqual(r.data, { authenticated: false, role: null });
});

test('保留已有 Worker 会话：非公开模式回退 users/sessions，公开模式旧会话不得携带审阅权限', async () => {
  const sql = new DatabaseSync(':memory:');
  sql.exec('CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER); CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);');
  const db = { prepare(query) { return { bind(...params) { return {
    async first() { return sql.prepare(query).get(...params) ?? null; },
  }; } }; } };
  sql.prepare('INSERT INTO users VALUES(?,?,0)').run('legacy-user', 'reviewer');
  const cookie = 'r'.repeat(43);
  sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(createHash('sha256').update(cookie).digest('hex'), 'legacy-user', '2099-01-01T00:00:00.000Z');

  let r = await session('/api/session', { DB: db }, { cookie });
  assert.deepEqual(r.data, { authenticated: true, role: 'reviewer' });

  const issuer = 'https://team-session-four.cloudflareaccess.com';
  stubJwks(issuer);
  // With Access (public mode) configured, a legacy cookie still authenticates
  // but must not provide independent reviewer authority.
  r = await session('/api/session', { DB: db, ...envFor(issuer) }, { cookie });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });

  // Ordinary public account login also counts as public mode.
  r = await session('/api/session', { DB: db, GITHUB_CLIENT_ID: 'github-client-id', GITHUB_CLIENT_SECRET: 'github-client-secret' }, { cookie });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });

  r = await session('/api/session', { DB: db, ...envFor(issuer) }, { cookie, jwtToken: 'invalid.jwt.value' });
  assert.deepEqual(r.data, { authenticated: false, role: null });
});

test('提案接口使用 Access 身份，不依赖 users/sessions，且审阅白名单生效', async () => {
  const sql = new DatabaseSync(':memory:');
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
  const issuer = 'https://team-integration.cloudflareaccess.com';
  const env = { DB: db, PUBLIC_ORIGIN: 'https://example.test', ...envFor(issuer) };
  const calls = stubJwks(issuer);
  const proposal = {
    year: 1950, level: 'county', province: '110000', featureId: 'a1',
    field: 'name', newValue: '新名称', reason: '私人理由', source: '私人来源',
    username: '普通访客', email: 'guest@example.com',
  };
  const emailId = email => `email:${createHash('sha256').update(`email\0${email}`).digest('hex')}`;

  async function call(path, token, { method = 'GET', body, accessCookie: signedCookie } = {}) {
    const headers = new Headers();
    if (token) headers.set('Cf-Access-Jwt-Assertion', token);
    if (signedCookie !== undefined) headers.set('Cookie', `CF_Authorization=${signedCookie}`);
    if (method === 'POST') { headers.set('Origin', 'https://example.test'); headers.set('Content-Type', 'application/json'); }
    const response = await handleProposals(new Request(`https://example.test${path}`, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
    }), env, async () => ({ type: 'Feature', properties: { name: '原名称', code: '123' } }));
    return response ? { status: response.status, data: await response.json() } : null;
  }

  const alice = jwt({ iss: issuer, email: 'alice@example.com', sub: 'alice-sub' });
  const bob = jwt({ iss: issuer, email: 'bob@example.com', sub: 'bob-sub' });
  const reviewer = jwt({ iss: issuer, email: 'REVIEWER@example.com', sub: 'reviewer-sub' });

  // Guest submission requires no login and writes only the isolated queue.
  let r = await call('/api/proposals', null, { method: 'POST', body: proposal });
  assert.equal(r.status, 201, JSON.stringify(r.data));
  assert.equal(typeof r.data.proposal.id, 'string');
  assert.equal(r.data.proposal.status, 'pending');
  const queueId = r.data.proposal.id;
  assert.equal(sql.prepare('SELECT count(*) AS n FROM web_proposals').get().n, 0);
  assert.equal(sql.prepare('SELECT status FROM contribution_items WHERE id=?').get(queueId).status, 'pending');

  // Legacy review entries still resolve owner/reviewer identity via Access.
  const id = sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at)
    VALUES(?,1950,'county','110000','a1','原名称','note','旧备注','审后备注','依据','私人来源','pending','legacy-session','2020-01-01') RETURNING id`)
    .get(emailId('alice@example.com')).id;
  assert.equal((await call('/api/proposals', bob)).data.proposals.length, 0);
  assert.equal((await call('/api/proposals', alice)).data.proposals.length, 1);
  assert.equal((await call('/api/reviews?status=pending', alice)).status, 403);
  assert.equal((await call('/api/reviews?status=pending', reviewer)).data.proposals.length, 1);

  r = await call('/api/reviews', alice, { method: 'POST', body: { id, decision: 'accept', reason: '越权' } });
  assert.equal(r.status, 403);
  assert.equal((await call('/api/reviews', reviewer, { method: 'POST', body: { id: queueId, decision: 'accept', reason: '队列' } })).status, 400);
  assert.equal(sql.prepare('SELECT status FROM contribution_items WHERE id=?').get(queueId).status, 'pending');
  r = await call('/api/reviews', reviewer, { method: 'POST', body: { id, decision: 'accept', reason: '同意' } });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.equal(r.data.proposal.status, 'accepted');

  r = await call('/api/reviews?status=accepted', null);
  assert.equal(r.status, 200);
  assert.equal(r.data.proposals.length, 1);
  for (const key of ['reason', 'source', 'reviewReason', 'owner']) assert.equal(Object.hasOwn(r.data.proposals[0], key), false);
  assert.equal(calls(), 1);

  // Unprotected routes receive the Access JWT through CF_Authorization.
  assert.equal((await call('/api/proposals', null, { accessCookie: alice })).data.proposals.length, 1);

  const standalone = await handleSession(request('/api/session', { accessCookie: reviewer }), env);
  assert.deepEqual(await standalone.json(), { authenticated: true, role: 'reviewer' });

  // Public accepted/proposal reads remain available even when Access breaks.
  env.ACCESS_ISSUER = 'broken';
  r = await call('/api/reviews?status=accepted', null, { accessCookie: 'invalid.cookie.token' });
  assert.equal(r.status, 200);
  assert.equal(r.data.proposals.length, 1);
  assert.equal(Object.hasOwn(r.data.proposals[0], 'reason'), false);
  r = await call('/api/proposals', null, { accessCookie: reviewer });
  assert.equal(r.status, 200);
  assert.deepEqual(r.data.proposals, []);

  // A JWKS outage also cannot block the public accepted list.
  env.ACCESS_ISSUER = 'https://team-outage.cloudflareaccess.com';
  globalThis.fetch = async () => new Response('down', { status: 500 });
  const outageToken = jwt({ iss: env.ACCESS_ISSUER, email: 'reviewer@example.com' });
  r = await call('/api/reviews?status=accepted', null, { accessCookie: outageToken });
  assert.equal(r.status, 200);
  assert.equal(r.data.proposals.length, 1);
  r = await call('/api/proposals', null, { accessCookie: outageToken });
  assert.equal(r.status, 200);
  assert.deepEqual(r.data.proposals, []);
});
