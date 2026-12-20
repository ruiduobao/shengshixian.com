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
      body = JSON.stringify(data);
    }
    const response = await handleClues(new Request(`${ORIGIN}${path}`, { method, headers: h, body }), envOverride, ctx);
    assert.ok(response instanceof Response, `${method} ${path} must return a Response`);
    const type = response.headers.get('content-type') || '';
    const parsed = type.includes('application/json') ? await response.json() : null;
    return { status: response.status, data: parsed, headers: response.headers, response };
  }

  async function createClue(who, fields, file) {
    const form = new FormData();
    for (const [key, value] of Object.entries(fields)) {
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

test('公开留言新写入：单变量 record、最小元数据、服务端唯一收件地址', async () => {
  const transport = makeTransport();
  const { sql, call } = setup({ env: notifyEnv(transport) });
  const secretBody = 'SECRET_COMMENT_BODY_13800000000 user@example.com';
  const { result: created, events } = await captureServerLogs(async () => await call('/api/clues/public', {
    method: 'POST', who: 'alice',
    data: {
      body: secretBody,
      author: 'SECRET_AUTHOR',
      source: 'SECRET_SOURCE',
      sourceUrl: 'https://evil.example/private',
    },
  }));
  assert.equal(created.status, 201, JSON.stringify(created.data));
  const sourceKey = created.data.sourceKey;
  assert.match(sourceKey, /^message:[0-9a-f-]{36}$/);

  assert.equal(transport.calls.length, 1);
  const sent = transport.calls[0];
  assert.deepEqual(sent.payload, { record: `新评论 ${sourceKey}` });
  assert.deepEqual(Object.keys(sent.payload), ['record']);
  assert.equal(sent.to, OWNER);
  assert.equal(sent.eventType, 'public_message_created');
  assert.equal(sent.recordId, sourceKey);
  const serialized = JSON.stringify(sent);
  for (const secret of [secretBody, 'SECRET_AUTHOR', 'SECRET_SOURCE', 'evil.example', '13800000000']) {
    assert.equal(serialized.includes(secret), false, `email payload must not contain ${secret}`);
  }
  assert.equal(OWNER_NOTIFICATION.TEMPLATE_VARIABLE, 'record');
  assert.equal(OWNER_NOTIFICATION.ENTRY_PATH, '/review/');
  assert.equal(OWNER_NOTIFICATION.FIXED_INSTRUCTION,
    '请在 CTAmap 管理入口核对这条记录的编号，按既有审核流程处理，向管理员汇报。');

  const row = sql.prepare('SELECT * FROM owner_notification_outbox').get();
  assert.equal(row.event_key, `v1:public_message_created:${sourceKey}`);
  assert.equal(row.status, 'sent');
  assert.equal(row.attempt_count, 1);
  assert.equal(row.provider_message_id, 'msg-synthetic-1');
  assert.equal(JSON.stringify(row).includes(OWNER), false, 'recipient is never persisted in outbox');

  const pub = await call('/api/clues/public');
  assert.equal(pub.status, 200);
  assert.equal(pub.data.items.some((item) => item.sourceKey === sourceKey), true);

  // Normal-path logs carry only event type, safe state and category; no ids/keys/recipient/MessageId.
  const deliveryLogs = events.filter((event) => event.event === 'ctamap.owner_notification_delivery.v1');
  assert.deepEqual(deliveryLogs, [{
    event: 'ctamap.owner_notification_delivery.v1',
    eventType: 'public_message_created',
    state: 'sent',
    attempt: 1,
    errorCode: null,
  }]);
  const logText = JSON.stringify(events);
  for (const sensitive of [sourceKey, OWNER, 'msg-synthetic-1', secretBody]) {
    assert.equal(logText.includes(sensitive), false, `logs must not contain ${sensitive}`);
  }
});

test('M2 Tencent transport 实际适配：只传单变量 record，目的地仅 OWNER_NOTIFY_EMAIL', async () => {
  const originalFetch = globalThis.fetch;
  const fetchCalls = [];
  globalThis.fetch = async (url, options) => {
    fetchCalls.push({ url: String(url), options });
    return Response.json({ Response: { MessageId: 'msg-m2-syn-1', RequestId: 'req-m2-syn-1' } });
  };
  try {
    const env = {
      AUTH_EMAIL_PROVIDER: 'tencent-ses',
      AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>',
      TENCENT_SES_SECRET_ID: 'synthetic-id-not-a-secret',
      TENCENT_SES_SECRET_KEY: 'synthetic-key-not-a-secret',
      TENCENT_SES_REGION: 'ap-guangzhou',
      TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID: '100092',
      OWNER_NOTIFY_EMAIL: OWNER,
    };
    const { sql, call } = setup({ env });
    const result = await call('/api/clues/public', {
      method: 'POST', who: 'alice',
      data: { body: '不要进入模板变量的私密正文', author: '不要进入变量', source: '不要进入变量' },
    });
    assert.equal(result.status, 201, JSON.stringify(result.data));
    assert.equal(fetchCalls.length, 1);
    assert.equal(fetchCalls[0].url, 'https://ses.tencentcloudapi.com/');
    const payload = JSON.parse(fetchCalls[0].options.body);
    assert.deepEqual(payload.Destination, [OWNER]);
    assert.equal(payload.Subject, 'CTAmap 站点通知');
    assert.equal(payload.TriggerType, 0);
    assert.equal(payload.Template.TemplateID, 100092);
    const data = JSON.parse(payload.Template.TemplateData);
    assert.deepEqual(data, { record: `新评论 ${result.data.sourceKey}` });
    assert.deepEqual(Object.keys(data), ['record']);
    assert.equal(payload.Template.TemplateData.includes('私密正文'), false);
    const row = sql.prepare('SELECT status,attempt_count,provider_message_id FROM owner_notification_outbox').get();
    assert.deepEqual({ ...row }, { status: 'sent', attempt_count: 1, provider_message_id: 'msg-m2-syn-1' });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('私有线索成功落库才触发：私有/公开投影/附件路径均只发 machine record', async () => {
  for (const mode of ['private', 'public', 'attachment']) {
    const transport = makeTransport();
    const { sql, env, createClue } = setup({ env: notifyEnv(transport) });
    const fields = {
      description: `SECRET_DESCRIPTION_${mode} 13800000000`,
      source: 'SECRET_SOURCE',
      year: '1953',
      level: 'county',
      province: '110000',
      featureId: 'syn-feature',
      name: '合成地名',
    };
    if (mode === 'public') {
      fields.publicRelease = '1';
      fields.publicBody = 'SECRET_PUBLIC_BODY';
      fields.publicAuthor = 'SECRET_PUBLIC_AUTHOR';
    }
    if (mode === 'attachment') fields.description += ' with-file';
    const file = mode === 'attachment' ? { bytes: PDF, name: 'evidence.pdf', type: 'application/pdf' } : undefined;
    const created = await createClue('alice', fields, file);
    assert.equal(created.status, 201, `${mode}: ${JSON.stringify(created.data)}`);
    const id = created.data.id;
    assert.equal(transport.calls.length, 1, mode);
    const sent = transport.calls[0];
    assert.deepEqual(sent.payload, { record: `新线索 ${id}` });
    assert.equal(sent.to, OWNER);
    assert.equal(sent.eventType, 'private_clue_created');
    assert.equal(JSON.stringify(sent).includes('SECRET_'), false, `${mode}: no user/private fields`);

    const clueRow = sql.prepare('SELECT id,owner,description FROM web_clues WHERE id=?').get(id);
    assert.equal(clueRow.owner, 'alice');
    assert.equal(clueRow.description.includes(`SECRET_DESCRIPTION_${mode}`), true);
    if (mode === 'public') {
      const pub = sql.prepare('SELECT status,clue_id FROM public_clues WHERE clue_id=?').get(id);
      assert.deepEqual({ ...pub }, { status: 'pending', clue_id: id });
    }
    if (mode === 'attachment') {
      assert.equal(env.CLUE_FILES.objects.size, 1);
      assert.equal(sql.prepare('SELECT file_name FROM web_clues WHERE id=?').get(id).file_name, 'evidence.pdf');
    }
    const outbox = sql.prepare('SELECT event_type,record_id,status,attempt_count FROM owner_notification_outbox').all();
    assert.deepEqual(outbox.map((item) => ({ ...item })), [{
      event_type: 'private_clue_created', record_id: String(id), status: 'sent', attempt_count: 1,
    }]);
  }
});

test('D1 batch 模糊失败不重复插入：公开留言与私有线索按唯一记录重读', async () => {
  // Public message: batch commits then throws; recovery re-reads source_key.
  {
    const transport = makeTransport();
    const { sql, state, call } = setup({ env: notifyEnv(transport), ambiguousCommitOnce: true });
    const created = await call('/api/clues/public', {
      method: 'POST', who: 'alice', data: { body: '模糊失败留言' },
    });
    assert.equal(created.status, 201, JSON.stringify(created.data));
    assert.equal(state.ambiguousCommitOnce, false);
    assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 1);
    assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 1);
    assert.equal(transport.calls.length, 1);
    assert.equal(sql.prepare('SELECT status FROM owner_notification_outbox').get().status, 'sent');
  }
  // Private clue with public projection: batch commits then throws; recovery re-reads explicit id + public row.
  {
    const transport = makeTransport();
    const { sql, createClue } = setup({ env: notifyEnv(transport), ambiguousCommitOnce: true });
    const created = await createClue('alice', {
      description: '模糊失败私有线索', year: '1955', level: 'county', province: '110000',
      publicRelease: '1', publicBody: '公开投影',
    });
    assert.equal(created.status, 201, JSON.stringify(created.data));
    assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 1);
    assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 1);
    assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 1);
    assert.equal(transport.calls.length, 1);
  }
  // Batch failed before commit: retry main statements only, reusing explicit clue id, no duplicate.
  {
    const transport = makeTransport();
    const { sql, createClue } = setup({ env: notifyEnv(transport), batchFailBeforeOnce: true });
    const created = await createClue('alice', { description: '未提交失败后重试', year: '1956', level: 'county' });
    assert.equal(created.status, 201, JSON.stringify(created.data));
    assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 1);
    assert.equal(sql.prepare('SELECT id FROM web_clues').get().id, created.data.id);
    assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 1);
    assert.equal(transport.calls.length, 1);
  }
});

