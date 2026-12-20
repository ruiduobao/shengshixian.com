import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import { handleAuth, authenticateAccount } from './accounts.mjs';
import { handleSession } from './session.mjs';
import { independentReviewer } from './review-identity.mjs';
import worker from './worker.mjs';

const ORIGIN = 'https://example.test';
const REAL_FETCH = globalThis.fetch;
const ACCOUNTS_SQL = readFileSync(new URL('./accounts.sql', import.meta.url), 'utf8');
const SCHEMA_SQL = readFileSync(new URL('./schema.sql', import.meta.url), 'utf8');
const RESEND_URL = 'https://api.resend.com/emails';
const CLOUDFLARE_ACCOUNT_ID = 'acct-test-123';
const CLOUDFLARE_EMAIL_API_TOKEN = 'cf_test_token_secret';
const CLOUDFLARE_SEND_URL = `https://api.cloudflare.com/client/v4/accounts/${CLOUDFLARE_ACCOUNT_ID}/email/sending/send`;
const TENCENT_SES_URL = 'https://ses.tencentcloudapi.com/';
const TENCENT_SES_FROM = 'CTAmap <noreply@example.test>';
const TENCENT_SES_SECRET_ID = 'AKIDfixtureSecretId000001';
const TENCENT_SES_SECRET_KEY = 'fixtureSecretKey0000000000000001';
const TENCENT_SES_REGION = 'ap-guangzhou';
const TENCENT_SES_TEMPLATE_ID = '123456';
const GITHUB_TOKEN_URL = 'https://github.com/login/oauth/access_token';
const GITHUB_USER_URL = 'https://api.github.com/user';
const GITHUB_EMAILS_URL = 'https://api.github.com/user/emails';

afterEach(() => { globalThis.fetch = REAL_FETCH; });

function freshDb() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(ACCOUNTS_SQL);
  sql.exec(`CREATE TABLE IF NOT EXISTS review_identity_keys(
    account_id TEXT NOT NULL, identity_key TEXT NOT NULL,
    PRIMARY KEY(account_id, identity_key)
  );`);
  return sql;
}

const OLD_ACCOUNTS_SQL = ACCOUNTS_SQL.replace(",\n  provider_message_id TEXT,\n  sent_at TEXT", "");

function freshOldDb() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(OLD_ACCOUNTS_SQL);
  sql.exec(`CREATE TABLE IF NOT EXISTS review_identity_keys(
    account_id TEXT NOT NULL, identity_key TEXT NOT NULL,
    PRIMARY KEY(account_id, identity_key)
  );`);
  return sql;
}

function d1(sql) {
  return {
    prepare(query) {
      return {
        bind(...params) {
          return {
            async first() { return sql.prepare(query).get(...params) ?? null; },
            async all() { return { results: sql.prepare(query).all(...params) }; },
            async run() { return sql.prepare(query).run(...params); },
          };
        },
      };
    },
  };
}

function envFor(sql, extra = {}) {
  return {
    DB: d1(sql),
    AUTH_ORIGIN: ORIGIN,
    RESEND_API_KEY: 're_test_secret_key',
    AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>',
    GITHUB_CLIENT_ID: 'github-client-id',
    GITHUB_CLIENT_SECRET: 'github-client-secret',
    ...extra,
  };
}

function makeRequest(path, { method = 'GET', headers = {}, body, origin = ORIGIN, urlOrigin = ORIGIN } = {}) {
  const h = new Headers(headers);
  if (method === 'POST') {
    if (origin !== null && !h.has('Origin')) h.set('Origin', origin);
    if (body !== undefined && !h.has('Content-Type')) h.set('Content-Type', 'application/json');
  }
  return new Request(`${urlOrigin}${path}`, {
    method,
    headers: h,
    body: body === undefined ? undefined : (typeof body === 'string' ? body : JSON.stringify(body)),
  });
}

async function auth(env, path, options) {
  const response = await handleAuth(makeRequest(path, options), env);
  const text = await response.text();
  let data = null;
  try { data = JSON.parse(text); } catch { /* non-JSON response */ }
  return { status: response.status, data, text, headers: response.headers };
}

async function sessionRoute(env, path, options) {
  const response = await handleSession(makeRequest(path, options), env);
  assert.ok(response, `expected a response for ${path}`);
  return { status: response.status, data: await response.json(), headers: response.headers };
}

function tokenFromSetCookie(response) {
  const raw = response.headers.get('Set-Cookie') || '';
  const match = /(?:^|,\s*)ctamap_auth=([A-Za-z0-9_-]*)/.exec(raw);
  return match ? match[1] : null;
}

function cookieHeader(token) {
  return { Cookie: `ctamap_auth=${token}` };
}

function sha256(value) {
  return createHash('sha256').update(value).digest('hex');
}

// Trusted native-precision root + manifest + year-index + shard for tests
// that exercise proposal lookup through the real Worker native-features path.
// Mirrors the existing native precision fixtures used by test-worker/test-topology
// without importing a test file (which would execute its test cases).
function trustedNativeRootEntries({ year, level, province, feature }) {
  const encoder = new TextEncoder();
  const bytesOf = (text) => encoder.encode(text).byteLength;
  const sha = (text) => sha256(text);
  const shardText = JSON.stringify({ type: 'FeatureCollection', features: [feature] });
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
  const scope = 'five-prefecture-layer-overlay';
  const overlay = { kind: scope, notNationwide: true, years: [year], levels: ['province', 'prefecture', 'county'] };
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
    version: 'accounts-integration-native-test',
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
    version: 'accounts-integration-native-test',
    scope,
    fullCoverage: false,
    overlay,
    coverage,
    entryIndex: { key: rootKey, bytes: bytesOf(rootText), sha256: sha(rootText) },
    baselineDependency: { stateSha256: 'a'.repeat(64), journalSha256: 'b'.repeat(64) },
  };
  return new Map([
    [rootKey, encoder.encode(rootText)],
    ['.native-features-manifest.json', encoder.encode(JSON.stringify(manifest))],
    [yearIndexKey, encoder.encode(yearIndexText)],
    [shardKey, encoder.encode(shardText)],
  ]);
}

function mockResend({ fail = false, missingId = false, badId = false } = {}) {
  const calls = [];
  let code = null;
  globalThis.fetch = async (url, options = {}) => {
    assert.equal(String(url), RESEND_URL);
    const payload = JSON.parse(options.body);
    calls.push({ url: String(url), options, payload });
    const match = /\b(\d{6})\b/.exec(payload.text || '');
    code = match ? match[1] : null;
    if (fail) return new Response('provider down', { status: 500 });
    if (missingId) return Response.json({});
    if (badId) return Response.json({ id: 'bad id with spaces' });
    return Response.json({ id: 'email-test-1' });
  };
  return {
    calls,
    get code() { return code; },
  };
}

function mockCloudflareRest({
  fail = false,
  failStatus = 500,
  successFalse = false,
  emptyBody = false,
  nonJsonBody = false,
  missingSuccess = false,
  stringSuccess = false,
  missingMessageId = false,
  badMessageId = false,
  networkError = false,
} = {}) {
  const calls = [];
  let code = null;
  globalThis.fetch = async (url, options = {}) => {
    assert.equal(String(url), CLOUDFLARE_SEND_URL);
    const payload = JSON.parse(options.body);
    calls.push({ url: String(url), options, payload });
    const match = /\b(\d{6})\b/.exec(payload.text || '');
    code = match ? match[1] : null;
    if (networkError) throw new Error('network down secret-detail');
    if (fail) return new Response('provider down secret-detail', { status: failStatus });
    if (emptyBody) return new Response('', { status: 200, headers: { 'Content-Type': 'application/json' } });
    if (nonJsonBody) return new Response('<html>not json secret-detail</html>', { status: 200, headers: { 'Content-Type': 'application/json' } });
    if (successFalse) {
      return Response.json({
        success: false,
        errors: [{ code: 10001, message: 'email.sending.error.invalid_request_schema secret-detail' }],
        messages: [],
        result: null,
      });
    }
    if (missingSuccess) {
      return Response.json({
        errors: [],
        messages: [],
        result: { message_id: `cf-email-${calls.length}` },
      });
    }
    if (stringSuccess) {
      return Response.json({
        success: 'true',
        errors: [],
        messages: [],
        result: { message_id: `cf-email-${calls.length}` },
      });
    }
    if (missingMessageId) {
      return Response.json({
        success: true,
        errors: [],
        messages: [],
        result: { delivered: [payload.to] },
      });
    }
    if (badMessageId) {
      return Response.json({
        success: true,
        errors: [],
        messages: [],
        result: { message_id: 'bad id with spaces' },
      });
    }
    return Response.json({
      success: true,
      errors: [],
      messages: [],
      result: {
        message_id: `cf-email-${calls.length}`,
        delivered: [payload.to],
        permanent_bounces: [],
        queued: [],
        suppressed_recipients: [],
      },
    });
  };
  return {
    calls,
    get code() { return code; },
  };
}

function cloudflareEnv(sql, extra = {}) {
  return {
    DB: d1(sql),
    AUTH_ORIGIN: ORIGIN,
    AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>',
    AUTH_EMAIL_PROVIDER: 'cloudflare',
    CLOUDFLARE_EMAIL_ACCOUNT_ID: CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_EMAIL_API_TOKEN: CLOUDFLARE_EMAIL_API_TOKEN,
    ...extra,
  };
}

function tencentSesEnv(sql, extra = {}) {
  return {
    DB: d1(sql),
    AUTH_ORIGIN: ORIGIN,
    AUTH_EMAIL_FROM: TENCENT_SES_FROM,
    AUTH_EMAIL_PROVIDER: 'tencent-ses',
    TENCENT_SES_SECRET_ID,
    TENCENT_SES_SECRET_KEY,
    TENCENT_SES_REGION,
    TENCENT_SES_OTP_TEMPLATE_ID: TENCENT_SES_TEMPLATE_ID,
    ...extra,
  };
}

function headerValue(options, name) {
  const headers = options && options.headers;
  if (!headers || typeof headers !== 'object') return undefined;
  if (typeof headers.get === 'function') return headers.get(name) ?? undefined;
  const target = name.toLowerCase();
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === target) return value;
  }
  return undefined;
}

function tencentPayloadCode(payload) {
  const template = payload && payload.Template;
  const raw = template && template.TemplateData !== undefined
    ? template.TemplateData
    : payload && payload.TemplateData;
  if (typeof raw !== 'string' || raw.length > 1024) return null;
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  return parsed && typeof parsed.code === 'string' ? parsed.code : null;
}

function mockTencentSes({
  status = 200,
  providerError = null,
  missingMessageId = false,
  networkError = false,
  rejectBody = false,
} = {}) {
  const calls = [];
  let code = null;
  globalThis.fetch = async (url, options = {}) => {
    assert.equal(String(url), TENCENT_SES_URL, 'Tencent adapter may only call the fixed SES endpoint');
    let payload = null;
    try { payload = JSON.parse(options.body); } catch { payload = null; }
    calls.push({ url: String(url), options, payload });
    if (networkError) throw new Error('fixture network failure secret-detail');
    if (rejectBody) return new Response('<html>not json secret-detail</html>', { status: 200 });
    if (status >= 500) return new Response('fixture provider down secret-detail', { status });
    if (providerError) {
      return Response.json({
        Response: {
          Error: { Code: providerError, Message: 'fixture provider message secret-detail' },
          RequestId: 'fixture-ses-request-1',
        },
      }, { status });
    }
    if (missingMessageId) {
      return Response.json({ Response: { RequestId: 'fixture-ses-request-1' } }, { status });
    }
    code = tencentPayloadCode(payload);
    return Response.json({
      Response: { RequestId: 'fixture-ses-request-1', MessageId: `fixture-ses-message-${calls.length}` },
    }, { status });
  };
  return {
    calls,
    get code() { return code; },
  };
}

async function startTencentEmail(env, email, mockOptions) {
  const mock = mockTencentSes(mockOptions);
  const started = await startEmail(env, email);
  return { ...started, mock, code: mock.code };
}

async function loginTencentEmail(env, email) {
  const started = await startTencentEmail(env, email);
  assert.equal(started.status, 200, JSON.stringify(started.data));
  assert.match(started.code, /^\d{6}$/);
  const verified = await auth(env, '/api/auth/email/verify', {
    method: 'POST',
    body: { email, code: started.code },
  });
  assert.equal(verified.status, 200, JSON.stringify(verified.data));
  return {
    ...started,
    verified,
    token: tokenFromSetCookie({ headers: verified.headers }),
  };
}

async function startEmail(env, email) {
  const r = await auth(env, '/api/auth/email/start', { method: 'POST', body: { email } });
  return r;
}

async function loginEmail(env, email) {
  const mock = mockResend();
  const started = await startEmail(env, email);
  assert.equal(started.status, 200, JSON.stringify(started.data));
  assert.match(mock.code, /^\d{6}$/);
  const verified = await auth(env, '/api/auth/email/verify', {
    method: 'POST',
    body: { email, code: mock.code },
  });
  assert.equal(verified.status, 200, JSON.stringify(verified.data));
  return { ...verified, code: mock.code, token: tokenFromSetCookie({ headers: verified.headers }) };
}

test('accounts.sql 独立幂等：仅新增 account_* 表，不触碰旧 schema', () => {
  const sql = new DatabaseSync(':memory:');
  try {
    const before = sql.prepare("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all();
    assert.deepEqual(before, []);
    sql.exec(ACCOUNTS_SQL);
    const once = sql.prepare("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all();
    sql.exec(ACCOUNTS_SQL);
    assert.deepEqual(
      sql.prepare("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all(),
      once,
    );
    assert.deepEqual(once.filter((item) => item.type === 'table').map((item) => item.name).sort(), [
      'account_email_codes', 'account_identities', 'account_oauth_states',
      'account_rate_limits', 'account_sessions', 'account_users',
    ]);
    assert.equal(once.some((item) => ['users', 'sessions', 'web_proposals'].includes(item.name)), false);
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');

    // Same-named legacy tables from the editor survive applying both schemas.
    const shared = new DatabaseSync(':memory:');
    try {
      shared.exec(`CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER);
        INSERT INTO users VALUES('old','reviewer',0);`);
      shared.exec(SCHEMA_SQL);
      shared.exec(ACCOUNTS_SQL);
      shared.exec(ACCOUNTS_SQL);
      assert.equal(shared.prepare("SELECT role FROM users WHERE id='old'").get().role, 'reviewer');
      assert.equal(shared.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
    } finally {
      shared.close();
    }
  } finally {
    sql.close();
  }
});

test('无配置准确禁用：provider 标志为 false，接口 503，不泄露密钥', async () => {
  const sql = freshDb();
  const db = d1(sql);
  let r = await auth({}, '/api/auth/session');
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { user: null, providers: { email: false, github: false } });

  for (const env of [
    {},
    { DB: db },
    { DB: db, RESEND_API_KEY: 're_super_secret_only' },
    { DB: db, AUTH_EMAIL_FROM: 'a@example.test' },
    { DB: db, RESEND_API_KEY: 're_super_secret_only', AUTH_EMAIL_FROM: 'a@example.test' },
    { DB: db, GITHUB_CLIENT_ID: 'id-only' },
    { DB: db, GITHUB_CLIENT_ID: 'id-only', GITHUB_CLIENT_SECRET: 'secret-only', PUBLIC_ORIGIN: 'http://not-https.example' },
  ]) {
    r = await auth(env, '/api/auth/session');
    assert.equal(r.status, 200);
    assert.equal(r.data.user, null);
    assert.deepEqual(r.data.providers, { email: false, github: false });

    const start = await auth(env, '/api/auth/email/start', { method: 'POST', body: { email: 'a@example.test' } });
    assert.equal(start.status, 503);
    assert.equal(typeof start.data.error, 'string');
    assert.equal(start.text.includes('re_super_secret_only'), false);
    assert.equal((await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'a@example.test', code: '123456' } })).status, 503);
    assert.equal((await auth(env, '/api/auth/github')).status, 503);
    assert.equal((await auth(env, '/api/auth/github/callback?code=x&state=' + 'a'.repeat(43))).status, 503);
    const logout = await auth(env, '/api/auth/logout', { method: 'POST' });
    assert.equal(logout.status, 503);
  }
  const onlyEmail = await auth({
    DB: db, RESEND_API_KEY: 're_x', AUTH_EMAIL_FROM: 'noreply@example.test', PUBLIC_ORIGIN: ORIGIN,
  }, '/api/auth/session');
  assert.deepEqual(onlyEmail.data.providers, { email: true, github: false });
  const onlyGithub = await auth({
    DB: db, GITHUB_CLIENT_ID: 'cid', GITHUB_CLIENT_SECRET: 'csecret', PUBLIC_ORIGIN: ORIGIN,
  }, '/api/auth/session');
  assert.deepEqual(onlyGithub.data.providers, { email: false, github: true });
  sql.close();
});

