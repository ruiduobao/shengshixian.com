// Real unit tests for cloud/guest-access.mjs: guest contact validation and
// dedicated admin/agent access gate. Synthetic only: no network, DB or secrets.
// Run: node --test cloud/test-guest-access.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readContact, hasReviewAccess } from './guest-access.mjs';

const ADMIN = 'a'.repeat(40);
const AGENT = 'b'.repeat(40);

function assertContactThrows(raw, message) {
  assert.throws(() => readContact(raw), (error) => {
    assert.equal(typeof error.status, 'number');
    assert.equal(error.status, 400, `${message}: status must be 400`);
    // The message must never echo the submitted value.
    const submitted = JSON.stringify(raw);
    assert.ok(!String(error.message).includes(submitted));
    return true;
  }, message);
}

test('readContact returns exactly { username, email } and drops extra fields', () => {
  const result = readContact({
    username: ' 张三 ',
    email: ' Zhang.San@Example.com ',
    role: 'admin',
    owner: 'private',
    name: '北京市',
  });
  assert.deepEqual(Object.keys(result).sort(), ['email', 'username']);
  assert.equal(result.username, '张三');
  assert.equal(result.email, 'Zhang.San@Example.com');
  assert.equal(result.owner, undefined);
  assert.equal(result.role, undefined);
});

test('readContact rejects a missing username even when name is present (no alias)', () => {
  // A private clue's `name` is a place name; it must never become a handle.
  assertContactThrows({ name: '北京市', email: 'a@b.co' }, 'name alias must be refused');
  assertContactThrows({ email: 'a@b.co' }, 'missing username');
});

test('readContact rejects non-object payloads', () => {
  for (const raw of [null, undefined, 'x', 42, [], ['a']]) {
    assertContactThrows(raw, `payload ${String(raw)}`);
  }
});

test('username length is 1..60 characters', () => {
  assert.equal(readContact({ username: '甲', email: 'a@b.co' }).username, '甲');
  assert.equal(readContact({ username: 'x'.repeat(60), email: 'a@b.co' }).username.length, 60);
  assertContactThrows({ username: '', email: 'a@b.co' }, 'empty username');
  assertContactThrows({ username: '   ', email: 'a@b.co' }, 'blank username');
  assertContactThrows({ username: 'x'.repeat(61), email: 'a@b.co' }, '61 chars');
});

test('username rejects control, zero-width and bidi characters', () => {
  for (const value of ['a\tb', 'a\nb', 'a\u0000b', 'a\u200Bb', 'a\u202Eb', 'a\uFEFFb']) {
    assertContactThrows({ username: value, email: 'a@b.co' }, `control ${JSON.stringify(value)}`);
  }
});

test('username rejects impersonation and email-shaped names', () => {
  for (const value of [
    'CTAmap', 'ctamap官方', '官方账号', '管理员', '管理员小王', '站长', '审核员',
    'admin', 'Admin Team', 'the-admin', 'root', 'support', 'official',
    '张三@example.com',
  ]) {
    assertContactThrows({ username: value, email: 'a@b.co' }, `impersonation ${value}`);
  }
});

test('ordinary institutional and academic handles are accepted', () => {
  for (const value of [
    '浙江大学历史地理团队', 'XX工作组', '地理信息系统研究者', 'academic',
    'webadmin notes', 'adminnotes', '历史地理爱好者', '李四',
  ]) {
    const result = readContact({ username: value, email: 'a@b.co' });
    assert.equal(result.username, value.trim(), `should accept ${value}`);
  }
});

test('email rules: <=254 chars, one @, dotted domain, no control chars', () => {
  assert.equal(readContact({ username: '王五', email: 'a@b.co' }).email, 'a@b.co');
  // Longest valid shape: 64-char local part and a multi-label domain near the
  // 254 ceiling (each domain label stays <= 63 characters).
  const longLocal = `${'a'.repeat(64)}@${'b'.repeat(63)}.${'c'.repeat(63)}.example.com`;
  assert.ok(longLocal.length <= 254, `fixture length ${longLocal.length}`);
  assert.equal(readContact({ username: '王五', email: longLocal }).email, longLocal);
  // Over the 254 ceiling in total length is refused even with valid labels.
  const tooLong = `${'a'.repeat(64)}@${'b'.repeat(63)}.${'c'.repeat(63)}.${'d'.repeat(63)}.example.com`;
  assert.ok(tooLong.length > 254, `fixture length ${tooLong.length}`);
  assertContactThrows({ username: '王五', email: tooLong }, 'over 254 total length');
  for (const value of [
    'plainaddress', 'a@b', 'a@@b.co', 'a@b.co\n', 'a b@c.co', '',
    'a@b.co\u0000', `${'a'.repeat(70)}@example.com`,
    `${'a'.repeat(64)}@${'b'.repeat(200)}.example.com`,
  ]) {
    assertContactThrows({ username: '王五', email: value }, `email ${JSON.stringify(value)}`);
  }
});

function makeRequest(url, headers = {}) {
  return new Request(url, { method: 'GET', headers });
}