test('outbox 写失败/通知异常不丢投稿，且留可检查状态', async () => {
  // Outbox statement fails in batch and direct fallback fails: message still saved.
  {
    const transport = makeTransport();
    const { sql, call } = setup({
      env: notifyEnv(transport), failOutboxBatchOnce: true, failOutboxDirectOnce: true,
    });
    const { result, events } = await captureServerLogs(async () => await call('/api/clues/public', {
      method: 'POST', who: 'alice', data: { body: '通知故障不能丢留言' },
    }));
    assert.equal(result.status, 201, JSON.stringify(result.data));
    assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 1);
    assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0);
    assert.equal(transport.calls.length, 0);
    const failed = events.find((event) => event.event === 'ctamap.owner_notification_enqueue_failed.v1');
    assert.deepEqual(failed, {
      event: 'ctamap.owner_notification_enqueue_failed.v1',
      eventType: 'public_message_created',
      state: 'not_queued',
      cause: 'Error',
    });
    assert.equal(JSON.stringify(events).includes(result.data.sourceKey), false);
  }
  // Private clue with attachment: real clue insert failure still cleans R2 attachment and outbox has no row.
  {
    const transport = makeTransport();
    const { sql, env, createClue } = setup({
      env: notifyEnv(transport), failClueInsertAlways: true,
    });
    const result = await createClue('alice', { description: '失败清理附件', year: '1958' },
      { bytes: PNG, name: 'pic.png', type: 'image/png' });
    assert.equal(result.status, 503);
    assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 0);
    assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0);
    assert.equal(env.CLUE_FILES.objects.size, 0);
    assert.equal(transport.calls.length, 0);
  }
});

