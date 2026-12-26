import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { handleClues } from './clues.mjs';
import worker from './worker.mjs';

const CLUES_SQL = readFileSync(new URL('./clues.sql', import.meta.url), 'utf8');
const GUEST_SQL = readFileSync(new URL('./migrations/011_guest_messages.sql', import.meta.url), 'utf8');
const ORIGIN = 'https://example.test';
const TOKENS = { alice: 'a', bob: 'b', reviewer: 'r', admin: 'm' };
const cookieFor = (who) => 'ctamap_session=' + (TOKENS[who] || who).repeat(43);
const PNG = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x01, 0x02]);
const JPEG = Uint8Array.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10]);
const PDF = new TextEncoder().encode('%PDF-1.4\n%%EOF\n');
const GPKG = new TextEncoder().encode('SQLite format 3\0' + 'padding');
const GEOJSON = new TextEncoder().encode('{"type":"FeatureCollection","features":[]}');

function mockR2({ failDelete = false } = {}) {
  const objects = new Map();
  const state = { failDelete };
  return {
    objects,
    state,
    async put(key, value, options = {}) {
      let bytes;
      if (value instanceof Uint8Array) bytes = new Uint8Array(value);
      else if (value instanceof ArrayBuffer) bytes = new Uint8Array(value);
      else throw new Error('unsupported body');
      objects.set(key, { bytes, httpMetadata: options.httpMetadata });
    },
    async get(key) {
      const item = objects.get(key);
      if (!item) return null;
      return {
        size: item.bytes.length,
        httpMetadata: item.httpMetadata,
        async arrayBuffer() {
          return item.bytes.slice().buffer;
        },
        async text() {
          return new TextDecoder().decode(item.bytes);
        },
      };
    },
    async delete(key) {
      if (state.failDelete) throw new Error('simulated private bucket delete failure');
      return objects.delete(key);
    },
  };
}

