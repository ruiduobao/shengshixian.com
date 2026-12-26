import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { handleClues } from './clues.mjs';
import { handleGuestMessages } from './guest-messages.mjs';
import {
  GUEST_REPLY_MAIL,
  drainGuestReplyMail,
  guestReplyMailConfigured,
} from './reply-mail.mjs';

const CLUES_SQL = readFileSync(new URL('./clues.sql', import.meta.url), 'utf8');
const GUEST_SQL = readFileSync(new URL('./migrations/011_guest_messages.sql', import.meta.url), 'utf8');
const ORIGIN = 'https://example.test';
const ADMIN_TOKEN = 'admin-test-token-0123456789abcdef';
const ADMIN_HEADERS = { Authorization: `Bearer ${ADMIN_TOKEN}` };
const TOKENS = { alice: 'a', admin: 'm' };

const PNG = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x01, 0x02]);

function mockR2() {
  const objects = new Map();
  return {
    objects,
    async put(key, value, options = {}) {
      objects.set(key, { bytes: new Uint8Array(value), httpMetadata: options.httpMetadata });
    },
    async get(key) { return objects.get(key) || null; },
    async delete(key) { return objects.delete(key); },
  };
}

function makeDb(sql, state = {}) {
  return {
    prepare(query) {
      return {
        query,
        params: [],
        bind(...params) { this.params = params; return this; },
        async first() { return sql.prepare(query).get(...this.params) ?? null; },
        async all() { return { results: sql.prepare(query).all(...this.params) }; },
        async run() { return sql.prepare(query).run(...this.params); },
      };
    },
    async batch(statements) {
      sql.exec('BEGIN');
      try {
        const results = [];
        for (const statement of statements) {
          if (state.failNextBatchWithOutbox && statement.query.includes('guest_reply_mail_outbox')) {
            state.failNextBatchWithOutbox = false;
            throw new Error('simulated batch outbox failure');
          }
          const result = sql.prepare(statement.query).run(...statement.params);
          results.push({ success: true, meta: { changes: Number(result.changes) }, results: [] });
        }
        sql.exec('COMMIT');
        return results;
      } catch (error) {
        try { sql.exec('ROLLBACK'); } catch { /* ignore */ }
        throw error;
      }
    },
  };
}

function acceptedOutcome(n = 1) {
  return {
    ok: true,
    provider: 'tencent-ses',
    outcome: 'accepted',
    accepted: true,
    deliveryVerified: false,
    httpStatus: 200,
    providerCode: 'OK',
    rateLimited: false,
    retryable: false,
    messageId: `msg-synthetic-${n}`,
    requestId: `req-synthetic-${n}`,
  };
}

function makeTransport(handler = null) {
  const calls = [];
  return {
    calls,
    async send({ kind, to, variables, templateId, payload }) {
      calls.push({
        kind,
        to,
        variables: JSON.parse(JSON.stringify(variables)),
        templateId,
        payload: payload ? JSON.parse(JSON.stringify(payload)) : null,
      });
      if (handler) return await handler({ kind, to, variables, templateId }, calls.length);
      return acceptedOutcome(calls.length);
    },
  };
}

function replyMailEnv(transport, extra = {}) {
  return {
    GUEST_REPLY_EMAIL_PROVIDER: 'tencent-ses',
    AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>',
    TENCENT_SES_SECRET_ID: 'synthetic-id-not-a-secret',
    TENCENT_SES_SECRET_KEY: 'synthetic-key-not-a-secret',
    TENCENT_SES_REGION: 'ap-guangzhou',
    TENCENT_SES_GUEST_REPLY_TEMPLATE_ID: '100201',
    TENCENT_SES_PRIVATE_REPLY_TEMPLATE_ID: '100202',
    ...(transport ? { GUEST_REPLY_MAIL_TRANSPORT: transport } : {}),
    ...extra,
  };
}