test('旧 308、历史行、审核/撤下与无新投稿的重试不触发邮件', async () => {
  const transport = makeTransport();
  const { sql, call } = setup({ env: notifyEnv(transport) });
  sql.prepare(`INSERT INTO public_clues(source_key,parent_source_key,kind,body,author,status,created_at,published_at)
    VALUES('legacy:308:syn-308',NULL,'legacy','旧 308 留言','旧作者','accepted','2025-01-01T00:00:00Z','2025-01-01T00:00:00Z')`).run();
  sql.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at,review_reason,reviewed_by,reviewed_at)
    VALUES(77,'alice','历史已审私有','accepted','2025-01-01T00:00:00Z','旧','reviewer','2025-01-02T00:00:00Z')`).run();
  sql.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at)
    VALUES(78,'alice','待审私有线索','pending','2025-01-01T00:00:00Z')`).run();

  const publicList = await call('/api/clues/public');
  assert.equal(publicList.status, 200);
  assert.equal(publicList.data.items.some((item) => item.sourceKey === 'legacy:308:syn-308'), true);
  const reviewList = await call('/api/clues?review=1', { who: 'reviewer' });
  assert.equal(reviewList.status, 200);
  const reviewed = await call('/api/clues/78/review', {
    method: 'POST', who: 'reviewer', data: { action: 'accept', reason: '通过' },
  });
  assert.equal(reviewed.status, 200);
  const removed = await call('/api/clues/public/legacy%3A308%3Asyn-308/remove', { method: 'POST', who: 'reviewer' });
  assert.equal(removed.status, 200);
  assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0);
  assert.equal(transport.calls.length, 0);

  // Protected retry when there is no pending outbox does nothing and sends nothing.
  const retry = await call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'admin' });
  assert.equal(retry.status, 200);
  assert.equal(retry.data.retry.attempted, false);
  assert.equal(transport.calls.length, 0);
});