test('邮箱验证码登录：Resend 模拟、哈希存储、单次短效、稳定不可逆 ID、会话撤销', async () => {
  const sql = freshDb();
  const env = envFor(sql);
  const mock = mockResend();

  let r = await auth(env, '/api/auth/session');
  assert.deepEqual(r.data, { user: null, providers: { email: true, github: true } });

  r = await startEmail(env, '  Alice@Example.com ');
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { ok: true });
  assert.equal(mock.calls.length, 1);
  const payload = mock.calls[0].payload;
  assert.equal(payload.from, 'CTAmap <noreply@example.test>');
  assert.deepEqual(payload.to, ['alice@example.com']);
  assert.equal(mock.calls[0].options.method, 'POST');
  assert.equal(mock.calls[0].options.headers.Authorization, 'Bearer re_test_secret_key');
  const code = mock.code;
  assert.match(code, /^\d{6}$/);
  assert.equal(r.text.includes(code), false);
  assert.equal(r.text.includes('re_test_secret_key'), false);
  assert.equal(r.text.includes('email-test-1'), false);

  const codeRow = sql.prepare('SELECT * FROM account_email_codes').get();
  assert.equal(codeRow.email, 'alice@example.com');
  assert.match(codeRow.code_hash, /^[0-9a-f]{64}$/);
  assert.notEqual(codeRow.code_hash, code);
  assert.equal(codeRow.code_hash, sha256(`code\x00alice@example.com\x00${code}`));
  assert.equal(JSON.stringify(codeRow).includes(code), false);
  assert.equal(codeRow.consumed_at, null);
  assert.equal(codeRow.provider_message_id, 'email-test-1');
  assert.equal(Number.isNaN(Date.parse(codeRow.sent_at)), false);

  const wrong = code === '000000' ? '111111' : '000000';
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code: wrong } });
  assert.equal(r.status, 400);
  assert.equal(typeof r.data.error, 'string');
  assert.equal(r.text.includes(code), false);
  assert.equal(sql.prepare('SELECT attempts FROM account_email_codes').get().attempts, 1);

  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'ALICE@example.com', code } });
  assert.equal(r.status, 200);
  assert.deepEqual(Object.keys(r.data), ['user']);
  assert.deepEqual(Object.keys(r.data.user).sort(), ['id', 'name']);
  assert.match(r.data.user.id, /^email:[0-9a-f]{64}$/);
  assert.equal(r.data.user.id.includes('alice'), false);
  assert.equal(r.data.user.id.includes('example'), false);
  assert.equal(r.data.user.name, 'alice');
  assert.equal(r.data.user.name.includes('@'), false);
  const token = tokenFromSetCookie({ headers: r.headers });
  assert.match(token, /^[A-Za-z0-9_-]{43}$/);
  const setCookie = r.headers.get('Set-Cookie');
  assert.match(setCookie, /^ctamap_auth=/);
  assert.match(setCookie, /HttpOnly/);
  assert.match(setCookie, /Secure/);
  assert.match(setCookie, /SameSite=Lax/);
  assert.match(setCookie, /Path=\//);
  assert.match(setCookie, /Max-Age=2592000/);
  assert.equal(r.text.includes(code), false);

  const sessionRow = sql.prepare('SELECT * FROM account_sessions').get();
  assert.equal(sessionRow.hash, sha256(token));
  assert.notEqual(sessionRow.hash, token);
  assert.equal(JSON.stringify(sessionRow).includes(token), false);
  assert.equal(sessionRow.revoked_at, null);
  const userRow = sql.prepare('SELECT * FROM account_users').get();
  assert.equal(userRow.id, r.data.user.id);
  assert.equal(userRow.name, 'alice');
  assert.equal(userRow.name.includes('@'), false);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_identities WHERE provider=? AND subject=?').get('email', 'alice@example.com').n, 1);

  // Code is single-use.
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code } });
  assert.equal(r.status, 400);

  // Session works through handleAuth and handleSession; /api/session sees role user.
  r = await auth(env, '/api/auth/session', { headers: cookieHeader(token) });
  assert.deepEqual(r.data, { user: { id: userRow.id, name: 'alice' }, providers: { email: true, github: true } });
  r = await sessionRoute(env, '/api/auth/session', { headers: cookieHeader(token) });
  assert.deepEqual(r.data, { user: { id: userRow.id, name: 'alice' }, providers: { email: true, github: true } });
  r = await sessionRoute(env, '/api/session', { headers: cookieHeader(token) });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });

  // Tampered and missing cookies are unauthenticated (never anonymous identity).
  r = await auth(env, '/api/auth/session', { headers: cookieHeader('x'.repeat(43)) });
  assert.equal(r.data.user, null);
  assert.equal((await sessionRoute(env, '/api/session', { headers: cookieHeader('x'.repeat(43)) })).data.authenticated, false);

  // New code invalidates older outstanding codes; same email keeps stable ID.
  const mock2 = mockResend();
  assert.equal((await startEmail(env, 'alice@example.com')).status, 200);
  const code2 = mock2.code;
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code } });
  assert.equal(r.status, 400);
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code: code2 } });
  assert.equal(r.status, 200);
  assert.equal(r.data.user.id, userRow.id);
  const token2 = tokenFromSetCookie({ headers: r.headers });
  assert.notEqual(token2, token);
  r = await auth(env, '/api/auth/session', { headers: cookieHeader(token2) });
  assert.equal(r.data.user.id, userRow.id);

  // Different email gets a different stable ID; name never echoes the email.
  const mockBob = mockResend();
  assert.equal((await startEmail(env, 'bob@example.com')).status, 200);
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'bob@example.com', code: mockBob.code } });
  assert.equal(r.status, 200);
  assert.notEqual(r.data.user.id, userRow.id);
  assert.equal(r.data.user.name, 'bob');
  assert.equal(r.data.user.name.includes('@'), false);

  // Expiry is enforced.
  const mockExp = mockResend();
  assert.equal((await startEmail(env, 'carol@example.com')).status, 200);
  sql.prepare('UPDATE account_email_codes SET expires_at=? WHERE email=?').run('2000-01-01T00:00:00.000Z', 'carol@example.com');
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'carol@example.com', code: mockExp.code } });
  assert.equal(r.status, 400);

  // Logout revokes only the presented account session and clears only ctamap_auth.
  r = await auth(env, '/api/auth/logout', {
    method: 'POST',
    headers: { ...cookieHeader(token), Cookie: `ctamap_auth=${token}; ctamap_session=${'l'.repeat(43)}; CF_Authorization=keep` },
  });
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { ok: true });
  const clear = r.headers.get('Set-Cookie');
  assert.match(clear, /^ctamap_auth=;/);
  assert.match(clear, /Max-Age=0/);
  assert.match(clear, /HttpOnly/);
  assert.match(clear, /Secure/);
  assert.match(clear, /SameSite=Lax/);
  assert.equal(clear.includes('ctamap_session'), false);
  assert.equal(clear.includes('CF_Authorization'), false);
  assert.notEqual(sql.prepare('SELECT revoked_at FROM account_sessions WHERE hash=?').get(sha256(token)).revoked_at, null);
  assert.equal((await auth(env, '/api/auth/session', { headers: cookieHeader(token) })).data.user, null);
  assert.equal((await sessionRoute(env, '/api/session', { headers: cookieHeader(token) })).data.authenticated, false);
  // Other sessions remain valid.
  assert.equal((await auth(env, '/api/auth/session', { headers: cookieHeader(token2) })).data.user.id, userRow.id);
  sql.close();
});

test('验证码尝试上限、限流、发送失败回滚、过期状态', async () => {
  // Attempt limit 5: after 4 wrong tries, fifth invalidates and returns 429.
  let sql = freshDb();
  let env = envFor(sql);
  let mock = mockResend();
  assert.equal((await startEmail(env, 'limit@example.com')).status, 200);
  const code = mock.code;
  const wrong = code === '000000' ? '111111' : '000000';
  for (let i = 0; i < 4; i += 1) {
    const r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'limit@example.com', code: wrong } });
    assert.equal(r.status, 400);
  }
  let r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'limit@example.com', code: wrong } });
  assert.equal(r.status, 429);
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'limit@example.com', code } });
  assert.equal(r.status, 400);
  assert.equal(sql.prepare('SELECT attempts FROM account_email_codes').get().attempts, 5);
  assert.notEqual(sql.prepare('SELECT consumed_at FROM account_email_codes').get().consumed_at, null);
  sql.close();

  // Start rate limit (5 per window per email).
  sql = freshDb();
  env = envFor(sql);
  mock = mockResend();
  for (let i = 0; i < 5; i += 1) {
    assert.equal((await startEmail(env, 'burst@example.com')).status, 200);
  }
  assert.equal(mock.calls.length, 5);
  r = await startEmail(env, 'burst@example.com');
  assert.equal(r.status, 429);
  assert.equal(mock.calls.length, 5);
  assert.equal(typeof r.data.error, 'string');
  // Different email still allowed.
  assert.equal((await startEmail(env, 'other@example.com')).status, 200);
  sql.close();

  // Resend failure invalidates the stored code and returns generic 502.
  sql = freshDb();
  env = envFor(sql);
  mock = mockResend({ fail: true });
  r = await startEmail(env, 'fail@example.com');
  assert.equal(r.status, 502);
  assert.equal(typeof r.data.error, 'string');
  assert.equal(r.text.includes('re_test_secret_key'), false);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes WHERE consumed_at IS NULL').get().n, 0);
  sql.close();
});

test('来源、方法、请求体校验：拒绝缺失/错误 Origin 与畸形 JSON', async () => {
  const sql = freshDb();
  const env = envFor(sql);
  const mock = mockResend();
  const path = '/api/auth/email/start';

  let r = await auth(env, path, { method: 'POST', origin: null, body: { email: 'a@example.com' } });
  assert.equal(r.status, 403);
  r = await auth(env, path, { method: 'POST', origin: 'https://evil.example', body: { email: 'a@example.com' } });
  assert.equal(r.status, 403);
  r = await auth(env, path, {
    method: 'POST',
    headers: { Origin: ORIGIN, 'Sec-Fetch-Site': 'cross-site', 'Content-Type': 'application/json' },
    body: { email: 'a@example.com' },
  });
  assert.equal(r.status, 403);
  r = await auth(env, path, {
    method: 'POST',
    headers: { Origin: ORIGIN, Referer: 'https://evil.example/page', 'Content-Type': 'application/json' },
    body: { email: 'a@example.com' },
  });
  assert.equal(r.status, 403);
  r = await auth(env, path, { method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: '{"email":"a@example.com"}' });
  assert.equal(r.status, 415);
  r = await auth(env, path, { method: 'POST', body: '{broken' });
  assert.equal(r.status, 400);
  r = await auth(env, path, { method: 'POST', body: '[]' });
  assert.equal(r.status, 400);
  r = await auth(env, path, { method: 'POST', body: '{"email":"a@example.com","email":"b@example.com"}' });
  assert.equal(r.status, 400);
  r = await auth(env, path, { method: 'POST', body: { email: 'a@example.com', extra: 1 } });
  assert.equal(r.status, 400);
  r = await auth(env, path, { method: 'POST', body: { email: 'x'.repeat(5000) + '@example.com' } });
  assert.equal(r.status, 413);
  for (const email of ['', 'not-an-email', 'a@b', 'a b@example.com', '@example.com', 'a@example.com\n', 42]) {
    r = await auth(env, path, { method: 'POST', body: { email } });
    assert.equal(r.status, 400, String(email));
  }
  assert.equal(mock.calls.length, 0);
  assert.equal((await auth(env, path)).status, 405);
  assert.equal((await auth(env, '/api/auth/email/verify')).status, 405);
  assert.equal((await auth(env, '/api/auth/logout')).status, 405);
  assert.equal((await auth(env, '/api/auth/github/callback?code=x&state=y', { method: 'POST' })).status, 405);
  assert.equal((await auth(env, '/api/auth/nope')).status, 404);
  assert.equal(await handleAuth(makeRequest('/api/session'), env), null);

  // Logout requires trusted Origin but is idempotent and never touches legacy cookies.
  r = await auth(env, '/api/auth/logout', { method: 'POST', origin: 'https://evil.example' });
  assert.equal(r.status, 403);
  r = await auth(env, '/api/auth/logout', {
    method: 'POST',
    headers: { Cookie: `ctamap_session=${'s'.repeat(43)}; CF_Authorization=keep` },
  });
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { ok: true });
  assert.match(r.headers.get('Set-Cookie'), /^ctamap_auth=;/);
  assert.equal(r.headers.get('Set-Cookie').includes('ctamap_session'), false);
  sql.close();
});

function mockGithub({ tokenStatus = 200, tokenBody = { access_token: 'gho_test_secret_token', token_type: 'bearer' }, profile = { id: 12345, login: 'octocat', name: 'The Octocat', email: 'octocat@example.com' }, profileStatus = 200, failToken = false, failUser = false, emails = [{ email: 'Octocat@Example.com', primary: true, verified: true, visibility: 'public' }, { email: 'unverified@example.com', primary: false, verified: false, visibility: 'private' }], emailsStatus = 200, emailsBody = undefined, failEmails = false } = {}) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const key = String(url);
    calls.push({ url: key, options });
    if (key === GITHUB_TOKEN_URL) {
      if (failToken) throw new Error('network');
      return new Response(JSON.stringify(tokenBody), { status: tokenStatus, headers: { 'Content-Type': 'application/json' } });
    }
    if (key === GITHUB_USER_URL) {
      if (failUser) throw new Error('network');
      return new Response(JSON.stringify(profile), { status: profileStatus, headers: { 'Content-Type': 'application/json' } });
    }
    if (key === GITHUB_EMAILS_URL) {
      if (failEmails) throw new Error('network');
      return new Response(JSON.stringify(emailsBody === undefined ? emails : emailsBody), {
        status: emailsStatus,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    throw new Error(`unexpected fetch ${key}`);
  };
  return calls;
}

async function githubStart(env, returnTo = '/edit/') {
  const r = await auth(env, `/api/auth/github?returnTo=${encodeURIComponent(returnTo)}`);
  assert.equal(r.status, 302, JSON.stringify(r.data));
  const location = r.headers.get('Location');
  const parsed = new URL(location);
  assert.equal(parsed.origin + parsed.pathname, 'https://github.com/login/oauth/authorize');
  const rawCookie = r.headers.get('Set-Cookie') || '';
  const oauthToken = /(?:^|,\s*)ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(rawCookie)?.[1] || null;
  return {
    ...r,
    location,
    params: parsed.searchParams,
    oauthToken,
    oauthCookie: { Cookie: `ctamap_oauth_state=${oauthToken}` },
  };
}

test('GitHub OAuth：PKCE/state 单次短效、回调换票、稳定 ID、不自动关联未核实身份', async () => {
  const sql = freshDb();
  const env = envFor(sql);
  const calls = mockGithub();

  let r = await auth(env, '/api/auth/github');
  assert.equal(r.status, 302);
  const oauthCookie = r.headers.get('Set-Cookie') || '';
  assert.match(oauthCookie, /^ctamap_oauth_state=[A-Za-z0-9_-]{43};/);
  assert.match(oauthCookie, /HttpOnly/);
  assert.match(oauthCookie, /Secure/);
  assert.match(oauthCookie, /SameSite=Lax/);
  assert.match(oauthCookie, /Max-Age=600/);
  const oauthBinding = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(oauthCookie)[1];
  let state = r.headers.get('Location') && new URL(r.headers.get('Location')).searchParams.get('state');
  assert.match(state, /^[A-Za-z0-9_-]{43}$/);
  const stateRow = sql.prepare('SELECT * FROM account_oauth_states').get();
  assert.equal(stateRow.state_hash, sha256(state));
  assert.equal(JSON.stringify(stateRow).includes(state), false);
  assert.equal(stateRow.binding_hash, sha256(oauthBinding));
  assert.equal(JSON.stringify(stateRow).includes(oauthBinding), false);
  assert.match(stateRow.code_verifier, /^[A-Za-z0-9_-]{43}$/);
  assert.equal(stateRow.return_to, '/');

  for (const bad of ['//evil.example/', 'https://evil.example/x', '/\\evil.example', 'javascript:alert(1)', '/bad\r\nX-Test: 1', '']) {
    r = await auth(env, `/api/auth/github?returnTo=${encodeURIComponent(bad)}`);
    assert.equal(r.status, 400, bad);
  }
  assert.equal((await auth(env, '/api/auth/github?returnTo=%2Fedit%2F&returnTo=%2Fother%2F')).status, 400);

  // Missing/wrong browser binding and expired state are rejected before provider calls.
  r = await auth(env, `/api/auth/github/callback?code=abc&state=${state}`);
  assert.equal(r.status, 400);
  r = await auth(env, `/api/auth/github/callback?code=abc&state=${state}`, { headers: { Cookie: `ctamap_oauth_state=${'w'.repeat(43)}` } });
  assert.equal(r.status, 400);
  const savedExpiry = stateRow.expires_at;
  sql.prepare('UPDATE account_oauth_states SET expires_at=? WHERE state_hash=?').run('2000-01-01T00:00:00.000Z', stateRow.state_hash);
  r = await auth(env, `/api/auth/github/callback?code=abc&state=${state}`, { headers: { Cookie: `ctamap_oauth_state=${oauthBinding}` } });
  assert.equal(r.status, 400);
  sql.prepare('UPDATE account_oauth_states SET expires_at=? WHERE state_hash=?').run(savedExpiry, stateRow.state_hash);
  assert.equal(calls.length, 0);

  // Start a fresh flow and complete it.
  calls.length = 0;
  const started = await githubStart(env, '/edit/?x=1');
  assert.equal(started.params.get('client_id'), 'github-client-id');
  assert.equal(started.params.get('redirect_uri'), `${ORIGIN}/api/auth/callback/github`);
  assert.equal(started.params.get('scope'), 'user:email');
  assert.equal(started.params.get('code_challenge_method'), 'S256');
  assert.match(started.params.get('code_challenge'), /^[A-Za-z0-9_-]{43}$/);
  state = started.params.get('state');
  assert.match(started.oauthToken, /^[A-Za-z0-9_-]{43}$/);
  const stored = sql.prepare('SELECT * FROM account_oauth_states WHERE state_hash=?').get(sha256(state));
  assert.equal(stored.binding_hash, sha256(started.oauthToken));
  const challenge = createHash('sha256').update(stored.code_verifier).digest('base64url');
  assert.equal(started.params.get('code_challenge'), challenge);

  // Wrong browser cookie cannot redeem the state; correct cookie still can.
  r = await auth(env, `/api/auth/github/callback?code=gh-code-1&state=${state}`);
  assert.equal(r.status, 400);
  r = await auth(env, `/api/auth/github/callback?code=gh-code-1&state=${state}`, { headers: { Cookie: `ctamap_oauth_state=${'w'.repeat(43)}` } });
  assert.equal(r.status, 400);
  assert.equal(calls.length, 0);

  r = await auth(env, `/api/auth/github/callback?code=gh-code-1&state=${state}`, { headers: started.oauthCookie });
  assert.equal(r.status, 302, JSON.stringify(r.data));
  assert.equal(r.headers.get('Location'), '/edit/?x=1');
  const token = tokenFromSetCookie({ headers: r.headers });
  assert.match(token, /^[A-Za-z0-9_-]{43}$/);
  const callbackCookies = r.headers.get('Set-Cookie') || '';
  assert.match(callbackCookies, /HttpOnly/);
  assert.match(callbackCookies, /Secure/);
  assert.match(callbackCookies, /SameSite=Lax/);
  assert.match(callbackCookies, /ctamap_oauth_state=;.*Max-Age=0/);
  assert.equal(r.text.includes('gho_test_secret_token'), false);

  assert.equal(calls.length, 3);
  const tokenCall = calls.find((c) => c.url === GITHUB_TOKEN_URL);
  const userCall = calls.find((c) => c.url === GITHUB_USER_URL);
  const emailsCall = calls.find((c) => c.url === GITHUB_EMAILS_URL);
  assert.equal(tokenCall.options.method, 'POST');
  assert.equal(tokenCall.options.redirect, 'error');
  const form = new URLSearchParams(tokenCall.options.body);
  assert.equal(form.get('client_id'), 'github-client-id');
  assert.equal(form.get('client_secret'), 'github-client-secret');
  assert.equal(form.get('code'), 'gh-code-1');
  assert.equal(form.get('redirect_uri'), `${ORIGIN}/api/auth/callback/github`);
  assert.equal(form.get('code_verifier'), stored.code_verifier);
  assert.equal(createHash('sha256').update(form.get('code_verifier')).digest('base64url'), started.params.get('code_challenge'));
  assert.equal(userCall.options.headers.Authorization, 'Bearer gho_test_secret_token');
  assert.equal(userCall.options.redirect, 'error');
  assert.equal(emailsCall.options.headers.Authorization, 'Bearer gho_test_secret_token');
  assert.equal(emailsCall.options.redirect, 'error');

  assert.notEqual(sql.prepare('SELECT used_at FROM account_oauth_states WHERE state_hash=?').get(sha256(state)).used_at, null);
  const ghUser = sql.prepare("SELECT * FROM account_users WHERE id LIKE 'github:%'").get();
  assert.match(ghUser.id, /^github:[0-9a-f]{64}$/);
  assert.equal(ghUser.id.includes('12345'), false);
  assert.equal(ghUser.id.includes('octocat'), false);
  assert.equal(ghUser.name, 'The Octocat');
  assert.equal(sql.prepare("SELECT count(*) AS n FROM account_identities WHERE provider='github' AND subject='12345'").get().n, 1);
  // Only the verified, normalized email is stored as the canonical email hash.
  const expectedEmailKey = `email:${sha256('email\x00octocat@example.com')}`;
  const identityKeyRows = sql.prepare('SELECT account_id,identity_key FROM review_identity_keys ORDER BY identity_key').all()
    .map((row) => ({ ...row }));
  assert.deepEqual(identityKeyRows, [{ account_id: ghUser.id, identity_key: expectedEmailKey }]);
  assert.equal(JSON.stringify(identityKeyRows).includes('Octocat@Example.com'), false);
  assert.equal(JSON.stringify(identityKeyRows).includes('unverified'), false);

  r = await auth(env, '/api/auth/session', { headers: cookieHeader(token) });
  assert.deepEqual(r.data.user, { id: ghUser.id, name: 'The Octocat' });
  assert.deepEqual(r.data.providers, { email: true, github: true });
  assert.deepEqual((await sessionRoute(env, '/api/session', { headers: cookieHeader(token) })).data, { authenticated: true, role: 'user' });

  // Replay of the same state/code fails and makes no extra provider requests.
  r = await auth(env, `/api/auth/github/callback?code=gh-code-1&state=${state}`, { headers: started.oauthCookie });
  assert.equal(r.status, 400);
  assert.equal(calls.length, 3);

  // Second login with same GitHub numeric id keeps the same user ID and keys.
  const second = await githubStart(env, '/');
  r = await auth(env, `/api/auth/github/callback?code=gh-code-2&state=${second.params.get('state')}`, { headers: second.oauthCookie });
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('Location'), '/');
  const token2 = tokenFromSetCookie({ headers: r.headers });
  r = await auth(env, '/api/auth/session', { headers: cookieHeader(token2) });
  assert.equal(r.data.user.id, ghUser.id);
  assert.equal(sql.prepare("SELECT count(*) AS n FROM account_users WHERE id LIKE 'github:%'").get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM review_identity_keys WHERE account_id=?').get(ghUser.id).n, 1);
  // Profile email is never used for linking, even if it matches an email account:
  // the key makes them the same human for review independence, but accounts stay separate.
  const emailLogin = await loginEmail(env, 'octocat@example.com');
  assert.match(emailLogin.data.user.id, /^email:/);
  assert.notEqual(emailLogin.data.user.id, ghUser.id);
  assert.equal(emailLogin.data.user.id, expectedEmailKey);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 2);
  const ghIdentities = sql.prepare("SELECT count(*) AS n FROM account_identities WHERE provider='github'").get().n;
  assert.equal(ghIdentities, 1);
  assert.equal(sql.prepare("SELECT count(*) AS n FROM account_identities WHERE provider='email' AND subject='octocat@example.com'").get().n, 1);

  sql.close();
});