function setup(options = {}) {
  const sql = new DatabaseSync(':memory:');
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER);
    CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);`);
  sql.exec(CLUES_SQL);
  sql.exec(CLUES_SQL);
  sql.exec(GUEST_SQL);
  sql.exec(GUEST_SQL);
  sql.prepare("INSERT INTO users VALUES('alice','user',0)").run();
  sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
    createHash('sha256').update('a'.repeat(43)).digest('hex'), 'alice', '2099-01-01T00:00:00.000Z',
  );
  sql.prepare("INSERT INTO users VALUES('admin','admin',0)").run();
  sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
    createHash('sha256').update('m'.repeat(43)).digest('hex'), 'admin', '2099-01-01T00:00:00.000Z',
  );

  const state = { failNextBatchWithOutbox: false };
  const env = {
    DB: makeDb(sql, state),
    PUBLIC_ORIGIN: ORIGIN,
    CLUE_FILES: mockR2(),
    CTA_ADMIN_TOKEN: ADMIN_TOKEN,
    ...(options.env || {}),
  };

  async function clues(path, { method = 'GET', who, form, data, origin = ORIGIN, headers = {} } = {}) {
    const h = new Headers(headers);
    if (who) h.set('Cookie', `ctamap_session=${TOKENS[who].repeat(43)}`);
    let body;
    if (method === 'POST' && origin !== null) h.set('Origin', origin);
    if (form !== undefined) body = form;
    else if (data !== undefined) {
      h.set('Content-Type', 'application/json');
      body = JSON.stringify(data);
    }
    assert.ok(typeof handleClues === 'function');
    const response = await handleClues(new Request(`${ORIGIN}${path}`, { method, headers: h, body }), env);
    const type = response.headers.get('content-type') || '';
    return {
      status: response.status,
      data: type.includes('application/json') ? await response.json() : null,
      headers: response.headers,
    };
  }

  async function admin(path, { method = 'GET', data, headers = ADMIN_HEADERS, rawBody } = {}) {
    const h = new Headers(headers);
    let body;
    if (rawBody !== undefined) {
      if (!h.has('Content-Type')) h.set('Content-Type', 'application/json');
      body = rawBody;
    } else if (data !== undefined) {
      h.set('Content-Type', 'application/json');
      body = JSON.stringify(data);
    }
    const response = await handleGuestMessages(new Request(`${ORIGIN}${path}`, { method, headers: h, body }), env, null);
    assert.ok(response instanceof Response, `${method} ${path} must return a Response`);
    return { status: response.status, data: await response.json(), headers: response.headers };
  }

  return { sql, env, state, clues, admin };
}

function assertNoLeak(value, secrets, label) {
  const text = JSON.stringify(value);
  for (const secret of secrets) {
    assert.equal(text.includes(secret), false, `${label} must not contain ${secret}`);
  }
}

// ---- Migration ------------------------------------------------------------

test('011 迁移可独立加法执行、幂等且不改动既有公开/私密数据', () => {
  const empty = new DatabaseSync(':memory:');
  try {
    empty.exec(GUEST_SQL);
    empty.exec(GUEST_SQL);
    const tables = empty.prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").all()
      .map((row) => row.name);
    assert.deepEqual(tables, [
      'guest_clue_replies', 'guest_message_contacts', 'guest_public_replies',
      'guest_reply_mail_outbox', 'sqlite_sequence',
    ]);
    for (const table of ['guest_message_contacts', 'guest_public_replies', 'guest_clue_replies', 'guest_reply_mail_outbox']) {
      assert.equal(empty.prepare(`SELECT count(*) n FROM ${table}`).get().n, 0);
    }
  } finally { empty.close(); }

  const clues = new DatabaseSync(':memory:');
  try {
    clues.exec(CLUES_SQL);
    clues.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at)
      VALUES(9,'alice','历史私有','accepted','2025-01-01T00:00:00Z')`).run();
    clues.prepare(`INSERT INTO public_clues(source_key,parent_source_key,kind,body,author,status,created_at,published_at)
      VALUES('legacy:308:syn-1',NULL,'legacy','旧留言','旧作者','accepted','2025-01-01T00:00:00Z','2025-01-01T00:00:00Z')`).run();
    const webBefore = clues.prepare('SELECT * FROM web_clues WHERE id=9').get();
    const publicBefore = clues.prepare("SELECT * FROM public_clues WHERE source_key='legacy:308:syn-1'").get();
    clues.exec(GUEST_SQL);
    clues.exec(GUEST_SQL);
    assert.deepEqual(clues.prepare('SELECT * FROM web_clues WHERE id=9').get(), webBefore);
    assert.deepEqual(clues.prepare("SELECT * FROM public_clues WHERE source_key='legacy:308:syn-1'").get(), publicBefore);
    assert.equal(clues.prepare('SELECT count(*) n FROM guest_message_contacts').get().n, 0);
  } finally { clues.close(); }
});

// ---- Guest submissions ----------------------------------------------------

test('登录无关：公开留言必填 username/email，作者展示 username，邮箱只在私有联系人表', async () => {
  const { sql, clues } = setup();

  assert.equal((await clues('/api/clues/public', { method: 'POST', data: { body: '缺联系方式' } })).status, 400);
  assert.equal((await clues('/api/clues/public', {
    method: 'POST', data: { body: '缺邮箱', username: '访客甲' },
  })).status, 400);
  assert.equal((await clues('/api/clues/public', {
    method: 'POST', data: { body: '旧 author 不再代替 username', author: '旧昵称', email: 'x@example.test' },
  })).status, 400);
  assert.equal((await clues('/api/clues/public', {
    method: 'POST', data: { body: '冒充管理员', username: '管理员小王', email: 'x@example.test' },
  })).status, 400);
  assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0);

  const created = await clues('/api/clues/public', {
    method: 'POST', who: 'alice',
    data: { body: '免登录留言正文', username: '访客小明', email: 'Guest1@Example.Test' },
  });
  assert.equal(created.status, 201);
  assert.deepEqual(Object.keys(created.data), ['sourceKey']);
  assert.match(created.data.sourceKey, /^message:[0-9a-f-]{36}$/);

  const row = sql.prepare('SELECT author,body,status FROM public_clues WHERE source_key=?').get(created.data.sourceKey);
  assert.deepEqual({ ...row }, { author: '访客小明', body: '免登录留言正文', status: 'accepted' });
  const contact = sql.prepare(`SELECT username,email FROM guest_message_contacts
      WHERE target_kind='public_message' AND target_id=?`).get(created.data.sourceKey);
  assert.deepEqual({ ...contact }, { username: '访客小明', email: 'guest1@example.test' });

  const list = await clues('/api/clues/public');
  assert.equal(list.status, 200);
  assert.equal(list.data.items.length, 1);
  assert.equal(list.data.items[0].author, '访客小明');
  assertNoLeak(list.data, ['guest1@example.test', 'Guest1@Example.Test'], 'public list');

  // Multipart works too and ignores legacy nickname/author for display.
  const form = new FormData();
  form.append('body', '表单留言');
  form.append('username', '表单访客');
  form.append('email', 'form@example.test');
  form.append('nickname', '旧昵称不生效');
  assert.equal((await clues('/api/clues/public', { method: 'POST', form })).status, 201);
  const list2 = await clues('/api/clues/public');
  assert.equal(list2.data.items.length, 2);
  assert.equal(list2.data.items[0].author, '表单访客');
});

