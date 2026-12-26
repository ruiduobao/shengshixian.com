// Public /api/v1/contributions contract with the 010 unified queue.
// Real SQLite (node:sqlite) migrations 009 + 010, plus a D1-shaped batch
// wrapper so every write path exercises a real transaction.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import worker from './worker.mjs';
import { handlePublicIntake } from './public-intake.mjs';
import { enqueueContribution, handleContributionReview } from './contribution-review.mjs';

const ORIGIN = 'https://example.test';
const MIGRATION_009 = readFileSync(new URL('./migrations/009_public_intake.sql', import.meta.url), 'utf8');
const MIGRATION_010 = readFileSync(new URL('./migrations/010_contribution_review.sql', import.meta.url), 'utf8');
const SCHEMA_SQL = readFileSync(new URL('./schema.sql', import.meta.url), 'utf8');

function makeDb({ migrations = [MIGRATION_009, MIGRATION_010], failInsertValue = null } = {}) {
  const sql = new DatabaseSync(':memory:');
  for (const m of migrations) sql.exec(m);
  if (failInsertValue) {
    sql.exec(`CREATE TRIGGER test_force_fail BEFORE INSERT ON contribution_items
      WHEN NEW.reason = '${failInsertValue}'
      BEGIN SELECT RAISE(ABORT, 'forced test failure'); END;`);
  }
  function bound(query, params) {
    return {
      _sql: query, _params: params,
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
        for (const s of statements) {
          const q = String(s._sql || '').trim().toUpperCase();
          if (/\bRETURNING\b/.test(q)) {
            out.push({ success: true, results: sql.prepare(s._sql).all(...s._params), meta: { changes: 0 } });
          } else {
            const r = sql.prepare(s._sql).run(...s._params);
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
  return { sql, db };
}

function makeEnv(db) {
  return {
    DB: db,
    ASSETS: {
      async fetch(request) {
        const url = new URL(request.url);
        const body = { '/api/index.json': JSON.stringify({ name: 'x' }) }[url.pathname];
        if (body === undefined) return new Response('missing', { status: 404 });
        return new Response(body, { status: 200, headers: { 'Content-Type': 'application/json' } });
      },
    },
  };
}

function setup(options = {}) {
  const { sql, db } = makeDb(options);
  return { sql, db, env: makeEnv(db) };
}

function call(env, path, options = {}) {
  const req = new Request(`http://127.0.0.1${path}`, {
    method: options.method || 'GET',
    headers: options.headers,
    body: options.body,
  });
  return handlePublicIntake(req, env);
}

function valid(overrides = {}) {
  return {
    schema: 'ctamap.contribution.v1',
    username: '张三',
    email: 'zhangsan@example.com',
    target: { year: 2024, level: 'county', province: '110000', featureId: 'EX_ID' },
    field: 'name',
    newValue: '新名称',
    reason: '依据 2024 年民政部公告（正文第 3 条）。',
    evidence: [{ title: '民政部公告', url: 'https://www.mca.gov.cn/', locator: '正文' }],
    agent: { name: 'qa-agent', model: 'model-x', version: '1' },
    ...overrides,
  };
}

function post(env, body, headers = {}) {
  return call(env, '/api/v1/contributions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: typeof body === 'string' ? body : JSON.stringify(body),
  });
}

test('malformed submissions are 400 even without a D1 binding; valid body is 503', async () => {
  const env = {};
  for (const bad of [
    {},
    { schema: 'ctamap.contribution.v1', username: '张三', email: 'a@b.co' },
    valid({ username: undefined }),
    valid({ email: undefined }),
    valid({ email: 'not-an-email' }),
    valid({ username: 'official admin' }),
    valid({ field: 'geometry' }),
    valid({ target: { year: 1948, level: 'county', province: '110000', featureId: 'x' } }),
    valid({ target: { year: 2024, level: 'county', province: '11000', featureId: 'x' } }),
    valid({ target: { year: 2024, level: 'county', province: '110000', featureId: '' } }),
    valid({ field: 'code', newValue: 'not-code' }),
    valid({ newValue: '' }),
    valid({ reason: '' }),
    valid({ evidence: [] }),
    valid({ evidence: [{ title: 't', url: 'ftp://example.org/x' }] }),
    valid({ evidence: [{ title: 't', url: 'https://example.org/x?access_token=abc' }] }),
    valid({ evidence: [{ title: 't', url: 'https://user:pw@example.org/x' }] }),
    valid({ schema: 'ctamap.other.v1' }),
    valid({ contact: 'api_key=abcdefgh' }),
  ]) {
    const res = await post(env, bad);
    assert.equal(res.status, 400, JSON.stringify(bad).slice(0, 110));
    const body = await res.json();
    assert.equal(typeof (body.error || body.code), 'string');
    assert.equal(res.headers.get('cache-control'), 'no-store');
    assert.equal(JSON.stringify(body).includes('@'), false, 'must not echo email');
  }
  let res = await call(env, '/api/v1/contributions', {
    method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: 'x',
  });
  assert.equal(res.status, 415);
  const huge = JSON.stringify(valid({ reason: 'x'.repeat(70 * 1024) }));
  res = await post(env, huge);
  assert.equal(res.status, 413);
  res = await post(env, valid());
  assert.equal(res.status, 503);
  assert.equal((await res.json()).code, 'intake_unavailable');
});

test('valid submission atomically writes 009 + 010 queue + private contact only', async () => {
  const { sql, env } = setup({ migrations: [SCHEMA_SQL, MIGRATION_009, MIGRATION_010] });
  const res = await post(env, valid(), { 'Idempotency-Key': 'k1', 'User-Agent': 'secret-ua/1.0', 'X-Forwarded-For': '203.0.113.9' });
  assert.equal(res.status, 201);
  const body = await res.json();
  assert.deepEqual(Object.keys(body).sort(), ['agent', 'createdAt', 'field', 'id', 'newValue', 'reason', 'status', 'target']);
  assert.equal(body.status, 'pending');
  assert.equal(body.agent, 'qa-agent (model-x) 1');
  assert.equal(body.target.featureId, 'EX_ID');
  assert.equal(typeof body.id, 'string');

  // 009 ledger row (public receipt) and 010 queue item, linked 1:1.
  const legacy = sql.prepare('SELECT * FROM public_intake_proposals WHERE id=?').get(body.id);
  assert.equal(legacy.status, 'pending');
  assert.equal(legacy.idempotency_key, 'k1');
  assert.equal(legacy.agent_ua, null, 'User-Agent must never be stored');
  assert.equal(legacy.baseline_json, null);
  const item = sql.prepare('SELECT * FROM contribution_items WHERE id=?').get(`q-${body.id}`);
  assert.equal(item.kind, 'attribute');
  assert.equal(item.origin, 'public-intake');
  assert.equal(item.legacy_intake_id, body.id);
  assert.equal(item.status, 'pending');
  assert.equal(item.version, 0);
  assert.equal(item.dedupe_key, legacy.dedupe_key);
  assert.equal(item.subject_id.length, 32);

  // Contact is private and only in contribution_contacts.
  const contact = sql.prepare('SELECT * FROM contribution_contacts').all();
  assert.equal(contact.length, 1);
  assert.equal(contact[0].username, '张三');
  assert.equal(contact[0].email, 'zhangsan@example.com');
  assert.equal(contact[0].subject_id, item.subject_id);
  const itemCols = sql.prepare("SELECT name FROM pragma_table_info('contribution_items')").all().map((r) => r.name);
  assert.equal(itemCols.some((c) => /email|username|subject_contact|user_agent|agent_ua|\bip\b/i.test(c)), false);
  const legacyCols = sql.prepare("SELECT name FROM pragma_table_info('public_intake_proposals')").all().map((r) => r.name);
  assert.equal(legacyCols.includes('email'), false);
  assert.equal(legacyCols.includes('username'), false);

  // Published/proposal side untouched.
  for (const table of ['web_proposals', 'topology_features', 'reviewed_attribute_patches', 'web_review_events']) {
    assert.equal(sql.prepare(`SELECT count(*) n FROM ${table}`).get().n, 0, table);
  }

  // Public receipt and list never expose contact or UA.
  const receipt = await (await call(env, `/api/v1/contributions/${body.id}`)).json();
  assert.deepEqual(Object.keys(receipt).sort(),
    ['agent', 'createdAt', 'field', 'id', 'newValue', 'reason', 'status', 'target']);
  const list = await (await call(env, '/api/v1/contributions?status=pending&limit=5')).json();
  assert.equal(list.items.length, 1);
  assert.equal(list.items[0].id, body.id);
  const serialized = JSON.stringify([body, receipt, list]);
  for (const secret of ['zhangsan@example.com', '张三', 'secret-ua', '203.0.113.9', 'agent_ua', 'subject_id', 'dedupe_key']) {
    assert.equal(serialized.includes(secret), false, `leaked ${secret}`);
  }
});

test('idempotency replay, key conflict, content duplicate and new content', async () => {
  const { sql, env } = setup();
  const created = await post(env, valid(), { 'Idempotency-Key': 'k1' });
  assert.equal(created.status, 201);
  const createdBody = await created.json();

  const replay = await post(env, valid(), { 'Idempotency-Key': 'k1' });
  assert.equal(replay.status, 200);
  const replayBody = await replay.json();
  assert.equal(replayBody.id, createdBody.id);
  assert.equal(replayBody.idempotentReplay, true);
  assert.equal(sql.prepare('SELECT count(*) n FROM public_intake_proposals').get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contacts').get().n, 1);

  // Same key, different content -> 409 idempotency_conflict, no new rows.
  const conflict = await post(env, valid({ newValue: '另一个名称' }), { 'Idempotency-Key': 'k1' });
  assert.equal(conflict.status, 409);
  const conflictBody = await conflict.json();
  assert.equal(conflictBody.code, 'idempotency_conflict');
  assert.equal(conflictBody.existingId, createdBody.id);
  assert.equal(conflictBody.error.includes('zhangsan'), false);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) n FROM public_intake_proposals').get().n, 1);

  // Same content, no key -> 409 duplicate pointing at the live row.
  const dup = await post(env, valid());
  assert.equal(dup.status, 409);
  const dupBody = await dup.json();
  assert.equal(dupBody.code, 'duplicate');
  assert.equal(dupBody.existingId, createdBody.id);
  assert.equal(sql.prepare('SELECT count(*) n FROM public_intake_proposals').get().n, 1);

  // Different content + new key -> a second independent pending row.
  const other = await post(env, valid({ newValue: '另一个名称' }), { 'Idempotency-Key': 'k2' });
  assert.equal(other.status, 201);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 2);
  assert.equal(sql.prepare('SELECT count(*) n FROM public_intake_proposals').get().n, 2);
  // Two submissions by the same email share one private contact row.
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contacts').get().n, 1);
});

test('replay checks contact, agent and origin before writing and after a UNIQUE race', async () => {
  const { sql, db, env } = setup();
  const key = { 'Idempotency-Key': 'strict-replay' };
  const first = await post(env, valid(), key);
  assert.equal(first.status, 201);
  const { id } = await first.json();
  const snapshot = () => ['public_intake_proposals', 'contribution_items', 'contribution_contacts']
    .map((table) => sql.prepare(`SELECT * FROM ${table}`).all());
  const before = snapshot();

  // Hide the winner during the precheck. SQLite still enforces the unique key
  // during the write, and conflict recovery sees the committed winner.
  const raceDb = () => {
    let writing = false;
    return {
      prepare(query) {
        if (!writing && /^SELECT .+ WHERE idempotency_key = \?/.test(query)) {
          return { bind: () => ({ first: async () => null }) };
        }
        return db.prepare(query);
      },
      batch(statements) {
        writing = true;
        return db.batch(statements);
      },
    };
  };
  for (const binding of [() => db, raceDb]) {
    const replay = await post({ ...env, DB: binding() }, valid({
      username: ' 张三 ', email: 'ZHANGSAN@EXAMPLE.COM',
    }), key);
    assert.equal(replay.status, 200);
    assert.equal((await replay.json()).id, id);
    for (const overrides of [
      { email: 'changed@example.com' },
      { username: '另一署名' },
      { agent: { ...valid().agent, name: 'changed-agent' } },
    ]) {
      const response = await post({ ...env, DB: binding() }, valid(overrides), key);
      assert.equal(response.status, 409);
      const body = await response.json();
      assert.equal(body.code, 'idempotency_conflict');
      assert.equal(body.existingId, id);
    }
    await assert.rejects(() => enqueueContribution(binding(), {
      ...valid(), kind: 'attribute', origin: 'editor', agentLabel: 'qa-agent (model-x) 1',
      idempotencyKey: 'strict-replay',
    }), { status: 409, code: 'idempotency_conflict' });
  }
  assert.deepEqual(snapshot(), before);
  assert.equal((await call(env, `/api/v1/contributions/${id}`)).status, 200);

  const editor = await enqueueContribution(db, {
    ...valid(), kind: 'attribute', origin: 'editor', agentLabel: 'qa-agent (model-x) 1',
    idempotencyKey: 'editor-key',
  });
  const crossEntry = await post(env, valid(), { 'Idempotency-Key': 'editor-key' });
  assert.equal(crossEntry.status, 409);
  assert.equal((await crossEntry.json()).existingId, null);
  const receipt = await (await call(env, `/api/v1/contributions/${editor.id}`)).json();
  assert.deepEqual(Object.keys(receipt).sort(), ['createdAt', 'id', 'kind', 'status', 'updatedAt', 'version']);
});

test('earlier 010 public rows replay only when their saved contact and agent still match', async () => {
  const { sql, env } = setup();
  const input = valid();
  const key = { 'Idempotency-Key': 'prior-010' };
  const created = await post(env, input, key);
  assert.equal(created.status, 201);
  const { id } = await created.json();
  // Recreate the prior content digest from its sorted payload keys.
  const priorPayload = JSON.stringify({
    baseline: null,
    evidence: [{ locator: input.evidence[0].locator, title: input.evidence[0].title, url: input.evidence[0].url }],
    field: input.field, kind: 'attribute', newValue: input.newValue, reason: input.reason,
    target: { featureId: input.target.featureId, level: input.target.level, province: input.target.province, year: input.target.year },
  });
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(priorPayload));
  sql.exec('DROP TRIGGER contribution_items_content_immutable');
  sql.prepare('UPDATE contribution_items SET content_hash=? WHERE legacy_intake_id=?')
    .run(Buffer.from(digest).toString('hex'), id);

  const replay = await post(env, input, key);
  assert.equal(replay.status, 200);
  assert.equal((await replay.json()).id, id);
  for (const overrides of [{ username: '不同署名' }, { email: 'changed@example.com' }]) {
    assert.equal((await post(env, valid(overrides), key)).status, 409);
  }
  // The old hash did not contain the agent. The ledger supplies that check.
  sql.prepare('UPDATE public_intake_proposals SET agent_label=? WHERE id=?').run('different-label', id);
  assert.equal((await post(env, input, key)).status, 409);
});

test('atomic failure rolls back contact, 009 row and 010 item together', async () => {
  const { sql, env } = setup({ failInsertValue: 'FORCE-ROLLBACK' });
  const res = await post(env, valid({ reason: 'FORCE-ROLLBACK' }));
  assert.equal(res.status, 503);
  assert.equal((await res.json()).code, 'intake_unavailable');
  for (const table of ['public_intake_proposals', 'contribution_items', 'contribution_contacts']) {
    assert.equal(sql.prepare(`SELECT count(*) n FROM ${table}`).get().n, 0, `${table} must stay empty`);
  }
});

test('010 without 009 fails closed with zero partial rows', async () => {
  const { sql, env } = setup({ migrations: [MIGRATION_010] });
  const res = await post(env, valid());
  assert.equal(res.status, 503);
  assert.equal((await res.json()).code, 'intake_unavailable');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contacts').get().n, 0);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 0);
});

test('009-only database fails closed (queue table missing)', async () => {
  const { sql, env } = setup({ migrations: [MIGRATION_009] });
  const res = await post(env, valid());
  assert.equal(res.status, 503);
  assert.equal((await res.json()).code, 'intake_unavailable');
  assert.equal(sql.prepare('SELECT count(*) n FROM public_intake_proposals').get().n, 0);
});

test('GET list/receipt validation, cursor pagination and legacy 009 history', async () => {
  const { sql, env } = setup();
  const ids = [];
  for (const [name, key] of [['A名', 'a'], ['B名', 'b'], ['C名', 'c']]) {
    const r = await post(env, valid({ newValue: name }), { 'Idempotency-Key': key });
    assert.equal(r.status, 201);
    ids.push((await r.json()).id);
  }
  const page1 = await (await call(env, '/api/v1/contributions?status=pending&limit=2')).json();
  assert.equal(page1.status, 'pending');
  assert.equal(page1.limit, 2);
  assert.equal(page1.items.length, 2);
  assert.equal(page1.items[0].id, ids[2]);
  assert.equal(typeof page1.nextCursor, 'string');
  const page2 = await (await call(env, `/api/v1/contributions?status=pending&limit=2&cursor=${page1.nextCursor}`)).json();
  assert.equal(page2.items.length, 1);
  assert.equal(page2.items[0].id, ids[0]);
  assert.equal(page2.nextCursor, null);

  assert.equal((await call(env, '/api/v1/contributions?status=accepted')).status, 400);
  assert.equal((await call(env, '/api/v1/contributions?limit=51')).status, 400);
  assert.equal((await call(env, '/api/v1/contributions?limit=0')).status, 400);
  assert.equal((await call(env, '/api/v1/contributions?extra=1')).status, 400);
  assert.equal((await call(env, '/api/v1/contributions?cursor=abc')).status, 400);
  assert.equal((await call(env, '/api/v1/contributions/does-not-exist')).status, 404);

  // A pre-010 009 row (legacy history) stays readable and listable.
  sql.prepare(`INSERT INTO public_intake_proposals(
    id,dedupe_key,idempotency_key,subject_hash,agent_label,agent_ua,year,level,province,feature_id,
    field,new_value,reason,evidence_json,baseline_json,status,created_at)
    VALUES('legacy-1', '${'a'.repeat(64)}', NULL, '${'b'.repeat(32)}', NULL, NULL, 2020, 'county',
      '340000', 'LEG', 'name', '旧名', '历史提交', '[]', NULL, 'triaged', '2020-01-01T00:00:00.000Z')`).run();
  const legacy = await call(env, '/api/v1/contributions/legacy-1');
  assert.equal(legacy.status, 200);
  const legacyBody = await legacy.json();
  assert.equal(legacyBody.status, 'triaged');
  assert.equal(legacyBody.id, 'legacy-1');
  assert.equal(JSON.stringify(legacyBody).includes('email'), false);
  const triaged = await (await call(env, '/api/v1/contributions?status=triaged')).json();
  assert.equal(triaged.items.length, 1);
  assert.equal(triaged.items[0].id, 'legacy-1');
});

test('legacy 009 receipt stays readable and its key cannot replay without a contact snapshot', async () => {
  const { sql, env } = setup();
  // Compute the exact legacy digest for the canonical valid() payload.
  const digest = await (async () => {
    const d = valid();
    const sorted = d.evidence.map((e) => [e.title, e.url, e.locator || ''])
      .sort((a, b) => (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
    const raw = JSON.stringify({
      target: d.target,
      field: d.field,
      newValue: d.newValue,
      reason: d.reason,
      evidence: sorted,
      agent: 'qa-agent (model-x) 1',
    });
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(raw));
    return Array.from(new Uint8Array(hash), (b) => b.toString(16).padStart(2, '0')).join('');
  })();
  sql.prepare(`INSERT INTO public_intake_proposals(
    id,dedupe_key,idempotency_key,subject_hash,agent_label,agent_ua,year,level,province,feature_id,
    field,new_value,reason,evidence_json,baseline_json,status,created_at)
    VALUES('legacy-key', ?, 'legacy-k', '${'c'.repeat(32)}', 'qa-agent (model-x) 1', NULL,
      2024, 'county', '110000', 'EX_ID', 'name', '新名称', ?, ?, NULL, 'pending', '2024-01-01T00:00:00.000Z')`)
    .run(digest, valid().reason, JSON.stringify(valid().evidence));
  const before = sql.prepare('SELECT * FROM public_intake_proposals').get();
  for (const input of [valid(), valid({ newValue: '不同内容' })]) {
    const response = await post(env, input, { 'Idempotency-Key': 'legacy-k' });
    assert.equal(response.status, 409);
    const body = await response.json();
    assert.equal(body.code, 'idempotency_conflict');
    assert.equal(body.existingId, 'legacy-key');
    assert.equal((await call(env, `/api/v1/contributions/${body.existingId}`)).status, 200);
  }
  assert.deepEqual(sql.prepare('SELECT * FROM public_intake_proposals').get(), before);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contacts').get().n, 0);
});

test('worker wiring keeps CORS, HEAD and preflight behavior for the anonymous route', async () => {
  const { env } = setup();
  const created = await (await post(env, valid(), { 'Idempotency-Key': 'h' })).json();
  const get = await worker.fetch(new Request(`${ORIGIN}/api/v1/contributions/${created.id}`), env, {});
  assert.equal(get.status, 200);
  assert.equal(get.headers.get('access-control-allow-origin'), '*');
  const head = await worker.fetch(new Request(`${ORIGIN}/api/v1/contributions/${created.id}`, { method: 'HEAD' }), env, {});
  assert.equal(head.status, 200);
  assert.equal(head.body, null);
  assert.equal(head.headers.get('access-control-allow-origin'), '*');
  const pre = await worker.fetch(new Request(`${ORIGIN}/api/v1/contributions`, {
    method: 'OPTIONS', headers: { Origin: 'https://agent.example', 'Access-Control-Request-Method': 'POST' },
  }), env, {});
  assert.equal(pre.status, 204);
  assert.match(pre.headers.get('access-control-allow-headers'), /Idempotency-Key/);
  const method = await call(env, '/api/v1/contributions/x', { method: 'DELETE' });
  assert.equal(method.status, 405);
  assert.match(method.headers.get('allow'), /GET/);
});

test('editor q-UUID receipt exposes only minimal status fields and never public-intake internals', async () => {
  const { db, env } = setup();
  const editor = await enqueueContribution(db, {
    kind: 'attribute', origin: 'editor', username: '编辑乙', email: 'editor.b@example.com',
    target: { year: 2024, level: 'county', province: '110000', featureId: 'FEAT_9' },
    field: 'name', newValue: '编辑器新名称', reason: '依据省级公告，联系人 editor.b@example.com',
    evidence: [{ title: '省级公告', url: 'https://example.gov.cn/notice' }],
    baseline: { oldValue: '旧名', baseVersion: 'v2' },
  });
  assert.match(editor.id, /^q-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);

  const res = await call(env, `/api/v1/contributions/${editor.id}`);
  assert.equal(res.status, 200);
  const body = await res.json();
  assert.deepEqual(Object.keys(body).sort(), ['createdAt', 'id', 'kind', 'status', 'updatedAt', 'version']);
  assert.equal(body.id, editor.id);
  assert.equal(body.kind, 'attribute');
  assert.equal(body.status, 'pending');
  assert.equal(body.version, 0);
  const text = JSON.stringify(body);
  for (const forbidden of [
    'editor.b@example.com', '编辑乙', '编辑器新名称', 'FEAT_9', '依据省级公告', 'example.gov.cn',
    '旧名', 'v2', 'evidence', 'reason', 'newValue', 'target', 'baseline', 'email', 'username',
  ]) {
    assert.equal(text.includes(forbidden), false, `editor receipt leaked ${forbidden}`);
  }

  // Approve the editor item: the receipt says approved (never published) and
  // still only exposes the minimal six fields.
  const reviewEnv = { DB: db, CTA_ADMIN_TOKEN: 'A'.repeat(40), CTA_REVIEW_AGENT_TOKEN: 'B'.repeat(40) };
  const decision = await handleContributionReview(new Request(`http://127.0.0.1/api/admin/contributions/${editor.id}/decision`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${reviewEnv.CTA_ADMIN_TOKEN}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision: 'approve', version: 0, reason: '证据充分，通过。' }),
  }), reviewEnv);
  assert.equal(decision.status, 200);
  const approved = await (await call(env, `/api/v1/contributions/${editor.id}`)).json();
  assert.deepEqual(Object.keys(approved).sort(), ['createdAt', 'id', 'kind', 'status', 'updatedAt', 'version']);
  assert.equal(approved.status, 'approved');
  assert.equal(approved.version, 1);
  assert.equal(JSON.stringify(approved).includes('published'), false);
  assert.equal(JSON.stringify(approved).includes('adopted'), false);

  // The public-intake q-id (`q-<009 id>`) must never be readable through the
  // editor q-UUID receipt path, even though the 009 bare id stays readable.
  const publicItem = await (await post(env, valid(), { 'Idempotency-Key': 'qtest' })).json();
  const publicQ = `q-${publicItem.id}`;
  assert.equal((await call(env, `/api/v1/contributions/${publicItem.id}`)).status, 200);
  const leaked = await call(env, `/api/v1/contributions/${publicQ}`);
  assert.equal(leaked.status, 404);
  assert.equal((await leaked.json()).code, 'not_found');

  // Unknown or non-canonical q shapes never resolve either.
  for (const bad of [
    'q-00000000-0000-4000-8000-000000000000',
    `q-${editor.id.slice(2).toUpperCase()}`,
    `Q-${editor.id.slice(2)}`,
    'q-ffffffff-ffff-ffff-ffff-ffffffffffff',
  ]) {
    const r = await call(env, `/api/v1/contributions/${bad}`);
    assert.equal(r.status, 404, bad);
  }
});