function setup(options = {}) {
  const sql = new DatabaseSync(':memory:');
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER);
    CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);`);
  // Applying the standalone clues schema twice must stay idempotent.
  sql.exec(CLUES_SQL);
  sql.exec(CLUES_SQL);
  sql.exec(GUEST_SQL);
  sql.exec(GUEST_SQL);
  const state = {
    failBatchAt: options.failBatchAt ?? null,
    failPublicInsert: Boolean(options.failPublicInsert),
    failDeleteClue: Boolean(options.failDeleteClue),
    failClueInsert: Boolean(options.failClueInsert),
  };
  function checkFault(query) {
    if (state.failClueInsert && query.includes('INSERT INTO web_clues')) {
      throw new Error('simulated clue insert failure');
    }
    if (state.failPublicInsert && query.includes('INSERT INTO public_clues')) {
      throw new Error('simulated public insert failure');
    }
    if (state.failDeleteClue && query.includes('DELETE FROM web_clues')) {
      throw new Error('simulated clue delete failure');
    }
  }
  const db = {
    prepare(query) {
      const statement = {
        query,
        params: [],
        bind(...params) { this.params = params; return this; },
        async first() {
          checkFault(query);
          return sql.prepare(query).get(...this.params) ?? null;
        },
        async all() {
          checkFault(query);
          return { results: sql.prepare(query).all(...this.params) };
        },
        async run() {
          checkFault(query);
          return sql.prepare(query).run(...this.params);
        },
      };
      return statement;
    },
    async batch(statements) {
      if (!Array.isArray(statements)) throw new Error('batch statements required');
      sql.exec('BEGIN');
      try {
        const results = [];
        for (let index = 0; index < statements.length; index += 1) {
          if (state.failBatchAt === index + 1) {
            const error = new Error('simulated batch statement failure');
            error.name = 'D1Error';
            throw error;
          }
          const statement = statements[index];
          checkFault(statement.query);
          const result = sql.prepare(statement.query).run(...statement.params);
          results.push({ success: true, meta: { changes: Number(result.changes) }, results: [] });
        }
        sql.exec('COMMIT');
        return results;
      } catch (error) {
        try { sql.exec('ROLLBACK'); } catch { /* ignore rollback failure */ }
        throw error;
      }
    },
  };
  for (const [id, role, char] of [
    ['alice', 'user', 'a'], ['bob', 'user', 'b'],
    ['reviewer', 'reviewer', 'r'], ['admin', 'admin', 'm'],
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
    CLUE_FILES: mockR2({ failDelete: Boolean(options.r2FailDelete) }),
    // The handler must only use the private CLUE_FILES binding.
    DATA: {
      async get() { throw new Error('public DATA bucket must not be used for clues'); },
      async put() { throw new Error('public DATA bucket must not be used for clues'); },
    },
  };
  async function call(path, {
    method = 'GET', who, form, data, origin = ORIGIN, headers = {},
  } = {}) {
    const h = new Headers(headers);
    if (who) h.set('Cookie', cookieFor(who));
    let body;
    if (method === 'POST') {
      if (origin !== null) h.set('Origin', origin);
    }
    if (form !== undefined) {
      body = form;
    } else if (data !== undefined) {
      h.set('Content-Type', 'application/json');
      body = JSON.stringify(data);
    }
    const response = await handleClues(new Request(`${ORIGIN}${path}`, { method, headers: h, body }), env);
    assert.ok(response instanceof Response, `${method} ${path} should return a Response`);
    const type = response.headers.get('content-type') || '';
    const parsed = type.includes('application/json') ? await response.json() : null;
    return { status: response.status, data: parsed, headers: response.headers, response, type };
  }
  async function createClue(who, fields, file, options = {}) {
    const form = new FormData();
    const defaults = {
      username: who ? `member${who}` : 'guest-visitor',
      email: who ? `${who}@example.test` : 'guest-visitor@example.test',
      ...fields,
    };
    for (const [key, value] of Object.entries(defaults)) {
      if (value !== undefined && value !== null) form.append(key, String(value));
    }
    if (file) {
      form.append('file', new Blob([file.bytes], { type: file.type || 'application/octet-stream' }), file.name);
    }
    return call('/api/clues', { method: 'POST', who, form, ...options });
  }
  async function reviewClue(who, id, action, reason, options = {}) {
    return call(`/api/clues/${id}/review`, {
      method: 'POST', who, data: reason === undefined ? { action } : { action, reason }, ...options,
    });
  }
  async function fileResponse(who, id) {
    const form = new Headers();
    if (who) form.set('Cookie', cookieFor(who));
    const response = await handleClues(new Request(`${ORIGIN}/api/clues/${id}/file`, { headers: form }), env);
    assert.ok(response instanceof Response);
    return response;
  }
  return { sql, env, state, call, createClue, reviewClue, fileResponse };
}

async function captureServerErrors(fn) {
  const logs = [];
  const original = console.error;
  console.error = (...args) => { logs.push(args.map((arg) => String(arg)).join(' ')); };
  try {
    const result = await fn();
    return { result, logs };
  } finally {
    console.error = original;
  }
}

function parseServerEvents(logs) {
  return logs.flatMap((line) => {
    try {
      const value = JSON.parse(line);
      return value && typeof value === 'object' ? [value] : [];
    } catch {
      return [];
    }
  });
}

test('匿名读取仍然拒绝；匿名提交必须提供用户名和邮箱且按 guest 记录', async () => {
  const { call, createClue, reviewClue, fileResponse, sql } = setup();
  const requests = [
    await call('/api/clues'),
    await call('/api/clues?review=1'),
    await reviewClue(undefined, 1, 'accept', '通过'),
  ];
  const file = await fileResponse(undefined, 1);
  requests.push({ status: file.status, data: await file.json() });
  for (const item of requests) {
    assert.equal(item.status, 401);
    assert.equal(typeof item.data.error, 'string');
    assert.ok(item.data.error.length > 0);
  }
  const missing = await createClue(undefined, {
    description: '匿名线索缺联系方式', username: null, email: null,
  });
  assert.equal(missing.status, 400);
  const created = await createClue(undefined, { description: '匿名线索' });
  assert.equal(created.status, 201);
  const row = sql.prepare('SELECT owner,status FROM web_clues WHERE id=?').get(created.data.id);
  assert.equal(row.owner.startsWith('guest:'), true);
  assert.equal(row.status, 'pending');
  const contact = sql.prepare(`SELECT username,email FROM guest_message_contacts
      WHERE target_kind='private_clue' AND target_id=?`).get(String(created.data.id));
  assert.deepEqual({ ...contact }, { username: 'guest-visitor', email: 'guest-visitor@example.test' });
});

test('创建、审核队列可见、字段形状与 SQL 注入按字面保存', async () => {
  const { call, createClue, sql } = setup();
  const description = "1953年边界记录 '); DROP TABLE web_clues;--";
  const created = await createClue('alice', {
    description,
    source: "https://example.test/src'); DELETE FROM web_clues;--",
    year: '1953',
    level: 'county',
    province: '110000',
    featureId: 'a1',
    name: '测试线索',
  });
  assert.equal(created.status, 201);
  assert.deepEqual(Object.keys(created.data), ['id']);
  const id = created.data.id;
  assert.ok(Number.isSafeInteger(id) && id > 0);

  // Guest submissions carry no personal identity: an ordinary legacy session
  // can no longer read them back, only the reviewer queue can.
  assert.equal((await call('/api/clues', { who: 'alice' })).status, 403);
  const review = await call('/api/clues?review=1', { who: 'reviewer' });
  assert.equal(review.status, 200);
  assert.equal(review.data.items.length, 1);
  const item = review.data.items[0];
  assert.deepEqual(Object.keys(item).sort(), [
    'createdAt', 'description', 'featureId', 'file', 'id', 'level', 'name', 'province',
    'reviewReason', 'source', 'status', 'year',
  ].sort());
  assert.equal(item.id, id);
  assert.equal(item.description, description);
  assert.equal(item.source, "https://example.test/src'); DELETE FROM web_clues;--");
  assert.equal(item.year, 1953);
  assert.equal(item.level, 'county');
  assert.equal(item.province, '110000');
  assert.equal(item.featureId, 'a1');
  assert.equal(item.name, '测试线索');
  assert.equal(item.status, 'pending');
  assert.equal(item.file, null);
  assert.equal(item.reviewReason, null);
  assert.equal(typeof item.createdAt, 'string');
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 1);
  const owner = sql.prepare('SELECT owner FROM web_clues WHERE id=?').get(id).owner;
  assert.equal(owner.startsWith('guest:'), true, 'no personal account is linked as owner');
  assert.equal(owner.includes('alice'), false);

  assert.deepEqual((await call('/api/clues', { who: 'bob' })).status, 403);
});

test('私有附件仅授权审核可取，响应为附件且禁止嗅探', async () => {
  const { createClue, call, fileResponse, env } = setup();
  const created = await createClue('alice', { description: '带证据的线索' }, {
    name: '证据 图.png', bytes: PNG, type: 'image/png',
  });
  assert.equal(created.status, 201);
  const id = created.data.id;

  const list = await call('/api/clues?review=1', { who: 'reviewer' });
  const item = list.data.items[0];
  assert.deepEqual(item.file, { name: '证据 图.png', size: PNG.length });
  assert.equal(JSON.stringify(list.data).includes('clues/'), false, 'R2 key must not leak');

  // An ordinary legacy session (even the submitter) is not a valid read grant.
  assert.equal((await fileResponse('alice', id)).status, 403);
  assert.equal((await fileResponse('bob', id)).status, 403);

  const reviewer = await fileResponse('reviewer', id);
  assert.equal(reviewer.status, 200);
  assert.equal(reviewer.headers.get('content-type'), 'image/png');
  assert.equal(reviewer.headers.get('x-content-type-options'), 'nosniff');
  assert.match(reviewer.headers.get('content-disposition'), /^attachment;/);
  assert.match(reviewer.headers.get('cache-control'), /private/);
  assert.match(reviewer.headers.get('cache-control'), /no-store/);
  assert.deepEqual(new Uint8Array(await reviewer.arrayBuffer()), PNG);
  assert.equal(env.CLUE_FILES.objects.size, 1);
});

test('审核列表与处理权限：普通用户拒绝、不可自审、仅状态变化且不重复处理', async () => {
  const { createClue, call, reviewClue, sql, fileResponse } = setup();
  const aliceClue = await createClue('alice', { description: '待审线索' }, {
    name: 'a.pdf', bytes: PDF, type: 'application/pdf',
  });
  const id = aliceClue.data.id;

  assert.equal((await call('/api/clues?review=1', { who: 'alice' })).status, 403);
  assert.equal((await reviewClue('alice', id, 'accept', '越权')).status, 403);
  assert.equal((await reviewClue('bob', id, 'reject', '越权')).status, 403);
  assert.equal(sql.prepare('SELECT status FROM web_clues WHERE id=?').get(id).status, 'pending');

  const reviewList = await call('/api/clues?review=1', { who: 'reviewer' });
  assert.equal(reviewList.status, 200);
  assert.equal(reviewList.data.items.length, 1);
  assert.deepEqual(reviewList.data.items[0].file, { name: 'a.pdf', size: PDF.length });

  const accepted = await reviewClue('reviewer', id, 'accept', '资料清楚');
  assert.equal(accepted.status, 200);
  assert.equal(accepted.data.item.status, 'accepted');
  assert.equal(accepted.data.item.reviewReason, '资料清楚');

  // Guest submissions are unlinked from any legacy session: no personal read
  // of the row, no personal attachment read.
  assert.equal((await call('/api/clues', { who: 'alice' })).status, 403);
  assert.equal((await fileResponse('alice', id)).status, 403);
  assert.equal((await fileResponse('bob', id)).status, 403);
  assert.equal((await fileResponse('reviewer', id)).status, 200);

  assert.equal((await reviewClue('reviewer', id, 'reject', '重复处理')).status, 409);
  assert.equal((await reviewClue('reviewer', id, 'accept', '重复处理')).status, 409);

  // Reject requires a reason; accepted empty reasons are allowed.
  const bobClue = await createClue('bob', { description: '第二条线索' });
  const bobId = bobClue.data.id;
  assert.equal((await reviewClue('reviewer', bobId, 'reject', '   ')).status, 400);
  const rejected = await reviewClue('reviewer', bobId, 'reject', '证据不足');
  assert.equal(rejected.status, 200);
  assert.equal(rejected.data.item.status, 'rejected');
  const rejectedView = (await call('/api/clues?review=1', { who: 'reviewer' })).data.items
    .find((entry) => entry.id === bobId);
  assert.equal(rejectedView.reviewReason, '证据不足');

  const bobAccept = await createClue('bob', { description: '空理由采纳' });
  assert.equal((await reviewClue('reviewer', bobAccept.data.id, 'accept', '')).status, 200);
  const bobAcceptedView = (await call('/api/clues?review=1', { who: 'reviewer' })).data.items
    .find((entry) => entry.id === bobAccept.data.id);
  assert.equal(bobAcceptedView.status, 'accepted');

  // Self-review is forbidden even for reviewers/admins. New guest submissions
  // never carry the reviewer's identity as owner, so this remains a conflict on
  // the independent-identity gate (guest owners are not linked accounts).
  const own = await createClue('reviewer', { description: '审核员自己的线索' });
  assert.equal((await reviewClue('reviewer', own.data.id, 'accept', '自审')).status, 200,
    'guest owner is not the reviewer identity, so no self-review conflict');
  assert.equal(sql.prepare('SELECT status FROM web_clues WHERE id=?').get(own.data.id).status, 'accepted');
  assert.equal(sql.prepare('SELECT owner FROM web_clues WHERE id=?').get(own.data.id).owner.startsWith('guest:'), true);

  // Reviewing changes only the clue row, never a map/topology table.
  const tables = sql.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").all().map((r) => r.name);
  assert.deepEqual(tables, [
    'clue_rate_limits', 'guest_clue_replies', 'guest_message_contacts',
    'guest_public_replies', 'guest_reply_mail_outbox', 'public_clues',
    'review_identity_keys', 'sessions', 'users', 'web_clues',
  ]);
});

test('附件格式按扩展名与魔数校验，支持声明的格式且拒绝伪装文件', async () => {
  const { createClue, env } = setup();
  const formats = [
    ['a.zip', Uint8Array.from([0x50, 0x4b, 0x03, 0x04, 0x00])],
    ['a.7z', Uint8Array.from([0x37, 0x7a, 0xbc, 0xaf, 0x27, 0x1c, 0x00])],
    ['a.rar', Uint8Array.from([0x52, 0x61, 0x72, 0x21, 0x1a, 0x07, 0x01, 0x00])],
    ['a.geojson', GEOJSON],
    ['a.gpkg', GPKG],
    ['a.pdf', PDF],
    ['a.png', PNG],
    ['a.jpg', JPEG],
    ['a.jpeg', JPEG],
  ];
  for (const [name, bytes] of formats) {
    const r = await createClue('alice', { description: `格式 ${name}` }, { name, bytes });
    assert.equal(r.status, 201, name);
  }
  const before = env.CLUE_FILES.objects.size;
  const bad = [
    ['run.exe', Uint8Array.from([0x4d, 0x5a])],
    ['page.png', new TextEncoder().encode('<script>alert(1)</script>')],
    ['fake.zip', new TextEncoder().encode('not a zip')],
    ['fake.7z', new TextEncoder().encode('not a 7z')],
    ['fake.rar', new TextEncoder().encode('not a rar')],
    ['fake.gpkg', new TextEncoder().encode('not sqlite')],
    ['fake.pdf', new TextEncoder().encode('<html>pdf</html>')],
    ['fake.jpg', Uint8Array.from([0x89, 0x50, 0x4e, 0x47])],
    ['fake.geojson', new TextEncoder().encode('{"type":"NotGeoJson"}')],
    ['broken.geojson', new TextEncoder().encode('{not json')],
    ['noext', PNG],
  ];
  for (const [name, bytes] of bad) {
    const r = await createClue('alice', { description: `坏附件 ${name}` }, { name, bytes });
    assert.equal(r.status, 415, name);
    assert.equal(typeof r.data.error, 'string', name);
  }
  assert.equal(env.CLUE_FILES.objects.size, before);
});

test('表单字段、文件数量、大小与请求来源校验', async () => {
  const { createClue, call, env } = setup();
  assert.equal((await createClue('alice', { source: '只有来源' })).status, 400);
  assert.equal((await createClue('alice', { description: '   ' })).status, 400);
  assert.equal((await createClue('alice', { description: '坏年份', year: '1950x' })).status, 400);
  assert.equal((await createClue('alice', { description: '坏级别', level: 'city' })).status, 400);
  assert.equal((await createClue('alice', { description: '坏控制符', source: 'a\r\nb' })).status, 400);

  const unknown = new FormData();
  unknown.append('description', 'x');
  unknown.append('password', 'secret-value');
  let r = await call('/api/clues', { method: 'POST', who: 'alice', form: unknown });
  assert.equal(r.status, 400);
  assert.equal(JSON.stringify(r.data).includes('secret-value'), false);

  const duplicate = new FormData();
  duplicate.append('description', 'a');
  duplicate.append('description', 'b');
  assert.equal((await call('/api/clues', { method: 'POST', who: 'alice', form: duplicate })).status, 400);

  const twoFiles = new FormData();
  twoFiles.append('description', 'two files');
  twoFiles.append('file', new Blob([PNG]), 'a.png');
  twoFiles.append('file', new Blob([PNG]), 'b.png');
  assert.equal((await call('/api/clues', { method: 'POST', who: 'alice', form: twoFiles })).status, 400);

  assert.equal((await createClue('alice', { description: '错误来源' }, undefined, { origin: 'https://evil.test' })).status, 403);
  assert.equal((await createClue('alice', { description: '缺少来源' }, undefined, { origin: null })).status, 403);
  assert.equal((await createClue('alice', { description: '跨站' }, undefined, {
    headers: { 'Sec-Fetch-Site': 'cross-site' },
  })).status, 403);
  assert.equal((await createClue('alice', { description: '坏引用' }, undefined, {
    headers: { Referer: 'https://evil.test/page' },
  })).status, 403);

  const badType = await call('/api/clues', {
    method: 'POST', who: 'alice', headers: { 'Content-Type': 'application/json' }, data: { description: 'x' },
  });
  assert.equal(badType.status, 415);

  const noOriginConfig = await createClue('alice', { description: '缺配置' }, undefined, {
    // Temporarily unset via a copy is not possible through setup closure; mutate and restore.
  });
  assert.equal(noOriginConfig.status, 201);
  const saved = env.PUBLIC_ORIGIN;
  env.PUBLIC_ORIGIN = undefined;
  assert.equal((await createClue('alice', { description: '无配置' })).status, 503);
  env.PUBLIC_ORIGIN = saved;
});

test('附件上限 16 MiB 且超限不写入 D1 或 R2', async () => {
  const { createClue, sql, env } = setup();
  const tooBig = new Uint8Array(16 * 1024 * 1024 + 1);
  tooBig.set(PNG, 0);
  const r = await createClue('alice', { description: '超大附件' }, { name: 'big.png', bytes: tooBig });
  assert.equal(r.status, 413);
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 0);
  assert.equal(env.CLUE_FILES.objects.size, 0);

  const exact = new Uint8Array(16 * 1024 * 1024);
  exact.set(PNG, 0);
  const ok = await createClue('alice', { description: '恰好上限' }, { name: 'ok.png', bytes: exact });
  assert.equal(ok.status, 201);
  assert.equal(env.CLUE_FILES.objects.size, 1);
});

test('16 MiB 边界的合法 ZIP 与 RAR4/RAR5 真实文件头', async () => {
  const { createClue, env } = setup();
  function validZipOfSize(target) {
    // Minimal ZIP with a single STORED entry; adjust the stored payload so the
    // total encoded length is exactly target bytes (local+central+EOCD framing).
    const member = 'pad.bin';
    function build(n) {
      const parts = [];
      const local = new Uint8Array(30 + member.length + n);
      const dv = new DataView(local.buffer);
      dv.setUint32(0, 0x04034b50, true);
      dv.setUint16(4, 20, true);
      dv.setUint16(6, 0, true);
      dv.setUint16(8, 0, true); // stored
      dv.setUint16(10, 0, true);
      dv.setUint16(12, 0, true);
      const nameBytes = new TextEncoder().encode(member);
      local.set(nameBytes, 30);
      local.fill(0x5a, 30 + member.length);
      parts.push(local);
      const central = new Uint8Array(46 + member.length);
      const cv = new DataView(central.buffer);
      cv.setUint32(0, 0x02014b50, true);
      cv.setUint16(4, 20, true);
      cv.setUint16(6, 20, true);
      cv.setUint16(8, 0, true);
      cv.setUint16(10, 0, true);
      cv.setUint16(12, 0, true);
      cv.setUint16(28, 30 + member.length + n, true);
      cv.setUint32(42, 0, true);
      central.set(nameBytes, 46);
      parts.push(central);
      const eocd = new Uint8Array(22);
      const ev = new DataView(eocd.buffer);
      ev.setUint32(0, 0x06054b50, true);
      ev.setUint16(8, 1, true);
      ev.setUint16(10, 1, true);
      ev.setUint32(12, central.length, true);
      ev.setUint32(16, local.length, true);
      parts.push(eocd);
      let size = 0;
      for (const p of parts) size += p.length;
      const out = new Uint8Array(size);
      let off = 0;
      for (const p of parts) { out.set(p, off); off += p.length; }
      return out;
    }
    const base = build(8);
    return build(8 + target - base.length);
  }

  const exact = validZipOfSize(16 * 1024 * 1024);
  assert.equal(exact.length, 16 * 1024 * 1024);
  const ok = await createClue('alice', { description: '合法 ZIP 恰好 16 MiB' }, {
    name: 'exact.zip', bytes: exact,
  });
  assert.equal(ok.status, 201, JSON.stringify(ok.data));
  assert.equal(env.CLUE_FILES.objects.size, 1);

  const over = validZipOfSize(16 * 1024 * 1024 + 1);
  const tooBig = await createClue('alice', { description: '合法 ZIP 超过 16 MiB' }, {
    name: 'over.zip', bytes: over,
  });
  assert.equal(tooBig.status, 413);

  const headers = [
    ['rar4.rar', [0x52, 0x61, 0x72, 0x21, 0x1a, 0x07, 0x00]],
    ['rar5.rar', [0x52, 0x61, 0x72, 0x21, 0x1a, 0x07, 0x01, 0x00]],
    ['seven.7z', [0x37, 0x7a, 0xbc, 0xaf, 0x27, 0x1c]],
  ];
  for (const [name, sig] of headers) {
    const bytes = new Uint8Array([...sig, ...new Array(32).fill(0)]);
    const r = await createClue('alice', { description: `真实文件头 ${name}` }, { name, bytes });
    assert.equal(r.status, 201, `${name}: ${JSON.stringify(r.data)}`);
  }
});

test('审核请求严格 JSON，数据库冲突和异常状态保持安全', async () => {
  const { createClue, call, reviewClue, sql } = setup();
  const created = await createClue('alice', { description: '审核校验' });
  const id = created.data.id;
  assert.equal((await reviewClue('reviewer', id, 'other', '理由')).status, 400);
  assert.equal((await reviewClue('reviewer', id, 'accept', 'x'.repeat(1001))).status, 400);
  assert.equal((await reviewClue('reviewer', id, 'reject', '')).status, 400);
  assert.equal((await reviewClue('reviewer', id, 'accept', '通过', { data: { action: 'accept', reason: 'a', extra: 1 } })).status, 400);
  assert.equal((await reviewClue('reviewer', 9999, 'accept', '不存在')).status, 404);
  const dup = await call(`/api/clues/${id}/review`, {
    method: 'POST', who: 'reviewer',
    data: undefined,
    headers: { 'Content-Type': 'application/json' },
  });
  // data is undefined => helper sends no body; verify empty body is rejected.
  assert.equal(dup.status, 400);
  const duplicateKey = await handleCluesRaw(`/api/clues/${id}/review`, '{"action":"accept","action":"reject","reason":"x"}');
  assert.equal(duplicateKey.status, 400);
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues WHERE status=\'accepted\'').get().n, 0);
});

async function handleCluesRaw(path, rawJson, who = 'reviewer') {
  const response = await handleClues(new Request(`${ORIGIN}${path}`, {
    method: 'POST',
    headers: {
      Cookie: 'ctamap_session=' + 'r'.repeat(43),
      Origin: ORIGIN,
      'Content-Type': 'application/json',
    },
    body: rawJson,
  }), {
    DB: (() => {
      const sql = new DatabaseSync(':memory:');
      sql.exec('CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER); CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);');
      sql.exec(CLUES_SQL);
      sql.exec("INSERT INTO users VALUES('reviewer','reviewer',0);");
      sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
        createHash('sha256').update('r'.repeat(43)).digest('hex'), 'reviewer', '2099-01-01T00:00:00.000Z',
      );
      const db = {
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
      return db;
    })(),
    PUBLIC_ORIGIN: ORIGIN,
    CLUE_FILES: mockR2(),
  });
  return { status: response.status, data: await response.json() };
}

test('查询参数、方法与路径校验', async () => {
  const { call, reviewClue } = setup();
  assert.equal((await call('/api/clues?review=0', { who: 'alice' })).status, 400);
  assert.equal((await call('/api/clues?review=1&review=1', { who: 'reviewer' })).status, 400);
  assert.equal((await call('/api/clues?status=pending', { who: 'alice' })).status, 400);
  assert.equal((await call('/api/clues', { method: 'DELETE', who: 'alice' })).status, 405);
  assert.equal((await call('/api/clues/1/review', { method: 'GET', who: 'reviewer' })).status, 405);
  assert.equal((await call('/api/clues/1/file', { method: 'POST', who: 'alice' })).status, 405);
  assert.equal((await call('/api/clues/0/file', { who: 'alice' })).status, 404);
  assert.equal((await call('/api/clues/abc/review', { method: 'POST', who: 'reviewer', data: { action: 'accept', reason: '' } })).status, 404);
  assert.equal((await call('/api/clues/unknown', { who: 'alice' })).status, 404);
  // A legacy session no longer owns a personal submission list.
  assert.equal((await call('/api/clues', { who: 'alice' })).status, 403);
  assert.equal((await call('/api/clues', { who: 'reviewer' })).status, 200);
  assert.equal((await reviewClue('reviewer', 1, 'accept', 'x')).status, 404);
});

test('访客提交不按旧账号限流，旧会话不再作为提交/读取身份', async () => {
  const { createClue, sql, call } = setup();
  for (let i = 1; i <= 21; i += 1) {
    const r = await createClue('alice', { description: `访客提交 ${i}` });
    assert.equal(r.status, 201, `request ${i}`);
  }
  assert.equal(sql.prepare('SELECT count(*) n FROM clue_rate_limits').get().n, 0,
    'guest submissions must not create account rate-limit entries');
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 21);
  const owners = sql.prepare('SELECT DISTINCT owner FROM web_clues').all().map((row) => row.owner);
  assert.equal(owners.every((owner) => owner.startsWith('guest:') && !owner.includes('alice')), true);
  // A legacy Cookie on a read route is still rejected for non-reviewers.
  assert.equal((await call('/api/clues', { who: 'alice' })).status, 403);
  assert.equal((await call('/api/clues', { who: 'bob' })).status, 403);
});

test('匿名可见新公开：审核通过前不公开，通过后仅返回公开投影与分页', async () => {
  const { call, createClue, reviewClue } = setup();
  const publicFields = {
    publicRelease: '1',
    publicBody: '合成公开正文一',
    publicAuthor: '合成公开署名',
    publicTime: '合成公开时间 2024年',
    publicSource: '合成公开来源',
  };
  const created = await createClue('alice', {
    description: '私有线索描述不应公开',
    source: '私有来源不应公开',
    ...publicFields,
  });
  assert.equal(created.status, 201);
  const id = created.data.id;

  // Pending public opt-in rows are not anonymously visible yet.
  let anon = await call('/api/clues/public');
  assert.equal(anon.status, 200);
  assert.deepEqual(anon.data, { items: [], nextOffset: null });
  assert.equal(anon.headers.get('cache-control'), 'no-store');

  // Reviewers can see the pending public projection before deciding.
  const reviewList = await call('/api/clues?review=1', { who: 'reviewer' });
  assert.equal(reviewList.status, 200);
  const reviewItem = reviewList.data.items.find((item) => item.id === id);
  assert.equal(reviewItem.public.body, '合成公开正文一');
  assert.equal(reviewItem.public.author, '合成公开署名');
  assert.equal(reviewItem.public.time, '合成公开时间 2024年');
  assert.equal(reviewItem.public.source, '合成公开来源');

  // Accepting publishes the public projection via the review trigger.
  const accepted = await reviewClue('reviewer', id, 'accept', '合成审核理由');
  assert.equal(accepted.status, 200);
  assert.equal(accepted.data.item.public.body, '合成公开正文一');

  anon = await call('/api/clues/public');
  assert.equal(anon.status, 200);
  assert.equal(anon.data.items.length, 1);
  assert.equal(anon.data.nextOffset, null);
  const item = anon.data.items[0];
  assert.deepEqual(Object.keys(item).sort(), [
    'author', 'body', 'parentSourceKey', 'source', 'sourceKey', 'sourceUrl', 'time',
  ].sort());
  assert.deepEqual(item, {
    sourceKey: `clue:${id}`,
    body: '合成公开正文一',
    author: '合成公开署名',
    time: '合成公开时间 2024年',
    source: '合成公开来源',
    sourceUrl: null,
    parentSourceKey: null,
  });
  const serialized = JSON.stringify(anon.data);
  assert.equal(serialized.includes('私有线索描述不应公开'), false);
  assert.equal(serialized.includes('私有来源不应公开'), false);
  assert.equal(serialized.includes('合成审核理由'), false);
  assert.equal(serialized.includes('alice'), false);
  assert.equal(serialized.includes('file'), false);

  // Rejected public opt-in rows stay unpublished.
  const rejectedCreated = await createClue('bob', {
    description: '另一条线索',
    publicBody: '合成未通过公开正文',
    publicAuthor: '合成署名乙',
  });
  assert.equal(rejectedCreated.status, 201);
  assert.equal((await reviewClue('reviewer', rejectedCreated.data.id, 'reject', '合成驳回')).status, 200);
  assert.equal((await call('/api/clues/public')).data.items.length, 1);

  // Pagination over accepted public rows only.
  const second = await createClue('bob', {
    description: '第二条公开线索',
    publicRelease: '1',
    publicBody: '合成公开正文二',
    publicAuthor: '合成署名丙',
  });
  assert.equal(second.status, 201);
  assert.equal((await reviewClue('reviewer', second.data.id, 'accept', '')).status, 200);
  const page1 = await call('/api/clues/public?limit=1');
  assert.equal(page1.status, 200);
  assert.equal(page1.data.items.length, 1);
  assert.equal(page1.data.items[0].body, '合成公开正文二');
  assert.equal(page1.data.nextOffset, 1);
  const page2 = await call('/api/clues/public?limit=1&offset=1');
  assert.equal(page2.status, 200);
  assert.equal(page2.data.items.length, 1);
  assert.equal(page2.data.items[0].body, '合成公开正文一');
  assert.equal(page2.data.nextOffset, null);
  assert.equal((await call('/api/clues/public?limit=0')).status, 400);
  assert.equal((await call('/api/clues/public?limit=101')).status, 400);
  assert.equal((await call('/api/clues/public?offset=-1')).status, 400);
  assert.equal((await call('/api/clues/public?status=accepted')).status, 400);
  assert.equal((await call('/api/clues/public?limit=1&limit=2')).status, 400);
  assert.equal((await call('/api/clues/public', { method: 'POST' })).status, 415);
  assert.equal((await call('/api/clues/public', { method: 'DELETE' })).status, 405);
});

test('旧私有不泄露：历史已采纳私有线索不出现在匿名公开投影', async () => {
  const { call, createClue, reviewClue, sql } = setup();
  const created = await createClue('alice', {
    description: '历史私有承诺正文',
    source: '历史私有来源',
    publicAuthor: '',
  });
  assert.equal(created.status, 201);
  assert.equal((await reviewClue('reviewer', created.data.id, 'accept', '历史采纳')).status, 200);
  assert.equal(sql.prepare('SELECT status FROM web_clues WHERE id=?').get(created.data.id).status, 'accepted');
  assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0);

  const anon = await call('/api/clues/public');
  assert.equal(anon.status, 200);
  assert.deepEqual(anon.data.items, []);
  assert.equal(JSON.stringify(anon.data).includes('历史私有'), false);

  // Existing private endpoints still require login; historical private data is
  // preserved but is no longer readable through an ordinary legacy session.
  assert.equal((await call('/api/clues')).status, 401);
  const own = await call('/api/clues', { who: 'alice' });
  assert.equal(own.status, 403);
  assert.equal((await call('/api/clues', { who: 'bob' })).status, 403);
  const reviewRows = await call('/api/clues?review=1', { who: 'reviewer' });
  assert.equal(reviewRows.status, 200);
  assert.equal(reviewRows.data.items[0].description, '历史私有承诺正文');
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 1, 'history preserved');
});

test('附件权限：公开线索附件仅授权审核可取，公开投影不含附件', async () => {
  const { call, createClue, reviewClue, fileResponse, env } = setup();
  const created = await createClue('alice', {
    description: '带私有附件的公开线索',
    publicBody: '合成公开正文',
    publicAuthor: '合成署名',
  }, { name: '证据.png', bytes: PNG, type: 'image/png' });
  assert.equal(created.status, 201);
  const id = created.data.id;
  assert.equal((await reviewClue('reviewer', id, 'accept', '合成采纳')).status, 200);

  const anon = await call('/api/clues/public');
  assert.equal(anon.status, 200);
  assert.equal(anon.data.items.length, 1);
  assert.equal(JSON.stringify(anon.data).includes('证据.png'), false);
  assert.equal(JSON.stringify(anon.data).includes('clues/'), false);

  assert.equal((await fileResponse(undefined, id)).status, 401);
  assert.equal((await fileResponse('bob', id)).status, 403);
  // Old sessions are not a new grant for historical private attachments.
  assert.equal((await fileResponse('alice', id)).status, 403);
  const reviewer = await fileResponse('reviewer', id);
  assert.equal(reviewer.status, 200);
  assert.deepEqual(new Uint8Array(await reviewer.arrayBuffer()), PNG);
  assert.equal(env.CLUE_FILES.objects.size, 1);
});

test('重复来源和父子：独立唯一来源键与父回复投影保持可展示', async () => {
  const { call, sql } = setup();
  const insert = sql.prepare(`INSERT INTO public_clues(
      source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,source,status,created_at,published_at
    ) VALUES(?,?,?,NULL,'legacy',?,?,?,?,'accepted',?,?)`);
  insert.run(
    'legacy:syn-parent', 'https://example.invalid/article/1', null, '合成父正文',
    '合成署名甲', '2024-01-01 10:00', '合成来源', '2024-01-01T00:00:00.000Z', '2024-01-01T00:00:00.000Z',
  );
  insert.run(
    'legacy:syn-child', 'https://example.invalid/article/1', 'legacy:syn-parent', '合成子回复',
    '合成署名乙', '2024-01-01 10:05', '合成来源', '2024-01-01T00:01:00.000Z', '2024-01-01T00:01:00.000Z',
  );
  assert.throws(() => insert.run(
    'legacy:syn-parent', null, null, '重复来源不应写入', null, null, null,
    '2024-01-01T00:02:00.000Z', '2024-01-01T00:02:00.000Z',
  ));
  assert.throws(() => insert.run(
    'legacy:self', null, 'legacy:self', '自引用不应写入', null, null, null,
    '2024-01-01T00:03:00.000Z', '2024-01-01T00:03:00.000Z',
  ));

  const anon = await call('/api/clues/public');
  assert.equal(anon.status, 200);
  assert.equal(anon.data.items.length, 2);
  const byKey = Object.fromEntries(anon.data.items.map((item) => [item.sourceKey, item]));
  assert.equal(byKey['legacy:syn-parent'].parentSourceKey, null);
  assert.equal(byKey['legacy:syn-parent'].sourceUrl, null);
  assert.equal(JSON.stringify(anon.data).includes('https://example.invalid/article/1'), false);
  assert.equal(sql.prepare('SELECT source_url FROM public_clues WHERE source_key=?').get('legacy:syn-parent').source_url,
    'https://example.invalid/article/1');
  assert.equal(byKey['legacy:syn-child'].parentSourceKey, 'legacy:syn-parent');
  assert.equal(byKey['legacy:syn-child'].body, '合成子回复');
  assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 2);
});

test('公开写入 D1 batch 原子提交：显式 id 与 source_key 对应且保持顺序', async () => {
  const { sql, createClue, reviewClue, call } = setup();
  const created = await createClue('alice', {
    description: '私有描述',
    publicBody: '合成公开正文',
    publicAuthor: '合成署名',
  });
  assert.equal(created.status, 201);
  const id = created.data.id;
  assert.ok(Number.isSafeInteger(id) && id > 0);
  const clue = sql.prepare('SELECT id,status FROM web_clues WHERE id=?').get(id);
  assert.equal(clue.status, 'pending');
  const publicRow = sql.prepare(
    'SELECT source_key,clue_id,status,body FROM public_clues WHERE clue_id=?',
  ).get(id);
  assert.equal(publicRow.source_key, `clue:${id}`);
  assert.equal(publicRow.status, 'pending');
  assert.equal(publicRow.body, '合成公开正文');

  const next = await createClue('alice', { description: '后续私有线索' });
  assert.equal(next.status, 201);
  assert.ok(next.data.id > id, 'explicit batch id must keep later AUTOINCREMENT ids ordered');

  assert.equal((await reviewClue('reviewer', id, 'accept', '合成采纳')).status, 200);
  const anon = await call('/api/clues/public');
  assert.equal(anon.status, 200);
  assert.equal(anon.data.items.length, 1);
  assert.equal(anon.data.items[0].sourceKey, `clue:${id}`);
});

test('公开写入单语句失败：D1 batch 原子回滚并清理私有附件', async () => {
  for (const failBatchAt of [1, 2]) {
    const { sql, env, createClue } = setup({ failBatchAt });
    const { result, logs } = await captureServerErrors(() => createClue(
      'alice',
      { description: '原子失败私有', publicBody: '合成公开正文' },
      { name: '证据.png', bytes: PNG, type: 'image/png' },
    ));
    assert.equal(result.status, 503, `fail at statement ${failBatchAt}`);
    assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 0);
    assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0);
    assert.equal(env.CLUE_FILES.objects.size, 0, 'R2 compensation must remove uploaded object');

    const events = parseServerEvents(logs);
    const failed = events.find((event) => event.event === 'ctamap.clue_write_failed.v1');
    assert.ok(failed, 'batch failure must emit a structured event');
    assert.equal(failed.boundary, 'd1_public_batch');
    assert.equal(failed.atomic, true);
    assert.equal(failed.publicRowCreated, false);
    assert.equal(failed.cleanup, 'atomic_rollback');
    assert.ok(Number.isSafeInteger(failed.clueId));
    assert.equal(events.some((event) => event.event === 'ctamap.clue_attachment_orphan.v1'), false);
  }
});

test('公开写入失败且 R2 清理失败：无公开部分并输出可追踪 orphan 日志', async () => {
  const { sql, env, createClue, call } = setup({ failBatchAt: 2, r2FailDelete: true });
  const { result, logs } = await captureServerErrors(() => createClue(
    'alice',
    { description: '清理失败私有', publicBody: '合成公开正文' },
    { name: '证据.png', bytes: PNG, type: 'image/png' },
  ));
  assert.equal(result.status, 503);
  assert.match(result.data.error, /附件存储清理未完成/);
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 0);
  assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0);
  assert.equal(env.CLUE_FILES.objects.size, 1);
  const publicList = await call('/api/clues/public');
  assert.equal(publicList.status, 200);
  assert.deepEqual(publicList.data.items, []);

  const events = parseServerEvents(logs);
  const failed = events.find((event) => event.event === 'ctamap.clue_write_failed.v1');
  assert.ok(failed);
  assert.equal(failed.boundary, 'd1_public_batch');
  assert.equal(failed.atomic, true);
  assert.equal(failed.publicRowCreated, false);
  const orphan = events.find((event) => event.event === 'ctamap.clue_attachment_orphan.v1');
  assert.ok(orphan, 'R2 cleanup failure must emit existing orphan event');
  assert.equal(orphan.boundary, 'private_clue_bucket');
  assert.equal(orphan.cleanup, 'delete_failed');
  assert.match(orphan.key, /^clues\//);
});

test('无 batch 降级路径：正常兼容与失败清理均明确记录，遗留仅私有 pending', async () => {
  {
    const { sql, env, createClue } = setup();
    const savedBatch = env.DB.batch;
    delete env.DB.batch;
    try {
      const ok = await createClue('alice', {
        description: '降级正常私有', publicBody: '合成公开正文',
      });
      assert.equal(ok.status, 201);
      const rows = sql.prepare('SELECT source_key,clue_id,status FROM public_clues').all();
      assert.equal(rows.length, 1);
      assert.equal(rows[0].source_key, `clue:${ok.data.id}`);
      assert.equal(rows[0].clue_id, ok.data.id);
      assert.equal(rows[0].status, 'pending');
    } finally {
      env.DB.batch = savedBatch;
    }
  }
  {
    const { sql, env, createClue } = setup({ failPublicInsert: true });
    const savedBatch = env.DB.batch;
    delete env.DB.batch;
    try {
      const { result, logs } = await captureServerErrors(() => createClue('alice', {
        description: '降级单步失败私有', publicBody: '合成公开正文',
      }));
      assert.equal(result.status, 503);
      assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 0);
      assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0);
      const events = parseServerEvents(logs);
      const failed = events.find((event) => event.event === 'ctamap.clue_write_failed.v1');
      assert.ok(failed);
      assert.equal(failed.boundary, 'd1_public_fallback');
      assert.equal(failed.cleanup, 'deleted');
      assert.equal(events.some((event) => event.event === 'ctamap.clue_write_orphan.v1'), false);
    } finally {
      env.DB.batch = savedBatch;
    }
  }
  {
    const { sql, env, call, createClue } = setup({ failPublicInsert: true, failDeleteClue: true });
    const savedBatch = env.DB.batch;
    delete env.DB.batch;
    try {
      const { result, logs } = await captureServerErrors(() => createClue('alice', {
        description: '降级清理失败私有', publicBody: '合成公开正文',
      }));
      assert.equal(result.status, 503);
      assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 1);
      assert.equal(sql.prepare('SELECT status FROM web_clues').get().status, 'pending');
      assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0);
      const publicList = await call('/api/clues/public');
      assert.equal(publicList.status, 200);
      assert.deepEqual(publicList.data.items, []);

      const events = parseServerEvents(logs);
      const failed = events.find((event) => event.event === 'ctamap.clue_write_failed.v1');
      assert.ok(failed);
      assert.equal(failed.boundary, 'd1_public_fallback');
      assert.equal(failed.atomic, false);
      assert.equal(failed.publicRowCreated, false);
      assert.equal(failed.cleanup, 'delete_failed');
      const orphan = events.find((event) => event.event === 'ctamap.clue_write_orphan.v1');
      assert.ok(orphan, 'DB delete failure must emit traceable orphan event');
      assert.equal(orphan.boundary, 'd1_public_fallback');
      assert.equal(orphan.publicRowCreated, false);
      assert.equal(orphan.cleanup, 'delete_failed');
      assert.equal(sql.prepare('SELECT id FROM web_clues').get().id, orphan.clueId);
    } finally {
      env.DB.batch = savedBatch;
    }
  }
});

test('公开留言免登录直出：username/email 必填、联系人仅在私有表、列表不泄邮箱', async () => {
  const { sql, call } = setup();
  const created = await call('/api/clues/public', {
    method: 'POST', who: 'alice',
    data: { body: '合成公开留言正文', username: '合成公开昵称', email: 'Guest@Example.test' },
  });
  assert.equal(created.status, 201);
  assert.deepEqual(Object.keys(created.data), ['sourceKey']);
  assert.match(created.data.sourceKey, /^message:/);

  const row = sql.prepare(`SELECT kind,status,clue_id,body,author,source_key,published_at,created_at
      FROM public_clues WHERE source_key=?`).get(created.data.sourceKey);
  assert.equal(row.kind, 'clue');
  assert.equal(row.status, 'accepted');
  assert.equal(row.clue_id, null);
  assert.equal(row.body, '合成公开留言正文');
  assert.equal(row.author, '合成公开昵称');
  assert.ok(row.published_at);
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 0,
    'direct public message must not enter the private/review clue table');
  const contact = sql.prepare(`SELECT username,email FROM guest_message_contacts
      WHERE target_kind='public_message' AND target_id=?`).get(created.data.sourceKey);
  assert.deepEqual({ ...contact }, { username: '合成公开昵称', email: 'guest@example.test' });

  const first = await call('/api/clues/public');
  assert.equal(first.status, 200);
  assert.equal(first.data.items.length, 1);
  const item = first.data.items[0];
  assert.equal(item.sourceKey, created.data.sourceKey);
  assert.equal(item.body, '合成公开留言正文');
  assert.equal(item.author, '合成公开昵称');
  assert.ok(item.time);
  assert.deepEqual(Object.keys(item).sort(), [
    'author', 'body', 'parentSourceKey', 'source', 'sourceKey', 'sourceUrl', 'time',
  ].sort());
  assert.equal(JSON.stringify(first.data).includes('example.test'), false, 'email must never leak publicly');
  assert.equal(JSON.stringify(first.data).includes('guest@example'), false);

  const second = await call('/api/clues/public');
  assert.deepEqual(second.data, first.data, 'refresh / another browser sees the published message');

  const reviewList = await call('/api/clues?review=1', { who: 'reviewer' });
  assert.equal(reviewList.status, 200);
  assert.equal(reviewList.data.items.length, 0, 'admin clue queue stays separate');

  // Multipart short form also works in guest mode; legacy nickname/author are ignored.
  const form = new FormData();
  form.append('body', '合成表单留言');
  form.append('username', '合成表单昵称');
  form.append('email', 'form-guest@example.test');
  form.append('nickname', '旧昵称不生效');
  const viaForm = await call('/api/clues/public', { method: 'POST', who: 'bob', form });
  assert.equal(viaForm.status, 201);
  const list = await call('/api/clues/public');
  assert.equal(list.data.items.length, 2);
  assert.equal(list.data.items[0].body, '合成表单留言');
  assert.equal(list.data.items[0].author, '合成表单昵称');
});

test('公开留言输入校验：免登录、来源、用户名邮箱与字段边界', async () => {
  const { sql, call } = setup();
  const contact = { username: '留言访客', email: 'visitor@example.test' };
  // Missing contact fields are rejected even without login.
  assert.equal((await call('/api/clues/public', {
    method: 'POST', data: { body: '匿名直出' },
  })).status, 400);
  assert.equal((await call('/api/clues/public', {
    method: 'POST', data: { body: '缺少邮箱', username: '留言访客' },
  })).status, 400);
  assert.equal((await call('/api/clues/public', {
    method: 'POST', data: { body: '冒充管理员', username: '管理员小王', email: 'x@example.test' },
  })).status, 400);
  assert.equal((await call('/api/clues/public', {
    method: 'POST', data: { body: '邮箱当成用户名', username: 'someone@example.test', email: 'x@example.test' },
  })).status, 400);
  assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0);
  assert.equal((await call('/api/clues/public', {
    method: 'POST', who: 'alice', origin: 'https://evil.test', data: { body: '错误来源', ...contact },
  })).status, 403);
  assert.equal((await call('/api/clues/public', {
    method: 'POST', who: 'alice', origin: null, data: { body: '缺少来源', ...contact },
  })).status, 403);
  assert.equal((await call('/api/clues/public', {
    method: 'POST', who: 'alice', headers: { 'Sec-Fetch-Site': 'cross-site' }, data: { body: '跨站', ...contact },
  })).status, 403);

  for (const body of [
    {},
    { body: '   ' },
    { body: 'x'.repeat(5001) },
    { body: '合法', author: 'y'.repeat(121) },
    { body: '合法', author: '昵称', nickname: '重复昵称' },
    { body: '合法', owner: 'alice' },
    { body: '合法', status: 'accepted' },
    { body: '合法', sourceUrl: 'a\nb' },
  ]) {
    const response = await call('/api/clues/public', {
      method: 'POST', who: 'alice', data: { ...contact, ...body },
    });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(typeof response.data.error, 'string');
  }

  const withFile = new FormData();
  withFile.append('body', '合成公开留言');
  withFile.append('username', contact.username);
  withFile.append('email', contact.email);
  withFile.append('file', new Blob([PNG], { type: 'image/png' }), '证据.png');
  const fileRes = await call('/api/clues/public', { method: 'POST', who: 'alice', form: withFile });
  assert.equal(fileRes.status, 400);
  assert.match(fileRes.data.error, /不接受附件/);

  const unknownForm = new FormData();
  unknownForm.append('body', '合成公开留言');
  unknownForm.append('username', contact.username);
  unknownForm.append('email', contact.email);
  unknownForm.append('owner', 'alice');
  assert.equal((await call('/api/clues/public', {
    method: 'POST', who: 'alice', form: unknownForm,
  })).status, 400);

  assert.equal((await call('/api/clues/public', { method: 'DELETE', who: 'alice' })).status, 405);
  assert.equal((await call('/api/clues/public', { method: 'GIVE', who: 'alice' })).status, 405);
});

test('审核员可撤下公开留言与公开投影，私有审核状态与历史私有不被改动', async () => {
  const { sql, call, createClue, reviewClue } = setup();
  const direct = await call('/api/clues/public', {
    method: 'POST', who: 'alice',
    data: { body: '合成直出留言', username: '合成昵称', email: 'direct@example.test' },
  });
  const directKey = encodeURIComponent(direct.data.sourceKey);
  assert.equal((await call(`/api/clues/public/${directKey}/remove`, { method: 'POST' })).status, 401);
  assert.equal((await call(`/api/clues/public/${directKey}/remove`, {
    method: 'POST', who: 'alice',
  })).status, 403);
  const removed = await call(`/api/clues/public/${directKey}/remove`, {
    method: 'POST', who: 'reviewer',
  });
  assert.equal(removed.status, 200);
  assert.equal(removed.data.removed, true);
  assert.equal(sql.prepare('SELECT status FROM public_clues WHERE source_key=?')
    .get(direct.data.sourceKey).status, 'rejected');
  assert.equal((await call('/api/clues/public')).data.items.length, 0);

  // Remove by numeric public row id as well.
  const direct2 = await call('/api/clues/public', {
    method: 'POST', who: 'alice',
    data: { body: '按编号撤下', username: '二次访客', email: 'direct2@example.test' },
  });
  const publicId = sql.prepare('SELECT id FROM public_clues WHERE source_key=?')
    .get(direct2.data.sourceKey).id;
  assert.equal((await call(`/api/clues/public/${publicId}/remove`, {
    method: 'POST', who: 'reviewer',
  })).status, 200);
  assert.equal((await call('/api/clues/public')).data.items.length, 0);

  // Accepted opt-in private clue becomes public; reviewer remove hides only the
  // public projection while the private clue remains accepted and owned.
  const created = await createClue('alice', {
    description: '私有线索正文', publicBody: '合成公开线索正文', publicAuthor: '合成署名',
  });
  const id = created.data.id;
  assert.equal((await reviewClue('reviewer', id, 'accept', '合成采纳')).status, 200);
  assert.equal((await call('/api/clues/public')).data.items.length, 1);
  const clueKey = encodeURIComponent(`clue:${id}`);
  assert.equal((await call(`/api/clues/public/${clueKey}/remove`, {
    method: 'POST', who: 'reviewer',
  })).status, 200);
  assert.equal((await call('/api/clues/public')).data.items.length, 0);
  assert.equal(sql.prepare('SELECT status FROM web_clues WHERE id=?').get(id).status, 'accepted');
  assert.equal((await call('/api/clues', { who: 'alice' })).status, 403);
  assert.equal((await call('/api/clues?review=1', { who: 'reviewer' })).data.items
    .find((entry) => entry.id === id).status, 'accepted');

  // Rejecting a pending opt-in clue never publishes it.
  const pending = await createClue('bob', {
    description: '待审私有', publicBody: '合成待审公开正文',
  });
  assert.equal((await reviewClue('reviewer', pending.data.id, 'reject', '合成驳回')).status, 200);
  assert.equal((await call('/api/clues/public')).data.items.length, 0);
});

test('worker 挂载：匿名公开列表与登录公开发言经真实 worker 路由', async () => {
  const { env, sql } = setup();
  const initial = await worker.fetch(new Request(`${ORIGIN}/api/clues/public`), env);
  assert.equal(initial.status, 200);
  // Anonymous public read: wildcard CORS + short shared cache (no credentials).
  assert.equal(initial.headers.get('access-control-allow-origin'), '*');
  assert.match(initial.headers.get('cache-control'), /^public, max-age=/);
  assert.equal(initial.headers.get('access-control-allow-credentials'), null);
  assert.deepEqual(await initial.json(), { items: [], nextOffset: null });

  const post = await worker.fetch(new Request(`${ORIGIN}/api/clues/public`, {
    method: 'POST',
    headers: {
      Cookie: cookieFor('alice'),
      Origin: ORIGIN,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ body: '挂载公开留言', username: '挂载昵称', email: 'mount@example.test' }),
  }), env);
  assert.equal(post.status, 201);
  const postData = await post.json();
  assert.match(postData.sourceKey, /^message:/);
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 0);

  const after = await worker.fetch(new Request(`${ORIGIN}/api/clues/public`), env);
  assert.equal(after.status, 200);
  const list = await after.json();
  assert.equal(list.items.length, 1);
  assert.equal(list.items[0].body, '挂载公开留言');
  assert.equal(list.items[0].author, '挂载昵称');
  assert.equal(JSON.stringify(list).includes('mount@example.test'), false);

  const privateAnon = await worker.fetch(new Request(`${ORIGIN}/api/clues`), env);
  assert.equal(privateAnon.status, 401);
});

test('切换认证方式的同人拒绝，不同验证人允许，无关联github拒绝且错误不放行', async () => {
  const { sql, env, createClue, reviewClue, fileResponse, call } = setup();
  const ghOwner = 'github:' + '1'.repeat(64);
  const emSame = 'email:' + '2'.repeat(64);
  const emOther = 'email:' + '3'.repeat(64);
  const ghNoLink = 'github:' + '4'.repeat(64);
  const addUser = (id, role, char) => {
    sql.prepare('INSERT INTO users VALUES(?,?,0)').run(id, role);
    sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(
      createHash('sha256').update(char.repeat(43)).digest('hex'), id, '2099-01-01T00:00:00.000Z',
    );
  };
  const key = (account, identity) => sql.prepare('INSERT INTO review_identity_keys VALUES(?,?)').run(account, identity);
  addUser(ghOwner, 'user', 'e');
  addUser(emSame, 'reviewer', 'f');
  addUser(emOther, 'reviewer', 'g');
  addUser(ghNoLink, 'reviewer', 'h');
  addUser('email:' + '9'.repeat(64), 'user', 'i');
  key(ghOwner, 'email:person@example.test');
  key(emSame, 'email:person@example.test');
  key('email:' + '9'.repeat(64), 'email:person@example.test');
  key(emOther, 'email:other@example.test');

  // New guest submissions never carry an account owner, so the independent
  // review gate is exercised on a historical account-owned private clue
  // (seeded directly, exactly like pre-existing production rows).
  const created = await createClue('e', { description: '新访客提交不关联账号' }, {
    name: 'guest.pdf', bytes: PDF, type: 'application/pdf',
  });
  assert.equal(created.status, 201);
  assert.equal(sql.prepare('SELECT owner FROM web_clues WHERE id=?').get(created.data.id).owner
    .startsWith('guest:'), true);
  assert.equal((await reviewClue('f', created.data.id, 'accept', '访客线索')).status, 200);

  sql.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at,file_key,file_name,file_size,file_type)
    VALUES(4801,?, '历史账号私有线索','pending','2025-01-01T00:00:00Z','clues/hist-1','历史.pdf',8,'application/pdf')`)
    .run(ghOwner);
  env.CLUE_FILES.put('clues/hist-1', PDF); // seed private object for the historical row
  const id = 4801;
  assert.equal((await reviewClue('f', id, 'accept', '同人换号')).status, 403);
  assert.equal((await reviewClue('f', id, 'reject', '同人换号')).status, 403);
  assert.equal((await reviewClue('h', id, 'accept', '无关联github')).status, 403);
  assert.equal((await fileResponse('i', id)).status, 403);
  assert.equal((await call('/api/clues', { who: 'i' })).status, 403);
  assert.equal(sql.prepare('SELECT owner,status FROM web_clues WHERE id=?').get(id).status, 'pending');
  assert.equal(sql.prepare('SELECT owner FROM web_clues WHERE id=?').get(id).owner, ghOwner);
  assert.equal((await reviewClue('g', id, 'accept', '不同验证人')).status, 200);
  assert.equal(sql.prepare('SELECT status FROM web_clues WHERE id=?').get(id).status, 'accepted');
  assert.equal((await call('/api/clues', { who: 'f' })).status, 200);
  const reviewerOwn = await call('/api/clues', { who: 'f' });
  assert.equal(reviewerOwn.data.items.some((entry) => Number(entry.id) === id), false,
    'reviewer self-list stays scoped to its own historical rows only');

  sql.exec('DROP TABLE review_identity_keys');
  // A historical account-owned pending row must fail closed when the identity
  // table is unavailable (the review trigger cannot verify independence).
  sql.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at)
    VALUES(4901,'email:${'1'.repeat(64)}','错误不得放行线索','pending','2025-01-01T00:00:00Z')`).run();
  assert.equal((await reviewClue('reviewer', 4901, 'accept', '错误不得放行')).status, 403,
    'missing identity-key table fails closed for account-owned rows');
  assert.equal(sql.prepare('SELECT status FROM web_clues WHERE id=?').get(4901).status, 'pending');
});


test('threads=1：按顶层线程分页，第一页父与全部后代同页、深回复与跨页不丢不重且 sourceUrl 不泄', async () => {
  const { call, sql } = setup();
  const insert = sql.prepare(`INSERT INTO public_clues(
      id,source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,source,status,created_at,published_at
    ) VALUES(?,?,?,?,NULL,'legacy',?,?,?,?,'accepted',?,?)`);
  const add = (id, key, parent, body, author, time) => insert.run(
    id, key, `https://example.invalid/private-thread/${id}`, parent,
    body, author, time, '合成来源', '2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z',
  );
  add(1, 'legacy:syn-root-c', null, '合成根丙', '合成署名丙', '2026-01-01 00:01');
  add(2, 'legacy:syn-root-b', null, '合成根乙', '合成署名乙', '2026-01-01 00:02');
  add(3, 'legacy:syn-b1', 'legacy:syn-root-b', '合成回复乙一', '合成署名乙', '2026-01-01 00:03');
  add(4, 'legacy:syn-b1a', 'legacy:syn-b1', '合成深回复乙二', '合成署名乙', '2026-01-01 00:04');
  add(5, 'legacy:syn-b1a1', 'legacy:syn-b1a', '合成深回复乙三', '合成署名乙', '2026-01-01 00:05');
  add(6, 'legacy:syn-root-a', null, '合成根甲', '合成署名甲', '2026-01-01 00:06');
  add(7, 'legacy:syn-a1', 'legacy:syn-root-a', '合成回复甲一', '合成署名甲', '2026-01-01 00:07');
  add(8, 'legacy:syn-a2', 'legacy:syn-root-a', '合成回复甲二', '合成署名甲', '2026-01-01 00:08');
  add(9, 'legacy:syn-a2a', 'legacy:syn-a2', '合成深回复甲三', '合成署名甲', '2026-01-01 00:09');

  const page1 = await call('/api/clues/public?threads=1&limit=2&offset=0');
  assert.equal(page1.status, 200);
  assert.deepEqual(page1.data.items.map((item) => item.sourceKey), [
    'legacy:syn-root-a', 'legacy:syn-a2', 'legacy:syn-a2a', 'legacy:syn-a1',
    'legacy:syn-root-b', 'legacy:syn-b1', 'legacy:syn-b1a', 'legacy:syn-b1a1',
  ]);
  assert.equal(page1.data.nextOffset, 2, 'nextOffset 按顶层线程计数，不是扁平 items 长度');
  assert.equal(page1.data.items.every((item) => item.sourceUrl === null), true);
  assert.equal(JSON.stringify(page1.data).includes('example.invalid'), false);
  const page1Keys = new Set(page1.data.items.map((item) => item.sourceKey));
  for (const item of page1.data.items) {
    if (item.parentSourceKey) assert.ok(page1Keys.has(item.parentSourceKey), '父项必须在该页同一响应内');
  }

  const page2 = await call('/api/clues/public?threads=1&limit=2&offset=2');
  assert.equal(page2.status, 200);
  assert.deepEqual(page2.data.items.map((item) => item.sourceKey), ['legacy:syn-root-c']);
  assert.equal(page2.data.nextOffset, null);
  const all = [...page1.data.items, ...page2.data.items];
  assert.equal(all.length, 9);
  assert.equal(new Set(all.map((item) => item.sourceKey)).size, 9, '分页无重复、无丢失');
  const byKey = Object.fromEntries(all.map((item) => [item.sourceKey, item]));
  assert.equal(byKey['legacy:syn-a1'].parentSourceKey, 'legacy:syn-root-a');
  assert.equal(byKey['legacy:syn-a2a'].parentSourceKey, 'legacy:syn-a2');
  assert.equal(byKey['legacy:syn-b1a1'].parentSourceKey, 'legacy:syn-b1a');

  // Existing flat API behavior remains compatible; anonymous sourceUrl is null; DB retains provenance.
  const flat = await call('/api/clues/public?limit=2&offset=0');
  assert.equal(flat.status, 200);
  assert.deepEqual(flat.data.items.map((item) => item.sourceKey), ['legacy:syn-a2a', 'legacy:syn-a2']);
  assert.equal(flat.data.nextOffset, 2);
  assert.equal(flat.data.items[0].sourceUrl, null);
  assert.equal(sql.prepare('SELECT source_url FROM public_clues WHERE source_key=?').get('legacy:syn-root-a').source_url,
    'https://example.invalid/private-thread/6');

  for (const bad of [
    '/api/clues/public?threads=0',
    '/api/clues/public?threads=1&threads=1',
    '/api/clues/public?threads=1&limit=0',
    '/api/clues/public?threads=1&offset=-1',
  ]) {
    assert.equal((await call(bad)).status, 400, bad);
  }
  assert.equal((await call('/api/clues/public?threads=1', { method: 'POST' })).status, 415);
});

