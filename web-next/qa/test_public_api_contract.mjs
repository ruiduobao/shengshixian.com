/*
 * Worker (cloud/worker.mjs) public-API contract for the refactor.
 *
 * Covers the new machine-readable surface the docs/API agents specified:
 *   GET /api                      discovery index
 *   GET /api/openapi.json         OpenAPI 3.x document
 *   GET /api/schemas/v1/index.json  JSON Schema index
 *   POST /api/v1/contributions    unauthenticated pending-only proposals
 *   CORS: public GET => Access-Control-Allow-Origin: *, private auth routes => none
 *   ETag/304 for cacheable JSON
 *   /api/nonexistent stays a JSON 404 (never an SPA/HTML fallback)
 *
 * The Worker agent (W) lands these incrementally.  Each new-surface assertion is
 * capability-gated: while the route is still a 404/503 "not implemented" the
 * test SKIPs with an actionable reason instead of failing.  Set
 * ``CTAMAP_QA_STRICT_ARTIFACTS=1`` (mirrors the e2e --strict-artifacts flag) to
 * turn any still-missing capability into a hard failure for the integration run.
 *
 * No network/browser; run: node --test qa/test_public_api_contract.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import worker from '../cloud/worker.mjs';

const ORIGIN = 'https://example.test';
const STRICT = process.env.CTAMAP_QA_STRICT_ARTIFACTS === '1'
  || process.env.CTAMAP_QA_STRICT_ARTIFACTS === 'true';

function call(path, { method = 'GET', env = {}, headers = {}, body } = {}) {
  const init = { method, headers };
  if (body !== undefined) init.body = typeof body === 'string' ? body : JSON.stringify(body);
  return worker.fetch(new Request(`${ORIGIN}${path}`, init), env, {});
}

async function readBody(response) {
  const text = await response.text();
  if (!text) return null;
  try { return JSON.parse(text); } catch { return text; }
}

// A public `/api/years` needs a data bucket; this minimal fake keeps it 200 without
// touching any real storage.  Reused to probe CORS/ETag on an implemented endpoint.
function fakeDataEnv() {
  return {
    DATA: {
      async get(key) {
        if (key === 'manifest.json') {
          return { async text() { return JSON.stringify({ years: [1999, 2026] }); } };
        }
        return null;
      },
      async put() {},
    },
  };
}

// A static-asset fake so discovery routes that stream /api/*.json from Pages work.
function fakeAssets(files) {
  return {
    async fetch(request) {
      const url = new URL(request.url);
      const body = files[url.pathname];
      if (body === undefined) {
        return new Response('missing', { status: 404, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
      }
      return new Response(request.method === 'HEAD' ? null : body, {
        status: 200,
        headers: { 'Content-Type': 'application/json; charset=utf-8' },
      });
    },
  };
}

function unavailable(status, body) {
  // Treat these as "not implemented yet" rather than a contract violation.
  if (status === 404 || status === 501) return true;
  if (status === 503) {
    const text = JSON.stringify(body ?? '');
    return /暂不可用|unavailable|接口不存在/.test(text);
  }
  return false;
}

// Minimal D1-shaped in-memory SQLite env for POST/GET /api/v1/contributions.
// Applies the 009 intake ledger and the 010 unified review queue so the real
// 201-create / 200-idempotent-replay / 400-contact validation paths run offline.
function sqliteContributionEnv() {
  const sql = new DatabaseSync(':memory:');
  for (const file of ['../cloud/migrations/009_public_intake.sql', '../cloud/migrations/010_contribution_review.sql']) {
    sql.exec(readFileSync(new URL(file, import.meta.url), 'utf8'));
  }
  function bound(query, params) {
    return {
      _sql: query,
      _params: params,
      async first() { return sql.prepare(query).get(...params) ?? null; },
      async all() { return { results: sql.prepare(query).all(...params) }; },
      async run() {
        const r = sql.prepare(query).run(...params);
        return { success: true, meta: { changes: Number(r.changes || 0) } };
      },
    };
  }
  const db = {
    prepare(query) {
      return {
        bind(...params) { return bound(query, params); },
        async first() { return bound(query, []).first(); },
        async all() { return bound(query, []).all(); },
        async run() { return bound(query, []).run(); },
      };
    },
    async batch(statements) {
      sql.exec('BEGIN');
      const out = [];
      try {
        for (const statement of statements) {
          const q = String(statement._sql || '').trim().toUpperCase();
          if (/\bRETURNING\b/.test(q)) {
            out.push({ success: true, results: sql.prepare(statement._sql).all(...statement._params), meta: { changes: 0 } });
          } else {
            const r = sql.prepare(statement._sql).run(...statement._params);
            out.push({ success: true, results: [], meta: { changes: Number(r.changes || 0) } });
          }
        }
        sql.exec('COMMIT');
      } catch (error) {
        try { sql.exec('ROLLBACK'); } catch { /* ignore */ }
        throw error;
      }
      return out;
    },
  };
  return { env: { DB: db }, sql };
}

