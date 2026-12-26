import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash, randomUUID } from 'node:crypto';
import { handleClues } from './clues.mjs';
import worker from './worker.mjs';
import {
  OWNER_NOTIFICATION,
  drainOwnerNotifications,
  prepareOwnerNotification,
} from './owner-notifications.mjs';

const CLUES_SQL = readFileSync(new URL('./clues.sql', import.meta.url), 'utf8');
const NOTIFY_SQL = readFileSync(new URL('./migrations/007_owner_notifications.sql', import.meta.url), 'utf8');
const GUEST_SQL = readFileSync(new URL('./migrations/011_guest_messages.sql', import.meta.url), 'utf8');
const SCHEMA_SQL = readFileSync(new URL('./schema.sql', import.meta.url), 'utf8');
const ORIGIN = 'https://example.test';
const OWNER = 'owner-notify@example.test';
const TOKENS = { alice: 'a', bob: 'b', reviewer: 'r', admin: 'm' };
const PNG = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x01, 0x02]);
const PDF = new TextEncoder().encode('%PDF-1.4\n%%EOF\n');

function mockR2() {
  const objects = new Map();
  return {
    objects,
    async put(key, value, options = {}) {
      const bytes = value instanceof Uint8Array ? new Uint8Array(value) : new Uint8Array(value);
      objects.set(key, { bytes, httpMetadata: options.httpMetadata });
    },
    async get(key) {
      const item = objects.get(key);
      if (!item) return null;
      return {
        size: item.bytes.length,
        httpMetadata: item.httpMetadata,
        async arrayBuffer() { return item.bytes.slice().buffer; },
        async text() { return new TextDecoder().decode(item.bytes); },
      };
    },
    async delete(key) { return objects.delete(key); },
  };
}