function assertGithubFailureRedirect(r, reason, expectedReturnTo = '/', expectedOrigin = ORIGIN) {
  assert.equal(r.status, 302, JSON.stringify({ status: r.status, text: r.text, data: r.data }));
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.equal(r.text, '');
  const location = r.headers.get('Location');
  assert.equal(typeof location, 'string', 'expected /login/ Location');
  const parsed = new URL(location, expectedOrigin);
  assert.equal(parsed.origin, expectedOrigin);
  assert.equal(parsed.pathname, '/login/');
  assert.deepEqual([...parsed.searchParams.keys()].sort(), ['authError', 'returnTo']);
  assert.equal(parsed.searchParams.get('authError'), reason);
  assert.equal(parsed.searchParams.get('returnTo'), expectedReturnTo);
  assert.equal(location.includes('secret'), false);
  assert.equal(location.includes('gho_test_secret_token'), false);
  assert.equal(location.includes('github-client'), false);
  return parsed;
}

function mockGithubStep(step, fn) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const key = String(url);
    calls.push({ url: key, options });
    if (key === GITHUB_TOKEN_URL) {
      if (step === 'token') return await fn();
      return Response.json({ access_token: 'gho_test_secret_token', token_type: 'bearer' });
    }
    if (key === GITHUB_USER_URL) {
      if (step === 'user') return await fn();
      return Response.json({ id: 12345, login: 'octocat', name: 'The Octocat' });
    }
    if (key === GITHUB_EMAILS_URL) {
      if (step === 'emails') return await fn();
      return Response.json([{ email: 'octocat@example.com', primary: true, verified: true }]);
    }
    throw new Error(`unexpected fetch ${key}`);
  };
  return calls;
}