function gate(t, ok, reason) {
  if (ok) return true;
  if (STRICT) throw new Error(`STRICT: ${reason}`);
  t.skip(reason);
  return false;
}

// ---- Always-true regression: unknown /api path must stay a JSON 404 ----------
test('/api and /api/nonexistent still answer a JSON 404 (no HTML/SPA fallback)', async () => {
  for (const path of ['/api/definitely-not-a-route', '/api/v1/nope']) {
    const res = await call(path, { env: fakeAssets({}) });
    assert.equal(res.status, 404, `${path} status`);
    const data = await readBody(res);
    assert.equal(typeof data, 'object', `${path} must be JSON, not HTML`);
    assert.equal(typeof data.error, 'string', `${path} must carry an error message`);
    assert.match(res.headers.get('content-type') || '', /application\/json/);
  }
});

// ---- Discovery: GET /api index --------------------------------------------
test('GET /api serves a discovery index once implemented', async (t) => {
  const res = await call('/api', { env: fakeAssets({ '/api/index.json': JSON.stringify({ name: 'x' }) }) });
  const body = await readBody(res);
  if (unavailable(res.status, body)) {
    return gate(t, false, 'workers: GET /api discovery index not implemented yet (returns 404)');
  }
  assert.equal(res.status, 200, `GET /api status: ${res.status}`);
  assert.equal(typeof body, 'object', 'GET /api must return JSON');
  // Index must advertise the canonical machine docs; exact shape is W's choice.
  const text = JSON.stringify(body).toLowerCase();
  assert.ok(/openapi/.test(text), 'GET /api index should reference the openapi document');
  assert.ok(/schemas/.test(text), 'GET /api index should reference the schema index');
});

// ---- Discovery: GET /api/openapi.json --------------------------------------
test('GET /api/openapi.json serves an OpenAPI 3.x document once implemented', async (t) => {
  const staticDoc = JSON.stringify({
    openapi: '3.1.0',
    info: { title: 'CTAmap', version: '1.0.0' },
    paths: { '/api/years': { get: {} } },
  });
  const res = await call('/api/openapi.json', { env: fakeAssets({ '/api/openapi.json': staticDoc }) });
  const body = await readBody(res);
  if (unavailable(res.status, body)) {
    return gate(t, false, 'workers: GET /api/openapi.json not implemented yet (returns 404)');
  }
  assert.equal(res.status, 200, `openapi status: ${res.status}`);
  assert.equal(typeof body, 'object', 'openapi document must be JSON');
  assert.match(String(body.openapi), /^3\.\d+\.\d+$/, `openapi version must be 3.x.y, got ${body.openapi}`);
  assert.equal(typeof body.info?.title, 'string', 'openapi info.title missing');
  assert.ok(body.paths && Object.keys(body.paths).length > 0, 'openapi paths must be non-empty');
});