test('未配置/误配/transport 未全：照常保存，不给历史建待发事件', async () => {
  // Disabled: no recipient env -> no outbox row, no send.
  {
    const transport = makeTransport();
    const { sql, call } = setup({ env: { OWNER_NOTIFICATION_TRANSPORT: transport } });
    const { result, events } = await captureServerLogs(async () => await call('/api/clues/public', {
      method: 'POST', who: 'alice', data: { body: '未启用通知' },
    }));
    assert.equal(result.status, 201);
    assert.equal(sql.prepare('SELECT count(*) n FROM owner_notification_outbox').get().n, 0);
    assert.equal(transport.calls.length, 0);
    const skipped = events.find((event) => event.event === 'ctamap.owner_notification_skipped.v1');
    assert.deepEqual(skipped, {
      event: 'ctamap.owner_notification_skipped.v1',
      eventType: 'public_message_created',
      state: 'not_queued',
      reason: 'disabled',
    });
    assert.equal('recordId' in skipped, false);
    assert.equal('eventKey' in skipped, false);
  }
  // Invalid recipient (comma list) -> terminal suppressed row, never pending; fixing env later does not resend history.
  {
    const transport = makeTransport();
    const { sql, env, call } = setup({
      env: notifyEnv(transport, { OWNER_NOTIFY_EMAIL: `${OWNER},attacker@example.test` }),
    });
    const created = await call('/api/clues/public', {
      method: 'POST', who: 'alice', data: { body: '误配收件地址' },
    });
    assert.equal(created.status, 201);
    assert.equal(transport.calls.length, 0);
    const row = sql.prepare('SELECT status,last_error_code FROM owner_notification_outbox').get();
    assert.deepEqual({ ...row }, { status: 'suppressed', last_error_code: 'invalid_recipient' });
    env.OWNER_NOTIFY_EMAIL = OWNER;
    const retry = await drainOwnerNotifications(env, { minIntervalMs: 0 });
    assert.equal(retry.attempted, false);
    assert.equal(transport.calls.length, 0, 'suppressed row must never become pending/sent');
  }
  // Missing M2 config -> transport_unconfigured suppressed row, no network.
  {
    const { sql, call } = setup({
      env: { OWNER_NOTIFY_EMAIL: OWNER, AUTH_EMAIL_PROVIDER: 'tencent-ses', PUBLIC_ORIGIN: ORIGIN },
    });
    const created = await call('/api/clues/public', {
      method: 'POST', who: 'alice', data: { body: 'transport 未配置' },
    });
    assert.equal(created.status, 201);
    const row = sql.prepare('SELECT status,last_error_code FROM owner_notification_outbox').get();
    assert.deepEqual({ ...row }, { status: 'suppressed', last_error_code: 'transport_unconfigured' });
  }
});

test('明确未受理：retryable 退避、冷却限流、最大次数后 failed', async () => {
  const transport = makeTransport(() => rejectedOutcome({ retryable: true, code: 'RequestLimitExceeded' }));
  const { sql, env, call } = setup({ env: notifyEnv(transport) });
  const created = await call('/api/clues/public', { method: 'POST', who: 'alice', data: { body: '限流重试' } });
  assert.equal(created.status, 201);
  assert.equal(transport.calls.length, 1);
  let row = sql.prepare('SELECT * FROM owner_notification_outbox').get();
  assert.equal(row.status, 'retryable');
  assert.equal(row.attempt_count, 1);
  assert.ok(row.next_attempt_at && Date.parse(row.next_attempt_at) > Date.now());
  assert.equal(row.last_error_code, 'RequestLimitExceeded');

  // Immediate drain is blocked by global cooldown; no tight retry loop.
  const immediate = await drainOwnerNotifications(env);
  assert.equal(immediate.attempted, false);
  assert.equal(immediate.reason, 'cooldown');
  assert.equal(transport.calls.length, 1);

  // Before next_attempt_at, nothing is claimed even with cooldown disabled.
  const early = await drainOwnerNotifications(env, {
    now: Date.parse(row.next_attempt_at) - 1, minIntervalMs: 0, timeoutMs: 100,
  });
  assert.equal(early.attempted, false);
  assert.equal(early.reason, 'empty');
  assert.equal(transport.calls.length, 1);

  // Drive to max attempts with synthetic clock beyond each backoff.
  let now = Date.parse(row.next_attempt_at);
  for (let attempt = 2; attempt <= 5; attempt += 1) {
    const result = await drainOwnerNotifications(env, { now, minIntervalMs: 0, timeoutMs: 100 });
    assert.equal(result.attempted, true, `attempt ${attempt}`);
    assert.equal(result.attempt, attempt);
    row = sql.prepare('SELECT * FROM owner_notification_outbox').get();
    if (attempt < 5) {
      assert.equal(row.status, 'retryable');
      assert.equal(row.attempt_count, attempt);
      now = Date.parse(row.next_attempt_at);
    }
  }
  assert.equal(row.status, 'failed');
  assert.equal(row.attempt_count, 5);
  const after = await drainOwnerNotifications(env, { now: now + 10_000_000, minIntervalMs: 0 });
  assert.equal(after.attempted, false);
  assert.equal(transport.calls.length, 5);
});