function acceptedOutcome(n = 1) {
  return {
    ok: true,
    provider: 'tencent-ses',
    purpose: 'owner-notice',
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

function rejectedOutcome({ retryable = false, code = 'SavedSyntheticRejected' } = {}) {
  return {
    ok: false,
    provider: 'tencent-ses',
    purpose: 'owner-notice',
    outcome: 'rejected',
    accepted: false,
    deliveryVerified: false,
    httpStatus: retryable ? 429 : 400,
    providerCode: code,
    rateLimited: retryable,
    retryable,
    messageId: null,
    requestId: null,
  };
}

function unknownOutcome(code = 'Timeout') {
  return {
    ok: false,
    provider: 'tencent-ses',
    purpose: 'owner-notice',
    outcome: 'unknown',
    accepted: false,
    deliveryVerified: false,
    httpStatus: 0,
    providerCode: code,
    rateLimited: false,
    retryable: false,
    messageId: null,
    requestId: null,
  };
}

function makeTransport(handler) {
  const calls = [];
  return {
    calls,
    async send(payload, meta = {}) {
      calls.push({
        payload: JSON.parse(JSON.stringify(payload)),
        to: meta.to,
        eventKey: meta.eventKey,
        eventType: meta.eventType,
        recordId: meta.recordId,
        hasSignal: Boolean(meta.signal),
      });
      if (handler) return await handler(payload, meta, calls.length);
      return acceptedOutcome(calls.length);
    },
  };
}

function notifyEnv(transport, extra = {}) {
  return {
    OWNER_NOTIFY_EMAIL: OWNER,
    ...(transport ? { OWNER_NOTIFICATION_TRANSPORT: transport } : {}),
    ...extra,
  };
}

function setup(options = {}) {
  const sql = new DatabaseSync(':memory:');
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER);
    CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);`);
  if (options.applyClues !== false) {
    sql.exec(CLUES_SQL);
    sql.exec(CLUES_SQL);
    sql.exec(GUEST_SQL);
    sql.exec(GUEST_SQL);
  }
  if (options.applyNotify !== false) {
    sql.exec(NOTIFY_SQL);
    sql.exec(NOTIFY_SQL);
  }

  const state = {
    ambiguousCommitOnce: Boolean(options.ambiguousCommitOnce),
    batchFailBeforeOnce: Boolean(options.batchFailBeforeOnce),
    failOutboxBatchOnce: Boolean(options.failOutboxBatchOnce),
    failOutboxDirectOnce: Boolean(options.failOutboxDirectOnce),
    failClueInsertAlways: Boolean(options.failClueInsertAlways),
    failPublicInsertAlways: Boolean(options.failPublicInsertAlways),
  };

  function baseFault(query) {
    if (state.failClueInsertAlways && query.includes('INSERT INTO web_clues')) {
      const error = new Error('simulated clue insert failure');
      error.name = 'D1Error';
      throw error;
    }
    if (state.failPublicInsertAlways && query.includes('INSERT INTO public_clues')) {
      const error = new Error('simulated public insert failure');
      error.name = 'D1Error';
      throw error;
    }
  }

  function directFault(query) {
    baseFault(query);
    if (state.failOutboxDirectOnce && query.includes('owner_notification_outbox')) {
      state.failOutboxDirectOnce = false;
      throw new Error('simulated outbox direct failure');
    }
  }

  function runBatch(statements) {
    sql.exec('BEGIN');
    try {
      const results = [];
      for (const statement of statements) {
        if (state.failOutboxBatchOnce && statement.query.includes('owner_notification_outbox')) {
          state.failOutboxBatchOnce = false;
          throw new Error('simulated outbox batch statement failure');
        }
        baseFault(statement.query);
        const result = sql.prepare(statement.query).run(...statement.params);
        results.push({ success: true, meta: { changes: Number(result.changes) }, results: [] });
      }
      sql.exec('COMMIT');
      return results;
    } catch (error) {
      try { sql.exec('ROLLBACK'); } catch { /* ignore */ }
      throw error;
    }
  }

  const db = {
    prepare(query) {
      const statement = {
        query,
        params: [],
        bind(...params) { this.params = params; return this; },
        async first() {
          directFault(query);
          const row = sql.prepare(query).get(...this.params);
          return row === undefined ? null : row;
        },
        async all() {
          directFault(query);
          return { results: sql.prepare(query).all(...this.params) };
        },
        async run() {
          directFault(query);
          const result = sql.prepare(query).run(...this.params);
          return { success: true, meta: { changes: Number(result.changes) }, results: [] };
        },
      };
      return statement;
    },
    async batch(statements) {
      if (!Array.isArray(statements)) throw new Error('batch statements required');
      if (state.ambiguousCommitOnce) {
        state.ambiguousCommitOnce = false;
        runBatch(statements);
        const error = new Error('ambiguous D1 failure after commit');
        error.name = 'D1Error';
        throw error;
      }
      if (state.batchFailBeforeOnce) {
        state.batchFailBeforeOnce = false;
        const error = new Error('simulated D1 failure before commit');
        error.name = 'D1Error';
        throw error;
      }
      return runBatch(statements);
    },
  };

  for (const [id, role, char] of [
    ['alice', 'user', 'a'], ['bob', 'user', 'b'], ['reviewer', 'reviewer', 'r'], ['admin', 'admin', 'm'],
  ]) {
    sql.prepare('INSERT INTO users VALUES(?,?,0)').run(id, role);
    sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
      createHash('sha256').update(char.repeat(43)).digest('hex'), id, '2099-01-01T00:00:00.000Z',
    );
    sql.prepare('INSERT INTO review_identity_keys VALUES(?,?)').run(id, `email:${id}@example.test`);
  }

  const env = {
    DB: db,
    PUBLIC_ORIGIN: ORIGIN,
    CLUE_FILES: mockR2(),
    DATA: {
      async get() { throw new Error('public DATA must not be used for clues'); },
      async put() { throw new Error('public DATA must not be used for clues'); },
    },
    ...(options.env || {}),
  };

  async function call(path, {
    method = 'GET', who, form, data, origin = ORIGIN, headers = {}, ctx = null, envOverride = env,
  } = {}) {
    const h = new Headers(headers);
    if (who) h.set('Cookie', `ctamap_session=${TOKENS[who].repeat(43)}`);
    let body;
    if (method === 'POST' && origin !== null) h.set('Origin', origin);
    if (form !== undefined) body = form;
    else if (data !== undefined) {
      h.set('Content-Type', 'application/json');
      const payload = (path === '/api/clues/public' && method === 'POST'
        && data && typeof data === 'object' && !Array.isArray(data)
        && data.username === undefined && data.email === undefined)
        ? { ...data, username: 'guest-user', email: 'guest@example.test' }
        : data;
      body = JSON.stringify(payload);
    }
    const response = await handleClues(new Request(`${ORIGIN}${path}`, { method, headers: h, body }), envOverride, ctx);
    assert.ok(response instanceof Response, `${method} ${path} must return a Response`);
    const type = response.headers.get('content-type') || '';
    const parsed = type.includes('application/json') ? await response.json() : null;
    return { status: response.status, data: parsed, headers: response.headers, response };
  }

  async function createClue(who, fields, file) {
    const form = new FormData();
    const merged = {
      username: who ? `member${who}` : 'guest-visitor',
      email: who ? `${who}@example.test` : 'guest-visitor@example.test',
      ...fields,
    };
    for (const [key, value] of Object.entries(merged)) {
      if (value !== undefined && value !== null) form.append(key, String(value));
    }
    if (file) form.append('file', new Blob([file.bytes], { type: file.type || 'application/octet-stream' }), file.name);
    return call('/api/clues', { method: 'POST', who, form });
  }

  return { sql, env, state, db, call, createClue };
}

async function captureServerLogs(fn) {
  const logs = [];
  const original = console.error;
  console.error = (...args) => { logs.push(args.map((value) => String(value)).join(' ')); };
  try {
    const result = await fn();
    const events = logs.flatMap((line) => {
      try {
        const value = JSON.parse(line);
        return value && typeof value === 'object' ? [value] : [];
      } catch { return []; }
    });
    return { result, logs, events };
  } finally {
    console.error = original;
  }
}

function seedOutbox(sql, {
  eventType = 'public_message_created',
  recordId = `message:${randomUUID()}`,
  status = 'pending',
  attemptCount = 0,
  maxAttempts = 5,
  nextAttemptAt = null,
  leaseUntil = null,
  createdAt = new Date().toISOString(),
  updatedAt = createdAt,
} = {}) {
  const eventKey = `v1:${eventType}:${recordId}`;
  sql.prepare(`INSERT INTO owner_notification_outbox(
      event_key,event_type,record_id,status,attempt_count,max_attempts,next_attempt_at,
      lease_until,provider_message_id,last_error_code,created_at,updated_at,sent_at
    ) VALUES(?,?,?,?,?,?,?,?,NULL,NULL,?,?,NULL)`).run(
    eventKey, eventType, recordId, status, attemptCount, maxAttempts,
    nextAttemptAt, leaseUntil, createdAt, updatedAt,
  );
  return { eventKey, recordId };
}

test('007 迁移可独立加法执行、幂等且不回填旧 308/历史资料', () => {
  // Standalone on an empty database (no 001-006, no clues schema present).
  const empty = new DatabaseSync(':memory:');
  try {
    empty.exec(NOTIFY_SQL);
    empty.exec(NOTIFY_SQL);
    const tables = empty.prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").all()
      .map((row) => row.name);
    assert.deepEqual(tables, ['owner_notification_outbox', 'sqlite_sequence']);
    assert.equal(empty.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0);
  } finally { empty.close(); }

  // On an existing clues database with legacy 308/public and historical private rows.
  const clues = new DatabaseSync(':memory:');
  try {
    clues.exec(CLUES_SQL);
    clues.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at,review_reason,reviewed_by,reviewed_at)
      VALUES(1,'alice','历史私有','accepted','2025-01-01T00:00:00Z','历史','reviewer','2025-01-02T00:00:00Z')`).run();
    clues.prepare(`INSERT INTO public_clues(source_key,parent_source_key,kind,body,author,status,created_at,published_at)
      VALUES('legacy:308:syn-1',NULL,'legacy','旧308留言','旧作者','accepted','2025-01-01T00:00:00Z','2025-01-01T00:00:00Z')`).run();
    const tablesBefore = clues.prepare("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all();
    const webBefore = clues.prepare('SELECT * FROM web_clues WHERE id=1').get();
    const publicBefore = clues.prepare("SELECT * FROM public_clues WHERE source_key='legacy:308:syn-1'").get();

    clues.exec(NOTIFY_SQL);
    assert.equal(clues.prepare("SELECT count(*) n FROM sqlite_master WHERE type='table' AND name='owner_notification_outbox'").get().n, 1);
    assert.equal(clues.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0,
      'migration must not backfill legacy 308 or historical rows');
    assert.deepEqual(clues.prepare('SELECT * FROM web_clues WHERE id=1').get(), webBefore);
    assert.deepEqual(clues.prepare("SELECT * FROM public_clues WHERE source_key='legacy:308:syn-1'").get(), publicBefore);
    clues.exec(NOTIFY_SQL);
    assert.equal(clues.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');

    const tablesAfter = clues.prepare("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all();
    const newNames = tablesAfter.filter((obj) => !tablesBefore.some((old) => old.name === obj.name)).map((obj) => obj.name);
    assert.ok(newNames.includes('owner_notification_outbox'));
    assert.equal(tablesAfter.filter((obj) => obj.type === 'trigger').length,
      tablesBefore.filter((obj) => obj.type === 'trigger').length, 'migration adds no clue triggers');
  } finally { clues.close(); }

  // Also additive on the main collaboration schema without requiring 005/006.
  const main = new DatabaseSync(':memory:');
  try {
    main.exec(SCHEMA_SQL);
    const before = main.prepare("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all();
    main.exec(NOTIFY_SQL);
    assert.equal(main.prepare("SELECT count(*) n FROM sqlite_master WHERE type='table' AND name='owner_notification_outbox'").get().n, 1);
    assert.equal(main.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0);
    const after = main.prepare("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all();
    for (const object of before) {
      assert.ok(after.some((row) => row.type === object.type && row.name === object.name),
        `existing object preserved: ${object.type} ${object.name}`);
    }
  } finally { main.close(); }
});


// ---- Guest isolation: submissions must never touch legacy owner mail ---------

test('访客提交（公开/私密/附件）绝不触发旧 owner 通知，旧会话也不得读回私密', async () => {
  for (const mode of ['public', 'private', 'attachment']) {
    const transport = makeTransport();
    const { sql, env, createClue, call } = setup({ env: notifyEnv(transport) });
    const secret = 'SECRET_GUEST_' + mode + '_13800000000 person@example.com';
    const { result, events } = await captureServerLogs(async () => {
      if (mode === 'public') {
        return await call('/api/clues/public', {
          method: 'POST', who: 'alice',
          data: { body: secret, source: 'SECRET_SOURCE', sourceUrl: 'https://evil.example/private' },
        });
      }
      const fields = { description: secret, source: 'SECRET_SOURCE', year: '1953', level: 'county', province: '110000' };
      if (mode === 'private') return await createClue('alice', fields);
      return await createClue('alice', fields, { bytes: PDF, name: 'evidence.pdf', type: 'application/pdf' });
    });
    assert.equal(result.status, 201, mode + ': ' + JSON.stringify(result.data));
    assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0, mode + ': no legacy outbox row');
    assert.equal(transport.calls.length, 0, mode + ': no owner mail');
    assert.equal(events.some((event) => String(event.event || '').startsWith('ctamap.owner_notification_')), false,
      mode + ': no owner notification log event');
    assert.equal(JSON.stringify(events).includes('SECRET_GUEST'), false);
    assert.equal(JSON.stringify(events).includes(OWNER), false);

    if (mode !== 'public') {
      const id = result.data.id;
      const owner = sql.prepare('SELECT owner FROM web_clues WHERE id=?').get(id).owner;
      assert.equal(owner.startsWith('guest:'), true, mode + ': no personal account owner');
      assert.equal((await call('/api/clues', { who: 'alice' })).status, 403, mode + ': old cookie is not a read grant');
    } else {
      const sourceKey = result.data.sourceKey;
      assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox WHERE record_id=?').get(sourceKey).n, 0);
      assert.equal(JSON.stringify(events).includes(sourceKey), false, 'guest message id never logged');
    }
  }
});

test('旧 owner 通知模块独立保留：单变量 record、固定收件、幂等事件 key', async () => {
  const transport = makeTransport();
  const { sql, env, db } = setup({ env: notifyEnv(transport) });
  const sourceKey = 'message:' + randomUUID();
  db.prepare("INSERT INTO public_clues(source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time," +
      "source,status,created_at,published_at) VALUES(?,NULL,NULL,NULL,'clue','x',NULL,NULL,NULL,'accepted',?,?)")
    .bind(sourceKey, new Date().toISOString(), new Date().toISOString()).run();

  const first = await prepareOwnerNotification(env, {
    eventType: OWNER_NOTIFICATION.EVENTS.PUBLIC_MESSAGE_CREATED,
    recordId: sourceKey,
    createdAt: new Date().toISOString(),
  });
  const second = await prepareOwnerNotification(env, {
    eventType: OWNER_NOTIFICATION.EVENTS.PUBLIC_MESSAGE_CREATED,
    recordId: sourceKey,
    createdAt: new Date().toISOString(),
  });
  assert.equal(first.eventKey, second.eventKey);
  assert.equal(first.queued, true);
  await db.batch([first.statement, second.statement]);
  assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 1);

  const sent = await drainOwnerNotifications(env, { minIntervalMs: 0 });
  assert.equal(sent.attempted, true);
  assert.equal(sent.status, 'sent');
  const call = transport.calls[0];
  assert.deepEqual(call.payload, { record: '新评论 ' + sourceKey });
  assert.deepEqual(Object.keys(call.payload), ['record']);
  assert.equal(call.to, OWNER, 'recipient only from server env');
  assert.equal(OWNER_NOTIFICATION.TEMPLATE_VARIABLE, 'record');
  const row = sql.prepare('SELECT event_key,status,attempt_count,provider_message_id FROM owner_notification_outbox').get();
  assert.deepEqual({ ...row }, {
    event_key: 'v1:public_message_created:' + sourceKey,
    status: 'sent', attempt_count: 1, provider_message_id: 'msg-synthetic-1',
  });
  assert.equal(JSON.stringify(row).includes(OWNER), false, 'recipient never persisted');

  const duplicate = await drainOwnerNotifications(env, { now: Date.now() + 10_000_000, minIntervalMs: 0 });
  assert.equal(duplicate.attempted, false);
  assert.equal(transport.calls.length, 1, 'one delivery only');
});