test('threads=1：登录后同站公开留言即时成为顶层留言，且公开响应不含原帖 sourceUrl', async () => {
  const { call, createClue, reviewClue, sql } = setup();
  const created = await call('/api/clues/public', {
    method: 'POST', who: 'alice',
    data: { body: '合成同站公开留言', username: '合成署名甲', email: 'threads@example.test' },
  });
  assert.equal(created.status, 201);
  const listed = await call('/api/clues/public?threads=1&limit=5&offset=0');
  assert.equal(listed.status, 200);
  assert.equal(listed.data.items.length, 1);
  assert.equal(listed.data.items[0].sourceKey, created.data.sourceKey);
  assert.equal(listed.data.items[0].parentSourceKey, null);
  assert.equal(listed.data.items[0].sourceUrl, null);
  assert.equal(listed.data.nextOffset, null);

  // Private owner/review flow remains authenticated and unchanged.
  assert.equal((await call('/api/clues')).status, 401);
  const clue = await createClue('alice', {
    description: '私有线索', publicBody: '合成公开线索正文', publicAuthor: '合成署名乙',
  });
  assert.equal(clue.status, 201);
  const accepted = await reviewClue('reviewer', clue.data.id, 'accept', '合成审核通过');
  assert.equal(accepted.status, 200);
  assert.equal(accepted.data.item.public.body, '合成公开线索正文');
  assert.equal(sql.prepare('SELECT count(*) n FROM web_clues').get().n, 1);
});