test('送达未知/超时/异常/租约过期：终止 unknown，绝不盲重发', async () => {
  // Provider returned unknown outcome.
  {
    const transport = makeTransport(() => unknownOutcome('Timeout'));
    const { sql, env, call } = setup({ env: notifyEnv(transport) });
    const created = await call('/api/clues/public', { method: 'POST', who: 'alice', data: { body: '未知结果' } });
    assert.equal(created.status, 201);
    let row = sql.prepare('SELECT status,attempt_count,last_error_code FROM owner_notification_outbox').get();
    assert.deepEqual({ ...row }, { status: 'unknown', attempt_count: 1, last_error_code: 'Timeout' });
    const again = await drainOwnerNotifications(env, { now: Date.now() + 10_000_000, minIntervalMs: 0 });
    assert.equal(again.attempted, false);
    assert.equal(transport.calls.length, 1);
  }
  // Thrown transport error without explicit not-accepted classification -> unknown, no retry.
  {
    const transport = makeTransport(() => { throw Object.assign(new Error('network'), { code: 'NetworkError' }); });
    const { sql, env, call } = setup({ env: notifyEnv(transport) });
    const created = await call('/api/clues/public', { method: 'POST', who: 'alice', data: { body: '异常结果' } });
    assert.equal(created.status, 201);
    const row = sql.prepare('SELECT status,attempt_count,last_error_code FROM owner_notification_outbox').get();
    assert.deepEqual({ ...row }, { status: 'unknown', attempt_count: 1, last_error_code: 'NetworkError' });
    const again = await drainOwnerNotifications(env, { now: Date.now() + 10_000_000, minIntervalMs: 0 });
    assert.equal(again.attempted, false);
    assert.equal(transport.calls.length, 1);
  }
  // Transport never resolves -> timeout becomes unknown; no second delivery.
  {
    const transport = makeTransport(() => new Promise(() => {}));
    const { sql, env } = setup({ env: notifyEnv(transport) });
    const seeded = seedOutbox(sql);
    const result = await drainOwnerNotifications(env, { timeoutMs: 25, minIntervalMs: 0 });
    assert.equal(result.attempted, true);
    assert.equal(result.status, 'unknown');
    assert.equal(result.errorCode, 'TimeoutUnknown');
    const row = sql.prepare('SELECT status,attempt_count,last_error_code FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey);
    assert.deepEqual({ ...row }, { status: 'unknown', attempt_count: 1, last_error_code: 'TimeoutUnknown' });
    const again = await drainOwnerNotifications(env, { now: Date.now() + 10_000_000, minIntervalMs: 0 });
    assert.equal(again.attempted, false);
    assert.equal(transport.calls.length, 1);
  }
  // Expired lease left in status='sending' is terminal unknown, not resent.
  {
    const transport = makeTransport();
    const { sql, env } = setup({ env: notifyEnv(transport) });
    const old = new Date(Date.now() - 60_000).toISOString();
    const seeded = seedOutbox(sql, {
      status: 'sending', attemptCount: 1, leaseUntil: old, updatedAt: old, createdAt: old,
    });
    const result = await drainOwnerNotifications(env, { minIntervalMs: 0 });
    assert.equal(result.attempted, false);
    const row = sql.prepare('SELECT status,last_error_code FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey);
    assert.deepEqual({ ...row }, { status: 'unknown', last_error_code: 'lease_expired_unknown' });
    assert.equal(transport.calls.length, 0);
  }
});

test('明确不可重试拒绝 -> failed，不产生循环重发', async () => {
  const transport = makeTransport(() => rejectedOutcome({ retryable: false, code: 'InvalidParameter' }));
  const { sql, env, call } = setup({ env: notifyEnv(transport) });
  const created = await call('/api/clues/public', { method: 'POST', who: 'alice', data: { body: '永久拒绝' } });
  assert.equal(created.status, 201);
  const row = sql.prepare('SELECT status,attempt_count,last_error_code FROM owner_notification_outbox').get();
  assert.deepEqual({ ...row }, { status: 'failed', attempt_count: 1, last_error_code: 'InvalidParameter' });
  const again = await drainOwnerNotifications(env, { now: Date.now() + 10_000_000, minIntervalMs: 0 });
  assert.equal(again.attempted, false);
  assert.equal(transport.calls.length, 1);
});

test('吞吐控制：连续投稿不连发，受保护管理员触发可处理无新投稿时的 retryable 记录', async () => {
  const transport = makeTransport((payload, meta, n) => (
    n === 1 ? rejectedOutcome({ retryable: true, code: 'RequestLimitExceeded' }) : acceptedOutcome(n)
  ));
  const { sql, call } = setup({ env: notifyEnv(transport) });
  const first = await call('/api/clues/public', { method: 'POST', who: 'alice', data: { body: '第一条' } });
  assert.equal(first.status, 201);
  const second = await call('/api/clues/public', { method: 'POST', who: 'bob', data: { body: '第二条' } });
  assert.equal(second.status, 201);
  assert.equal(transport.calls.length, 1, 'second submission must respect cooldown, not loop');
  const rows = sql.prepare('SELECT status,attempt_count FROM owner_notification_outbox ORDER BY id').all();
  assert.deepEqual(rows.map((item) => ({ ...item })), [
    { status: 'retryable', attempt_count: 1 },
    { status: 'pending', attempt_count: 0 },
  ]);

  // Fresh state: no further submissions; only an old retryable row awaits recovery.
  const triggerTransport = makeTransport();
  const trigger = setup({ env: notifyEnv(triggerTransport) });
  const old = '2020-01-01T00:00:00.000Z';
  const seeded = seedOutbox(trigger.sql, {
    status: 'retryable', attemptCount: 1, nextAttemptAt: old, updatedAt: old, createdAt: old,
  });
  const unauth = await trigger.call('/api/clues/owner-notifications/retry', { method: 'POST' });
  assert.equal(unauth.status, 401);
  const user = await trigger.call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'alice' });
  assert.equal(user.status, 403);
  const reviewer = await trigger.call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'reviewer' });
  assert.equal(reviewer.status, 403);
  const crossOrigin = await trigger.call('/api/clues/owner-notifications/retry', {
    method: 'POST', who: 'admin', origin: 'https://evil.example',
  });
  assert.equal(crossOrigin.status, 403);
  assert.equal(triggerTransport.calls.length, 0);

  const admin = await trigger.call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'admin' });
  assert.equal(admin.status, 200, JSON.stringify(admin.data));
  assert.equal(admin.data.retry.attempted, true);
  assert.equal(admin.data.retry.status, 'sent');
  assert.equal(admin.data.retry.eventType, 'public_message_created');
  assert.equal('eventKey' in admin.data.retry, false);
  assert.equal('recordId' in admin.data.retry, false);
  assert.equal(triggerTransport.calls.length, 1);
  const sentRow = trigger.sql.prepare('SELECT status,attempt_count FROM owner_notification_outbox WHERE event_key=?').get(seeded.eventKey);
  assert.deepEqual({ ...sentRow }, { status: 'sent', attempt_count: 2 });

  // Immediate second trigger is cooldown-bounded.
  const again = await trigger.call('/api/clues/owner-notifications/retry', { method: 'POST', who: 'admin' });
  assert.equal(again.status, 200);
  assert.equal(again.data.retry.attempted, false);
  assert.equal(again.data.retry.reason, 'cooldown');
  assert.equal(triggerTransport.calls.length, 1);
});