test('GitHub 错误路径：授权取消/换票失败/网络失败转站内登录反馈且不泄露秘密', async () => {
  let sql = freshDb();
  let env = envFor(sql);
  let calls = mockGithub();
  let started = await githubStart(env, '/');
  let r = await auth(env, `/api/auth/github/callback?error=access_denied&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assertGithubFailureRedirect(r, 'github_cancelled', '/');
  assert.equal(calls.length, 0);
  assert.notEqual(sql.prepare('SELECT used_at FROM account_oauth_states WHERE state_hash=?').get(sha256(started.params.get('state'))).used_at, null);
  // Replaying the consumed cancellation state fails closed as JSON, not a redirect.
  r = await auth(env, `/api/auth/github/callback?error=access_denied&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assert.equal(r.status, 400);
  assert.equal(r.headers.get('Location'), null);

  // Token exchange returns an error payload; returnTo stays safely normalized.
  calls = mockGithub({ tokenBody: { error: 'bad_verification_code', error_description: 'secret-detail' } });
  started = await githubStart(env, '/edit/?q=中文&next=%2Freview%2F');
  r = await auth(env, `/api/auth/github/callback?code=bad&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assertGithubFailureRedirect(r, 'github_unavailable', '/edit/?q=%E4%B8%AD%E6%96%87&next=%2Freview%2F');
  assert.equal(r.headers.get('Location').includes('secret-detail'), false);
  assert.equal(r.headers.get('Location').includes('github-client-secret'), false);
  assert.equal(r.headers.get('Set-Cookie'), null);

  // Network failure while fetching profile.
  calls = mockGithub({ failUser: true });
  started = await githubStart(env, '/');
  r = await auth(env, `/api/auth/github/callback?code=abc&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assertGithubFailureRedirect(r, 'github_unavailable', '/');
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.equal(r.headers.get('Location').includes('gho_test_secret_token'), false);

  // Malformed profile id fails closed in-site.
  calls = mockGithub({ profile: { login: 'noid' } });
  started = await githubStart(env, '/');
  r = await auth(env, `/api/auth/github/callback?code=abc&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assertGithubFailureRedirect(r, 'github_unavailable', '/');
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.equal(r.headers.get('Location').includes('github-client-secret'), false);

  // Verified-email endpoint failure or malformed payload fails closed in-site.
  calls = mockGithub({ failEmails: true });
  started = await githubStart(env, '/');
  r = await auth(env, `/api/auth/github/callback?code=abc&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assertGithubFailureRedirect(r, 'github_unavailable', '/');
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.equal(r.headers.get('Location').includes('gho_test_secret_token'), false);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 0);
  calls = mockGithub({ emailsBody: { not: 'an-array' } });
  started = await githubStart(env, '/');
  r = await auth(env, `/api/auth/github/callback?code=abc&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assertGithubFailureRedirect(r, 'github_unavailable', '/');
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 0);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_sessions').get().n, 0);

  // AUTH_ORIGIN takes precedence over PUBLIC_ORIGIN for the redirect URI.
  env = envFor(sql, { AUTH_ORIGIN: 'https://auth.example.test', PUBLIC_ORIGIN: 'https://public.example.test' });
  r = await auth(env, '/api/auth/github', { urlOrigin: 'https://auth.example.test' });
  assert.equal(r.status, 302);
  assert.equal(new URL(r.headers.get('Location')).searchParams.get('redirect_uri'), 'https://auth.example.test/api/auth/callback/github');
  sql.close();
});

test('GitHub 回调可恢复错误仅对已验证消费的 state/binding 转站内页，安全错误与旧 session 不变', async () => {
  // 1) Cancellation/unverified parameters never redirect and never consume state.
  const sql = freshDb();
  const env = envFor(sql);
  let started = await githubStart(env, '/');
  let state = started.params.get('state');
  let r = await auth(env, `/api/auth/callback/github?error=access_denied&state=${state}`);
  assert.equal(r.status, 400);
  assert.equal(r.headers.get('Location'), null);
  r = await auth(env, `/api/auth/callback/github?error=access_denied&state=${state}`, {
    headers: { Cookie: `ctamap_oauth_state=${'w'.repeat(43)}` },
  });
  assert.equal(r.status, 400);
  assert.equal(r.headers.get('Location'), null);
  r = await auth(env, `/api/auth/callback/github?error=access_denied&state=${state}`, {
    headers: started.oauthCookie, urlOrigin: 'https://www.shengshixian.com',
  });
  assert.equal(r.status, 403);
  assert.equal(r.headers.get('Location'), null);

  // Ambiguous parameter shapes are rejected as 400 without consuming state or
  // making any provider call: provider error needs 1 non-empty error, 1 state,
  // 0 code; normal success needs 0 error, 1 code, 1 state.
  let providerCalls = 0;
  globalThis.fetch = async () => {
    providerCalls += 1;
    throw new Error('ambiguous callback must not fetch');
  };
  const ambiguousPaths = [
    `/api/auth/callback/github?error=a&error=b&state=${state}`,
    `/api/auth/callback/github?error=access_denied&code=gh-code-1&state=${state}`,
    `/api/auth/callback/github?error=access_denied&code=a&code=b&state=${state}`,
    `/api/auth/callback/github?error=access_denied&code=&state=${state}`,
    `/api/auth/callback/github?error=access_denied&state=${state}&state=${state}`,
    `/api/auth/callback/github?error=&state=${state}`,
    `/api/auth/callback/github?error=%20%20&state=${state}`,
    '/api/auth/callback/github?error=access_denied',
    '/api/auth/callback/github?error=access_denied&state=short',
    `/api/auth/callback/github?code=gh-code-1&code=gh-code-2&state=${state}`,
    `/api/auth/callback/github?code=gh-code-1&state=${state}&state=${state}`,
    `/api/auth/callback/github?code=gh-code-1&error=&state=${state}`,
    '/api/auth/callback/github?code=gh-code-1',
    `/api/auth/callback/github?state=${state}`,
  ];
  for (const path of ambiguousPaths) {
    r = await auth(env, path, { headers: started.oauthCookie });
    assert.equal(r.status, 400, path);
    assert.equal(r.headers.get('Location'), null, path);
    assert.equal(typeof r.data?.error, 'string', path);
  }
  assert.equal(providerCalls, 0);
  assert.equal(sql.prepare('SELECT used_at FROM account_oauth_states WHERE state_hash=?').get(sha256(state)).used_at, null);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 0);

  // Verified cancellation consumes state and redirects in-site exactly once.
  r = await auth(env, `/api/auth/callback/github?error=access_denied&state=${state}`, { headers: started.oauthCookie });
  assertGithubFailureRedirect(r, 'github_cancelled', '/');
  assert.equal(providerCalls, 0);
  assert.notEqual(sql.prepare('SELECT used_at FROM account_oauth_states WHERE state_hash=?').get(sha256(state)).used_at, null);
  r = await auth(env, `/api/auth/callback/github?error=access_denied&state=${state}`, { headers: started.oauthCookie });
  assert.equal(r.status, 400);
  assert.equal(r.headers.get('Location'), null);
  sql.close();

  // 2) Timeout / upstream 429/502 / non-JSON / malformed payloads across token,
  //    user and emails all map to the same fixed in-site code and never re-exchange code.
  const sql2 = freshDb();
  const env2 = envFor(sql2);
  const capturedWarnings = [];
  const realWarn = console.warn;
  console.warn = (...args) => { capturedWarnings.push(args.map(String).join(' ')); };
  const failures = [
    ['token timeout', 'token', () => { throw new DOMException('timeout', 'TimeoutError'); }],
    ['token upstream 502', 'token', () => new Response('bad gateway', { status: 502 })],
    ['token upstream 429', 'token', () => Response.json({ message: 'rate limited' }, { status: 429 })],
    ['token non-JSON', 'token', () => new Response('<html>not json</html>', { status: 200, headers: { 'Content-Type': 'text/html' } })],
    ['token error payload', 'token', () => Response.json({ error: 'invalid_grant', error_description: 'provider-detail' })],
    ['token bad type', 'token', () => Response.json({ access_token: 'gho_test_secret_token', token_type: 'mac' })],
    ['user timeout', 'user', () => { throw new DOMException('timeout', 'TimeoutError'); }],
    ['user upstream 502', 'user', () => new Response('bad gateway', { status: 502 })],
    ['user non-JSON', 'user', () => new Response('oops', { status: 200 })],
    ['user 401', 'user', () => Response.json({ message: 'Bad credentials' }, { status: 401 })],
    ['emails timeout', 'emails', () => { throw new DOMException('timeout', 'TimeoutError'); }],
    ['emails upstream 502', 'emails', () => new Response('bad gateway', { status: 502 })],
    ['emails non-JSON', 'emails', () => new Response('oops', { status: 200 })],
    ['emails non-array', 'emails', () => Response.json({ not: 'an-array' })],
  ];
  for (const [index, [label, step, fn]] of failures.entries()) {
    const calls = mockGithubStep(step, fn);
    const flow = await githubStart(env2, '/edit/?q=中文');
    const callbackPath = `/api/auth/callback/github?code=gh-code-${index}&state=${flow.params.get('state')}`;
    const cbHeaders = { ...flow.oauthCookie, 'CF-Connecting-IP': `198.51.100.${index + 1}` };
    r = await auth(env2, callbackPath, { headers: cbHeaders });
    assertGithubFailureRedirect(r, 'github_unavailable', '/edit/?q=%E4%B8%AD%E6%96%87');
    assert.equal(r.headers.get('Location').includes('provider-detail'), false, label);
    assert.equal(r.headers.get('Location').includes('gho_test_secret_token'), false, label);
    assert.equal(r.headers.get('Location').includes('github-client-secret'), false, label);
    assert.notEqual(sql2.prepare('SELECT used_at FROM account_oauth_states WHERE state_hash=?').get(sha256(flow.params.get('state'))).used_at, null, label);
    assert.equal(sql2.prepare('SELECT count(*) AS n FROM account_users').get().n, 0, label);
    assert.equal(sql2.prepare('SELECT count(*) AS n FROM account_sessions').get().n, 0, label);
    const beforeReplay = calls.length;
    r = await auth(env2, callbackPath, { headers: cbHeaders });
    assert.equal(r.status, 400, label);
    assert.equal(r.headers.get('Location'), null, label);
    assert.equal(calls.length, beforeReplay, label);
  }
  console.warn = realWarn;
  assert.deepEqual(capturedWarnings.sort(), [
    'ctamap.auth.github_callback_fetch_failed stage=emails error=TimeoutError',
    'ctamap.auth.github_callback_fetch_failed stage=token error=TimeoutError',
    'ctamap.auth.github_callback_fetch_failed stage=user error=TimeoutError',
  ]);
  assert.equal(capturedWarnings.join('\n').includes('gho_test_secret_token'), false);
  sql2.close();

  // 3) A failed callback must not invalidate an existing valid session.
  const sql3 = freshDb();
  const env3 = envFor(sql3);
  mockGithub();
  const first = await githubStart(env3, '/');
  r = await auth(env3, `/api/auth/callback/github?code=gh-code-ok&state=${first.params.get('state')}`, { headers: first.oauthCookie });
  assert.equal(r.status, 302);
  const token = tokenFromSetCookie({ headers: r.headers });
  assert.match(token, /^[A-Za-z0-9_-]{43}$/);
  mockGithubStep('token', () => { throw new DOMException('timeout', 'TimeoutError'); });
  const second = await githubStart(env3, '/');
  r = await auth(env3, `/api/auth/callback/github?code=gh-code-fail&state=${second.params.get('state')}`, { headers: second.oauthCookie });
  assertGithubFailureRedirect(r, 'github_unavailable', '/');
  r = await auth(env3, '/api/auth/session', { headers: cookieHeader(token) });
  assert.equal(r.status, 200);
  assert.match(r.data.user.id, /^github:[0-9a-f]{64}$/);
  assert.deepEqual(r.data.providers, { email: true, github: true });
  assert.equal(sql3.prepare('SELECT count(*) AS n FROM account_users').get().n, 1);
  assert.equal(sql3.prepare('SELECT count(*) AS n FROM account_sessions').get().n, 1);
  sql3.close();

  // 4) Worker on the production canonical pair redirects in-site on failure,
  //    while a www callback remains a JSON 403 without a Location.
  const sql4 = freshDb();
  const env4 = envFor(sql4, {
    AUTH_ORIGIN: 'https://shengshixian.com',
    PUBLIC_ORIGIN: 'https://shengshixian.com',
  });
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';
  const workerCalls = mockGithubStep('token', () => { throw new DOMException('timeout', 'TimeoutError'); });
  let res = await worker.fetch(new Request(`${apex}/api/auth/github?returnTo=%2Fedit%2F`), env4, {});
  assert.equal(res.status, 302);
  const authorize = new URL(res.headers.get('Location'));
  const workerState = authorize.searchParams.get('state');
  const workerBinding = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(res.headers.get('Set-Cookie') || '')[1];
  // Ambiguous error+code through the Worker stays JSON 400 without consuming
  // state or touching the provider.
  res = await worker.fetch(new Request(`${apex}/api/auth/callback/github?error=access_denied&code=gh-code-ambiguous&state=${workerState}`, {
    headers: { Cookie: `ctamap_oauth_state=${workerBinding}` },
  }), env4, {});
  assert.equal(res.status, 400);
  assert.equal(res.headers.get('Location'), null);
  assert.equal((await res.json()).error, '授权参数无效');
  assert.equal(workerCalls.length, 0);
  assert.equal(sql4.prepare('SELECT used_at FROM account_oauth_states').get().used_at, null);
  res = await worker.fetch(new Request(`${apex}/api/auth/callback/github?code=gh-code-1&state=${workerState}`, {
    headers: { Cookie: `ctamap_oauth_state=${workerBinding}` },
  }), env4, {});
  const failureBody = await res.text();
  assert.equal(res.status, 302);
  const failure = assertGithubFailureRedirect({
    status: res.status,
    text: failureBody,
    data: null,
    headers: res.headers,
  }, 'github_unavailable', '/edit/', apex);
  assert.equal(failure.origin, apex);
  assert.match(res.headers.get('Cache-Control') || '', /no-store/i);
  assert.equal(res.headers.get('Referrer-Policy'), 'no-referrer');

  const secondWorker = await worker.fetch(new Request(`${apex}/api/auth/github?returnTo=%2F`), env4, {});
  assert.equal(secondWorker.status, 302);
  const secondState = new URL(secondWorker.headers.get('Location')).searchParams.get('state');
  const secondBinding = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(secondWorker.headers.get('Set-Cookie') || '')[1];
  res = await worker.fetch(new Request(`${www}/api/auth/callback/github?code=gh-code-2&state=${secondState}`, {
    headers: { Cookie: `ctamap_oauth_state=${secondBinding}` },
  }), env4, {});
  assert.equal(res.status, 403);
  assert.equal(res.headers.get('Location'), null);
  sql4.close();

  // 5) In-site login page owns the fixed error-code mapping (no provider text echoed).
  const loginView = readFileSync(new URL('../src/accounts/LoginView.vue', import.meta.url), 'utf8');
  assert.match(loginView, /github_cancelled:\s*'已取消 GitHub 授权/);
  assert.match(loginView, /github_unavailable:\s*'GitHub 登录暂时未能完成，请重试/);
});

test('GitHub 可信邮箱键阻止同人跨登录自审，独立审核与失败拒绝', async () => {
  const sql = freshDb();
  const env = envFor(sql);
  mockGithub();
  const started = await githubStart(env, '/');
  const callback = await auth(env, `/api/auth/github/callback?code=gh-code-1&state=${started.params.get('state')}`, { headers: started.oauthCookie });
  assert.equal(callback.status, 302);
  const ghId = sql.prepare("SELECT id FROM account_users WHERE id LIKE 'github:%'").get().id;
  const db = d1(sql);
  const sameActor = `email:${sha256('email\x00octocat@example.com')}`;
  const otherActor = `email:${sha256('email\x00other@example.com')}`;

  // GitHub owner with a verified email key vs the same person's Access/email id.
  assert.equal(await independentReviewer(db, ghId, sameActor), false);
  assert.equal(await independentReviewer(db, sameActor, ghId), false);
  // A genuinely different verified email remains independent.
  assert.equal(await independentReviewer(db, ghId, otherActor), true);
  // Same raw id is never independent.
  assert.equal(await independentReviewer(db, ghId, ghId), false);

  // A GitHub account without any trusted key can never be an independent party.
  const ghNoKeys = `github:${'c'.repeat(64)}`;
  assert.equal(await independentReviewer(db, ghNoKeys, otherActor), false);
  assert.equal(await independentReviewer(db, ghId, ghNoKeys), false);
  // Verified-email login that only returns unverified addresses records no key.
  mockGithub({ profile: { id: 22222, login: 'no-verified', name: 'No Verified' }, emails: [{ email: 'unverified@example.com', verified: false }] });
  const second = await githubStart(env, '/');
  const secondCallback = await auth(env, `/api/auth/github/callback?code=gh-code-2&state=${second.params.get('state')}`, { headers: second.oauthCookie });
  assert.equal(secondCallback.status, 302);
  const ghId2 = sql.prepare("SELECT id FROM account_users WHERE id LIKE 'github:%' AND id<>?").get(ghId).id;
  assert.equal(sql.prepare('SELECT count(*) AS n FROM review_identity_keys WHERE account_id=?').get(ghId2).n, 0);
  assert.equal(await independentReviewer(db, ghId2, otherActor), false);

  // Database or table failure fails closed.
  const broken = { prepare() { throw new Error('db down'); } };
  assert.equal(await independentReviewer(broken, sameActor, otherActor), false);
  sql.exec('DROP TABLE review_identity_keys');
  assert.equal(await independentReviewer(db, sameActor, otherActor), false);
  sql.close();
});

function workerRequest(path, { method = 'GET', headers = {}, body, origin = ORIGIN } = {}) {
  const h = new Headers(headers);
  if (method === 'POST') {
    if (!h.has('Origin')) h.set('Origin', origin);
    if (body !== undefined && !h.has('Content-Type')) h.set('Content-Type', 'application/json');
  }
  return new Request(`${ORIGIN}${path}`, {
    method,
    headers: h,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

test('与 Worker/Access/提案集成：账号仅 user、跨方式独立审核、旧会话兼容', async () => {
  const sql = new DatabaseSync(':memory:');
  const issuer = 'https://team-accounts.cloudflareaccess.com';
  const { publicKey, privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
  const jwk = { ...publicKey.export({ format: 'jwk' }), alg: 'RS256', use: 'sig', kid: 'key-1' };
  const jwt = (email, sub) => {
    const now = Math.floor(Date.now() / 1000);
    const encode = (value) => Buffer.from(JSON.stringify(value)).toString('base64url');
    const input = `${encode({ alg: 'RS256', kid: 'key-1', typ: 'JWT' })}.${encode({
      iss: issuer, aud: 'aud-main', email, sub, exp: now + 600, iat: now - 5,
    })}`;
    return `${input}.${sign('RSA-SHA256', Buffer.from(input), privateKey).toString('base64url')}`;
  };

  sql.exec(SCHEMA_SQL);
  sql.exec(ACCOUNTS_SQL);
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER);
    CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);`);
  sql.prepare('INSERT INTO users VALUES(?,?,0)').run('legacy-user', 'reviewer');
  const legacyToken = 'l'.repeat(43);
  sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(sha256(legacyToken), 'legacy-user', '2099-01-01T00:00:00.000Z');

  const feature = {
    type: 'Feature',
    properties: {
      featureId: 'a1', code: '110101', name: '原名称', level: 'county',
      provinceCode: '110000', provinceName: '北京市', year: 1950, kind: '市辖区',
    },
    geometry: null,
  };
  const nativeEntries = trustedNativeRootEntries({
    year: 1950, level: 'county', province: '110000', feature,
  });
  const nativeReads = [];
  const resendCalls = [];
  globalThis.fetch = async (url, options = {}) => {
    const key = String(url);
    if (key === `${issuer}/cdn-cgi/access/certs`) {
      return Response.json({ keys: [jwk] });
    }
    if (key === RESEND_URL) {
      const payload = JSON.parse(options.body);
      resendCalls.push(payload);
      return Response.json({ id: 'email-1' });
    }
    throw new Error(`unexpected fetch ${key}`);
  };

  const env = {
    DB: d1(sql),
    DATA: { async get(key) {
      nativeReads.push(key);
      const bytes = nativeEntries.get(key);
      if (bytes === undefined) return null;
      return {
        size: bytes.byteLength,
        async arrayBuffer() { return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength); },
        async text() { return new TextDecoder().decode(bytes); },
      };
    } },
    PUBLIC_ORIGIN: ORIGIN,
    AUTH_ORIGIN: ORIGIN,
    RESEND_API_KEY: 're_test_secret_key',
    AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>',
    GITHUB_CLIENT_ID: 'github-client-id',
    GITHUB_CLIENT_SECRET: 'github-client-secret',
    PROPOSALS_POSTING_MODE: 'authenticated',
    ACCESS_ISSUER: issuer,
    ACCESS_AUD: 'aud-main',
    ACCESS_REVIEWER_EMAILS: 'reviewer@example.com,reviewer2@example.com',
  };

  async function call(path, { method = 'GET', headers = {}, body } = {}) {
    const res = await worker.fetch(workerRequest(path, { method, headers, body }), env, {});
    const text = await res.text();
    let data = null;
    try { data = JSON.parse(text); } catch { /* html */ }
    return { status: res.status, data, text, headers: res.headers };
  }

  // Email login through the Worker; provider flags reflect real config.
  let r = await call('/api/auth/session');
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { user: null, providers: { email: true, github: true } });
  r = await call('/api/auth/email/start', { method: 'POST', body: { email: 'reviewer@example.com' } });
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { ok: true });
  assert.equal(resendCalls.length, 1);
  const code = /\b(\d{6})\b/.exec(resendCalls[0].text)[1];
  r = await call('/api/auth/email/verify', { method: 'POST', body: { email: 'reviewer@example.com', code } });
  assert.equal(r.status, 200);
  assert.deepEqual(Object.keys(r.data), ['user']);
  const reviewerEmail = r.data.user;
  const accountToken = /ctamap_auth=([A-Za-z0-9_-]{43})/.exec(r.headers.get('Set-Cookie'))[1];
  const accountCookie = { Cookie: `ctamap_auth=${accountToken}` };

  // Account gets role user even though the email is in ACCESS_REVIEWER_EMAILS.
  r = await call('/api/session', { headers: accountCookie });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });
  r = await call('/api/auth/session', { headers: accountCookie });
  assert.deepEqual(r.data.user, reviewerEmail);

  // Account can submit a proposal owned by its stable ID.
  const proposal = {
    year: 1950, level: 'county', province: '110000', featureId: 'a1',
    field: 'name', newValue: '新名称', reason: '依据', source: '来源',
  };
  r = await call('/api/proposals', { method: 'POST', headers: accountCookie, body: proposal });
  assert.equal(r.status, 201, JSON.stringify(r.data));
  assert.ok(nativeReads.includes('native-features/index.json'));
  assert.ok(nativeReads.includes('.native-features-manifest.json'));
  assert.ok(nativeReads.includes('native-features/shards/1950/county/110000.json'));
  assert.equal(nativeReads.some((key) => key.startsWith('packages/')), false);
  const id = r.data.proposal.id;
  assert.equal(sql.prepare('SELECT owner FROM web_proposals WHERE id=?').get(id).owner, reviewerEmail.id);

  // Account role user cannot access review queue or decide reviews.
  assert.equal((await call('/api/reviews?status=pending', { headers: accountCookie })).status, 403);
  assert.equal((await call('/api/reviews', {
    method: 'POST', headers: accountCookie, body: { id, decision: 'accept', reason: '自审' },
  })).status, 403);

  // Access reviewer with the same verified email shares the canonical ID, so
  // switching to Access cannot bypass independent review.
  const sameReviewerJwt = jwt('reviewer@example.com', 'sub-reviewer');
  r = await call('/api/reviews', {
    method: 'POST',
    headers: { 'Cf-Access-Jwt-Assertion': sameReviewerJwt },
    body: { id, decision: 'accept', reason: '越权' },
  });
  assert.equal(r.status, 403);
  assert.equal(r.data.error, '不能审阅自己的提案');
  assert.equal((await call('/api/session', { headers: { 'Cf-Access-Jwt-Assertion': sameReviewerJwt } })).data.role, 'reviewer');

  // A different Access reviewer still has independent review authority.
  const reviewer2Jwt = jwt('reviewer2@example.com', 'sub-reviewer-2');
  r = await call('/api/reviews', {
    method: 'POST',
    headers: { 'Cf-Access-Jwt-Assertion': reviewer2Jwt },
    body: { id, decision: 'accept', reason: '同意' },
  });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.equal(r.data.proposal.status, 'accepted');

  // Invalid Access JWT fails closed even when a valid account cookie is also sent.
  r = await call('/api/session', {
    headers: { 'Cf-Access-Jwt-Assertion': 'invalid.jwt.token', ...accountCookie },
  });
  assert.deepEqual(r.data, { authenticated: false, role: null });

  // Legacy cookie keeps authenticating and is not cleared by account logout,
  // but in public mode it must not carry reviewer/admin review authority.
  r = await call('/api/session', { headers: { Cookie: `ctamap_session=${legacyToken}` } });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });
  assert.equal((await call('/api/reviews?status=pending', {
    headers: { Cookie: `ctamap_session=${legacyToken}` },
  })).status, 403);
  r = await call('/api/auth/logout', { method: 'POST', headers: accountCookie });
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { ok: true });
  assert.equal(r.headers.get('Set-Cookie').includes('ctamap_session'), false);
  r = await call('/api/session', { headers: { Cookie: `ctamap_session=${legacyToken}` } });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });
  r = await call('/api/session', { headers: accountCookie });
  assert.deepEqual(r.data, { authenticated: false, role: null });

  // Access identity itself still authenticates users with an Access JWT.
  const aliceJwt = jwt('alice@example.com', 'sub-alice');
  r = await call('/api/session', { headers: { 'Cf-Access-Jwt-Assertion': aliceJwt } });
  assert.deepEqual(r.data, { authenticated: true, role: 'user' });
  r = await call('/api/auth/session', { headers: { 'Cf-Access-Jwt-Assertion': aliceJwt } });
  assert.equal(r.data.user.id, `email:${sha256('email\x00alice@example.com')}`);
  assert.equal(r.data.user.name, 'alice');
  assert.equal(r.data.user.name.includes('@'), false);
  // Direct handleAuth also resolves existing cloud identities.
  const direct = await handleAuth(makeRequest('/api/auth/session', {
    headers: { 'Cf-Access-Jwt-Assertion': aliceJwt },
  }), env);
  assert.equal((await direct.json()).user.id, `email:${sha256('email\x00alice@example.com')}`);

  sql.close();
});