test('hasReviewAccess: admin and agent tokens are independent and constant-time', async () => {
  const env = { CTA_ADMIN_TOKEN: ADMIN, CTA_REVIEW_AGENT_TOKEN: AGENT };
  const url = 'https://ctamap.test/api/admin/contributions';
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${ADMIN}` }), env, 'admin'), true);
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${ADMIN}` }), env, 'agent'), false);
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${AGENT}` }), env, 'agent'), true);
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${AGENT}` }), env, 'admin'), false);
});

test('hasReviewAccess: missing role token denies that role only', async () => {
  // Only an admin token configured: agent is denied, admin still works.
  const adminOnly = { CTA_ADMIN_TOKEN: ADMIN };
  const url = 'https://ctamap.test/api/admin/messages';
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${ADMIN}` }), adminOnly, 'admin'), true);
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${ADMIN}` }), adminOnly, 'agent'), false);
  // Only an agent token configured: admin is denied, agent still works.
  const agentOnly = { CTA_REVIEW_AGENT_TOKEN: AGENT };
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${AGENT}` }), agentOnly, 'agent'), true);
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${AGENT}` }), agentOnly, 'admin'), false);
  // Nothing configured: both deny.
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${ADMIN}` }), {}, 'admin'), false);
});

test('hasReviewAccess: short or identical tokens are rejected for both roles', async () => {
  const shortEnv = { CTA_ADMIN_TOKEN: 'short', CTA_REVIEW_AGENT_TOKEN: 'alsoshort' };
  const url = 'https://ctamap.test/api/admin/contributions';
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: 'Bearer short' }), shortEnv, 'admin'), false);
  const same = 'c'.repeat(40);
  const sameEnv = { CTA_ADMIN_TOKEN: same, CTA_REVIEW_AGENT_TOKEN: same };
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${same}` }), sameEnv, 'admin'), false);
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${same}` }), sameEnv, 'agent'), false);
});

test('hasReviewAccess: only well-formed Bearer header counts, never cookies or queries', async () => {
  const env = { CTA_ADMIN_TOKEN: ADMIN, CTA_REVIEW_AGENT_TOKEN: AGENT };
  const base = 'https://ctamap.test/api/v1/review-queue';
  const variants = [
    { Authorization: ADMIN }, // missing scheme
    { Authorization: `Basic ${ADMIN}` },
    { Authorization: `Bearer ${ADMIN} extra` },
    { Authorization: 'Bearer ' },
    { Cookie: `cta_admin=${ADMIN}` },
    { 'X-Review-Token': ADMIN },
    {},
  ];
  for (const headers of variants) {
    assert.equal(await hasReviewAccess(makeRequest(base, headers), env, 'admin'), false, JSON.stringify(headers));
  }
  assert.equal(
    await hasReviewAccess(makeRequest(`${base}?token=${ADMIN}`, {}), env, 'admin'),
    false,
    'query token must be ignored',
  );
});

test('hasReviewAccess: HTTPS required, loopback HTTP tolerated, unknown role denied', async () => {
  const env = { CTA_ADMIN_TOKEN: ADMIN, CTA_REVIEW_AGENT_TOKEN: AGENT };
  const plain = makeRequest('http://ctamap.test/api/admin/contributions', { Authorization: `Bearer ${ADMIN}` });
  assert.equal(await hasReviewAccess(plain, env, 'admin'), false, 'non-loopback HTTP must fail');
  const loopback = makeRequest('http://127.0.0.1:8787/api/admin/contributions', { Authorization: `Bearer ${ADMIN}` });
  assert.equal(await hasReviewAccess(loopback, env, 'admin'), true, 'loopback HTTP is allowed for tests');
  const localhost = makeRequest('http://localhost:8787/api/admin/contributions', { Authorization: `Bearer ${ADMIN}` });
  assert.equal(await hasReviewAccess(localhost, env, 'admin'), true);
  for (const role of ['reviewer', 'user', '', null, undefined, 'ADMIN']) {
    assert.equal(await hasReviewAccess(makeRequest('https://ctamap.test/x', { Authorization: `Bearer ${ADMIN}` }), env, role), false,
      `role ${String(role)} is denied`);
  }
});

test('hasReviewAccess: token whitespace/control chars make the config unusable', async () => {
  const env = {
    CTA_ADMIN_TOKEN: `${'d'.repeat(40)} bad`,
    CTA_REVIEW_AGENT_TOKEN: AGENT,
  };
  const url = 'https://ctamap.test/api/admin/contributions';
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${'d'.repeat(40)} bad` }), env, 'admin'), false);
  // Agent token untouched by the admin misconfiguration still works.
  assert.equal(await hasReviewAccess(makeRequest(url, { Authorization: `Bearer ${AGENT}` }), env, 'agent'), true);
});

test('hasReviewAccess: never returns true on malformed input', async () => {
  const env = { CTA_ADMIN_TOKEN: ADMIN, CTA_REVIEW_AGENT_TOKEN: AGENT };
  for (const request of [null, {}, { url: 'not-a-url', headers: {} }]) {
    assert.equal(await hasReviewAccess(request, env, 'admin'), false);
  }
});