test('幂等事件 key：重复 prepare/写入不产生第二行、不二次发送', async () => {
  const transport = makeTransport();
  const { sql, env, db } = setup({ env: notifyEnv(transport) });
  const sourceKey = `message:${randomUUID()}`;
  db.prepare(`INSERT INTO public_clues(source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,
      source,status,created_at,published_at) VALUES(?,NULL,NULL,NULL,'clue','x',NULL,NULL,NULL,'accepted',?,?)`)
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
  const duplicate = await drainOwnerNotifications(env, { now: Date.now() + 10_000_000, minIntervalMs: 0 });
  assert.equal(duplicate.attempted, false);
  assert.equal(transport.calls.length, 1);
});

test('Worker 请求生命周期：ctx.waitUntil 存在时提交及时返回，后台完成后状态 sent', async () => {
  let resolveSend;
  const sendGate = new Promise((resolve) => { resolveSend = resolve; });
  const transport = makeTransport(async (payload, meta) => {
    await sendGate;
    return acceptedOutcome(1);
  });
  const { sql, env } = setup({ env: notifyEnv(transport) });
  const waitUntilTasks = [];
  const ctx = { waitUntil(promise) { waitUntilTasks.push(promise); } };
  const headers = new Headers({
    Cookie: `ctamap_session=${'a'.repeat(43)}`,
    Origin: ORIGIN,
    'Content-Type': 'application/json',
  });
  const request = new Request(`${ORIGIN}/api/clues/public`, {
    method: 'POST', headers, body: JSON.stringify({ body: '等待后台发送的留言' }),
  });
  const response = await worker.fetch(request, env, ctx);
  assert.equal(response.status, 201);
  assert.equal(waitUntilTasks.length, 1, 'worker ctx.waitUntil must own the bounded drain');
  assert.equal(transport.calls.length, 1);
  assert.equal(sql.prepare('SELECT status,attempt_count FROM owner_notification_outbox').get().status, 'sending');

  resolveSend();
  await Promise.all(waitUntilTasks);
  const row = sql.prepare('SELECT status,attempt_count FROM owner_notification_outbox').get();
  assert.deepEqual({ ...row }, { status: 'sent', attempt_count: 1 });
});
test('Worker 正常入口同一合成会话：公开留言和私有线索各唯一事件仅两次transport并验证公开/私有读回权限', async () => {
  const transport = makeTransport();
  const { sql, env } = setup({ env: notifyEnv(transport) });
  const waitUntilTasks = [];
  const ctx = { waitUntil(promise) { waitUntilTasks.push(Promise.resolve(promise)); } };
  const flushWaitUntil = async () => {
    while (waitUntilTasks.length) await Promise.all(waitUntilTasks.splice(0));
  };
  const cookieFor = (who) => 'ctamap_session=' + TOKENS[who].repeat(43);
  const workerFetch = async (path, { method = 'GET', cookie, headers = {}, body } = {}) => {
    const h = new Headers(headers);
    if (cookie) h.set('Cookie', cookie);
    if (method === 'POST') {
      if (!h.has('Origin')) h.set('Origin', ORIGIN);
      h.set('Sec-Fetch-Site', 'same-origin');
      if (!h.has('Referer')) h.set('Referer', ORIGIN + '/');
    }
    return worker.fetch(new Request(`${ORIGIN}${path}`, { method, headers: h, body }), env, ctx);
  };

  // One public message through normal Worker entry using alice's synthetic session.
  const publicBody = '合成公开留言_可公开_仅测试';
  let res = await workerFetch('/api/clues/public', {
    method: 'POST',
    cookie: cookieFor('alice'),
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ body: publicBody, author: '合成公开作者' }),
  });
  assert.equal(res.status, 201, await res.clone().text());
  const publicData = await res.json();
  assert.match(publicData.sourceKey, /^message:[0-9a-f-]{36}$/);
  await flushWaitUntil();
  assert.equal(transport.calls.length, 1, 'public message must produce one transport call');
  const firstCall = transport.calls[0];
  assert.equal(firstCall.eventType, 'public_message_created');
  assert.equal(firstCall.recordId, publicData.sourceKey);
  assert.deepEqual(firstCall.payload, { record: '新评论 ' + publicData.sourceKey });
  assert.equal(firstCall.to, OWNER);

  // One private clue through normal Worker entry using the same alice synthetic session.
  const privateDescription = '合成私有线索正文_不可公开_仅测试';
  const form = new FormData();
  for (const [key, value] of Object.entries({
    description: privateDescription,
    source: '合成私有来源_仅测试',
    year: '1953',
    level: 'county',
    province: '110000',
    featureId: 'syn-feature',
    name: '合成地名',
  })) form.append(key, value);
  res = await workerFetch('/api/clues', { method: 'POST', cookie: cookieFor('alice'), body: form });
  assert.equal(res.status, 201, await res.clone().text());
  const privateData = await res.json();
  assert.ok(Number.isSafeInteger(Number(privateData.id)) && Number(privateData.id) > 0);
  await flushWaitUntil();
  // Normal 60s drain cooldown leaves the second event pending, not lost or duplicated.
  assert.equal(transport.calls.length, 1, 'second immediate drain must respect normal cooldown');
  let rows = sql.prepare('SELECT event_type,record_id,event_key,status,attempt_count FROM owner_notification_outbox ORDER BY id').all();
  assert.deepEqual(rows.map((row) => ({ ...row })), [
    {
      event_type: 'public_message_created',
      record_id: publicData.sourceKey,
      event_key: 'v1:public_message_created:' + publicData.sourceKey,
      status: 'sent',
      attempt_count: 1,
    },
    {
      event_type: 'private_clue_created',
      record_id: String(privateData.id),
      event_key: 'v1:private_clue_created:' + privateData.id,
      status: 'pending',
      attempt_count: 0,
    },
  ]);

  // Simulate elapsed cooldown on the test DB only (no product behavior change), then
  // use the normal Worker protected retry entry once to deliver the pending second event.
  sql.prepare("UPDATE owner_notification_outbox SET updated_at='2020-01-01T00:00:00.000Z' WHERE status='sent'").run();
  res = await workerFetch('/api/clues/owner-notifications/retry', {
    method: 'POST',
    cookie: cookieFor('admin'),
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  });
  assert.equal(res.status, 200, await res.clone().text());
  const retryBody = await res.json();
  assert.equal(retryBody.retry.attempted, true);
  assert.equal(retryBody.retry.status, 'sent');
  assert.equal(retryBody.retry.eventType, 'private_clue_created');

  assert.equal(transport.calls.length, 2, 'exactly two transport calls for the two event types');
  const publicCall = transport.calls.find((call) => call.eventType === 'public_message_created');
  const privateCall = transport.calls.find((call) => call.eventType === 'private_clue_created');
  assert.ok(publicCall && privateCall);
  assert.equal(publicCall.recordId, publicData.sourceKey);
  assert.equal(privateCall.recordId, String(privateData.id));
  assert.deepEqual(privateCall.payload, { record: '新线索 ' + privateData.id });
  assert.equal(privateCall.to, OWNER);
  assert.notEqual(publicCall.eventKey, privateCall.eventKey);
  assert.equal(new Set(transport.calls.map((call) => call.eventKey)).size, 2);

  rows = sql.prepare('SELECT event_type,record_id,event_key,status,attempt_count,provider_message_id FROM owner_notification_outbox ORDER BY id').all();
  assert.deepEqual(rows.map((row) => ({ ...row })), [
    {
      event_type: 'public_message_created',
      record_id: publicData.sourceKey,
      event_key: 'v1:public_message_created:' + publicData.sourceKey,
      status: 'sent',
      attempt_count: 1,
      provider_message_id: 'msg-synthetic-1',
    },
    {
      event_type: 'private_clue_created',
      record_id: String(privateData.id),
      event_key: 'v1:private_clue_created:' + privateData.id,
      status: 'sent',
      attempt_count: 1,
      provider_message_id: 'msg-synthetic-2',
    },
  ]);
  const sentText = JSON.stringify(transport.calls);
  assert.equal(sentText.includes(privateDescription), false);
  assert.equal(sentText.includes(publicBody), false);
  assert.equal(sentText.includes('合成公开作者'), false);

  // Immediate second retry must stay cooldown-bounded and not emit a third transport call.
  res = await workerFetch('/api/clues/owner-notifications/retry', {
    method: 'POST',
    cookie: cookieFor('admin'),
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  });
  assert.equal(res.status, 200);
  assert.equal((await res.json()).retry.attempted, false);
  assert.equal(transport.calls.length, 2);

  // Public readback is anonymous and exposes only the public projection, not private clue content.
  res = await workerFetch('/api/clues/public');
  assert.equal(res.status, 200);
  const publicRead = await res.json();
  assert.ok(publicRead.items.some((item) => item.sourceKey === publicData.sourceKey && item.body === publicBody));
  const publicReadText = JSON.stringify(publicRead);
  assert.equal(publicReadText.includes(privateDescription), false);
  assert.equal(publicReadText.includes('合成私有来源_仅测试'), false);
  assert.equal(res.headers.get('Set-Cookie'), null);

  // Private reads enforce permissions on the normal Worker entry.
  res = await workerFetch('/api/clues');
  assert.equal(res.status, 401);
  res = await workerFetch('/api/clues?review=1');
  assert.equal(res.status, 401);

  res = await workerFetch('/api/clues', { cookie: cookieFor('bob') });
  assert.equal(res.status, 200);
  const bobRead = await res.json();
  assert.equal(bobRead.items.some((item) => Number(item.id) === Number(privateData.id)), false);
  assert.equal(JSON.stringify(bobRead).includes(privateDescription), false);

  res = await workerFetch('/api/clues', { cookie: cookieFor('alice') });
  assert.equal(res.status, 200);
  const aliceRead = await res.json();
  assert.equal(aliceRead.items.some((item) => Number(item.id) === Number(privateData.id) && item.description === privateDescription), true);
  assert.equal(aliceRead.items.some((item) => item.description === publicBody), false);

  res = await workerFetch('/api/clues?review=1', { cookie: cookieFor('alice') });
  assert.equal(res.status, 403);
  res = await workerFetch('/api/clues?review=1', { cookie: cookieFor('reviewer') });
  assert.equal(res.status, 200);
  const reviewRead = await res.json();
  assert.equal(reviewRead.items.some((item) => Number(item.id) === Number(privateData.id)), true);

  // All readbacks are side-effect free for notifications.
  assert.equal(transport.calls.length, 2);
  assert.equal(sql.prepare('SELECT count(*) AS n FROM owner_notification_outbox').get().n, 2);
  sql.close();
});