test('GitHub OAuth 正式双宿主：www 规范化至裸域、新回调合同、旧别名与回跳保真', async () => {
  const sql = freshDb();
  const env = envFor(sql, {
    AUTH_ORIGIN: 'https://shengshixian.com',
    PUBLIC_ORIGIN: 'https://shengshixian.com',
  });
  const calls = mockGithub();
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';
  const returnTo = '/edit/?q=中文&next=%2Freview%2F';
  const expectedReturn = '/edit/?q=%E4%B8%AD%E6%96%87&next=%2Freview%2F';

  // Starting at www never creates state/PKCE or a cookie there: it bounces to
  // the apex with only the validated returnTo preserved.
  let r = await auth(env, `/api/auth/github?returnTo=${encodeURIComponent(returnTo)}&ignored=1`, { urlOrigin: www });
  assert.equal(r.status, 302);
  const bounce = new URL(r.headers.get('Location'));
  assert.equal(bounce.origin, apex);
  assert.equal(bounce.pathname, '/api/auth/github');
  assert.equal(bounce.searchParams.get('returnTo'), expectedReturn);
  assert.equal(bounce.searchParams.has('ignored'), false);
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_oauth_states').get().n, 0);
  assert.equal(calls.length, 0);

  // Invalid or duplicated returnTo on www fails closed with no redirect/state.
  for (const bad of ['//evil.example/x', 'https://evil.example/x', '/\\evil.example']) {
    r = await auth(env, `/api/auth/github?returnTo=${encodeURIComponent(bad)}`, { urlOrigin: www });
    assert.equal(r.status, 400, bad);
  }
  r = await auth(env, '/api/auth/github?returnTo=%2Fedit%2F&returnTo=%2Fother%2F', { urlOrigin: www });
  assert.equal(r.status, 400);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_oauth_states').get().n, 0);
  assert.equal(calls.length, 0);

  // Follow the normalized apex start: state/PKCE/host-only binding cookie are
  // created there and the exact new callback URI is generated.
  const started = await auth(env, `${bounce.pathname}${bounce.search}`, { urlOrigin: apex });
  assert.equal(started.status, 302);
  const authorize = new URL(started.headers.get('Location'));
  assert.equal(authorize.origin + authorize.pathname, 'https://github.com/login/oauth/authorize');
  assert.equal(authorize.searchParams.get('redirect_uri'), `${apex}/api/auth/callback/github`);
  assert.equal(authorize.searchParams.get('scope'), 'user:email');
  assert.equal(authorize.searchParams.get('code_challenge_method'), 'S256');
  assert.match(authorize.searchParams.get('code_challenge'), /^[A-Za-z0-9_-]{43}$/);
  const state = authorize.searchParams.get('state');
  assert.match(state, /^[A-Za-z0-9_-]{43}$/);
  const oauthCookieHeader = started.headers.get('Set-Cookie') || '';
  assert.match(oauthCookieHeader, /^ctamap_oauth_state=[A-Za-z0-9_-]{43};/);
  assert.match(oauthCookieHeader, /HttpOnly/);
  assert.match(oauthCookieHeader, /Secure/);
  assert.match(oauthCookieHeader, /SameSite=Lax/);
  assert.equal(/\bDomain=/i.test(oauthCookieHeader), false);
  const oauthBinding = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(oauthCookieHeader)[1];
  const oauthCookie = { Cookie: `ctamap_oauth_state=${oauthBinding}` };
  const stored = sql.prepare('SELECT * FROM account_oauth_states').get();
  assert.equal(stored.state_hash, sha256(state));
  assert.equal(stored.binding_hash, sha256(oauthBinding));
  assert.equal(stored.return_to, expectedReturn);
  assert.equal(JSON.stringify(stored).includes(state), false);
  assert.equal(JSON.stringify(stored).includes(oauthBinding), false);
  assert.equal(
    createHash('sha256').update(stored.code_verifier).digest('base64url'),
    authorize.searchParams.get('code_challenge'),
  );

  // The new callback consumes the same binding checks as the legacy alias.
  r = await auth(env, `/api/auth/callback/github?code=gh-code-1&state=${state}`, { urlOrigin: apex });
  assert.equal(r.status, 400);
  r = await auth(env, `/api/auth/callback/github?code=gh-code-1&state=${state}`, {
    headers: { Cookie: `ctamap_oauth_state=${'w'.repeat(43)}` }, urlOrigin: apex,
  });
  assert.equal(r.status, 400);
  // A callback on www is rejected, not silently accepted without its cookie.
  r = await auth(env, `/api/auth/callback/github?code=gh-code-1&state=${state}`, {
    headers: oauthCookie, urlOrigin: www,
  });
  assert.equal(r.status, 403);
  assert.equal(calls.length, 0);

  r = await auth(env, `/api/auth/callback/github?code=gh-code-1&state=${state}`, {
    headers: oauthCookie, urlOrigin: apex,
  });
  assert.equal(r.status, 302, JSON.stringify(r.data));
  assert.equal(r.headers.get('Location'), expectedReturn);
  assert.equal(r.headers.get('Location').includes('%25'), false);
  const callbackCookies = r.headers.get('Set-Cookie') || '';
  assert.match(callbackCookies, /ctamap_auth=[A-Za-z0-9_-]{43};/);
  assert.match(callbackCookies, /HttpOnly/);
  assert.match(callbackCookies, /Secure/);
  assert.match(callbackCookies, /SameSite=Lax/);
  assert.match(callbackCookies, /ctamap_oauth_state=;.*Max-Age=0/);
  assert.equal(/\bDomain=/i.test(callbackCookies), false);
  const sessionToken = tokenFromSetCookie({ headers: r.headers });
  assert.match(sessionToken, /^[A-Za-z0-9_-]{43}$/);

  // Authorization and redemption use the identical exact production URI.
  assert.equal(calls.length, 3);
  const tokenCall = calls.find((c) => c.url === GITHUB_TOKEN_URL);
  const tokenForm = new URLSearchParams(tokenCall.options.body);
  assert.equal(tokenForm.get('redirect_uri'), `${apex}/api/auth/callback/github`);
  assert.equal(tokenForm.get('code_verifier'), stored.code_verifier);
  assert.equal(tokenForm.get('code'), 'gh-code-1');

  // Only the verified normalized GitHub email is recorded; unverified is dropped.
  const ghUser = sql.prepare("SELECT * FROM account_users WHERE id LIKE 'github:%'").get();
  const expectedEmailKey = `email:${sha256('email\x00octocat@example.com')}`;
  const identityRows = sql.prepare('SELECT account_id,identity_key FROM review_identity_keys ORDER BY identity_key').all()
    .map((row) => ({ ...row }));
  assert.deepEqual(identityRows, [{ account_id: ghUser.id, identity_key: expectedEmailKey }]);
  assert.equal(JSON.stringify(identityRows).includes('unverified'), false);

  // Session resolves only with the host-only cookie and is not shared to www.
  r = await auth(env, '/api/auth/session', { headers: cookieHeader(sessionToken), urlOrigin: apex });
  assert.equal(r.status, 200);
  assert.equal(r.data.user.id, ghUser.id);

  // Replaying the new callback fails closed and makes no provider calls.
  r = await auth(env, `/api/auth/callback/github?code=gh-code-1&state=${state}`, {
    headers: oauthCookie, urlOrigin: apex,
  });
  assert.equal(r.status, 400);
  assert.equal(calls.length, 3);

  // Legacy alias still works at apex for an old in-flight link, but never
  // becomes the generated redirect_uri; www alias is rejected.
  const second = await auth(env, '/api/auth/github', { urlOrigin: apex });
  assert.equal(second.status, 302);
  const secondParams = new URL(second.headers.get('Location')).searchParams;
  assert.equal(secondParams.get('redirect_uri'), `${apex}/api/auth/callback/github`);
  const secondCookie = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(second.headers.get('Set-Cookie') || '')[1];
  r = await auth(env, `/api/auth/github/callback?code=gh-code-2&state=${secondParams.get('state')}`, {
    headers: { Cookie: `ctamap_oauth_state=${secondCookie}` }, urlOrigin: apex,
  });
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('Location'), '/');
  const aliasTokenCall = calls.filter((c) => c.url === GITHUB_TOKEN_URL)[1];
  assert.equal(new URLSearchParams(aliasTokenCall.options.body).get('redirect_uri'), `${apex}/api/auth/callback/github`);
  r = await auth(env, `/api/auth/github/callback?code=gh-code-3&state=${secondParams.get('state')}`, {
    headers: { Cookie: `ctamap_oauth_state=${secondCookie}` }, urlOrigin: www,
  });
  assert.equal(r.status, 403);

  // Raw Chinese and pre-encoded query values survive one serialization pass.
  const encodedQueryPath = '/edit/?q=%E4%B8%AD%E6%96%87&next=%2Freview%2F';
  const sql2 = freshDb();
  const env2 = envFor(sql2, { AUTH_ORIGIN: `${www}`, PUBLIC_ORIGIN: www });
  mockGithub();
  const encodedStart = await auth(env2, `/api/auth/github?returnTo=${encodeURIComponent(encodedQueryPath)}`, { urlOrigin: apex });
  assert.equal(encodedStart.status, 302);
  const encodedParams = new URL(encodedStart.headers.get('Location')).searchParams;
  assert.equal(encodedParams.get('redirect_uri'), `${apex}/api/auth/callback/github`);
  const encodedCookie = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(encodedStart.headers.get('Set-Cookie') || '')[1];
  r = await auth(env2, `/api/auth/callback/github?code=gh-code-4&state=${encodedParams.get('state')}`, {
    headers: { Cookie: `ctamap_oauth_state=${encodedCookie}` }, urlOrigin: apex,
  });
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('Location'), encodedQueryPath);
  assert.equal(r.headers.get('Location').includes('%25'), false);
  sql2.close();
  sql.close();
});

test('Worker 正常入口：www 登录规范到裸域、新回调路径完成换票', async () => {
  const sql = freshDb();
  const env = envFor(sql, {
    AUTH_ORIGIN: 'https://www.shengshixian.com',
    PUBLIC_ORIGIN: 'https://www.shengshixian.com',
  });
  const calls = mockGithub();
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';

  let res = await worker.fetch(new Request(`${www}/api/auth/github?returnTo=%2Fedit%2F%3Fq%3D%E4%B8%AD%E6%96%87`), env, {});
  assert.equal(res.status, 302);
  const bounce = new URL(res.headers.get('Location'));
  assert.equal(bounce.origin, apex);
  assert.equal(bounce.pathname, '/api/auth/github');
  assert.equal(bounce.searchParams.get('returnTo'), '/edit/?q=%E4%B8%AD%E6%96%87');
  assert.equal(res.headers.get('Set-Cookie'), null);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_oauth_states').get().n, 0);

  res = await worker.fetch(new Request(`${bounce.origin}${bounce.pathname}${bounce.search}`), env, {});
  assert.equal(res.status, 302);
  const authorize = new URL(res.headers.get('Location'));
  assert.equal(authorize.searchParams.get('redirect_uri'), `${apex}/api/auth/callback/github`);
  const state = authorize.searchParams.get('state');
  const binding = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(res.headers.get('Set-Cookie') || '')[1];
  const oauthCookie = { Cookie: `ctamap_oauth_state=${binding}` };

  res = await worker.fetch(new Request(`${apex}/api/auth/callback/github?code=gh-code-1&state=${state}`, { headers: oauthCookie }), env, {});
  assert.equal(res.status, 302, await res.clone().text());
  assert.equal(res.headers.get('Location'), '/edit/?q=%E4%B8%AD%E6%96%87');
  assert.equal(res.headers.get('Location').includes('%25'), false);
  const setCookie = res.headers.get('Set-Cookie') || '';
  assert.match(setCookie, /ctamap_auth=[A-Za-z0-9_-]{43};/);
  assert.equal(/\bDomain=/i.test(setCookie), false);
  const tokenCall = calls.find((c) => c.url === GITHUB_TOKEN_URL);
  assert.equal(new URLSearchParams(tokenCall.options.body).get('redirect_uri'), `${apex}/api/auth/callback/github`);
  assert.equal(new URLSearchParams(tokenCall.options.body).get('code_verifier'), sql.prepare('SELECT code_verifier FROM account_oauth_states').get().code_verifier);
  sql.close();
});

test('returnTo 边界：锚点原样保留、规范化 // 路径与不可信入口拒绝', async () => {
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';
  const fragment = '/atlas/?year=2024&featureId=f-1#tab';
  const sql = freshDb();
  const env = envFor(sql, { AUTH_ORIGIN: apex, PUBLIC_ORIGIN: apex });
  const firstCalls = mockGithub();

  // A legal in-site fragment survives www -> apex -> callback -> legacy alias.
  let r = await auth(env, `/api/auth/github?returnTo=${encodeURIComponent(fragment)}`, { urlOrigin: www });
  assert.equal(r.status, 302);
  const bounce = new URL(r.headers.get('Location'));
  assert.equal(bounce.origin, apex);
  assert.equal(bounce.searchParams.get('returnTo'), fragment);
  assert.equal(r.headers.get('Set-Cookie'), null);
  const started = await auth(env, `${bounce.pathname}${bounce.search}`, { urlOrigin: apex });
  assert.equal(started.status, 302);
  const authorize = new URL(started.headers.get('Location'));
  assert.equal(authorize.searchParams.get('redirect_uri'), `${apex}/api/auth/callback/github`);
  const binding = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(started.headers.get('Set-Cookie') || '')[1];
  assert.equal(sql.prepare('SELECT return_to FROM account_oauth_states').get().return_to, fragment);
  r = await auth(env, `/api/auth/callback/github?code=gh-code-1&state=${authorize.searchParams.get('state')}`, {
    headers: { Cookie: `ctamap_oauth_state=${binding}` }, urlOrigin: apex,
  });
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('Location'), fragment);
  assert.equal(r.headers.get('Location').includes('%23'), false);

  // Legacy alias preserves the same fragment as well.
  const legacyStart = await auth(env, `/api/auth/github?returnTo=${encodeURIComponent(fragment)}`, { urlOrigin: apex });
  assert.equal(legacyStart.status, 302);
  const legacyParams = new URL(legacyStart.headers.get('Location')).searchParams;
  const legacyBinding = /ctamap_oauth_state=([A-Za-z0-9_-]{43})/.exec(legacyStart.headers.get('Set-Cookie') || '')[1];
  r = await auth(env, `/api/auth/github/callback?code=gh-code-2&state=${legacyParams.get('state')}`, {
    headers: { Cookie: `ctamap_oauth_state=${legacyBinding}` }, urlOrigin: apex,
  });
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('Location'), fragment);
  assert.equal(new URLSearchParams(firstCalls.filter((c) => c.url === GITHUB_TOKEN_URL).at(-1).options.body).get('redirect_uri'), `${apex}/api/auth/callback/github`);
  sql.close();

  // Dot-segment normalization must not turn a validated path into '//evil'.
  const sql2 = freshDb();
  const env2 = envFor(sql2, { AUTH_ORIGIN: apex, PUBLIC_ORIGIN: apex });
  const secondCalls = mockGithub();
  for (const bad of ['/.//evil.example/x', '/a/..//evil.example/x', '/%2e//evil.example']) {
    r = await auth(env2, `/api/auth/github?returnTo=${encodeURIComponent(bad)}`, { urlOrigin: apex });
    assert.equal(r.status, 400, bad);
    assert.equal(r.headers.get('Location'), null, bad);
    assert.equal(r.headers.get('Set-Cookie'), null, bad);
  }
  // Any host outside the trusted pair is rejected before state/cookie/network.
  r = await auth(env2, '/api/auth/github?returnTo=%2F', { urlOrigin: 'https://evil.example' });
  assert.equal(r.status, 403);
  assert.equal(r.headers.get('Location'), null);
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.equal(sql2.prepare('SELECT count(*) AS n FROM account_oauth_states').get().n, 0);
  assert.equal(secondCalls.length, 0);
  sql2.close();
});

test('邮箱登录双宿主：www /login/ 在生产 apex+www 组合下规范到裸域，裸域提供登录壳', async () => {
  const sql = freshDb();
  const html = '<!doctype html><html><head></head><body><div id="app"></div></body></html>';
  const assets = {
    async fetch(request) {
      return new Response(request.method === 'HEAD' ? null : html, {
        status: 200,
        headers: { 'Content-Type': 'text/html; charset=utf-8' },
      });
    },
  };
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';
  const env = envFor(sql, { AUTH_ORIGIN: apex, PUBLIC_ORIGIN: www, ASSETS: assets });
  for (const path of ['/login/?returnTo=%2Fclues%2F', '/login?returnTo=%2Fclues%2F', '/login/index.html?returnTo=%2Fclues%2F']) {
    for (const method of ['GET', 'HEAD']) {
      const res = await worker.fetch(new Request(`${www}${path}`, { method }), env, {});
      assert.equal(res.status, 302, `${method} ${path}`);
      assert.equal(res.headers.get('Location'), `${apex}/login/?returnTo=%2Fclues%2F`, `${method} ${path}`);
      assert.equal(res.headers.get('Set-Cookie'), null, `${method} ${path}`);
    }
  }
  // External-looking returnTo values are preserved only as apex query data;
  // the browser is never redirected off-site (the login page sanitizes it).
  for (const value of ['https%3A%2F%2Fevil.example%2F', '%2F%2Fevil.example%2Fx', '%2Fclues%2F%3Fq%3D%E4%B8%AD%E6%96%87']) {
    const res = await worker.fetch(new Request(`${www}/login/?returnTo=${value}`, { method: 'GET' }), env, {});
    assert.equal(res.status, 302);
    const location = new URL(res.headers.get('Location'));
    assert.equal(location.origin, apex);
    assert.equal(location.pathname, '/login/');
    assert.equal(location.search, `?returnTo=${value}`);
    assert.equal(res.headers.get('Set-Cookie'), null);
  }
  const apexRes = await worker.fetch(new Request(`${apex}/login/?returnTo=%2Fclues%2F`, { method: 'GET' }), env, {});
  assert.equal(apexRes.status, 200);
  assert.equal(apexRes.headers.get('Location'), null);
  assert.equal(apexRes.headers.get('X-CTAmap-Site'), 'next');
  assert.equal(apexRes.headers.get('X-Robots-Tag'), 'noindex, nofollow');
  // Anonymous GET login shell is read-only: no cookies, accounts, or provider calls.
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 0);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_sessions').get().n, 0);
  sql.close();
});