test('私密线索免登录可提交：username/email 必填且区划 name 不能替代 username', async () => {
  const { sql, clues } = setup();
  const makeForm = (fields) => {
    const form = new FormData();
    for (const [key, value] of Object.entries(fields)) {
      if (value !== undefined && value !== null) form.append(key, String(value));
    }
    return form;
  };

  // Region `name` must never substitute for username.
  const noUsername = await clues('/api/clues', {
    method: 'POST',
    form: makeForm({ description: '缺用户名', name: '合成区划名', email: 'guest@example.test' }),
  });
  assert.equal(noUsername.status, 400);

  const noEmail = await clues('/api/clues', {
    method: 'POST',
    form: makeForm({ description: '缺邮箱', username: '访客甲' }),
  });
  assert.equal(noEmail.status, 400);

  const anonymous = await clues('/api/clues', {
    method: 'POST',
    form: makeForm({
      description: '匿名私有线索', name: '合成区划名',
      username: '访客乙', email: 'PrivateGuest@Example.test',
    }),
  });
  assert.equal(anonymous.status, 201);
  const id = anonymous.data.id;
  const row = sql.prepare('SELECT owner,status,description,name FROM web_clues WHERE id=?').get(id);
  assert.equal(row.owner.startsWith('guest:'), true);
  assert.equal(row.status, 'pending');
  assert.equal(row.name, '合成区划名', 'region name is stored as region name only');
  assert.equal(sql.prepare("SELECT count(*) n FROM guest_message_contacts WHERE username='合成区划名'").get().n, 0,
    'region name must never become the guest username');
  const contact = sql.prepare(`SELECT username,email FROM guest_message_contacts
      WHERE target_kind='private_clue' AND target_id=?`).get(String(id));
  assert.deepEqual({ ...contact }, { username: '访客乙', email: 'privateguest@example.test' });

  // Anonymous cannot list private clues; reviewer list is account-gated and has no email.
  assert.equal((await clues('/api/clues')).status, 401);
  assert.equal((await clues('/api/clues?review=1')).status, 401);
  const review = await clues('/api/clues?review=1', { who: 'alice' });
  assert.equal(review.status, 403);

  // Submissions are unconditional guest submissions even when a legacy cookie
  // is present: no contact-less path, no account owner, no personal readback.
  const missing = await clues('/api/clues', {
    method: 'POST', who: 'alice',
    form: makeForm({ description: '旧会话也不能省略联系方式' }),
  });
  assert.equal(missing.status, 400);
  const loggedIn = await clues('/api/clues', {
    method: 'POST', who: 'alice',
    form: makeForm({ description: '旧会话提交', username: '登录访客', email: 'alice-guest@example.test' }),
  });
  assert.equal(loggedIn.status, 201);
  const owner = sql.prepare('SELECT owner FROM web_clues WHERE id=?').get(loggedIn.data.id).owner;
  assert.equal(owner.startsWith('guest:'), true, 'old cookie is never linked as owner');
  assert.equal(owner.includes('alice'), false);
  // An ordinary legacy session is not a read grant for private clues.
  assert.equal((await clues('/api/clues', { who: 'alice' })).status, 403);
  const reviewList = await clues('/api/clues?review=1', { who: 'admin' });
  assert.equal(reviewList.status, 200);
  assertNoLeak(reviewList.data, ['alice-guest@example.test'], 'review clue list');
});

// ---- Admin auth gate ------------------------------------------------------

test('管理接口必须通过独立 Bearer 校验：无凭据/错凭据/弱配置均 403', async () => {
  const { env, admin } = setup();
  assert.equal((await admin('/api/admin/messages', { headers: {} })).status, 403);
  assert.equal((await admin('/api/admin/messages', { headers: { Authorization: 'Bearer wrong' } })).status, 403);
  assert.equal((await admin('/api/admin/messages', {
    headers: { Authorization: `Bearer ${ADMIN_TOKEN}` },
  })).status, 200);
  // Old session cookie alone is never sufficient.
  assert.equal((await admin('/api/admin/messages', {
    headers: { Cookie: `ctamap_session=${'a'.repeat(43)}` },
  })).status, 403);
  // POST routes are gated too, before body parsing.
  assert.equal((await admin('/api/admin/messages/mail-retry', { method: 'POST', headers: {}, data: {} })).status, 403);
  assert.equal((await admin('/api/admin/messages/1/reply', { method: 'POST', headers: {}, data: { body: 'x' } })).status, 403);

  // Token shorter than the minimum fails closed.
  const weak = setup({ env: { CTA_ADMIN_TOKEN: 'too-short' } });
  assert.equal((await weak.admin('/api/admin/messages')).status, 403);
});

// ---- Public reply flow ----------------------------------------------------