// ---- Discovery: GET /api/schemas/v1/index.json -----------------------------
test('GET /api/schemas/v1/index.json serves a schema index once implemented', async (t) => {
  const staticDoc = JSON.stringify({ schemas: [{ name: 'years', file: 'years.schema.json' }] });
  const res = await call('/api/schemas/v1/index.json', {
    env: fakeAssets({ '/api/schemas/v1/index.json': staticDoc }),
  });
  const body = await readBody(res);
  if (unavailable(res.status, body)) {
    return gate(t, false, 'workers: GET /api/schemas/v1/index.json not implemented yet (returns 404)');
  }
  assert.equal(res.status, 200, `schema index status: ${res.status}`);
  const list = Array.isArray(body) ? body : body.schemas;
  assert.ok(Array.isArray(list) && list.length > 0, 'schema index must expose a non-empty schema list');
});

// ---- CORS policy -----------------------------------------------------------
test('public GET allows any origin; private auth routes expose no CORS once implemented', async (t) => {
  const publicRes = await call('/api/years', { env: fakeDataEnv(), headers: { Origin: 'https://agent.example' } });
  const acao = publicRes.headers.get('access-control-allow-origin');
  if (!acao) {
    return gate(t, false,
      'workers: public CORS not implemented yet (no Access-Control-Allow-Origin on /api/years; '
      + 'note existing test-worker asserts no-CORS and must be updated by W)');
  }
  assert.equal(acao, '*', `public ACAO must be "*", got ${JSON.stringify(acao)}`);
  // Vary/credentials must not pair with a wildcard origin.
  assert.notEqual(publicRes.headers.get('access-control-allow-credentials'), 'true',
    'wildcard ACAO must not allow credentials');

  // Private auth path must never emit CORS headers (even for a preflight).
  const authRes = await call('/api/auth/login', {
    method: 'OPTIONS',
    headers: { Origin: 'https://agent.example', 'Access-Control-Request-Method': 'POST' },
  });
  assert.equal(authRes.headers.get('access-control-allow-origin'), null,
    `private /api/auth/* must not expose ACAO (got ${authRes.headers.get('access-control-allow-origin')})`);
});

// ---- ETag / 304 for cacheable JSON ----------------------------------------
test('cacheable JSON API returns a validating ETag and honours If-None-Match once implemented', async (t) => {
  const cold = await call('/api/years', { env: fakeDataEnv() });
  const etag = cold.headers.get('etag');
  if (cold.status !== 200 || !etag) {
    return gate(t, false,
      'workers: JSON ETag/304 not implemented yet (/api/years has no ETag; only native-features is cacheable today)');
  }
  assert.match(etag, /^"[^"]+"$/, `ETag must be a quoted strong validator, got ${etag}`);
  const warm = await call('/api/years', { env: fakeDataEnv(), headers: { 'If-None-Match': etag } });
  assert.equal(warm.status, 304, `If-None-Match on the same ETag must yield 304, got ${warm.status}`);
  assert.equal(await warm.text(), '', '304 must have an empty body');
  assert.equal(warm.headers.get('etag'), etag, '304 must echo the ETag');
});

// ---- Contributions API -----------------------------------------------------
function validContribution(overrides = {}) {
  return {
    schema: 'ctamap.contribution.v1',
    username: '地理爱好者',
    email: 'reader@example.com',
    target: { year: 2024, level: 'county', province: '110000', featureId: 'EX_ID' },
    field: 'name',
    newValue: '新名称',
    reason: '依据 2024 年民政部公告（正文第 3 条）。',
    evidence: [{ title: '民政部公告', url: 'https://www.mca.gov.cn/', locator: '正文' }],
    ...overrides,
  };
}

async function postContribution(body, { env = {}, headers = {} } = {}) {
  return call('/api/v1/contributions', {
    method: 'POST',
    env,
    headers: { 'Content-Type': 'application/json', ...headers },
    body,
  }).then(async (res) => ({ res, data: await readBody(res) }));
}