test('邮箱登录双宿主：混淆 PUBLIC_ORIGIN/AUTH_ORIGIN 时保持实际可信 origin 与安全边界', async () => {
  const sql = freshDb();
  const html = '<!doctype html><html><head></head><body><div id="app"></div></body></html>';
  const assets = {
    async fetch(request) {
      return new Response(request.method === 'HEAD' ? null : html, {
        status: 200,
        headers: { 'Content-Type': 'text/html; charset=utf-8' },
      });
    },
  };
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';
  const page = (env, origin) => worker.fetch(new Request(`${origin}/login/?returnTo=%2Fclues%2F`, { method: 'GET' }), env, {});

  // Trusted auth origin is www (explicit AUTH_ORIGIN=www or fallback PUBLIC_ORIGIN=www):
  // do not bounce www to apex, because apex is not the trusted email POST origin.
  for (const env of [
    envFor(sql, { AUTH_ORIGIN: www, PUBLIC_ORIGIN: www, ASSETS: assets }),
    envFor(sql, { AUTH_ORIGIN: undefined, PUBLIC_ORIGIN: www, ASSETS: assets }),
    envFor(sql, { AUTH_ORIGIN: www, PUBLIC_ORIGIN: apex, ASSETS: assets }),
  ]) {
    const wwwRes = await page(env, www);
    assert.equal(wwwRes.status, 200);
    assert.equal(wwwRes.headers.get('Location'), null);
    assert.equal(wwwRes.headers.get('X-CTAmap-Site'), 'next');
    const apexRes = await page(env, apex);
    assert.equal(apexRes.status, 200);
    assert.equal(apexRes.headers.get('Location'), null);
  }

  // Trusted auth origin is apex with PUBLIC_ORIGIN=apex (or trailing slash normalization):
  // www login still moves to the trusted apex.
  for (const env of [
    envFor(sql, { AUTH_ORIGIN: undefined, PUBLIC_ORIGIN: apex, ASSETS: assets }),
    envFor(sql, { AUTH_ORIGIN: `${apex}/`, PUBLIC_ORIGIN: www, ASSETS: assets }),
  ]) {
    const wwwRes = await page(env, www);
    assert.equal(wwwRes.status, 302);
    assert.equal(wwwRes.headers.get('Location'), `${apex}/login/?returnTo=%2Fclues%2F`);
    assert.equal(wwwRes.headers.get('Set-Cookie'), null);
  }

  // Invalid auth origin never crashes or redirects off the requested host.
  const invalid = envFor(sql, { AUTH_ORIGIN: 'not-a-valid-origin', PUBLIC_ORIGIN: www, ASSETS: assets });
  const invalidRes = await page(invalid, www);
  assert.equal(invalidRes.status, 200);
  assert.equal(invalidRes.headers.get('Location'), null);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 0);
  sql.close();
});

test('邮箱登录完整正向：www按钮入口 -> 规范 apex 登录 -> 合成 OTP 首次/再次登录', async () => {
  const sql = freshDb();
  const html = '<!doctype html><html><head></head><body><div id="app"></div></body></html>';
  const assets = {
    async fetch(request) {
      return new Response(request.method === 'HEAD' ? null : html, {
        status: 200,
        headers: { 'Content-Type': 'text/html; charset=utf-8' },
      });
    },
  };
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';
  const env = tencentSesEnv(sql, { AUTH_ORIGIN: apex, PUBLIC_ORIGIN: www, ASSETS: assets });
  const mock = mockTencentSes();
  const counts = () => ({
    users: sql.prepare('SELECT count(*) AS n FROM account_users').get().n,
    identities: sql.prepare('SELECT count(*) AS n FROM account_identities').get().n,
    sessions: sql.prepare('SELECT count(*) AS n FROM account_sessions').get().n,
    codes: sql.prepare('SELECT count(*) AS n FROM account_email_codes').get().n,
  });
  const email = 'normal-user@example.com';
  const loginPath = '/login/?returnTo=%2Fclues%2F';

  // 1. Normal user clicks the site login button on www (relative /login/?returnTo=...).
  let res = await worker.fetch(new Request(`${www}${loginPath}`, { method: 'GET' }), env, {});
  assert.equal(res.status, 302);
  assert.equal(res.headers.get('Location'), `${apex}${loginPath}`);
  assert.equal(res.headers.get('Set-Cookie'), null);
  assert.deepEqual(counts(), { users: 0, identities: 0, sessions: 0, codes: 0 });
  assert.equal(mock.calls.length, 0);

  // 2. Browser follows to apex login shell; anonymous GET is read-only.
  res = await worker.fetch(new Request(`${apex}${loginPath}`, { method: 'GET' }), env, {});
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('Location'), null);
  assert.equal(res.headers.get('X-CTAmap-Site'), 'next');
  assert.equal(res.headers.get('Set-Cookie'), null);
  assert.deepEqual(counts(), { users: 0, identities: 0, sessions: 0, codes: 0 });

  // 3. Anonymous provider probe on apex.
  res = await worker.fetch(new Request(`${apex}/api/auth/session`, { method: 'GET' }), env, {});
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { user: null, providers: { email: true, github: false } });
  assert.equal(res.headers.get('Set-Cookie'), null);
  assert.deepEqual(counts(), { users: 0, identities: 0, sessions: 0, codes: 0 });
  assert.equal(mock.calls.length, 0);

  const post = (path, body) => worker.fetch(new Request(`${apex}${path}`, {
    method: 'POST',
    headers: {
      Origin: apex,
      Referer: `${apex}${loginPath}`,
      'Sec-Fetch-Site': 'same-origin',
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(body),
  }), env, {});

  // 4. First login: workspace start -> mock Tencent SES OTP -> verify.
  res = await post('/api/auth/email/start', { email });
  assert.equal(res.status, 200, await res.clone().text());
  assert.equal(mock.calls.length, 1);
  const firstCode = mock.code;
  assert.match(firstCode, /^\d{6}$/);
  assert.equal(res.headers.get('Set-Cookie'), null);
  assert.equal((await res.text()).includes(firstCode), false);
  assert.deepEqual(counts(), { users: 0, identities: 0, sessions: 0, codes: 1 });

  res = await post('/api/auth/email/verify', { email, code: firstCode });
  assert.equal(res.status, 200, await res.clone().text());
  const firstBody = await res.json();
  assert.equal(firstBody.user.id, `email:${sha256(`email\x00${email}`)}`);
  assert.equal(firstBody.user.name, 'normal-user');
  const firstCookie = res.headers.get('Set-Cookie') || '';
  assert.match(firstCookie, /^ctamap_auth=[A-Za-z0-9_-]{43};/);
  assert.match(firstCookie, /HttpOnly/);
  assert.match(firstCookie, /Secure/);
  assert.match(firstCookie, /SameSite=Lax/);
  assert.match(firstCookie, /Path=\//);
  assert.equal(/\bDomain=/i.test(firstCookie), false);
  const firstToken = tokenFromSetCookie({ headers: res.headers });
  assert.match(firstToken, /^[A-Za-z0-9_-]{43}$/);
  assert.deepEqual(counts(), { users: 1, identities: 1, sessions: 1, codes: 1 });

  // 5. Session read on apex resolves the new account; no cookie is shared to www.
  res = await worker.fetch(new Request(`${apex}/api/auth/session`, {
    method: 'GET', headers: { Cookie: `ctamap_auth=${firstToken}` },
  }), env, {});
  assert.equal(res.status, 200);
  assert.equal((await res.json()).user.id, firstBody.user.id);
  assert.equal(/\bDomain=/i.test(firstCookie), false);

  // 6. Second login (same normal user, next OTP) keeps canonical account and
  // creates a second host-only session without creating another user/identity.
  res = await post('/api/auth/email/start', { email });
  assert.equal(res.status, 200, await res.clone().text());
  assert.equal(mock.calls.length, 2);
  const secondCode = mock.code;
  assert.match(secondCode, /^\d{6}$/);
  assert.notEqual(secondCode, firstCode);
  res = await post('/api/auth/email/verify', { email, code: secondCode });
  assert.equal(res.status, 200, await res.clone().text());
  const secondBody = await res.json();
  assert.equal(secondBody.user.id, firstBody.user.id);
  assert.equal(secondBody.user.name, firstBody.user.name);
  const secondCookie = res.headers.get('Set-Cookie') || '';
  assert.match(secondCookie, /^ctamap_auth=[A-Za-z0-9_-]{43};/);
  assert.match(secondCookie, /HttpOnly/);
  assert.match(secondCookie, /Secure/);
  assert.match(secondCookie, /SameSite=Lax/);
  assert.match(secondCookie, /Path=\//);
  assert.equal(/\bDomain=/i.test(secondCookie), false);
  const secondToken = tokenFromSetCookie({ headers: res.headers });
  assert.notEqual(secondToken, firstToken);
  assert.deepEqual(counts(), { users: 1, identities: 1, sessions: 2, codes: 2 });
  // Old code is single-use and cannot mint another cookie.
  res = await post('/api/auth/email/verify', { email, code: firstCode });
  assert.equal(res.status, 400);
  assert.equal(res.headers.get('Set-Cookie'), null);
  sql.close();
});

test('Cloudflare Email Sending REST 显式切换：假邮件收件箱验证登录、TTL、单次消费与过期', async () => {
  const sql = freshDb();
  const inbox = mockCloudflareRest();
  const env = cloudflareEnv(sql);

  let r = await auth(env, '/api/auth/session');
  assert.equal(r.status, 200);
  assert.deepEqual(r.data, { user: null, providers: { email: true, github: false } });

  r = await startEmail(env, '  Alice@Example.com ');
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.deepEqual(r.data, { ok: true });
  assert.equal(inbox.calls.length, 1);
  const call = inbox.calls[0];
  const payload = call.payload;
  assert.equal(call.url, CLOUDFLARE_SEND_URL);
  assert.equal(call.options.method, 'POST');
  assert.equal(call.options.headers.Authorization, `Bearer ${CLOUDFLARE_EMAIL_API_TOKEN}`);
  assert.equal(call.options.headers['Content-Type'], 'application/json');
  assert.equal(call.options.redirect, 'error');
  assert.equal(payload.from, 'CTAmap <noreply@example.test>');
  assert.equal(payload.to, 'alice@example.com');
  assert.equal(payload.subject, 'CTAmap 登录验证码');
  const code = inbox.code;
  assert.match(code, /^\d{6}$/);
  assert.match(payload.text, new RegExp(code));
  assert.match(payload.html, new RegExp(code));
  assert.equal(r.text.includes(code), false);
  assert.equal(r.text.includes(CLOUDFLARE_EMAIL_API_TOKEN), false);

  const row = sql.prepare('SELECT * FROM account_email_codes').get();
  assert.equal(row.email, 'alice@example.com');
  assert.equal(row.code_hash, sha256(`code\x00alice@example.com\x00${code}`));
  assert.equal(JSON.stringify(row).includes(code), false);
  assert.equal(row.attempts, 0);
  assert.equal(row.consumed_at, null);
  assert.equal(row.provider_message_id, 'cf-email-1');
  assert.equal(Number.isNaN(Date.parse(row.sent_at)), false);
  assert.equal(new Date(row.expires_at).getTime() - new Date(row.created_at).getTime(), 10 * 60 * 1000);

  // Anonymous probe remains null; no identity is derived from the email row.
  r = await auth(env, '/api/auth/session');
  assert.equal(r.data.user, null);

  const wrong = code === '000000' ? '111111' : '000000';
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code: wrong } });
  assert.equal(r.status, 400);
  assert.equal(sql.prepare('SELECT attempts FROM account_email_codes').get().attempts, 1);

  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'ALICE@example.com', code } });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.match(r.data.user.id, /^email:[0-9a-f]{64}$/);
  assert.equal(r.data.user.name, 'alice');
  const token = tokenFromSetCookie({ headers: r.headers });
  assert.match(token, /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(sql.prepare('SELECT consumed_at FROM account_email_codes').get().consumed_at, null);

  r = await auth(env, '/api/auth/session', { headers: cookieHeader(token) });
  assert.equal(r.data.user.id, sql.prepare('SELECT id FROM account_users').get().id);
  assert.deepEqual(r.data.providers, { email: true, github: false });
  assert.deepEqual((await sessionRoute(env, '/api/session', { headers: cookieHeader(token) })).data, { authenticated: true, role: 'user' });

  // Consumed code is single-use.
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code } });
  assert.equal(r.status, 400);

  // Expired code is rejected and consumed; no session cookie is issued.
  assert.equal((await startEmail(env, 'expired@example.com')).status, 200);
  assert.equal(inbox.calls.length, 2);
  const expiredCode = inbox.code;
  sql.prepare('UPDATE account_email_codes SET expires_at=? WHERE email=?').run('2000-01-01T00:00:00.000Z', 'expired@example.com');
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'expired@example.com', code: expiredCode } });
  assert.equal(r.status, 400);
  assert.equal(r.headers.get('Set-Cookie'), null);
  assert.notEqual(sql.prepare("SELECT consumed_at FROM account_email_codes WHERE email='expired@example.com'").get().consumed_at, null);

  sql.close();
});

test('Cloudflare REST 配置门禁：未显式切换或未完整配置不标可用，不回落 Resend', async () => {
  let fetchCalls = 0;
  const failingFetch = async () => { fetchCalls += 1; throw new Error('unexpected fetch'); };

  // Cloudflare env vars present but AUTH_EMAIL_PROVIDER unset keep legacy Resend
  // semantics: without RESEND_API_KEY email stays disabled and no request is made.
  let sql = freshDb();
  let env = {
    DB: d1(sql),
    AUTH_ORIGIN: ORIGIN,
    AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>',
    CLOUDFLARE_EMAIL_ACCOUNT_ID: CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_EMAIL_API_TOKEN: CLOUDFLARE_EMAIL_API_TOKEN,
  };
  globalThis.fetch = failingFetch;
  let r = await auth(env, '/api/auth/session');
  assert.deepEqual(r.data, { user: null, providers: { email: false, github: false } });
  assert.equal((await startEmail(env, 'gate@example.com')).status, 503);
  assert.equal(fetchCalls, 0);
  sql.close();

  // Explicit cloudflare without Cloudflare creds fails closed even if Resend env is set.
  sql = freshDb();
  const resend = mockResend();
  env = envFor(sql, { AUTH_EMAIL_PROVIDER: 'cloudflare' });
  r = await auth(env, '/api/auth/session');
  assert.deepEqual(r.data.providers, { email: false, github: true });
  assert.equal((await startEmail(env, 'gate2@example.com')).status, 503);
  assert.equal(resend.calls.length, 0);
  sql.close();

  fetchCalls = 0;
  globalThis.fetch = failingFetch;
  const cases = [
    { omit: 'AUTH_EMAIL_FROM' },
    { omit: 'AUTH_ORIGIN' },
    { omit: 'DB' },
    { omit: 'CLOUDFLARE_EMAIL_ACCOUNT_ID' },
    { omit: 'CLOUDFLARE_EMAIL_API_TOKEN' },
    { extra: { CLOUDFLARE_EMAIL_ACCOUNT_ID: '../evil' } },
    { extra: { CLOUDFLARE_EMAIL_ACCOUNT_ID: 'abc/def' } },
    { extra: { CLOUDFLARE_EMAIL_API_TOKEN: 'token\ninjected' } },
    { extra: { CLOUDFLARE_EMAIL_API_TOKEN: 123 } },
  ];
  for (const item of cases) {
    sql = freshDb();
    const base = cloudflareEnv(sql, item.extra || {});
    if (item.omit) delete base[item.omit];
    r = await auth(base, '/api/auth/session');
    assert.deepEqual(r.data.providers, { email: false, github: false });
    assert.equal((await startEmail(base, 'gate3@example.com')).status, 503);
    sql.close();
  }
  assert.equal(fetchCalls, 0);

  // Unknown provider values also fail closed.
  sql = freshDb();
  env = cloudflareEnv(sql, { AUTH_EMAIL_PROVIDER: 'sendgrid' });
  assert.deepEqual((await auth(env, '/api/auth/session')).data.providers, { email: false, github: false });
  assert.equal((await startEmail(env, 'gate4@example.com')).status, 503);
  assert.equal(fetchCalls, 0);
  sql.close();
});

test('Cloudflare REST 发送异常：清理未消费验证码、通用 502 且不泄露细节', async () => {
  let sql = freshDb();
  let mock = mockCloudflareRest({ fail: true });
  let env = cloudflareEnv(sql);
  let r = await startEmail(env, 'fail@example.com');
  assert.equal(r.status, 502);
  assert.equal(r.data.error, '验证码发送失败，请稍后再试');
  assert.equal(r.text.includes('secret-detail'), false);
  assert.equal(r.text.includes(CLOUDFLARE_EMAIL_API_TOKEN), false);
  assert.equal(r.text.includes(mock.code), false);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes WHERE consumed_at IS NULL').get().n, 0);
  assert.equal(mock.calls.length, 1);
  sql.close();

  // HTTP 200 with Cloudflare API success:false is still a failure + cleanup.
  sql = freshDb();
  mock = mockCloudflareRest({ successFalse: true });
  env = cloudflareEnv(sql);
  r = await startEmail(env, 'false@example.com');
  assert.equal(r.status, 502);
  assert.equal(r.data.error, '验证码发送失败，请稍后再试');
  assert.equal(r.text.includes('secret-detail'), false);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes WHERE consumed_at IS NULL').get().n, 0);
  sql.close();

  // Network error maps to the same generic 502 and rolls back the code.
  sql = freshDb();
  mock = mockCloudflareRest({ networkError: true });
  env = cloudflareEnv(sql);
  r = await startEmail(env, 'net@example.com');
  assert.equal(r.status, 502);
  assert.equal(r.data.error, '验证码发送失败，请稍后再试');
  assert.equal(r.text.includes('secret-detail'), false);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes WHERE consumed_at IS NULL').get().n, 0);
  sql.close();
});