test('旧 owner 通知未配置/误配时不发信且不建待发事件', async () => {
  const originalFetch = globalThis.fetch;
  let fetches = 0;
  globalThis.fetch = async () => { fetches += 1; throw new Error('no network while unconfigured'); };
  try {
    const variants = [
      (transport) => ({ OWNER_NOTIFICATION_TRANSPORT: transport }), // disabled: no recipient env
      (transport) => ({ OWNER_NOTIFY_EMAIL: OWNER + ',attacker@example.test' }), // invalid recipient list
      () => ({ OWNER_NOTIFY_EMAIL: OWNER, AUTH_EMAIL_PROVIDER: 'tencent-ses' }), // transport config incomplete
    ];
    for (const buildEnv of variants) {
      const transport = makeTransport();
      const { sql, env: bound, db } = setup({ env: buildEnv(transport) });
      const sourceKey = 'message:' + randomUUID();
      db.prepare("INSERT INTO public_clues(source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time," +
          "source,status,created_at,published_at) VALUES(?,NULL,NULL,NULL,'clue','x',NULL,NULL,NULL,'accepted',?,?)")
        .bind(sourceKey, new Date().toISOString(), new Date().toISOString()).run();
      const prepared = await prepareOwnerNotification(bound, {
        eventType: OWNER_NOTIFICATION.EVENTS.PUBLIC_MESSAGE_CREATED, recordId: sourceKey,
      });
      assert.equal(prepared.queued, false);
      const drained = await drainOwnerNotifications(bound, { minIntervalMs: 0 });
      assert.equal(drained.attempted, false);
      assert.equal(transport.calls.length, 0);
      assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0,
        'no pending event is created for unconfigured deployments');
      assert.equal(fetches, 0, 'no outbound network');
    }
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('旧 owner 通知状态机：retryable 退避直达 failed、unknown 不重发、过期 lease 终止', async () => {
  {
    const transport = makeTransport(() => rejectedOutcome({ retryable: true, code: 'RequestLimitExceeded' }));
    const { sql, env } = setup({ env: notifyEnv(transport) });
    const seeded = seedOutbox(sql);
    assert.equal(sql.prepare('SELECT max_attempts FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey).max_attempts, 5);
    let row;
    const first = await drainOwnerNotifications(env, { minIntervalMs: 0 });
    assert.equal(first.attempted, true);
    row = sql.prepare('SELECT * FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey);
    assert.equal(row.status, 'retryable');
    assert.equal(row.attempt_count, 1);
    assert.ok(Date.parse(row.next_attempt_at) > Date.now());
    assert.equal((await drainOwnerNotifications(env)).reason, 'cooldown');
    let now = Date.parse(row.next_attempt_at);
    for (let attempt = 2; attempt <= 5; attempt += 1) {
      const result = await drainOwnerNotifications(env, { now, minIntervalMs: 0, timeoutMs: 100 });
      assert.equal(result.attempt, attempt);
      row = sql.prepare('SELECT * FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey);
      if (attempt < 5) now = Date.parse(row.next_attempt_at);
    }
    assert.equal(row.status, 'failed');
    assert.equal(row.attempt_count, 5);
    assert.equal((await drainOwnerNotifications(env, { now: now + 10000000, minIntervalMs: 0 })).attempted, false);
    assert.equal(transport.calls.length, 5);
  }
  {
    const transport = makeTransport(() => unknownOutcome('Timeout'));
    const { sql, env } = setup({ env: notifyEnv(transport) });
    const seeded = seedOutbox(sql);
    const result = await drainOwnerNotifications(env, { minIntervalMs: 0 });
    assert.equal(result.status, 'unknown');
    const row = sql.prepare('SELECT status,last_error_code FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey);
    assert.deepEqual({ ...row }, { status: 'unknown', last_error_code: 'Timeout' });
    assert.equal((await drainOwnerNotifications(env, { now: Date.now() + 10000000, minIntervalMs: 0 })).attempted, false);
    assert.equal(transport.calls.length, 1);
  }
  {
    const transport = makeTransport();
    const { sql, env } = setup({ env: notifyEnv(transport) });
    const old = new Date(Date.now() - 60000).toISOString();
    const seeded = seedOutbox(sql, { status: 'sending', attemptCount: 1, leaseUntil: old, updatedAt: old, createdAt: old });
    const result = await drainOwnerNotifications(env, { minIntervalMs: 0 });
    assert.equal(result.attempted, false);
    const row = sql.prepare('SELECT status,last_error_code FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey);
    assert.deepEqual({ ...row }, { status: 'unknown', last_error_code: 'lease_expired_unknown' });
    assert.equal(transport.calls.length, 0, 'expired lease is never blind-resent');
  }
});

test('旧 owner 通知的人工重试路由仍受权限约束（与访客提交解耦）', async () => {
  const transport = makeTransport();
  const { sql, call } = setup({ env: notifyEnv(transport) });
  const old = '2020-01-01T00:00:00.000Z';
  seedOutbox(sql, { status: 'retryable', attemptCount: 1, nextAttemptAt: old, updatedAt: old, createdAt: old });
  assert.equal((await call('/api/clues/owner-notifications/retry', { method: 'POST' })).status, 401);
  assert.equal((await call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'alice' })).status, 403);
  assert.equal((await call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'reviewer' })).status, 403);
  assert.equal((await call('/api/clues/owner-notifications/retry', {
    method: 'POST', who: 'admin', origin: 'https://evil.example',
  })).status, 403);
  assert.equal(transport.calls.length, 0);
  const admin = await call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'admin' });
  assert.equal(admin.status, 200, JSON.stringify(admin.data));
  assert.equal(admin.data.retry.attempted, true);
  assert.equal(admin.data.retry.status, 'sent');
  assert.equal('eventKey' in admin.data.retry, false);
  assert.equal('recordId' in admin.data.retry, false);
  assert.equal(transport.calls.length, 1);
});