test('POST /api/v1/contributions rejects malformed bodies with 400 once implemented', async (t) => {
  // Probe with a clearly invalid body; a 404/503 means not implemented yet.
  const probe = await postContribution({});
  if (unavailable(probe.res.status, probe.data)) {
    return gate(t, false,
      'workers: POST /api/v1/contributions not implemented yet (returns 404/503)');
  }
  // Missing required fields must be 400 (never 500/201), including the
  // mandatory anonymous contact (username + email) and retired `contact`.
  for (const bad of [
    {},
    { schema: 'ctamap.contribution.v1' },
    validContribution({ field: 'geometry' }),
    validContribution({ target: { year: 1948, level: 'county', province: '110000', featureId: 'x' } }),
    validContribution({ target: { year: 2024, level: 'county', province: '11000', featureId: 'x' } }),
    validContribution({ username: undefined }),
    validContribution({ email: undefined }),
    validContribution({ username: '管理员小王' }),
    validContribution({ email: 'not-an-email' }),
    validContribution({ contact: 'legacy-contact@example.com' }),
  ]) {
    const { res, data } = await postContribution(bad);
    assert.equal(res.status, 400, `invalid body must be 400, got ${res.status}: ${JSON.stringify(bad)}`);
    if (data && typeof data === 'object') {
      assert.equal(typeof (data.error || data.message || data.code), 'string',
        'error responses must carry a message/code');
    }
  }
});

test('POST /api/v1/contributions creates a pending record and is idempotent once implemented', async (t) => {
  const probe = await postContribution({});
  if (unavailable(probe.res.status, probe.data)) {
    return gate(t, false,
      'workers: POST /api/v1/contributions not implemented yet (returns 404/503)');
  }
  // Real SQLite with 009 + 010 migrations: create (201) and idempotent replay (200).
  const { env } = sqliteContributionEnv();
  assert.ok(env.DB, 'SQLite 010 migration should load');
  const created = await postContribution(validContribution(), {
    env,
    headers: { 'Idempotency-Key': 'qa-idem-1' },
  });
  if (created.res.status === 503) {
    return gate(t, false,
      'workers: contributions storage unavailable in this isolated env (503); '
      + 'resubmit with a real proposals DB env to validate 201/200/409');
  }
  assert.equal(created.res.status, 201,
    `valid submission must be 201, got ${created.res.status}: ${JSON.stringify(created.data)}`);
  assert.ok(created.data && typeof created.data === 'object', 'response must be JSON');
  assert.ok(typeof created.data.id === 'string' && created.data.id.length > 0, 'response must include an id');
  assert.equal(created.data.status, 'pending',
    'a submission can only be pending (never auto-applied)');
  // Public receipt must never echo the private contact or raw evidence.
  const createdText = JSON.stringify(created.data);
  assert.equal(createdText.includes('reader@example.com'), false, 'public receipt must not echo email');
  assert.equal(createdText.includes('地理爱好者'), false, 'public receipt must not echo username');

  // Idempotent replay with the same Idempotency-Key must not create a new record.
  const replay = await postContribution(validContribution(), {
    env,
    headers: { 'Idempotency-Key': 'qa-idem-1' },
  });
  assert.equal(replay.res.status, 200,
    `idempotent replay must be 200, got ${replay.res.status}: ${JSON.stringify(replay.data)}`);
  assert.equal(replay.data?.id, created.data.id, 'idempotent replay must return the same id');
  assert.equal(replay.data?.idempotentReplay, true, 'replay must be marked idempotentReplay');

  // Same content without the key is a duplicate (409 duplicate + existingId).
  const duplicate = await postContribution(validContribution(), { env });
  assert.equal(duplicate.res.status, 409, 'identical live content must be 409 duplicate');
  assert.equal(duplicate.data?.code, 'duplicate');
  assert.equal(duplicate.data?.existingId, created.data.id, 'duplicate must return the public receipt id');

  // Different contact must still require username/email; missing contact is 400.
  const noContact = await postContribution(validContribution({ username: undefined, email: undefined }), { env });
  assert.equal(noContact.res.status, 400, 'missing username/email must be 400');
});