test('Cloudflare REST 2xx 必须为 JSON 且 success === true：空体/非 JSON/缺严格布尔均失败并清理，success:true 正例成功', async () => {
  const failureCases = [
    { name: 'empty-body', opts: { emptyBody: true } },
    { name: 'non-json', opts: { nonJsonBody: true } },
    { name: 'missing-success', opts: { missingSuccess: true } },
    { name: 'string-success', opts: { stringSuccess: true } },
  ];
  for (const item of failureCases) {
    const sql = freshDb();
    const mock = mockCloudflareRest(item.opts);
    const env = cloudflareEnv(sql);
    const r = await startEmail(env, `${item.name}@example.com`);
    assert.equal(r.status, 502, item.name);
    assert.equal(r.data.error, '验证码发送失败，请稍后再试', item.name);
    assert.equal(r.text.includes('secret-detail'), false, item.name);
    assert.equal(r.text.includes(CLOUDFLARE_EMAIL_API_TOKEN), false, item.name);
    assert.equal(r.text.includes(mock.code), false, item.name);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes WHERE consumed_at IS NULL').get().n, 0, item.name);
    const failedRow = sql.prepare('SELECT consumed_at,provider_message_id,sent_at FROM account_email_codes').get();
    assert.notEqual(failedRow.consumed_at, null, item.name);
    assert.equal(failedRow.provider_message_id, null, item.name);
    assert.equal(failedRow.sent_at, null, item.name);
    assert.equal(mock.calls.length, 1, item.name);
    sql.close();
  }

  // Qualified 2xx + JSON success === true is the only positive path.
  const sql = freshDb();
  const inbox = mockCloudflareRest();
  const env = cloudflareEnv(sql);
  const r = await startEmail(env, 'strict-true@example.com');
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.deepEqual(r.data, { ok: true });
  assert.equal(inbox.calls.length, 1);
  const code = inbox.code;
  assert.match(code, /^\d{6}$/);
  const row = sql.prepare('SELECT * FROM account_email_codes').get();
  assert.equal(row.consumed_at, null);
  assert.equal(row.attempts, 0);
  assert.equal(row.provider_message_id, 'cf-email-1');
  assert.equal(Number.isNaN(Date.parse(row.sent_at)), false);
  assert.equal(r.text.includes(code), false);
  assert.equal(r.text.includes('cf-email-1'), false);
  const verified = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'strict-true@example.com', code } });
  assert.equal(verified.status, 200, JSON.stringify(verified.data));
  assert.equal(verified.data.user.name, 'strict-true');
  sql.close();
});

test('Resend 默认兼容：未设 AUTH_EMAIL_PROVIDER 走 Resend；显式 cloudflare 不二次发送', async () => {
  let sql = freshDb();
  const resend = mockResend();
  let env = envFor(sql, {
    CLOUDFLARE_EMAIL_ACCOUNT_ID: CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_EMAIL_API_TOKEN: CLOUDFLARE_EMAIL_API_TOKEN,
  });
  let r = await startEmail(env, 'compat@example.com');
  assert.equal(r.status, 200);
  assert.equal(resend.calls.length, 1);
  assert.equal(resend.calls[0].url, RESEND_URL);
  assert.equal(resend.calls[0].payload.from, 'CTAmap <noreply@example.test>');
  assert.deepEqual(resend.calls[0].payload.to, ['compat@example.com']);
  assert.equal(resend.calls[0].options.headers.Authorization, 'Bearer re_test_secret_key');
  const code = resend.code;
  assert.match(code, /^\d{6}$/);
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'compat@example.com', code } });
  assert.equal(r.status, 200);
  sql.close();

  // Explicit cloudflare uses only the REST API even with RESEND_API_KEY present.
  sql = freshDb();
  const cf = mockCloudflareRest();
  env = envFor(sql, {
    AUTH_EMAIL_PROVIDER: 'cloudflare',
    CLOUDFLARE_EMAIL_ACCOUNT_ID: CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_EMAIL_API_TOKEN: CLOUDFLARE_EMAIL_API_TOKEN,
  });
  r = await startEmail(env, 'switch@example.com');
  assert.equal(r.status, 200);
  assert.equal(cf.calls.length, 1);
  assert.equal(cf.calls[0].url, CLOUDFLARE_SEND_URL);
  assert.equal(cf.calls[0].options.headers.Authorization, `Bearer ${CLOUDFLARE_EMAIL_API_TOKEN}`);
  sql.close();
});

test('Cloudflare email 配置下 GitHub 回归：回调合同、换票、独立身份与 provider flags 不变', async () => {
  const sql = freshDb();
  const env = cloudflareEnv(sql, {
    GITHUB_CLIENT_ID: 'github-client-id',
    GITHUB_CLIENT_SECRET: 'github-client-secret',
  });
  const ghCalls = mockGithub();
  const ghFetch = globalThis.fetch;
  const inbox = [];
  globalThis.fetch = async (url, options = {}) => {
    if (String(url) === CLOUDFLARE_SEND_URL) {
      const payload = JSON.parse(options.body);
      inbox.push({ url: String(url), options, payload });
      return Response.json({
        success: true,
        errors: [],
        messages: [],
        result: {
          message_id: `cf-email-${inbox.length}`,
          delivered: [payload.to],
          permanent_bounces: [],
          queued: [],
          suppressed_recipients: [],
        },
      });
    }
    return ghFetch(url, options);
  };

  let r = await auth(env, '/api/auth/session');
  assert.deepEqual(r.data, { user: null, providers: { email: true, github: true } });

  const started = await githubStart(env, '/edit/');
  assert.equal(started.params.get('redirect_uri'), `${ORIGIN}/api/auth/callback/github`);
  r = await auth(env, `/api/auth/callback/github?code=gh-code-cf&state=${started.params.get('state')}`, {
    headers: started.oauthCookie,
  });
  assert.equal(r.status, 302, JSON.stringify(r.data));
  assert.equal(r.headers.get('Location'), '/edit/');
  const ghToken = tokenFromSetCookie({ headers: r.headers });
  assert.match(ghToken, /^[A-Za-z0-9_-]{43}$/);
  r = await auth(env, '/api/auth/session', { headers: cookieHeader(ghToken) });
  assert.match(r.data.user.id, /^github:[0-9a-f]{64}$/);
  assert.deepEqual(r.data.providers, { email: true, github: true });
  assert.equal(ghCalls.length, 3);
  const tokenCall = ghCalls.find((c) => c.url === GITHUB_TOKEN_URL);
  assert.equal(new URLSearchParams(tokenCall.options.body).get('redirect_uri'), `${ORIGIN}/api/auth/callback/github`);

  // Replay of the same state fails closed and makes no extra provider call.
  r = await auth(env, `/api/auth/callback/github?code=gh-code-cf&state=${started.params.get('state')}`, {
    headers: started.oauthCookie,
  });
  assert.equal(r.status, 400);
  assert.equal(ghCalls.length, 3);

  // Email-code login through the REST adapter works in the same env and stays
  // a separate provider-scoped identity (no auto-linking to GitHub).
  assert.equal((await startEmail(env, 'octocat@example.com')).status, 200);
  assert.equal(inbox.length, 1);
  assert.equal(inbox[0].url, CLOUDFLARE_SEND_URL);
  const emailCode = /\b(\d{6})\b/.exec(inbox[0].payload.text)[1];
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'octocat@example.com', code: emailCode } });
  assert.equal(r.status, 200);
  assert.match(r.data.user.id, /^email:/);
  assert.notEqual(r.data.user.id, sql.prepare("SELECT id FROM account_users WHERE id LIKE 'github:%'").get().id);
  assert.equal(ghCalls.length, 3);
  sql.close();
});

test('Tencent SES 配置门禁：缺 SecretKey/模板/区/发信人不标可用，冷配置不回落且 GitHub 保持可用', async () => {
  let fetchCalls = 0;
  globalThis.fetch = async () => { fetchCalls += 1; throw new Error('unexpected fetch'); };
  const githubExtra = {
    GITHUB_CLIENT_ID: 'github-client-id',
    GITHUB_CLIENT_SECRET: 'github-client-secret',
  };
  const disabledCases = [
    { name: 'missing-secret-key', omit: 'TENCENT_SES_SECRET_KEY' },
    { name: 'missing-secret-id', omit: 'TENCENT_SES_SECRET_ID' },
    { name: 'missing-otp-template', omit: 'TENCENT_SES_OTP_TEMPLATE_ID' },
    { name: 'missing-region', omit: 'TENCENT_SES_REGION' },
    { name: 'missing-sender', omit: 'AUTH_EMAIL_FROM' },
    { name: 'selector-unset-no-auto-enable', omit: 'AUTH_EMAIL_PROVIDER' },
    { name: 'unknown-provider', extra: { AUTH_EMAIL_PROVIDER: 'unknown-provider' } },
    { name: 'cloudflare-selector-no-fallback', extra: { AUTH_EMAIL_PROVIDER: 'cloudflare', RESEND_API_KEY: 're_test_secret_key' } },
    { name: 'region-not-allowed', extra: { TENCENT_SES_REGION: 'ap-shanghai' } },
    { name: 'template-not-positive-decimal', extra: { TENCENT_SES_OTP_TEMPLATE_ID: '0' } },
    { name: 'template-not-decimal', extra: { TENCENT_SES_OTP_TEMPLATE_ID: '12abc' } },
    { name: 'secret-key-newline', extra: { TENCENT_SES_SECRET_KEY: 'key\ninjected' } },
    { name: 'secret-key-non-string', extra: { TENCENT_SES_SECRET_KEY: 123 } },
    { name: 'allowlist-malformed', extra: { TENCENT_SES_ALLOWED_RECIPIENTS: 'not-an-email' } },
  ];
  for (const item of disabledCases) {
    const sql = freshDb();
    const env = tencentSesEnv(sql, { ...githubExtra, ...(item.extra || {}) });
    if (item.omit) delete env[item.omit];
    let r = await auth(env, '/api/auth/session');
    assert.equal(r.status, 200, item.name);
    assert.equal(r.data.user, null, item.name);
    assert.deepEqual(r.data.providers, { email: false, github: true }, item.name);
    assert.equal(r.text.includes(TENCENT_SES_SECRET_KEY), false, item.name);
    r = await startEmail(env, 'gate@example.com');
    assert.equal(r.status, 503, item.name);
    assert.equal(typeof r.data.error, 'string', item.name);
    assert.equal(r.text.includes(TENCENT_SES_SECRET_KEY), false, item.name);
    assert.equal(r.text.includes(TENCENT_SES_SECRET_ID), false, item.name);
    r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'gate@example.com', code: '123456' } });
    assert.equal(r.status, 503, item.name);
    // GitHub remains selectable even while email is cold/disabled.
    r = await auth(env, '/api/auth/github?returnTo=%2Fadmin%2F');
    assert.equal(r.status, 302, item.name);
    assert.match(r.headers.get('Location'), /^https:\/\/github\.com\/login\/oauth\/authorize\?/, item.name);
    sql.close();
  }
  assert.equal(fetchCalls, 0);

  // Complete synthetic config reports email available without any network call.
  const sql = freshDb();
  const env = tencentSesEnv(sql, githubExtra);
  const session = await auth(env, '/api/auth/session');
  assert.equal(session.status, 200);
  assert.deepEqual(session.data, { user: null, providers: { email: true, github: true } });
  assert.equal(fetchCalls, 0);

  // Form entry state: email form is rendered only when providers.email is true;
  // the false branch shows the unavailable notice (no clickable send button).
  const loginView = readFileSync(new URL('../src/accounts/LoginView.vue', import.meta.url), 'utf8');
  assert.match(loginView, /const emailProvider = computed\(\(\) => ready\.value && authState\.providers\.email === true\)/);
  assert.match(loginView, /<template v-if="emailProvider">/);
  assert.match(loginView, /<p v-else class="login-unavailable">邮件登录尚未配置，暂不可用。<\/p>/);
  const formStart = loginView.indexOf('<template v-if="emailProvider">');
  const fallback = loginView.indexOf('<p v-else class="login-unavailable">邮件登录尚未配置，暂不可用。</p>');
  assert.ok(formStart >= 0 && fallback > formStart);
  const emailFormBlock = loginView.slice(formStart, fallback);
  assert.match(emailFormBlock, /发送验证码/);
  assert.match(emailFormBlock, /验证并登录/);
  sql.close();
});

test('Tencent SES 显式切换：同发信人、首次建号/既有邮箱回登录、原值保密与会话 cookie', async () => {
  const sql = freshDb();
  const env = tencentSesEnv(sql);
  const session = await auth(env, '/api/auth/session');
  assert.deepEqual(session.data, { user: null, providers: { email: true, github: false } });

  const first = await startTencentEmail(env, '  Alice@Example.com ');
  assert.equal(first.mock.calls.length, 1);
  const call = first.mock.calls[0];
  assert.equal(call.url, TENCENT_SES_URL);
  assert.equal(call.options.method, 'POST');
  assert.equal(call.options.redirect, 'error');
  const authorization = String(headerValue(call.options, 'Authorization') || '');
  assert.match(authorization, /^TC3-HMAC-SHA256\s/);
  assert.ok(authorization.includes(`Credential=${TENCENT_SES_SECRET_ID}/`));
  assert.equal(authorization.includes(TENCENT_SES_SECRET_KEY), false);
  assert.equal(headerValue(call.options, 'X-TC-Action'), 'SendEmail');
  assert.equal(headerValue(call.options, 'X-TC-Version'), '2020-10-02');
  assert.equal(headerValue(call.options, 'X-TC-Region'), TENCENT_SES_REGION);
  assert.match(String(headerValue(call.options, 'Content-Type') || ''), /^application\/json\b/i);

  const payload = call.payload;
  assert.ok(payload && typeof payload === 'object' && !Array.isArray(payload));
  assert.equal(payload.FromEmailAddress, TENCENT_SES_FROM);
  const destinations = Array.isArray(payload.Destination) ? payload.Destination : [payload.Destination];
  assert.deepEqual(destinations, ['alice@example.com']);
  assert.equal(payload.Subject, 'CTAmap 登录验证码');
  assert.ok(payload.Template && typeof payload.Template === 'object');
  assert.equal(String(payload.Template.TemplateID), TENCENT_SES_TEMPLATE_ID);
  assert.equal(payload.Template.TemplateData, JSON.stringify({ code: first.code }));
  assert.equal(payload.TriggerType, 1);
  const serializedPayload = JSON.stringify(payload);
  assert.equal(serializedPayload.includes(TENCENT_SES_SECRET_KEY), false);
  assert.equal(serializedPayload.includes(TENCENT_SES_SECRET_ID), false);
  assert.match(first.code, /^\d{6}$/);
  assert.equal(first.text.includes(first.code), false);
  assert.equal(first.text.includes(TENCENT_SES_SECRET_KEY), false);

  const row = sql.prepare('SELECT * FROM account_email_codes').get();
  assert.equal(row.email, 'alice@example.com');
  assert.equal(row.code_hash, sha256(`code\x00alice@example.com\x00${first.code}`));
  assert.notEqual(row.code_hash, first.code);
  assert.equal(JSON.stringify(row).includes(first.code), false);
  assert.equal(row.attempts, 0);
  assert.equal(row.consumed_at, null);
  assert.equal(row.provider_message_id, 'fixture-ses-message-1');
  assert.equal(Number.isNaN(Date.parse(row.sent_at)), false);
  assert.equal(new Date(row.expires_at).getTime() - new Date(row.created_at).getTime(), 10 * 60 * 1000);

  const wrong = first.code === '000000' ? '111111' : '000000';
  let r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code: wrong } });
  assert.equal(r.status, 400);
  assert.equal(sql.prepare('SELECT attempts FROM account_email_codes').get().attempts, 1);

  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'ALICE@example.com', code: first.code } });
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.deepEqual(Object.keys(r.data), ['user']);
  assert.match(r.data.user.id, /^email:[0-9a-f]{64}$/);
  assert.equal(r.data.user.id, `email:${sha256('email\x00alice@example.com')}`);
  assert.equal(r.data.user.name, 'alice');
  assert.equal(r.data.user.name.includes('@'), false);
  const firstUser = r.data.user;
  const setCookie = r.headers.get('Set-Cookie');
  assert.match(setCookie, /^ctamap_auth=[A-Za-z0-9_-]{43};/);
  assert.match(setCookie, /HttpOnly/);
  assert.match(setCookie, /Secure/);
  assert.match(setCookie, /SameSite=Lax/);
  assert.match(setCookie, /Path=\//);
  assert.match(setCookie, /Max-Age=2592000/);
  assert.equal(/\bDomain=/i.test(setCookie), false);
  const token = tokenFromSetCookie({ headers: r.headers });
  assert.match(token, /^[A-Za-z0-9_-]{43}$/);
  assert.equal(sql.prepare('SELECT hash FROM account_sessions').get().hash, sha256(token));
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 1);
  assert.equal(sql.prepare("SELECT count(*) AS n FROM account_identities WHERE provider='email' AND subject='alice@example.com'").get().n, 1);
  assert.notEqual(sql.prepare('SELECT consumed_at FROM account_email_codes ORDER BY id DESC LIMIT 1').get().consumed_at, null);

  // Existing email logs in to the same account via the same sender; no second account is created.
  const second = await loginTencentEmail(env, 'alice@example.com');
  assert.equal(second.mock.calls.length, 1);
  assert.equal(second.mock.calls[0].payload.FromEmailAddress, payload.FromEmailAddress);
  assert.deepEqual(
    Array.isArray(second.mock.calls[0].payload.Destination)
      ? second.mock.calls[0].payload.Destination
      : [second.mock.calls[0].payload.Destination],
    ['alice@example.com'],
  );
  assert.equal(second.verified.data.user.id, firstUser.id);
  assert.equal(second.verified.data.user.name, 'alice');
  assert.notEqual(second.token, token);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 1);
  assert.equal(sql.prepare("SELECT count(*) AS n FROM account_identities WHERE provider='email' AND subject='alice@example.com'").get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_sessions').get().n, 2);
  r = await auth(env, '/api/auth/session', { headers: cookieHeader(second.token) });
  assert.equal(r.data.user.id, firstUser.id);
  assert.equal(r.data.user.name, 'alice');

  // Code is single-use; reusing the first code fails and issues no cookie.
  r = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: 'alice@example.com', code: first.code } });
  assert.equal(r.status, 400);
  assert.equal(r.headers.get('Set-Cookie'), null);

  // A different email gets a new account and also uses the configured same sender.
  const bob = await loginTencentEmail(env, 'bob@example.com');
  assert.equal(bob.mock.calls[0].payload.FromEmailAddress, payload.FromEmailAddress);
  assert.notEqual(bob.verified.data.user.id, firstUser.id);
  assert.equal(bob.verified.data.user.name, 'bob');
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 2);
  sql.close();
});