test('公开回复：创建回复+入队发信、幂等重放、冲突 409，邮箱只从联系人表解析', async () => {
  const transport = makeTransport();
  const { sql, env, clues, admin } = setup({ env: replyMailEnv(transport) });
  const message = await clues('/api/clues/public', {
    method: 'POST', data: { body: '需要回复的留言', username: '留言访客', email: 'guest-reply@example.test' },
  });
  assert.equal(message.status, 201);
  const sourceKey = message.data.sourceKey;

  const first = await admin(`/api/admin/messages/${encodeURIComponent(sourceKey)}/reply`, {
    method: 'POST',
    headers: { ...ADMIN_HEADERS, 'Idempotency-Key': 'reply-key-1' },
    data: { body: '  感谢反馈，我们已核对。\n请留意后续更新。 ' },
  });
  assert.equal(first.status, 201, JSON.stringify(first.data));
  assert.equal(first.data.idempotentReplay, false);
  assert.equal(first.data.mailQueued, true);
  assert.equal(first.data.mail.status, 'sent');
  assert.match(first.data.replySourceKey, /^reply:[0-9a-f-]{36}$/);
  assert.equal(transport.calls.length, 1);
  const call = transport.calls[0];
  assert.equal(call.kind, 'public_message');
  assert.equal(call.to, 'guest-reply@example.test');
  assert.equal(call.templateId, 100201);
  assert.deepEqual(call.variables, { record: `新回复 ${first.data.replySourceKey}` });
  assert.equal(call.payload.TriggerType, 0);
  assert.deepEqual(call.payload.Destination, ['guest-reply@example.test']);
  assert.deepEqual(Object.keys(call.payload.Template.TemplateData ? JSON.parse(call.payload.Template.TemplateData) : {}), ['record']);
  assertNoLeak(call.variables, ['guest-reply@example.test'], 'public reply variables');

  const replyRow = sql.prepare(`SELECT parent_source_key,body,author,status,kind FROM public_clues
      WHERE source_key=?`).get(first.data.replySourceKey);
  assert.deepEqual({ ...replyRow }, {
    parent_source_key: sourceKey,
    body: '感谢反馈，我们已核对。\n请留意后续更新。',
    author: 'CTAmap 管理员',
    status: 'accepted',
    kind: 'clue',
  });
  const metab = sql.prepare(`SELECT target_source_key,idempotency_key,body_sha256 FROM guest_public_replies
      WHERE reply_source_key=?`).get(first.data.replySourceKey);
  assert.equal(metab.target_source_key, sourceKey);
  assert.equal(metab.idempotency_key, 'reply-key-1');
  assert.equal(metab.body_sha256.length, 64);
  const outbox = sql.prepare('SELECT * FROM guest_reply_mail_outbox').get();
  assert.equal(outbox.event_key, `v1:guest_reply:${first.data.replySourceKey}`);
  assert.equal(outbox.status, 'sent');
  assert.equal(outbox.provider_message_id, 'msg-synthetic-1');
  assert.equal(JSON.stringify(outbox).includes('guest-reply@example.test'), false, 'outbox stores no recipient');

  // Replay: same key + same body -> 200, no duplicate row, no second mail.
  const replay = await admin(`/api/admin/messages/${sourceKey}/reply`, {
    method: 'POST',
    headers: { ...ADMIN_HEADERS, 'Idempotency-Key': 'reply-key-1' },
    data: { body: '感谢反馈，我们已核对。\n请留意后续更新。' },
  });
  assert.equal(replay.status, 200);
  assert.equal(replay.data.idempotentReplay, true);
  assert.equal(replay.data.replySourceKey, first.data.replySourceKey);
  assert.equal(sql.prepare('SELECT count(*) n FROM guest_public_replies').get().n, 1);
  assert.equal(transport.calls.length, 1);

  // Same explicit key + different body -> 409.
  const conflict = await admin(`/api/admin/messages/${sourceKey}/reply`, {
    method: 'POST',
    headers: { ...ADMIN_HEADERS, 'Idempotency-Key': 'reply-key-1' },
    data: { body: '不同的回复正文' },
  });
  assert.equal(conflict.status, 409);

  // Numeric public id works too, and the derived idempotency key dedupes retries.
  const message2 = await clues('/api/clues/public', {
    method: 'POST', data: { body: '第二条留言', username: '第二位访客', email: 'second@example.test' },
  });
  assert.equal(message2.status, 201);
  const numeric2 = sql.prepare('SELECT id FROM public_clues WHERE source_key=?').get(message2.data.sourceKey).id;
  const derived1 = await admin(`/api/admin/messages/${numeric2}/reply`, {
    method: 'POST', data: { body: '派生幂等键回复' },
  });
  assert.equal(derived1.status, 201, JSON.stringify(derived1.data));
  assert.equal(derived1.data.mail.status, 'sent');
  assert.equal(transport.calls.length, 2);
  const derived2 = await admin(`/api/admin/messages/message%3A${message2.data.sourceKey.slice('message:'.length)}/reply`, {
    method: 'POST', data: { body: '派生幂等键回复' },
  });
  assert.equal(derived2.status, 200);
  assert.equal(derived2.data.idempotentReplay, true);
  assert.equal(derived2.data.replySourceKey, derived1.data.replySourceKey);
  assert.equal(transport.calls.length, 2, 'derived-key replay must not resend');
  assert.equal(sql.prepare('SELECT count(*) n FROM guest_public_replies').get().n, 2);

  const publicList = await clues('/api/clues/public?threads=1&limit=10&offset=0');
  assert.equal(publicList.status, 200);
  const keys = publicList.data.items.map((item) => item.sourceKey);
  assert.equal(keys.includes(sourceKey), true);
  assert.equal(keys.includes(first.data.replySourceKey), true);
  const parent = publicList.data.items.find((item) => item.sourceKey === sourceKey);
  assert.equal(parent.parentSourceKey, null);
  assertNoLeak(publicList.data, ['guest-reply@example.test'], 'public thread list');

  // Unknown target and malformed body.
  assert.equal((await admin('/api/admin/messages/message%3A00000000-0000-0000-0000-000000000000/reply', {
    method: 'POST', data: { body: '找不到' },
  })).status, 404);
  assert.equal((await admin(`/api/admin/messages/${sourceKey}/reply`, {
    method: 'POST', data: { body: '   ' },
  })).status, 400);
  assert.equal((await admin(`/api/admin/messages/${sourceKey}/reply`, {
    method: 'POST', data: { body: '带额外字段', email: 'attacker@example.test' },
  })).status, 400, 'cannot override recipient');
  assert.equal(transport.calls.length, 2, 'rejected requests never send mail');
});