test('GET /api/v1/contributions list is public-read and leaks no private fields once implemented', async (t) => {
  const { env } = sqliteContributionEnv();
  const created = await postContribution(validContribution(), {
    env,
    headers: { 'Idempotency-Key': 'qa-list-1' },
  });
  const probe = await call('/api/v1/contributions', { env });
  const body = await readBody(probe);
  if (unavailable(probe.status, body)) {
    return gate(t, false,
      'workers: GET /api/v1/contributions list/read not implemented yet (returns 404)');
  }
  if (created.res.status === 201) {
    assert.ok(Array.isArray(body.items) && body.items.length >= 1, 'list should include the created pending item');
    const item = body.items.find((entry) => entry.id === created.data.id);
    assert.ok(item, 'created id should appear in the pending list');
    assert.equal(item.status, 'pending');
    assert.equal(JSON.stringify(item).includes('reader@example.com'), false, 'list item must not echo email');
    assert.equal(JSON.stringify(item).includes('地理爱好者'), false, 'list item must not echo username');
  }
  assert.equal(probe.status, 200, `GET contributions status: ${probe.status}`);
  // Listing without an id must not leak private reviewer-only fields.
  const text = JSON.stringify(body);
  for (const secret of ['reviewerToken', 'reviewToken', 'internalNote', 'ownerEmail']) {
    assert.equal(text.includes(secret), false, `public contribution list leaked ${secret}`);
  }
});

// ---- Machine discovery links, review auth and unbound-deployment contract ----
test('GET /api preserves same-origin relative discovery links from the authored index', async () => {
  const authored = readFileSync(new URL('../public/api/index.json', import.meta.url), 'utf8');
  const res = await call('/api', { env: fakeAssets({ '/api/index.json': authored }) });
  assert.equal(res.status, 200);
  const body = await readBody(res);
  for (const [key, expected] of [['docs', '/ai/'], ['llmsTxt', '/llms.txt'], ['openapi', '/api/openapi.json'], ['schemaIndex', '/api/schemas/v1/index.json']]) {
    assert.equal(body[key], expected, `GET /api ${key} must stay same-origin root-relative`);
  }
  assert.equal(/401/.test(body.authentication.protectedReview), false,
    'GET /api protectedReview must not claim 401');
  assert.match(body.authentication.protectedReview, /403/);
  assert.match(body.authentication.protectedReview, /review_auth_required/);
});

test('review queue rejects missing or wrong credentials with 403 review_auth_required (not 401)', async () => {
  const cases = [
    ['GET', '/api/v1/review-queue', {}],
    ['GET', '/api/v1/review-queue/q-00000000-0000-4000-8000-000000000001', {}],
    ['POST', '/api/v1/review-queue/q-00000000-0000-4000-8000-000000000001/advice', { 'Content-Type': 'application/json' }],
    ['POST', '/api/v1/review-queue/q-00000000-0000-4000-8000-000000000001/decision', { 'Content-Type': 'application/json' }],
    ['GET', '/api/v1/review-queue', { Authorization: 'Bearer wrong-token' }],
  ];
  for (const [method, path, headers] of cases) {
    const res = await call(path, {
      method,
      env: {},
      headers,
      ...(method === 'POST' ? { body: {} } : {}),
    });
    assert.equal(res.status, 403, `${method} ${path} must be 403`);
    const data = await readBody(res);
    assert.equal(data?.code, 'review_auth_required', `${method} ${path} code`);
    assert.equal(res.headers.get('access-control-allow-origin'), null, `${method} ${path} ACAO`);
    assert.match(res.headers.get('cache-control') || '', /no-store/);
  }
});

test('unbound deployment: invalid guest content is 400 before binding, valid guest write is 503 (never silently accepted)', async () => {
  const invalid = await postContribution({ ...validContribution(), email: undefined });
  assert.equal(invalid.res.status, 400, 'invalid guest content must fail validation before any binding');
  assert.match(String(invalid.data?.code), /^invalid_(email|contact)$/);
  const valid = await postContribution(validContribution());
  assert.equal(valid.res.status, 503, 'valid guest write without DB must fail closed with 503');
  assert.equal(valid.data?.code, 'intake_unavailable');
  assert.equal(valid.data?.id, undefined, 'unbound deployment must not return an accepted receipt');
});