test('Tencent SES 发送失败与收件人沙箱：明确拒绝清理验证码、未知结果保留验证码，均通用 502 且不泄露细节', async () => {
  const failureCases = [
    { name: 'provider-error', opts: { providerError: 'RequestLimitExceeded' }, preserveCode: false },
    { name: 'missing-message-id', opts: { missingMessageId: true }, preserveCode: true },
    { name: 'non-json-body', opts: { rejectBody: true }, preserveCode: true },
    { name: 'network-error', opts: { networkError: true }, preserveCode: true },
    { name: 'http-500', opts: { status: 500 }, preserveCode: true },
  ];
  for (const item of failureCases) {
    const sql = freshDb();
    const env = tencentSesEnv(sql);
    const mock = mockTencentSes(item.opts);
    const r = await startEmail(env, `${item.name}@example.com`);
    assert.equal(r.status, 502, item.name);
    assert.equal(r.data.error, '验证码发送失败，请稍后再试', item.name);
    assert.equal(r.text.includes('secret-detail'), false, item.name);
    assert.equal(r.text.includes(TENCENT_SES_SECRET_KEY), false, item.name);
    assert.equal(r.text.includes(TENCENT_SES_SECRET_ID), false, item.name);
    assert.equal(r.text.includes(item.name), false, item.name);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes WHERE consumed_at IS NULL').get().n, item.preserveCode ? 1 : 0, item.name);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes').get().n, 1, item.name);
    const failedRow = sql.prepare('SELECT consumed_at,provider_message_id,sent_at FROM account_email_codes').get();
    if (item.preserveCode) assert.equal(failedRow.consumed_at, null, item.name);
    else assert.notEqual(failedRow.consumed_at, null, item.name);
    assert.equal(failedRow.provider_message_id, null, item.name);
    assert.equal(failedRow.sent_at, null, item.name);
    assert.equal(mock.calls.length, 1, item.name);
    const sentCode = tencentPayloadCode(mock.calls[0].payload);
    assert.match(sentCode, /^\d{6}$/, item.name);
    const verified = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email: `${item.name}@example.com`, code: sentCode } });
    assert.equal(verified.status, item.preserveCode ? 200 : 400, item.name);
    sql.close();
  }

  // Optional exact-recipient sandbox: out-of-list destinations are rejected
  // before any provider network call and cannot send arbitrary mail.
  let sql = freshDb();
  let env = tencentSesEnv(sql, { TENCENT_SES_ALLOWED_RECIPIENTS: 'allowed@example.com' });
  let mock = mockTencentSes();
  let r = await startEmail(env, 'blocked@example.com');
  assert.equal(r.status, 502);
  assert.equal(r.data.error, '验证码发送失败，请稍后再试');
  assert.equal(r.text.includes('blocked@example.com'), false);
  assert.equal(mock.calls.length, 0);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_email_codes WHERE consumed_at IS NULL').get().n, 0);
  sql.close();

  // In-list destination succeeds through the same adapter.
  sql = freshDb();
  env = tencentSesEnv(sql, { TENCENT_SES_ALLOWED_RECIPIENTS: 'allowed@example.com' });
  mock = mockTencentSes();
  r = await startEmail(env, ' allowed@example.com ');
  assert.equal(r.status, 200, JSON.stringify(r.data));
  assert.deepEqual(r.data, { ok: true });
  assert.equal(mock.calls.length, 1);
  assert.match(mock.code, /^\d{6}$/);
  sql.close();
});

test('Tencent SES 配置下 GitHub 回归：provider identity、owner 登录路径与跨 provider 不合并不变', async () => {
  const sql = freshDb();
  const env = tencentSesEnv(sql, {
    GITHUB_CLIENT_ID: 'github-client-id',
    GITHUB_CLIENT_SECRET: 'github-client-secret',
  });
  let r = await auth(env, '/api/auth/session');
  assert.deepEqual(r.data, { user: null, providers: { email: true, github: true } });

  mockGithub();
  const started = await githubStart(env, '/admin/');
  assert.equal(started.params.get('redirect_uri'), `${ORIGIN}/api/auth/callback/github`);
  r = await auth(env, `/api/auth/callback/github?code=gh-code-owner&state=${started.params.get('state')}`, {
    headers: started.oauthCookie,
  });
  assert.equal(r.status, 302, JSON.stringify(r.data));
  assert.equal(r.headers.get('Location'), '/admin/');
  const ghToken = tokenFromSetCookie({ headers: r.headers });
  assert.match(ghToken, /^[A-Za-z0-9_-]{43}$/);
  const ghId = `github:${sha256('github\x0012345')}`;
  assert.equal(sql.prepare("SELECT id FROM account_users WHERE id LIKE 'github:%'").get().id, ghId);
  const ghIdentity = sql.prepare("SELECT provider,subject,user_id FROM account_identities WHERE provider='github'").get();
  assert.equal(ghIdentity.provider, 'github');
  assert.equal(ghIdentity.subject, '12345');
  assert.equal(ghIdentity.user_id, ghId);
  r = await auth(env, '/api/auth/session', { headers: cookieHeader(ghToken) });
  assert.equal(r.data.user.id, ghId);
  assert.deepEqual(r.data.providers, { email: true, github: true });

  // Email account with the same address stays separate (no auto-link/merge).
  const emailLogin = await loginTencentEmail(env, 'octocat@example.com');
  assert.match(emailLogin.verified.data.user.id, /^email:/);
  assert.notEqual(emailLogin.verified.data.user.id, ghId);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM account_users').get().n, 2);
  assert.equal(sql.prepare("SELECT count(*) AS n FROM account_identities WHERE provider='github'").get().n, 1);
  assert.equal(sql.prepare("SELECT count(*) AS n FROM account_identities WHERE provider='email'").get().n, 1);
  sql.close();
});
test('Worker 正常入口合成邮箱：注册→登出撤销→新码复登', async () => {
  const sql = freshDb();
  const html = '<!doctype html><html><head></head><body><div id="app"></div></body></html>';
  const assets = {
    async fetch(request) {
      return new Response(request.method === 'HEAD' ? null : html, {
        status: 200,
        headers: { 'Content-Type': 'text/html; charset=utf-8' },
      });
    },
  };
  const apex = 'https://shengshixian.com';
  const env = tencentSesEnv(sql, { AUTH_ORIGIN: apex, PUBLIC_ORIGIN: apex, ASSETS: assets });
  const mock = mockTencentSes();
  const email = 'synthetic-relogin@example.test';
  const authCookie = (token) => 'ctamap_auth=' + token;
  const post = (path, body, cookie) => worker.fetch(new Request(`${apex}${path}`, {
    method: 'POST',
    headers: {
      Origin: apex,
      'Sec-Fetch-Site': 'same-origin',
      'Content-Type': 'application/json',
      ...(cookie ? { Cookie: cookie } : {}),
    },
    body: JSON.stringify(body),
  }), env, {});
  const session = (path, cookie) => worker.fetch(new Request(`${apex}${path}`, {
    method: 'GET',
    headers: cookie ? { Cookie: cookie } : {},
  }), env, {});
  const counts = () => ({
    users: sql.prepare('SELECT count(*) AS n FROM account_users').get().n,
    identities: sql.prepare('SELECT count(*) AS n FROM account_identities').get().n,
    sessions: sql.prepare('SELECT count(*) AS n FROM account_sessions').get().n,
    codes: sql.prepare('SELECT count(*) AS n FROM account_email_codes').get().n,
  });

  // 1. Registration through the normal Worker entry with a synthetic OTP email.
  let res = await post('/api/auth/email/start', { email });
  assert.equal(res.status, 200);
  assert.equal(mock.calls.length, 1);
  const firstCode = mock.code;
  assert.match(firstCode, /^\d{6}$/);
  assert.equal(res.headers.get('Set-Cookie'), null);
  assert.equal((await res.text()).includes(firstCode), false);
  const firstAccepted = sql.prepare('SELECT id,provider_message_id,sent_at FROM account_email_codes ORDER BY id DESC LIMIT 1').get();
  assert.equal(firstAccepted.provider_message_id, 'fixture-ses-message-1');
  assert.equal(Number.isNaN(Date.parse(firstAccepted.sent_at)), false);

  res = await post('/api/auth/email/verify', { email, code: firstCode });
  assert.equal(res.status, 200);
  const firstUser = (await res.json()).user;
  const firstToken = tokenFromSetCookie({ headers: res.headers });
  assert.match(firstToken, /^[A-Za-z0-9_-]{43}$/);
  const firstCookie = authCookie(firstToken);
  assert.deepEqual(counts(), { users: 1, identities: 1, sessions: 1, codes: 1 });

  res = await session('/api/auth/session', firstCookie);
  assert.equal(res.status, 200);
  assert.equal((await res.json()).user.id, firstUser.id);

  // 2. Logout through the normal Worker entry: revoke presented session and clear only ctamap_auth.
  res = await post('/api/auth/logout', {}, firstCookie);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { ok: true });
  const clear = res.headers.get('Set-Cookie') || '';
  assert.match(clear, /^ctamap_auth=;/);
  assert.match(clear, /Max-Age=0/);
  assert.equal(/\bDomain=/i.test(clear), false);
  assert.notEqual(sql.prepare('SELECT revoked_at FROM account_sessions WHERE hash=?').get(sha256(firstToken)).revoked_at, null);
  assert.deepEqual(counts(), { users: 1, identities: 1, sessions: 1, codes: 1 });

  res = await session('/api/auth/session', firstCookie);
  assert.equal(res.status, 200);
  assert.equal((await res.json()).user, null);
  res = await session('/api/session', firstCookie);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { authenticated: false, role: null });

  // 3. Fresh-code re-login through the normal Worker entry; old code remains consumed.
  res = await post('/api/auth/email/start', { email });
  assert.equal(res.status, 200);
  assert.equal(mock.calls.length, 2);
  const secondCode = mock.code;
  assert.match(secondCode, /^\d{6}$/);
  assert.notEqual(secondCode, firstCode);
  const secondAccepted = sql.prepare('SELECT id,provider_message_id,sent_at,consumed_at FROM account_email_codes ORDER BY id DESC LIMIT 1').get();
  assert.ok(secondAccepted.id > firstAccepted.id);
  assert.equal(secondAccepted.provider_message_id, 'fixture-ses-message-2');
  assert.notEqual(secondAccepted.provider_message_id, firstAccepted.provider_message_id);
  assert.equal(Number.isNaN(Date.parse(secondAccepted.sent_at)), false);
  assert.equal(secondAccepted.consumed_at, null);

  res = await post('/api/auth/email/verify', { email, code: firstCode });
  assert.equal(res.status, 400);
  assert.equal(res.headers.get('Set-Cookie'), null);

  res = await post('/api/auth/email/verify', { email, code: secondCode });
  assert.equal(res.status, 200);
  const secondUser = (await res.json()).user;
  assert.equal(secondUser.id, firstUser.id);
  const secondToken = tokenFromSetCookie({ headers: res.headers });
  assert.match(secondToken, /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(secondToken, firstToken);
  const secondCookie = authCookie(secondToken);
  assert.deepEqual(counts(), { users: 1, identities: 1, sessions: 2, codes: 2 });

  res = await session('/api/auth/session', secondCookie);
  assert.equal(res.status, 200);
  assert.equal((await res.json()).user.id, firstUser.id);
  res = await session('/api/session', secondCookie);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { authenticated: true, role: 'user' });
  res = await session('/api/session', firstCookie);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { authenticated: false, role: null });

  // New code is single-use and cannot be replayed for another session.
  res = await post('/api/auth/email/verify', { email, code: secondCode });
  assert.equal(res.status, 400);
  assert.equal(res.headers.get('Set-Cookie'), null);
  assert.deepEqual(counts(), { users: 1, identities: 1, sessions: 2, codes: 2 });
  sql.close();
});


test('Cloudflare 合法 success:true 无/非法 message_id：200 成功、元数据可空、验证码可用', async () => {
  for (const item of [
    { name: 'cf-no-id', opts: { missingMessageId: true } },
    { name: 'cf-bad-id', opts: { badMessageId: true } },
  ]) {
    const sql = freshDb();
    const mock = mockCloudflareRest(item.opts);
    const env = cloudflareEnv(sql);
    const email = `${item.name}@example.com`;
    const r = await startEmail(env, email);
    assert.equal(r.status, 200, item.name);
    assert.deepEqual(r.data, { ok: true }, item.name);
    assert.equal(r.text.includes('cf-email-1'), false, item.name);
    assert.equal(mock.calls.length, 1, item.name);
    const row = sql.prepare('SELECT consumed_at,provider_message_id,sent_at FROM account_email_codes').get();
    assert.equal(row.consumed_at, null, item.name);
    assert.equal(row.provider_message_id, null, item.name);
    assert.equal(Number.isNaN(Date.parse(row.sent_at)), false, item.name);
    const verified = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email, code: mock.code } });
    assert.equal(verified.status, 200, item.name);
    sql.close();
  }
});

test('Resend 2xx 无/非法 id：已受理成功、元数据可空、验证码可用', async () => {
  for (const item of [
    { name: 'resend-missing-id', opts: { missingId: true } },
    { name: 'resend-bad-id', opts: { badId: true } },
  ]) {
    const sql = freshDb();
    const mock = mockResend(item.opts);
    const env = envFor(sql);
    const email = `${item.name}@example.com`;
    const r = await startEmail(env, email);
    assert.equal(r.status, 200, item.name);
    assert.deepEqual(r.data, { ok: true }, item.name);
    assert.equal(r.text.includes('email-test-1'), false, item.name);
    assert.equal(r.text.includes('bad id with spaces'), false, item.name);
    assert.equal(mock.calls.length, 1, item.name);
    const row = sql.prepare('SELECT consumed_at,provider_message_id,sent_at FROM account_email_codes').get();
    assert.equal(row.consumed_at, null, item.name);
    assert.equal(row.provider_message_id, null, item.name);
    assert.equal(Number.isNaN(Date.parse(row.sent_at)), false, item.name);
    const verified = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email, code: mock.code } });
    assert.equal(verified.status, 200, item.name);
    sql.close();
  }
});

test('未迁移 pre-008 旧库兼容：三类 provider 发送成功后元数据缺失不报错、不消费验证码', async () => {
  const cases = [
    {
      name: 'old-tencent',
      build: (sql) => ({ env: tencentSesEnv(sql), mock: mockTencentSes() }),
      providerId: 'fixture-ses-message-1',
    },
    {
      name: 'old-cloudflare',
      build: (sql) => ({ env: cloudflareEnv(sql), mock: mockCloudflareRest() }),
      providerId: 'cf-email-1',
    },
    {
      name: 'old-resend',
      build: (sql) => ({ env: envFor(sql), mock: mockResend() }),
      providerId: 'email-test-1',
    },
  ];
  for (const item of cases) {
    const sql = freshOldDb();
    const cols = sql.prepare('PRAGMA table_info(account_email_codes)').all().map((r) => r.name);
    assert.equal(cols.includes('provider_message_id'), false, item.name);
    assert.equal(cols.includes('sent_at'), false, item.name);
    const { env, mock } = item.build(sql);
    const email = `${item.name}@example.com`;
    const r = await startEmail(env, email);
    assert.equal(r.status, 200, item.name);
    assert.deepEqual(r.data, { ok: true }, item.name);
    assert.equal(r.text.includes(item.providerId), false, item.name);
    assert.equal(mock.calls.length, 1, item.name);
    const row = sql.prepare('SELECT consumed_at FROM account_email_codes').get();
    assert.equal(row.consumed_at, null, item.name);
    const verified = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email, code: mock.code } });
    assert.equal(verified.status, 200, item.name);
    sql.close();
  }
});

test('accepted 后元数据回写抛错或零行：不误报失败、不消费验证码、不泄露', async () => {
  for (const mode of ['throw', 'zero']) {
    const sql = freshDb();
    const env = tencentSesEnv(sql);
    const baseDB = env.DB;
    env.DB = {
      prepare(query) {
        if (/UPDATE account_email_codes SET provider_message_id=/.test(query)) {
          return {
            bind() {
              return {
                async run() {
                  if (mode === 'throw') throw new Error('synthetic evidence write failure');
                  return { meta: { changes: 0 } };
                },
              };
            },
          };
        }
        return baseDB.prepare(query);
      },
    };
    const mock = mockTencentSes();
    const email = `metadata-${mode}@example.com`;
    const r = await startEmail(env, email);
    assert.equal(r.status, 200, mode);
    assert.deepEqual(r.data, { ok: true }, mode);
    assert.equal(r.text.includes('fixture-ses-message-1'), false, mode);
    assert.equal(r.text.includes('synthetic evidence write failure'), false, mode);
    assert.equal(mock.calls.length, 1, mode);
    const row = sql.prepare('SELECT consumed_at,provider_message_id,sent_at FROM account_email_codes').get();
    assert.equal(row.consumed_at, null, mode);
    assert.equal(row.provider_message_id, null, mode);
    assert.equal(row.sent_at, null, mode);
    const verified = await auth(env, '/api/auth/email/verify', { method: 'POST', body: { email, code: mock.code } });
    assert.equal(verified.status, 200, mode);
    sql.close();
  }
});