test('threads=1：顶层按发表时间严格倒序、同时间稳定 tie-break，回复同父按时间倒序', async () => {
  const { call, sql } = setup();
  const insert = sql.prepare(`INSERT INTO public_clues(
      id,source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,source,status,created_at,published_at
    ) VALUES(?,?,NULL,?,NULL,'legacy',?,?,?,?,'accepted',?,?)`);
  const add = (id, key, parent, time) => insert.run(
    id, key, parent, `合成正文${id}`, `合成署名${id}`, time, '合成来源',
    '2026-02-01T00:00:00.000Z', '2026-02-01T00:00:00.000Z',
  );
  add(1, 'legacy:syn-old-1', null, '2025-01-01T00:00:00Z');
  add(2, 'legacy:syn-old-2', null, '2025-01-01T00:00:00Z');
  add(3, 'legacy:syn-old-c1', 'legacy:syn-old-1', '2025-01-01T00:05:00Z');
  add(4, 'legacy:syn-old-c2', 'legacy:syn-old-1', '2025-01-01T00:09:00Z');
  add(5, 'legacy:syn-old-c3', 'legacy:syn-old-1', '2025-01-01T00:05:00Z');
  add(6, 'legacy:syn-new-root', null, '2026-01-01T00:00:00Z');

  const first = await call('/api/clues/public?threads=1&limit=10&offset=0');
  assert.equal(first.status, 200);
  assert.deepEqual(first.data.items.map((item) => item.sourceKey), [
    'legacy:syn-new-root',
    'legacy:syn-old-2',
    'legacy:syn-old-1',
    'legacy:syn-old-c2',
    'legacy:syn-old-c3',
    'legacy:syn-old-c1',
  ]);
  const again = await call('/api/clues/public?threads=1&limit=10&offset=0');
  assert.deepEqual(again.data.items.map((item) => item.sourceKey),
    first.data.items.map((item) => item.sourceKey));
  assert.equal(first.data.items.find((item) => item.sourceKey === 'legacy:syn-old-c2').parentSourceKey,
    'legacy:syn-old-1');
  assert.equal(first.data.items.find((item) => item.sourceKey === 'legacy:syn-old-c3').parentSourceKey,
    'legacy:syn-old-1');
  assert.equal(first.data.items.find((item) => item.sourceKey === 'legacy:syn-old-c1').parentSourceKey,
    'legacy:syn-old-1');
});