// ---- Unconfigured / switch behaviour --------------------------------------

test('未配置邮件：回复仍落库入队 pending，绝不 fetch；显式开启后才发送', async () => {
  const originalFetch = globalThis.fetch;
  let fetchCalls = 0;
  globalThis.fetch = async () => {
    fetchCalls += 1;
    throw new Error('network must not be called while reply mail is unconfigured');
  };
  try {
    const { sql, env, clues, admin } = setup();
    const message = await clues('/api/clues/public', {
      method: 'POST', data: { body: '未配置邮件时留言', username: '访客丙', email: 'off@example.test' },
    });
    assert.equal(message.status, 201);
    const reply = await admin(`/api/admin/messages/${message.data.sourceKey}/reply`, {
      method: 'POST', data: { body: '未配置时也会保存回复' },
    });
    assert.equal(reply.status, 201);
    assert.equal(reply.data.mailQueued, true);
    assert.equal(reply.data.mail.status, 'pending');
    assert.equal(fetchCalls, 0);
    assert.equal(guestReplyMailConfigured(env), false);

    const retryOff = await admin('/api/admin/messages/mail-retry', { method: 'POST', data: {} });
    assert.equal(retryOff.status, 200);
    assert.equal(retryOff.data.attempted, false);
    assert.equal(retryOff.data.reason, 'transport_unconfigured');
    assert.equal(fetchCalls, 0);

    // AUTH_EMAIL_PROVIDER=tencent-ses alone must never enable guest reply mail.
    env.AUTH_EMAIL_PROVIDER = 'tencent-ses';
    assert.equal(guestReplyMailConfigured(env), false);
    const retryLegacy = await admin('/api/admin/messages/mail-retry', { method: 'POST', data: {} });
    assert.equal(retryLegacy.data.reason, 'transport_unconfigured');
    assert.equal(fetchCalls, 0);

    // Explicitly enable with an injected transport (no network), then retry sends.
    const transport = makeTransport();
    Object.assign(env, replyMailEnv(transport));
    assert.equal(guestReplyMailConfigured(env, 'public_message'), true);
    assert.equal(guestReplyMailConfigured(env, 'private_clue'), true);
    const retryOn = await admin('/api/admin/messages/mail-retry', { method: 'POST', data: {} });
    assert.equal(retryOn.status, 200);
    assert.equal(retryOn.data.attempted, true);
    assert.equal(retryOn.data.status, 'sent');
    assert.equal(transport.calls.length, 1);
    assert.equal(transport.calls[0].to, 'off@example.test');
    assert.equal(sql.prepare('SELECT status FROM guest_reply_mail_outbox').get().status, 'sent');
    assert.equal(fetchCalls, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('默认未配置的公开留言/私密回复不触发网络；guest 提交不调用外网 fetch', async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => { calls += 1; throw new Error('unexpected outbound fetch'); };
  try {
    const { clues, admin } = setup();
    const message = await clues('/api/clues/public', {
      method: 'POST', data: { body: '无外网留言', username: '访客丁', email: 'offline@example.test' },
    });
    assert.equal(message.status, 201);
    const remote = await admin('/api/admin/messages', { headers: ADMIN_HEADERS });
    assert.equal(remote.status, 200);
    assert.equal(remote.data.items.length, 1);
    assert.equal(remote.data.items[0].email, 'offline@example.test');
    assert.equal(calls, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

// ---- Private clue admin + private reply -----------------------------------

test('私密线索后台可见；私密回复只写私有表并发信给原联系人，绝不写 public_clues', async () => {
  const transport = makeTransport();
  const { sql, clues, admin } = setup({ env: replyMailEnv(transport) });
  const form = new FormData();
  form.append('description', '待核对的私有线索');
  form.append('name', '合成区划名');
  form.append('username', '线索访客');
  form.append('email', 'clue-guest@example.test');
  const created = await clues('/api/clues', { method: 'POST', form });
  assert.equal(created.status, 201);
  const clueId = created.data.id;

  const list = await admin('/api/admin/messages?kind=private');
  assert.equal(list.status, 200);
  assert.equal(list.data.items.length, 1);
  const item = list.data.items[0];
  assert.equal(item.id, clueId);
  assert.equal(item.username, '线索访客');
  assert.equal(item.email, 'clue-guest@example.test');
  assert.equal(item.status, 'pending');
  assert.equal(item.name, '合成区划名');
  assert.deepEqual(item.replies, []);

  const publicBefore = sql.prepare('SELECT count(*) n FROM public_clues').get().n;
  const reply = await admin(`/api/admin/messages/private/${clueId}/reply`, {
    method: 'POST',
    headers: { ...ADMIN_HEADERS, 'Idempotency-Key': 'private-key-1' },
    data: { body: '已收到您的线索，我们正在核对。\n感谢提供。' },
  });
  assert.equal(reply.status, 201, JSON.stringify(reply.data));
  assert.equal(reply.data.idempotentReplay, false);
  assert.equal(reply.data.mailQueued, true);
  assert.equal(reply.data.mail.status, 'sent');
  assert.match(reply.data.replyId, /^private-reply:[0-9a-f-]{36}$/);

  assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, publicBefore,
    'private reply must never be written to public_clues');
  assert.equal(sql.prepare("SELECT count(*) n FROM public_clues WHERE body LIKE '%已收到您的线索%'").get().n, 0);
  assert.equal(sql.prepare('SELECT status FROM web_clues WHERE id=?').get(clueId).status, 'pending');
  const stored = sql.prepare('SELECT clue_id,body FROM guest_clue_replies WHERE reply_id=?').get(reply.data.replyId);
  assert.equal(stored.clue_id, clueId);
  assert.equal(stored.body, '已收到您的线索，我们正在核对。\n感谢提供。');

  assert.equal(transport.calls.length, 1);
  const call = transport.calls[0];
  assert.equal(call.kind, 'private_clue');
  assert.equal(call.to, 'clue-guest@example.test');
  assert.equal(call.templateId, 100202);
  assert.deepEqual(call.variables, { reply: '已收到您的线索，我们正在核对。\n感谢提供。' });
  assertNoLeak(call.variables, ['clue-guest@example.test'], 'private reply variables');

  // Replay + conflict.
  const replay = await admin(`/api/admin/messages/private/${clueId}/reply`, {
    method: 'POST',
    headers: { ...ADMIN_HEADERS, 'Idempotency-Key': 'private-key-1' },
    data: { body: '已收到您的线索，我们正在核对。\n感谢提供。' },
  });
  assert.equal(replay.status, 200);
  assert.equal(replay.data.idempotentReplay, true);
  assert.equal(replay.data.replyId, reply.data.replyId);
  assert.equal(transport.calls.length, 1);
  const conflict = await admin(`/api/admin/messages/private/${clueId}/reply`, {
    method: 'POST',
    headers: { ...ADMIN_HEADERS, 'Idempotency-Key': 'private-key-1' },
    data: { body: '不同内容' },
  });
  assert.equal(conflict.status, 409);

  const listAfter = await admin('/api/admin/messages?kind=private');
  assert.equal(listAfter.data.items[0].replies.length, 1);
  assert.equal(listAfter.data.items[0].replies[0].replyId, reply.data.replyId);
  assert.equal(listAfter.data.items[0].replies[0].mailStatus, 'sent');

  // Public list never contains private clue or reply content.
  const publicList = await clues('/api/clues/public');
  assert.equal(publicList.data.items.length, 0);
  assertNoLeak(publicList.data, ['待核对的私有线索', '已收到您的线索'], 'public list');

  // Missing/malformed ids.
  assert.equal((await admin('/api/admin/messages/private/999999/reply', {
    method: 'POST', data: { body: '不存在' },
  })).status, 404);
  assert.equal((await admin('/api/admin/messages/private/abc/reply', {
    method: 'POST', data: { body: '不存在' },
  })).status, 404);

  // Legacy clue without contact: reply saved, no mail queued.
  sql.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at)
    VALUES(4242,'alice','旧私有无线索','pending','2025-01-01T00:00:00Z')`).run();
  const legacy = await admin('/api/admin/messages/private/4242/reply', {
    method: 'POST', data: { body: '旧线索回复' },
  });
  assert.equal(legacy.status, 201);
  assert.equal(legacy.data.mailQueued, false);
  assert.equal(legacy.data.mail, null);
  assert.equal(transport.calls.length, 1);
});

// ---- Delivery state machine + raw Tencent SES request ---------------------

test('模拟发送：retryable 退避后重试、unknown 不重发、过期 lease 转 unknown', async () => {
  let mode = 'retry';
  const transport = makeTransport(({ kind }, n) => {
    if (mode === 'retry') return { outcome: 'rejected', accepted: false, retryable: true, providerCode: 'RequestLimitExceeded' };
    if (mode === 'unknown') return { outcome: 'unknown', accepted: false, providerCode: 'Timeout' };
    return acceptedOutcome(n);
  });
  const { sql, env, clues, admin } = setup({ env: replyMailEnv(transport) });
  const message = await clues('/api/clues/public', {
    method: 'POST', data: { body: '重试留言', username: '重试访客', email: 'retry@example.test' },
  });
  const reply = await admin(`/api/admin/messages/${message.data.sourceKey}/reply`, {
    method: 'POST', data: { body: '重试回复正文' },
  });
  assert.equal(reply.status, 201);
  assert.equal(reply.data.mail.status, 'retryable');
  assert.equal(transport.calls.length, 1);
  let row = sql.prepare('SELECT status,attempt_count,next_attempt_at,last_error_code FROM guest_reply_mail_outbox').get();
  assert.equal(row.status, 'retryable');
  assert.equal(row.attempt_count, 1);
  assert.equal(row.last_error_code, 'RequestLimitExceeded');
  const firstNext = Date.parse(row.next_attempt_at);
  assert.ok(firstNext > Date.now());

  // Before next_attempt_at, nothing happens even with cooldown disabled.
  const early = await drainGuestReplyMail(env, { minIntervalMs: 0, now: Date.now() + 1000 });
  assert.equal(early.attempted, false);
  assert.equal(transport.calls.length, 1);

  // After backoff window with a working transport: retried once and sent.
  mode = 'ok';
  const sent = await drainGuestReplyMail(env, { minIntervalMs: 0, now: firstNext + 1000 });
  assert.equal(sent.attempted, true);
  assert.equal(sent.status, 'sent');
  assert.equal(transport.calls.length, 2);
  row = sql.prepare('SELECT status,attempt_count,provider_message_id FROM guest_reply_mail_outbox').get();
  assert.deepEqual({ ...row }, { status: 'sent', attempt_count: 2, provider_message_id: 'msg-synthetic-2' });

  // A second message whose delivery outcome is unknown must never be resent.
  mode = 'unknown';
  const message2 = await clues('/api/clues/public', {
    method: 'POST', data: { body: '未知结果留言', username: '未知访客', email: 'unknown@example.test' },
  });
  const reply2 = await admin(`/api/admin/messages/${message2.data.sourceKey}/reply`, {
    method: 'POST', data: { body: '未知结果回复' },
  });
  assert.equal(reply2.status, 201);
  assert.equal(reply2.data.mail.status, 'unknown');
  const callsAfterUnknown = transport.calls.length;
  const noResend = await drainGuestReplyMail(env, { minIntervalMs: 0, now: Date.now() + 10_000_000 });
  assert.equal(noResend.attempted, false);
  assert.equal(transport.calls.length, callsAfterUnknown);

  // Expired sending lease becomes terminal unknown (never blind-resent).
  const nowIso = new Date().toISOString();
  sql.prepare(`INSERT INTO guest_reply_mail_outbox(
      event_key,ref,target_kind,target_id,status,attempt_count,max_attempts,next_attempt_at,
      lease_until,provider_message_id,last_error_code,created_at,updated_at,sent_at
    ) VALUES(?,?,?,?,'sending',1,5,NULL,?,NULL,NULL,?,?,NULL)`).run(
    'v1:guest_reply:reply:00000000-0000-0000-0000-000000000001',
    'reply:00000000-0000-0000-0000-000000000001',
    'public_message', 'message:00000000-0000-0000-0000-000000000002',
    '2020-01-01T00:00:00.000Z', nowIso, nowIso,
  );
  const expired = await drainGuestReplyMail(env, { minIntervalMs: 0 });
  assert.equal(expired.attempted, false, 'expired lease row is terminal unknown, not claimed');
  const leaseRow = sql.prepare("SELECT status,last_error_code FROM guest_reply_mail_outbox WHERE ref='reply:00000000-0000-0000-0000-000000000001'").get();
  assert.deepEqual({ ...leaseRow }, { status: 'unknown', last_error_code: 'lease_expired_unknown' });
  assert.equal(transport.calls.length, callsAfterUnknown);
});

test('真实腾讯云 SES 请求：固定域名/版本/模板变量，只发单变量且不泄邮箱密钥', async () => {
  const originalFetch = globalThis.fetch;
  const fetchCalls = [];
  const logs = [];
  const originalError = console.error;
  console.error = (...args) => { logs.push(args.map((value) => String(value)).join(' ')); };
  globalThis.fetch = async (url, options) => {
    fetchCalls.push({ url: String(url), options });
    return Response.json({ Response: { MessageId: 'msg-tencent-syn-1', RequestId: 'req-tencent-syn-1' } });
  };
  try {
    const { sql, clues, admin } = setup({ env: replyMailEnv(null) });
    const message = await clues('/api/clues/public', {
      method: 'POST', data: { body: '真实请求形状留言', username: '形状访客', email: 'shape@example.test' },
    });
    const reply = await admin(`/api/admin/messages/${message.data.sourceKey}/reply`, {
      method: 'POST', data: { body: '形状回复正文' },
    });
    assert.equal(reply.status, 201, JSON.stringify(reply.data));
    assert.equal(reply.data.mail.status, 'sent');
    assert.equal(fetchCalls.length, 1);
    const { url, options } = fetchCalls[0];
    assert.equal(url, 'https://ses.tencentcloudapi.com/');
    assert.equal(options.method, 'POST');
    assert.equal(options.redirect, 'error');
    const headers = options.headers;
    assert.equal(headers['X-TC-Action'], 'SendEmail');
    assert.equal(headers['X-TC-Version'], '2020-10-02');
    assert.equal(headers['X-TC-Region'], 'ap-guangzhou');
    assert.equal(headers['Content-Type'], 'application/json; charset=utf-8');
    assert.match(headers.Authorization, /^TC3-HMAC-SHA256 Credential=synthetic-id-not-a-secret\/\d{4}-\d{2}-\d{2}\/ses\/tc3_request, SignedHeaders=content-type;host, Signature=[0-9a-f]{64}$/);
    const payload = JSON.parse(options.body);
    assert.deepEqual(payload.Destination, ['shape@example.test']);
    assert.equal(payload.FromEmailAddress, 'CTAmap <noreply@example.test>');
    assert.equal(payload.Subject, 'CTAmap 留言回复通知');
    assert.equal(payload.TriggerType, 0);
    assert.equal(payload.Template.TemplateID, 100201);
    assert.deepEqual(JSON.parse(payload.Template.TemplateData), { record: `新回复 ${reply.data.replySourceKey}` });
    assert.equal(options.body.includes('形状回复正文'), false, 'public notice must not carry reply text');
    assert.equal(JSON.stringify(payload.Template.TemplateData).includes('shape@example.test'), false);

    const outbox = sql.prepare('SELECT status,provider_message_id,attempt_count FROM guest_reply_mail_outbox').get();
    assert.deepEqual({ ...outbox }, { status: 'sent', provider_message_id: 'msg-tencent-syn-1', attempt_count: 1 });

    // Private reply uses its own template and carries only the bounded reply text.
    const form = new FormData();
    form.append('description', '私密线索真实请求');
    form.append('username', '私密访客');
    form.append('email', 'private-shape@example.test');
    const clue = await clues('/api/clues', { method: 'POST', form });
    assert.equal(clue.status, 201);
    const privateReply = await admin(`/api/admin/messages/private/${clue.data.id}/reply`, {
      method: 'POST', data: { body: '私密回复正文\n第二行' },
    });
    assert.equal(privateReply.status, 201, JSON.stringify(privateReply.data));
    assert.equal(fetchCalls.length, 2);
    const privatePayload = JSON.parse(fetchCalls[1].options.body);
    assert.equal(privatePayload.Subject, 'CTAmap 线索回复通知');
    assert.equal(privatePayload.Template.TemplateID, 100202);
    assert.deepEqual(JSON.parse(privatePayload.Template.TemplateData), { reply: '私密回复正文\n第二行' });
    assert.deepEqual(privatePayload.Destination, ['private-shape@example.test']);

    const logText = logs.join('\n');
    for (const secret of ['synthetic-key-not-a-secret', 'shape@example.test', 'private-shape@example.test', '形状回复正文', '私密回复正文']) {
      assert.equal(logText.includes(secret), false, `logs must not contain ${secret}`);
    }
  } finally {
    globalThis.fetch = originalFetch;
    console.error = originalError;
  }
});

test('模板未配置/收件人不在允许名单：fail closed，保持待发或不发且不访问网络', async () => {
  // Only the public template is configured; private clue replies stay pending.
  const transport = makeTransport();
  const publicOnly = replyMailEnv(transport);
  delete publicOnly.TENCENT_SES_PRIVATE_REPLY_TEMPLATE_ID;
  const { sql, env, clues, admin } = setup({ env: publicOnly });
  assert.equal(guestReplyMailConfigured(env, 'public_message'), true);
  assert.equal(guestReplyMailConfigured(env, 'private_clue'), false);
  const form = new FormData();
  form.append('description', '模板缺失的私密线索');
  form.append('username', '模板访客');
  form.append('email', 'template@example.test');
  const clue = await clues('/api/clues', { method: 'POST', form });
  assert.equal(clue.status, 201);
  const reply = await admin(`/api/admin/messages/private/${clue.data.id}/reply`, {
    method: 'POST', data: { body: '缺少私密模板时排队' },
  });
  assert.equal(reply.status, 201);
  assert.equal(reply.data.mailQueued, true);
  assert.equal(reply.data.mail.status, 'pending');
  assert.equal(transport.calls.length, 0);
  const retry = await admin('/api/admin/messages/mail-retry', { method: 'POST', data: {} });
  assert.equal(retry.data.attempted, false);
  assert.equal(transport.calls.length, 0);
  assert.equal(sql.prepare('SELECT status FROM guest_reply_mail_outbox').get().status, 'pending');

  // Allowed-recipient allowlist mismatch: no send, terminal failed with safe code.
  const originalFetch = globalThis.fetch;
  let fetches = 0;
  globalThis.fetch = async () => { fetches += 1; return Response.json({ Response: {} }); };
  try {
    const allowListed = setup({
      env: replyMailEnv(null, { TENCENT_SES_ALLOWED_RECIPIENTS: 'only-allowed@example.test' }),
    });
    const msg = await allowListed.clues('/api/clues/public', {
      method: 'POST', data: { body: '名单外留言', username: '名单外', email: 'blocked@example.test' },
    });
    const reply2 = await allowListed.admin(`/api/admin/messages/${msg.data.sourceKey}/reply`, {
      method: 'POST', data: { body: '名单外回复' },
    });
    assert.equal(reply2.status, 201);
    assert.equal(reply2.data.mail.status, 'failed');
    assert.equal(fetches, 0);
    const row = allowListed.sql.prepare('SELECT status,last_error_code FROM guest_reply_mail_outbox').get();
    assert.deepEqual({ ...row }, { status: 'failed', last_error_code: 'TargetNotConfigured' });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('管理列表契约：分页、字段白名单与 kind 校验', async () => {
  const transport = makeTransport();
  const { sql, clues, admin } = setup({ env: replyMailEnv(transport) });
  for (let i = 1; i <= 3; i += 1) {
    const res = await clues('/api/clues/public', {
      method: 'POST', data: { body: `分页留言 ${i}`, username: `访客${i}`, email: `p${i}@example.test` },
    });
    assert.equal(res.status, 201);
  }
  const page1 = await admin('/api/admin/messages?limit=2');
  assert.equal(page1.status, 200);
  assert.equal(page1.data.items.length, 2);
  assert.equal(typeof page1.data.nextBefore, 'number');
  const cursor = page1.data.nextBefore;
  const page2 = await admin(`/api/admin/messages?limit=2&before=${cursor}`);
  assert.equal(page2.status, 200);
  assert.equal(page2.data.items.length, 1);
  assert.equal(page2.data.nextBefore, null);
  const allIds = [...page1.data.items, ...page2.data.items].map((item) => item.id);
  assert.equal(new Set(allIds).size, 3);
  const item = page1.data.items[0];
  assert.deepEqual(Object.keys(item).sort(), [
    'author', 'body', 'createdAt', 'email', 'id', 'replies', 'source', 'sourceKey', 'status', 'time', 'username',
  ].sort());

  for (const bad of [
    '/api/admin/messages?kind=other',
    '/api/admin/messages?limit=0',
    '/api/admin/messages?limit=101',
    '/api/admin/messages?before=0',
    '/api/admin/messages?before=abc',
    '/api/admin/messages?unknown=1',
  ]) {
    assert.equal((await admin(bad)).status, 400, bad);
  }
  assert.equal((await admin('/api/admin/messages', { method: 'POST', data: {} })).status, 405);
  assert.equal((await admin('/api/admin/messages/unknown/path')).status, 404);
  assert.equal(sql.prepare('SELECT count(*) n FROM guest_message_contacts').get().n, 3);
  assert.equal(GUEST_REPLY_MAIL.MAX_REPLY_TEXT, 2000);
});
