// Unified contribution review queue (010): auth separation, advice-only agent,
// admin optimistic-lock decisions, immutable history, private contact
// isolation, legacy 009 bridge, pagination and fail-closed behavior.
// Real SQLite (node:sqlite) with a D1-shaped transactional batch wrapper.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import {
  handleContributionReview, enqueueContribution, prepareContribution, ContributionError,
} from './contribution-review.mjs';

const SCHEMA_SQL = readFileSync(new URL('./schema.sql', import.meta.url), 'utf8');
const MIGRATION_009 = readFileSync(new URL('./migrations/009_public_intake.sql', import.meta.url), 'utf8');
const MIGRATION_010 = readFileSync(new URL('./migrations/010_contribution_review.sql', import.meta.url), 'utf8');
const ORIGIN = 'http://127.0.0.1';
const ADMIN_TOKEN = 'A'.repeat(40);
const AGENT_TOKEN = 'B'.repeat(40);

function makeDb({ migrations = [SCHEMA_SQL, MIGRATION_009, MIGRATION_010], omitBatch = false } = {}) {
  const sql = new DatabaseSync(':memory:');
  for (const m of migrations) sql.exec(m);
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
  };
  if (!omitBatch) {
    db.batch = async (statements) => {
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
    };
  }
  return { sql, db };
}

function makeEnv(db) {
  return { DB: db, CTA_ADMIN_TOKEN: ADMIN_TOKEN, CTA_REVIEW_AGENT_TOKEN: AGENT_TOKEN };
}

function call(env, path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.token) headers.Authorization = `Bearer ${options.token}`;
  if (options.body !== undefined) headers['Content-Type'] = headers['Content-Type'] || 'application/json';
  const body = options.body === undefined ? undefined
    : (typeof options.body === 'string' ? options.body : JSON.stringify(options.body));
  return handleContributionReview(new Request(`${ORIGIN}${path}`, {
    method: options.method || 'GET', headers, body,
  }), env);
}

async function callJson(env, path, options = {}) {
  const res = await call(env, path, options);
  if (res === null) return { status: null, body: null };
  return { status: res.status, body: await res.json(), headers: res.headers };
}

function editorInput(overrides = {}) {
  return {
    kind: 'attribute',
    origin: 'editor',
    username: '编辑甲',
    email: 'editor.a@example.com',
    target: { year: 2024, level: 'county', province: '110000', featureId: 'FEAT_1' },
    field: 'name',
    newValue: '新名称',
    reason: '依据 2024 年民政部公告。',
    evidence: [{ title: '民政部公告' }],
    baseline: { oldValue: '旧名称', baseVersion: 'v1' },
    ...overrides,
  };
}

function seed(sql, overrides = {}) {
  const row = {
    id: 'legacy-' + Math.random().toString(36).slice(2, 10),
    dedupe_key: 'd'.repeat(64),
    idempotency_key: null,
    subject_hash: 's'.repeat(32),
    agent_label: null,
    year: 2020, level: 'county', province: '340000', feature_id: 'LEG',
    field: 'name', new_value: '旧名', reason: '历史提交',
    evidence_json: '[]', baseline_json: null, status: 'pending',
    created_at: '2020-01-01T00:00:00.000Z',
    ...overrides,
  };
  sql.prepare(`INSERT INTO public_intake_proposals(
    id,dedupe_key,idempotency_key,subject_hash,agent_label,agent_ua,year,level,province,feature_id,
    field,new_value,reason,evidence_json,baseline_json,status,created_at)
    VALUES(?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?,?,?)`).run(
    row.id, row.dedupe_key, row.idempotency_key, row.subject_hash, row.agent_label,
    row.year, row.level, row.province, row.feature_id, row.field, row.new_value,
    row.reason, row.evidence_json, row.baseline_json, row.status, row.created_at,
  );
  return row;
}

// ---------------------------------------------------------------------------

test('admin and agent tokens are independent and fail closed', async () => {
  const { db } = makeDb();
  const env = makeEnv(db);

  for (const [path, opts] of [
    ['/api/admin/contributions', {}],
    ['/api/admin/contributions', { token: 'wrong' }],
    ['/api/admin/contributions', { token: AGENT_TOKEN }],
    ['/api/v1/review-queue', {}],
    ['/api/v1/review-queue', { token: AGENT_TOKEN.replace('B', 'C') }],
    ['/api/v1/review-queue', { token: ADMIN_TOKEN }],
  ]) {
    const r = await callJson(env, path, opts);
    assert.equal(r.status, 403, `${path} ${JSON.stringify(opts)}`);
    assert.equal(r.body.code, 'review_auth_required');
    assert.equal(r.headers.get('cache-control'), 'no-store');
  }
  assert.equal((await callJson(env, '/api/admin/contributions', { token: ADMIN_TOKEN })).status, 200);
  assert.equal((await callJson(env, '/api/v1/review-queue', { token: AGENT_TOKEN })).status, 200);
  // Unrelated paths and malformed paths return null / 404, never a private read.
  assert.equal(await handleContributionReview(new Request(`${ORIGIN}/api/years`), env), null);
  assert.equal((await callJson(env, '/api/admin/contributions/x/y/z', { token: ADMIN_TOKEN })).status, 404);

  // Missing DB / missing queue tables fail closed.
  const noDb = await callJson({ CTA_ADMIN_TOKEN: ADMIN_TOKEN }, '/api/admin/contributions', { token: ADMIN_TOKEN });
  assert.equal(noDb.status, 503);
  assert.equal(noDb.body.code, 'review_unavailable');
  const { db: pre010 } = makeDb({ migrations: [MIGRATION_009] });
  const oldDb = await callJson(makeEnv(pre010), '/api/admin/contributions', { token: ADMIN_TOKEN });
  assert.equal(oldDb.status, 503);
  const noBatch = makeDb({ omitBatch: true });
  const nb = await callJson(makeEnv(noBatch.db), '/api/admin/contributions', { token: ADMIN_TOKEN });
  assert.equal(nb.status, 503);
});

test('enqueueContribution stores contact privately and queues attribute/geometry/topology', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);

  const attr = await enqueueContribution(db, editorInput());
  assert.equal(attr.status, 'pending');
  assert.equal(attr.version, 0);
  assert.equal(attr.replay, false);
  assert.match(attr.id, /^q-/);
  assert.equal(attr.kind, 'attribute');
  assert.deepEqual(attr.baseline, { oldValue: '旧名称', baseVersion: 'v1' });
  assert.equal(attr.newValue, '新名称');

  const geo = await enqueueContribution(db, editorInput({
    kind: 'geometry', field: undefined, newValue: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] },
    reason: '几何纠偏', evidence: [{ title: '省测绘院', url: 'https://example.gov.cn/g' }],
    baseline: { geometrySha256: 'abc', geoVersion: 3 },
  }));
  assert.equal(geo.kind, 'geometry');
  assert.equal(geo.field, null);
  assert.equal(geo.newValue.type, 'Polygon');

  const topo = await enqueueContribution(db, editorInput({
    kind: 'topology', field: undefined, target: { year: 2024, level: 'province', province: '110000' },
    newValue: { changes: [{ id: 'FEAT_1', after: null }] }, reason: '拓扑调整', evidence: [{ title: '内部台帐' }],
    baseline: { baseHash: 'h', version: 2 },
  }));
  assert.equal(topo.kind, 'topology');
  assert.equal(topo.target.featureId, undefined);

  const contact = sql.prepare('SELECT * FROM contribution_contacts').all();
  assert.equal(contact.length, 1, 'same email shares one private contact');
  assert.equal(contact[0].username, '编辑甲');
  assert.equal(contact[0].email, 'editor.a@example.com');
  assert.equal(contact[0].email_domain, 'example.com');

  // No identity column exists on the queue table.
  const cols = sql.prepare("SELECT name FROM pragma_table_info('contribution_items')").all().map((r) => r.name);
  assert.equal(cols.some((c) => /email|username|user_agent|agent_ua|\bip\b/i.test(c)), false);

  const all = await callJson(env, '/api/admin/contributions', { token: ADMIN_TOKEN });
  assert.equal(all.status, 200);
  assert.equal(all.body.items.length, 3);
  assert.equal(all.body.nextCursor, null);
  const detail = await callJson(env, `/api/admin/contributions/${attr.id}`, { token: ADMIN_TOKEN });
  assert.equal(detail.status, 200);
  assert.deepEqual(detail.body.item.baseline, { oldValue: '旧名称', baseVersion: 'v1' });
  assert.deepEqual(detail.body.advices, []);
  assert.deepEqual(detail.body.decisions, []);
  assert.equal(detail.body.contactStatus, 'present');
  const serialized = JSON.stringify([all.body, detail.body]);
  for (const secret of ['editor.a@example.com', '编辑甲', 'subject_id', 'subjectId', 'email']) {
    assert.equal(serialized.includes(secret), false, `leaked ${secret}`);
  }

  // Portability failure: malformed geometry is rejected before storage.
  await assert.rejects(
    () => enqueueContribution(db, editorInput({ kind: 'geometry', field: undefined, newValue: '{bad json' })),
    (e) => e instanceof ContributionError && e.status === 400 && e.code === 'invalid_value',
  );
});

test('enqueue idempotency: same key replays, different content 409, duplicate content 409', async () => {
  const { sql, db } = makeDb();
  const input = editorInput({ idempotencyKey: 'idem-1' });
  const first = await enqueueContribution(db, input);
  assert.equal(first.replay, false);
  const replay = await enqueueContribution(db, editorInput({ idempotencyKey: 'idem-1' }));
  assert.equal(replay.replay, true);
  assert.equal(replay.id, first.id);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 1);

  await assert.rejects(
    () => enqueueContribution(db, editorInput({ idempotencyKey: 'idem-1', newValue: '改变内容' })),
    (e) => e instanceof ContributionError && e.status === 409 && e.code === 'idempotency_conflict',
  );
  await assert.rejects(
    () => enqueueContribution(db, editorInput()),
    (e) => e instanceof ContributionError && e.status === 409 && e.code === 'duplicate',
  );
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 1);
});

test('agent advice is append-only and can never change status or version', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const item = await enqueueContribution(db, editorInput());
  const before = sql.prepare('SELECT * FROM contribution_items WHERE id=?').get(item.id);

  const queue = await callJson(env, '/api/v1/review-queue', { token: AGENT_TOKEN });
  assert.equal(queue.status, 200);
  assert.equal(queue.body.items.length, 1);
  assert.equal(Object.hasOwn(queue.body.items[0], 'contactStatus'), false);
  const agentDetail = await callJson(env, `/api/v1/review-queue/${item.id}`, { token: AGENT_TOKEN });
  assert.equal(agentDetail.status, 200);
  assert.deepEqual(Object.keys(agentDetail.body).sort(), ['advices', 'item']);
  assert.deepEqual(agentDetail.body.advices, []);
  assert.equal(JSON.stringify(agentDetail.body).includes('editor.a@example.com'), false);

  const adviceBody = {
    advice: 'support', confidence: 0.82, rationale: '公告与省级文件一致。',
    evidence: [{ title: '民政部公告', url: 'https://www.mca.gov.cn/' }],
  };
  const a1 = await callJson(env, `/api/v1/review-queue/${item.id}/advice`, {
    token: AGENT_TOKEN, method: 'POST', body: adviceBody, headers: { 'X-Agent-Label': 'qa-agent' },
  });
  assert.equal(a1.status, 201);
  assert.equal(a1.body.advice.advice, 'support');
  assert.equal(a1.body.advice.confidence, 0.82);
  assert.equal(a1.body.item.status, 'advised');
  assert.equal(a1.body.item.version, 0, 'advice must not bump the decision version');

  const row = sql.prepare('SELECT * FROM contribution_items WHERE id=?').get(item.id);
  assert.equal(row.status, 'advised');
  assert.equal(row.version, 0);
  assert.equal(row.new_value_json, before.new_value_json);
  assert.equal(row.dedupe_key, before.dedupe_key);

  // A second independent advice is allowed and immutable history keeps both.
  const a2 = await callJson(env, `/api/v1/review-queue/${item.id}/advice`, {
    token: AGENT_TOKEN, method: 'POST',
    body: { advice: 'oppose', confidence: 0.3, rationale: '旧名仍有文件依据。', evidence: [] },
  });
  assert.equal(a2.status, 201);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_advices WHERE item_id=?').get(item.id).n, 2);
  assert.equal(sql.prepare('SELECT status FROM contribution_items WHERE id=?').get(item.id).status, 'advised');
  assert.equal(sql.prepare('SELECT version FROM contribution_items WHERE id=?').get(item.id).version, 0);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions').get().n, 0, 'advice is not a decision');

  // Agent cannot decide, admin cannot use the agent advice route, roles never mix.
  const agentDecide = await callJson(env, `/api/v1/review-queue/${item.id}/decision`, {
    token: AGENT_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: 'x' },
  });
  assert.equal(agentDecide.status, 403);
  assert.equal(agentDecide.body.code, 'advice_only');
  const adminOnAgent = await callJson(env, `/api/v1/review-queue/${item.id}/advice`, {
    token: ADMIN_TOKEN, method: 'POST', body: adviceBody,
  });
  assert.equal(adminOnAgent.status, 403);
  const adminAdviceRoute = await callJson(env, `/api/admin/contributions/${item.id}/advice`, {
    token: ADMIN_TOKEN, method: 'POST', body: adviceBody,
  });
  assert.equal(adminAdviceRoute.status, 403); // advice only exists on the agent scope
  const agentOnAdmin = await callJson(env, `/api/admin/contributions`, { token: AGENT_TOKEN });
  assert.equal(agentOnAdmin.status, 403);

  // Validation failures are 400 and store nothing.
  for (const bad of [
    { advice: 'approve', confidence: 0.9, rationale: 'x' },
    { advice: 'support', confidence: 1.5, rationale: 'x' },
    { advice: 'support', confidence: 0.5, rationale: '' },
    { advice: 'support', confidence: 0.5, rationale: 'x', extra: 1 },
    { advice: 'support', confidence: 0.5, rationale: 'x', evidence: 'not-array' },
  ]) {
    const r = await callJson(env, `/api/v1/review-queue/${item.id}/advice`, { token: AGENT_TOKEN, method: 'POST', body: bad });
    assert.equal(r.status, 400, JSON.stringify(bad));
  }
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_advices WHERE item_id=?').get(item.id).n, 2);
});

test('admin decisions use optimistic locks, legal transitions and preserve history', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const item = await enqueueContribution(db, editorInput());
  const before = sql.prepare('SELECT * FROM contribution_items WHERE id=?').get(item.id);
  const url = `/api/admin/contributions/${item.id}/decision`;

  // Stale version is rejected without writing anything.
  const stale = await callJson(env, url, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 1, reason: '同意' },
  });
  assert.equal(stale.status, 409);
  assert.equal(stale.body.code, 'version_conflict');
  assert.equal(stale.body.currentVersion, 0);
  assert.equal(stale.body.currentStatus, 'pending');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions').get().n, 0);

  // Malformed decisions.
  for (const bad of [
    { decision: 'merge', version: 0, reason: 'x' },
    { decision: 'approve', version: -1, reason: 'x' },
    { decision: 'approve', version: 0, reason: '' },
    { decision: 'approve', version: 0, reason: 'x', extra: true },
    { decision: 'approve', version: 0 },
  ]) {
    const r = await callJson(env, url, { token: ADMIN_TOKEN, method: 'POST', body: bad });
    assert.equal(r.status, 400, JSON.stringify(bad));
  }
  const raw = await call(env, url, { token: ADMIN_TOKEN, method: 'POST', body: '{"decision":', headers: { 'Content-Type': 'application/json' } });
  assert.equal(raw.status, 400);

  // Approve: pending -> approved (v0 -> v1). approved != published.
  const approved = await callJson(env, url, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: '证据充分，同意。' },
  });
  assert.equal(approved.status, 200);
  assert.equal(approved.body.item.status, 'approved');
  assert.equal(approved.body.item.version, 1);
  const afterApprove = sql.prepare('SELECT * FROM contribution_items WHERE id=?').get(item.id);
  for (const col of ['kind', 'origin', 'subject_id', 'target_json', 'field', 'new_value_json', 'reason', 'evidence_json', 'baseline_json', 'dedupe_key', 'content_hash', 'created_at']) {
    assert.equal(afterApprove[col], before[col], `${col} must stay immutable`);
  }
  // No official/overlay tables were touched.
  for (const table of ['web_proposals', 'topology_proposals', 'topology_features', 'reviewed_attribute_patches', 'reviewed_overlay_clock']) {
    assert.equal(sql.prepare(`SELECT count(*) n FROM ${table}`).get().n, 0, table);
  }
  const decisionsAfterApprove = sql.prepare('SELECT * FROM contribution_decisions WHERE item_id=?').all(item.id);
  assert.equal(decisionsAfterApprove.length, 1);
  assert.equal(decisionsAfterApprove[0].decision, 'approve');
  assert.equal(decisionsAfterApprove[0].new_status, 'approved');

  // Replaying the same stale version cannot double-apply.
  const replay = await callJson(env, url, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: '证据充分，同意。' },
  });
  assert.equal(replay.status, 409);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions WHERE item_id=?').get(item.id).n, 1);

  // Revert: approved -> pending (v1 -> v2).
  const reverted = await callJson(env, url, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'revert', version: 1, reason: '需补一份原始文件。' },
  });
  assert.equal(reverted.status, 200);
  assert.equal(reverted.body.item.status, 'pending');
  assert.equal(reverted.body.item.version, 2);
  // Approve again -> v3; full history retained.
  const reApproved = await callJson(env, url, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 2, reason: '补充文件已核实。' },
  });
  assert.equal(reApproved.status, 200);
  assert.equal(reApproved.body.item.status, 'approved');
  assert.equal(reApproved.body.item.version, 3);
  const history = sql.prepare('SELECT decision, expected_version, previous_status, new_status FROM contribution_decisions WHERE item_id=? ORDER BY id').all(item.id);
  assert.deepEqual(history.map((h) => h.decision), ['approve', 'revert', 'approve']);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions WHERE item_id=?').get(item.id).n, 3);

  // Illegal transitions: reject from approved without revert is refused, and
  // a rejected item never accepts a stale approve.
  const second = await enqueueContribution(db, editorInput({ newValue: '第二条' }));
  const rejectUrl = `/api/admin/contributions/${second.id}/decision`;
  const rejected = await callJson(env, rejectUrl, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'reject', version: 0, reason: '证据不足。' },
  });
  assert.equal(rejected.status, 200);
  assert.equal(rejected.body.item.status, 'rejected');
  const approveRejected = await callJson(env, rejectUrl, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 1, reason: '再议。' },
  });
  assert.equal(approveRejected.status, 409);
  assert.equal(approveRejected.body.code, 'transition_conflict');
  const revertRejected = await callJson(env, rejectUrl, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'revert', version: 1, reason: '新增证据后恢复。' },
  });
  assert.equal(revertRejected.status, 200);
  assert.equal(revertRejected.body.item.status, 'pending');
  assert.equal(revertRejected.body.item.version, 2);

  // Advice after a final decision is refused; admin detail shows the history.
  const lateAdvice = await callJson(env, `/api/v1/review-queue/${item.id}/advice`, {
    token: AGENT_TOKEN, method: 'POST',
    body: { advice: 'support', confidence: 0.5, rationale: '迟到意见' },
  });
  assert.equal(lateAdvice.status, 409);
  assert.equal(lateAdvice.body.code, 'state_conflict');
  const detail = await callJson(env, `/api/admin/contributions/${item.id}`, { token: ADMIN_TOKEN });
  assert.equal(detail.body.decisions.length, 3);
  assert.equal(detail.body.item.status, 'approved');
});

test('concurrent decisions and self-review are rejected at the database boundary', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const item = await enqueueContribution(db, editorInput());
  const subject = sql.prepare('SELECT subject_id FROM contribution_items WHERE id=?').get(item.id).subject_id;
  const url = `/api/admin/contributions/${item.id}/decision`;

  // A client-supplied actor header is NOT an identity proof: it must be ignored
  // entirely (no self-review shortcut, no impersonation shortcut). Admin tokens
  // carry no submitter identity, so the decision proceeds normally here.
  const forgedHeader = await callJson(env, url, {
    token: ADMIN_TOKEN, method: 'POST',
    headers: { 'X-Actor-Subject': subject },
    body: { decision: 'approve', version: 0, reason: '带伪造头' },
  });
  assert.equal(forgedHeader.status, 200, 'client header must not gate the decision');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions').get().n, 1);
  // Authoritative self-review control is the DB CHECK: actor_self must be 0.
  assert.throws(() => sql.prepare(`INSERT INTO contribution_decisions(
      item_id, actor_role, actor_self, decision, expected_version, previous_status, new_status, reason, created_at)
    VALUES(?, 'admin', 1, 'revert', 1, 'approved', 'pending', '自审', '2026-01-01T00:00:00.000Z')`).run(item.id));

  // Lost race: a second writer reusing an already-consumed version fails.
  const second = await callJson(env, url, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'reject', version: 0, reason: '后到' },
  });
  assert.equal(second.status, 409);
  assert.equal(second.body.code, 'version_conflict');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions WHERE item_id=?').get(item.id).n, 1);

  // Trigger-level guards even if a caller bypasses the HTTP pre-checks.
  assert.throws(() => sql.prepare(`INSERT INTO contribution_decisions(
      item_id, actor_role, actor_self, decision, expected_version, previous_status, new_status, reason, created_at)
    VALUES(?, 'admin', 0, 'revert', 0, 'approved', 'pending', '绕过', '2026-01-01T00:00:00.000Z')`).run(item.id),
  /version conflict/i);
  assert.throws(() => sql.prepare(`INSERT INTO contribution_decisions(
      item_id, actor_role, actor_self, decision, expected_version, previous_status, new_status, reason, created_at)
    VALUES(?, 'admin', 1, 'revert', 1, 'approved', 'pending', '自审', '2026-01-01T00:00:00.000Z')`).run(item.id),
  /self review conflict|CHECK constraint failed/i);
  assert.throws(() => sql.prepare(`INSERT INTO contribution_decisions(
      item_id, actor_role, actor_self, decision, expected_version, previous_status, new_status, reason, created_at)
    VALUES(?, 'agent', 0, 'revert', 1, 'approved', 'pending', '越权', '2026-01-01T00:00:00.000Z')`).run(item.id),
  /CHECK constraint failed/i);
  // A direct status UPDATE without a decision is refused.
  assert.throws(() => sql.prepare("UPDATE contribution_items SET status='pending', version=2 WHERE id=?").run(item.id),
    /decision required/i);
});

test('contact is private: only the audited admin endpoint returns it and opinion text cannot leak it', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const item = await enqueueContribution(db, editorInput({ email: 'leak@example.com', username: '隐私甲' }));

  const contact = await callJson(env, `/api/admin/contributions/${item.id}/contact`, { token: ADMIN_TOKEN });
  assert.equal(contact.status, 200);
  assert.deepEqual(contact.body.contact,
    { username: '隐私甲', email: 'leak@example.com', verified: false },
    'self-reported contact is never presented as a verified identity');
  assert.equal(contact.body.contactStatus, 'present');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contact_access').get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contact_access WHERE subject_id=?').get(sql.prepare('SELECT subject_id FROM contribution_items WHERE id=?').get(item.id).subject_id).n, 1);

  const agentContact = await callJson(env, `/api/v1/review-queue/${item.id}/contact`, { token: AGENT_TOKEN });
  assert.equal(agentContact.status, 403);
  const wrongRole = await callJson(env, `/api/admin/contributions/${item.id}/contact`, { token: AGENT_TOKEN });
  assert.equal(wrongRole.status, 403);
  const unauth = await callJson(env, `/api/admin/contributions/${item.id}/contact`);
  assert.equal(unauth.status, 403);

  for (const target of ['/api/admin/contributions', `/api/admin/contributions/${item.id}`, '/api/v1/review-queue', `/api/v1/review-queue/${item.id}`]) {
    const token = target.startsWith('/api/admin') ? ADMIN_TOKEN : AGENT_TOKEN;
    const r = await callJson(env, target, { token });
    assert.equal(r.status, 200);
    const text = JSON.stringify(r.body);
    for (const secret of ['leak@example.com', '隐私甲']) assert.equal(text.includes(secret), false, `${target} leaked ${secret}`);
  }

  // Opinion text must not echo the submitter's email (prevents it reaching
  // advice history, decision history and logs).
  const adviceLeak = await callJson(env, `/api/v1/review-queue/${item.id}/advice`, {
    token: AGENT_TOKEN, method: 'POST',
    body: { advice: 'support', confidence: 0.9, rationale: '联系 leak@example.com 核实', evidence: [] },
  });
  assert.equal(adviceLeak.status, 400);
  assert.equal(adviceLeak.body.code, 'contact_leak');
  assert.equal(JSON.stringify(adviceLeak.body).includes('leak@example.com'), false);
  const decisionLeak = await callJson(env, `/api/admin/contributions/${item.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST',
    body: { decision: 'approve', version: 0, reason: '已邮件联系 leak@example.com' },
  });
  assert.equal(decisionLeak.status, 400);
  assert.equal(decisionLeak.body.code, 'contact_leak');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_advices').get().n, 0);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions').get().n, 0);
});

test('legacy 009 rows are listed, decided and imported atomically; approved never claims adopted', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const pendingLegacy = seed(sql, { id: 'legacy-pend', dedupe_key: '1'.repeat(64), status: 'pending' });
  const adoptedLegacy = seed(sql, { id: 'legacy-adopt', dedupe_key: '2'.repeat(64), status: 'adopted', year: 2021 });
  const rejectedLegacy = seed(sql, { id: 'legacy-rej', dedupe_key: '3'.repeat(64), status: 'rejected', year: 2022 });

  const list = await callJson(env, '/api/admin/contributions?status=all&limit=20', { token: ADMIN_TOKEN });
  assert.equal(list.status, 200);
  assert.equal(list.body.items.length, 3);
  const byId = new Map(list.body.items.map((i) => [i.id, i]));
  assert.equal(byId.get(`q-${pendingLegacy.id}`).legacy, true);
  assert.equal(byId.get(`q-${pendingLegacy.id}`).status, 'pending');
  assert.equal(byId.get(`q-${pendingLegacy.id}`).version, 0);
  assert.equal(byId.get(`q-${adoptedLegacy.id}`).status, 'approved');
  assert.equal(byId.get(`q-${rejectedLegacy.id}`).status, 'rejected');
  // Legacy queue rows carry no contact by construction.
  const contact = await callJson(env, `/api/admin/contributions/q-${pendingLegacy.id}/contact`, { token: ADMIN_TOKEN });
  assert.equal(contact.status, 200);
  assert.equal(contact.body.contact, null);
  assert.equal(contact.body.contactStatus, 'missing');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 0, 'listing does not write');

  // Agent advice bridges a legacy row into the 010 queue atomically.
  const advice = await callJson(env, `/api/v1/review-queue/q-${pendingLegacy.id}/advice`, {
    token: AGENT_TOKEN, method: 'POST',
    body: { advice: 'insufficient', confidence: 0.4, rationale: '缺少原始文件', evidence: [] },
  });
  assert.equal(advice.status, 201);
  const imported = sql.prepare('SELECT * FROM contribution_items WHERE legacy_intake_id=?').get(pendingLegacy.id);
  assert.ok(imported);
  assert.equal(imported.status, 'advised');
  assert.equal(imported.subject_id, '0'.repeat(32));
  assert.equal(imported.legacy_intake_id, pendingLegacy.id);
  assert.equal(sql.prepare('SELECT status FROM public_intake_proposals WHERE id=?').get(pendingLegacy.id).status, 'pending');

  // Admin decision on a not-yet-imported legacy row imports + decides in one batch.
  const approve = await callJson(env, `/api/admin/contributions/q-${adoptedLegacy.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'revert', version: 0, reason: '恢复复核' },
  });
  assert.equal(approve.status, 200);
  assert.equal(approve.body.item.status, 'pending');
  assert.equal(approve.body.item.version, 1);
  // 009 status stays 'adopted' — sync never downgrades an adopted row.
  assert.equal(sql.prepare('SELECT status FROM public_intake_proposals WHERE id=?').get(adoptedLegacy.id).status, 'adopted');

  // Reject a legacy row: 009 is mirrored to reject, never 'adopted'.
  const reject = await callJson(env, `/api/admin/contributions/q-${pendingLegacy.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'reject', version: 0, reason: '证据不足，驳回。' },
  });
  assert.equal(reject.status, 200);
  const legacy9 = sql.prepare('SELECT status, triage_note FROM public_intake_proposals WHERE id=?').get(pendingLegacy.id);
  assert.equal(legacy9.status, 'rejected');
  assert.equal(legacy9.triage_note, '证据不足，驳回。');

  // Rejected legacy row can be reverted (not approved directly), then decided.
  const badApprove = await callJson(env, `/api/admin/contributions/q-${rejectedLegacy.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: '直接批准' },
  });
  assert.equal(badApprove.status, 409);
  assert.equal(badApprove.body.code, 'transition_conflict');
  const revertRej = await callJson(env, `/api/admin/contributions/q-${rejectedLegacy.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'revert', version: 0, reason: '恢复重审' },
  });
  assert.equal(revertRej.status, 200);
  assert.equal(sql.prepare('SELECT status FROM public_intake_proposals WHERE id=?').get(rejectedLegacy.id).status, 'pending');

  // After import the row is served from the 010 branch (legacy flag false),
  // and the id is stable across the transition.
  const after = await callJson(env, `/api/admin/contributions/q-${adoptedLegacy.id}`, { token: ADMIN_TOKEN });
  assert.equal(after.status, 200);
  assert.equal(after.body.item.id, `q-${adoptedLegacy.id}`);
  assert.equal(after.body.item.legacy, false);
  assert.equal(after.body.item.legacyIntakeId, adoptedLegacy.id);
  assert.equal(after.body.decisions.length, 1);
});

test('list pagination, filters, cursor validation and detail 404s', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const created = [];
  for (let i = 0; i < 5; i += 1) {
    const geo = i % 2 !== 0;
    created.push(await enqueueContribution(db, editorInput(geo
      ? {
          kind: 'geometry', field: undefined,
          newValue: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]], n: i },
        }
      : { kind: 'attribute', field: 'name', newValue: `名称${i}` })));
  }
  const page1 = await callJson(env, '/api/admin/contributions?status=pending&limit=2', { token: ADMIN_TOKEN });
  assert.equal(page1.status, 200);
  assert.equal(page1.body.items.length, 2);
  assert.equal(typeof page1.body.nextCursor, 'string');
  const seen = new Set(page1.body.items.map((i) => i.id));
  let cursor = page1.body.nextCursor;
  while (cursor) {
    const next = await callJson(env, `/api/admin/contributions?status=pending&limit=2&cursor=${encodeURIComponent(cursor)}`, { token: ADMIN_TOKEN });
    assert.equal(next.status, 200);
    for (const item of next.body.items) {
      assert.equal(seen.has(item.id), false, 'cursor pages must not overlap');
      seen.add(item.id);
    }
    cursor = next.body.nextCursor;
  }
  assert.equal(seen.size, 5);

  const geoOnly = await callJson(env, '/api/admin/contributions?kind=geometry&status=all', { token: ADMIN_TOKEN });
  assert.equal(geoOnly.body.items.length, 2);
  assert.equal(geoOnly.body.items.every((i) => i.kind === 'geometry'), true);

  for (const bad of ['status=nope', 'kind=nope', 'limit=0', 'limit=51', 'foo=1', 'cursor=@@@']) {
    const r = await callJson(env, `/api/admin/contributions?${bad}`, { token: ADMIN_TOKEN });
    assert.equal(r.status, 400, bad);
  }
  assert.equal((await callJson(env, '/api/admin/contributions/missing-id', { token: ADMIN_TOKEN })).status, 404);
  assert.equal((await callJson(env, '/api/v1/review-queue/missing-id', { token: AGENT_TOKEN })).status, 404);
  // Method checks.
  const postList = await call(env, '/api/admin/contributions', { token: ADMIN_TOKEN, method: 'POST', body: {} });
  assert.equal(postList.status, 405);
  assert.match(postList.headers.get('allow'), /GET/);
  // Agent list shows no decision details; admin sees advices+decisions.
  const aid = created[0].id;
  await callJson(env, `/api/v1/review-queue/${aid}/advice`, {
    token: AGENT_TOKEN, method: 'POST', body: { advice: 'support', confidence: 0.6, rationale: '可采信' },
  });
  await callJson(env, `/api/admin/contributions/${aid}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: '同意' },
  });
  const agentDetail = await callJson(env, `/api/v1/review-queue/${aid}`, { token: AGENT_TOKEN });
  assert.equal(agentDetail.body.advices.length, 1);
  assert.equal(Object.hasOwn(agentDetail.body, 'decisions'), false);
  const adminDetail = await callJson(env, `/api/admin/contributions/${aid}`, { token: ADMIN_TOKEN });
  assert.equal(adminDetail.body.decisions.length, 1);
  // Editor items never create 009 rows; review approval never touches 009.
  assert.equal(sql.prepare('SELECT count(*) n FROM public_intake_proposals').get().n, 0);
});

test('history is immutable at the database level (no updates, no deletes)', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const item = await enqueueContribution(db, editorInput());
  await callJson(env, `/api/v1/review-queue/${item.id}/advice`, {
    token: AGENT_TOKEN, method: 'POST', body: { advice: 'support', confidence: 0.7, rationale: '同意' },
  });
  await callJson(env, `/api/admin/contributions/${item.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: '通过' },
  });
  assert.throws(() => sql.prepare("UPDATE contribution_items SET new_value_json='\"篡改\"' WHERE id=?").run(item.id),
    /immutable contribution content/);
  assert.throws(() => sql.prepare('DELETE FROM contribution_items WHERE id=?').run(item.id),
    /immutable contribution/);
  assert.throws(() => sql.prepare("UPDATE contribution_advices SET rationale='改写' WHERE item_id=?").run(item.id),
    /immutable advice/);
  assert.throws(() => sql.prepare('DELETE FROM contribution_advices WHERE item_id=?').run(item.id),
    /immutable advice/);
  assert.throws(() => sql.prepare("UPDATE contribution_decisions SET reason='改写' WHERE item_id=?").run(item.id),
    /immutable decision/);
  assert.throws(() => sql.prepare('DELETE FROM contribution_decisions WHERE item_id=?').run(item.id),
    /immutable decision/);
  assert.throws(() => sql.prepare('DELETE FROM contribution_contacts').run(),
    /immutable contact/);
  assert.throws(() => sql.prepare("UPDATE contribution_contacts SET email='changed@example.com'").run(),
    /immutable contact/);
  assert.throws(() => sql.prepare("UPDATE contribution_contacts SET subject_id=?").run('x'.repeat(32)),
    /immutable contact/);
  assert.throws(() => sql.prepare("UPDATE contribution_contacts SET username='changed'").run(),
    /immutable contact/);
  // Counts survive all attempted mutations.
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_items').get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_advices').get().n, 1);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_decisions').get().n, 1);
});

test('010 enforces optimistic lock inside the database even when the app pre-check is bypassed', async () => {
  const { sql, db } = makeDb();
  const item = await enqueueContribution(db, editorInput());
  assert.throws(() => sql.prepare("UPDATE contribution_items SET status='approved' WHERE id=?").run(item.id), /decision required/);
  assert.throws(() => sql.prepare("UPDATE contribution_items SET version=5 WHERE id=?").run(item.id), /decision required/);
  assert.equal(sql.prepare('SELECT status FROM contribution_items WHERE id=?').get(item.id).status, 'pending');
  // prepareContribution is reusable by adapters without writing anything.
  const prepared = await prepareContribution(editorInput({ dedupeKey: 'f'.repeat(64) }));
  assert.equal(prepared.dedupeKey, 'f'.repeat(64));
  assert.equal(prepared.contact.email, 'editor.a@example.com');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contacts').get().n, 1);
});

test('010-only database works without the 009 ledger table', async () => {
  const { sql, db } = makeDb({ migrations: [MIGRATION_010] });
  const env = makeEnv(db);
  const item = await enqueueContribution(db, editorInput());
  const approve = await callJson(env, `/api/admin/contributions/${item.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: '通过' },
  });
  assert.equal(approve.status, 200);
  assert.equal(approve.body.item.status, 'approved');
  assert.equal(approve.body.item.version, 1);
  const revert = await callJson(env, `/api/admin/contributions/${item.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'revert', version: 1, reason: '恢复' },
  });
  assert.equal(revert.status, 200);
  assert.equal(revert.body.item.status, 'pending');
  assert.equal(revert.body.item.version, 2);
  assert.equal(sql.prepare("SELECT count(*) n FROM sqlite_master WHERE name='public_intake_proposals'").get().n, 0);
});

test('reverting an approval cannot collide with a newer live duplicate submission', async () => {
  const { db } = makeDb();
  const env = makeEnv(db);
  const first = await enqueueContribution(db, editorInput({ newValue: '可恢复名称' }));
  const approve = await callJson(env, `/api/admin/contributions/${first.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'approve', version: 0, reason: '通过' },
  });
  assert.equal(approve.status, 200);
  // A fresh identical submission is allowed once the first row left the live set.
  const second = await enqueueContribution(db, editorInput({ newValue: '可恢复名称' }));
  assert.notEqual(second.id, first.id);
  assert.equal(second.status, 'pending');
  const revert = await callJson(env, `/api/admin/contributions/${first.id}/decision`, {
    token: ADMIN_TOKEN, method: 'POST', body: { decision: 'revert', version: 1, reason: '恢复旧条目' },
  });
  assert.equal(revert.status, 409);
  assert.equal(revert.body.code, 'live_duplicate_conflict');
  const detail = await callJson(env, `/api/admin/contributions/${first.id}`, { token: ADMIN_TOKEN });
  assert.equal(detail.body.item.status, 'approved');
  assert.equal(detail.body.item.version, 1);
  assert.equal(detail.body.decisions.length, 1);
});

test('same email with a different display name cannot rewrite the first submission author', async () => {
  const { sql, db } = makeDb();
  const env = makeEnv(db);
  const first = await enqueueContribution(db, editorInput({ username: '甲署名', email: 'shared@example.com' }));
  const firstSubject = sql.prepare('SELECT subject_id FROM contribution_items WHERE id=?').get(first.id).subject_id;
  const firstContact = sql.prepare('SELECT * FROM contribution_contacts WHERE subject_id=?').get(firstSubject);
  assert.equal(firstContact.username, '甲署名');

  // Same email, different display name: new subject, new immutable snapshot.
  const second = await enqueueContribution(db, editorInput({
    username: '乙署名', email: 'SHARED@example.com', newValue: '第二条名称',
  }));
  const secondSubject = sql.prepare('SELECT subject_id FROM contribution_items WHERE id=?').get(second.id).subject_id;
  assert.notEqual(secondSubject, firstSubject, 'different username must yield a distinct subject');
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contacts').get().n, 2);

  // The first snapshot is byte-for-byte unchanged.
  const after = sql.prepare('SELECT * FROM contribution_contacts WHERE subject_id=?').get(firstSubject);
  assert.deepEqual(after, firstContact, 'first contact snapshot must never be overwritten');
  assert.equal(sql.prepare('SELECT subject_id FROM contribution_items WHERE id=?').get(first.id).subject_id, firstSubject);

  // Case-insensitive email still binds per-username, and identical (username,email)
  // replays onto ONE snapshot without duplication.
  const sameAgain = await enqueueContribution(db, editorInput({
    username: '甲署名', email: 'SHARED@example.com', newValue: '第三条名称',
  }));
  const againSubject = sql.prepare('SELECT subject_id FROM contribution_items WHERE id=?').get(sameAgain.id).subject_id;
  assert.equal(againSubject, firstSubject);
  assert.equal(sql.prepare('SELECT count(*) n FROM contribution_contacts').get().n, 2);

  // Contacts page renders author-agnostic; admin contact read returns the right one.
  for (const [id, expected] of [[first.id, '甲署名'], [second.id, '乙署名']]) {
    const contact = await callJson(env, `/api/admin/contributions/${id}/contact`, { token: ADMIN_TOKEN });
    assert.equal(contact.body.contact.username, expected);
  }
});

test('evidence keeps real provenance (title + url) and baseline is explicit about verification', async () => {
  const { db } = makeDb();
  const env = makeEnv(db);
  const attr = await enqueueContribution(db, editorInput({
    evidence: [{ title: '民政部公告', url: 'https://www.mca.gov.cn/article/x.html', locator: '第三节' }],
    baseline: { oldValue: '旧名称', baseVersion: 'v17', source: 'native' },
  }));
  const detail = await callJson(env, `/api/admin/contributions/${attr.id}`, { token: ADMIN_TOKEN });
  assert.equal(detail.status, 200);
  assert.equal(detail.body.item.evidence.length, 1);
  assert.equal(detail.body.item.evidence[0].title, '民政部公告');
  assert.equal(detail.body.item.evidence[0].url, 'https://www.mca.gov.cn/article/x.html');
  assert.equal(detail.body.item.evidence[0].locator, '第三节');
  assert.deepEqual(detail.body.item.baseline, { oldValue: '旧名称', baseVersion: 'v17', source: 'native' });
  assert.equal(detail.body.item.baselineVerified, true);

  // No baseline -> explicit false, never silently "verified".
  const noBase = await enqueueContribution(db, editorInput({
    baseline: null, newValue: '无基线名称', evidence: [{ title: '内部台帐' }],
  }));
  const noBaseDetail = await callJson(env, `/api/admin/contributions/${noBase.id}`, { token: ADMIN_TOKEN });
  assert.equal(noBaseDetail.body.item.baseline, null);
  assert.equal(noBaseDetail.body.item.baselineVerified, false);
  // Editor evidence may keep a title only (no fabricated URL).
  assert.deepEqual(noBaseDetail.body.item.evidence, [{ title: '内部台帐', url: null, locator: null }]);
});

test('cursor pagination never drops or duplicates rows across statuses and kinds', async () => {
  const { db } = makeDb();
  const env = makeEnv(db);
  const made = [];
  for (let i = 0; i < 23; i += 1) {
    const geo = i % 3 === 0;
    made.push(await enqueueContribution(db, editorInput(geo
      ? { kind: 'geometry', field: undefined, newValue: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]], i } }
      : { kind: 'attribute', field: 'name', newValue: `名称${i}` })));
  }
  const allIds = new Set(made.map((m) => m.id));
  const seen = new Set();
  let cursor = null;
  let pages = 0;
  do {
    const q = `/api/admin/contributions?status=pending&limit=7${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`;
    const page = await callJson(env, q, { token: ADMIN_TOKEN });
    assert.equal(page.status, 200);
    pages += 1;
    for (const item of page.body.items) {
      assert.equal(seen.has(item.id), false, `duplicate id ${item.id}`);
      seen.add(item.id);
    }
    cursor = page.body.nextCursor;
  } while (cursor && pages < 10);
  assert.equal(seen.size, allIds.size, 'every pending row reached exactly once');
  assert.ok(pages >= 4, 'pagination actually paged');

  // Cursors are opaque, not raw ids; tampering is rejected.
  const first = await callJson(env, '/api/admin/contributions?status=pending&limit=2', { token: ADMIN_TOKEN });
  assert.notEqual(first.body.nextCursor, made[made.length - 1].id);
  const bad = await callJson(env, '/api/admin/contributions?status=all&limit=2&cursor=not-a-cursor', { token: ADMIN_TOKEN });
  assert.equal(bad.status, 400);
  assert.equal(bad.body.code, 'invalid_cursor');
});

test('agent scope can never read contact identity, in any route or payload', async () => {
  const { db } = makeDb();
  const env = makeEnv(db);
  const item = await enqueueContribution(db, editorInput({
    username: '身份甲', email: 'secret-agent@example.com',
    reason: '请联系 secret-agent@example.com 核实', newValue: '机密名称',
  }));
  const probes = [
    ['/api/v1/review-queue', AGENT_TOKEN],
    [`/api/v1/review-queue/${item.id}`, AGENT_TOKEN],
  ];
  for (const [path, token] of probes) {
    const r = await callJson(env, path, { token });
    assert.equal(r.status, 200);
    const text = JSON.stringify(r.body);
    for (const secret of ['secret-agent@example.com', 'example.com', '身份甲', 'subject_id', 'subjectId', 'contactStatus']) {
      assert.equal(text.includes(secret), false, `${path} leaked ${secret}`);
    }
    // A submitter email typed into reason is masked, not echoed.
    assert.equal(/"email"/.test(text.replace(/\[email\]/g, '[masked]')), false);
  }
  // Agent cannot hit the contact endpoint at all: agent scope answers 403
  // admin_only, and the admin scope refuses the agent token with 403.
  const agentScopeContact = await callJson(env, `/api/v1/review-queue/${item.id}/contact`, { token: AGENT_TOKEN });
  assert.equal(agentScopeContact.status, 403);
  assert.equal(agentScopeContact.body.code, 'admin_only');
  const adminScopeContact = await callJson(env, `/api/admin/contributions/${item.id}/contact`, { token: AGENT_TOKEN });
  assert.equal(adminScopeContact.status, 403);
  for (const body of [agentScopeContact.body, adminScopeContact.body]) {
    assert.equal(JSON.stringify(body).includes('secret-agent@example.com'), false);
  }
  // Admin list/detail also redacts a submitter email typed into reason/newValue.
  const adminList = await callJson(env, '/api/admin/contributions', { token: ADMIN_TOKEN });
  const adminDetail = await callJson(env, `/api/admin/contributions/${item.id}`, { token: ADMIN_TOKEN });
  for (const body of [adminList.body, adminDetail.body]) {
    assert.equal(JSON.stringify(body).includes('secret-agent@example.com'), false, 'admin payload redacted');
  }
  assert.equal(adminDetail.body.item.reason.includes('[email]'), true);
});

test('migration file has no NUL bytes and creates every required table when applied fresh', () => {
  const raw = readFileSync(new URL('./migrations/010_contribution_review.sql', import.meta.url));
  assert.equal(raw.includes(0), false, 'migration must contain no NUL byte (silent exec truncation)');
  const text = raw.toString('utf8');
  for (const table of ['contribution_contacts', 'contribution_contact_access', 'contribution_items',
    'contribution_advices', 'contribution_decisions']) {
    assert.match(text, new RegExp(`CREATE TABLE IF NOT EXISTS ${table}`), `missing ${table}`);
  }
  // Fresh 010-only database really has all tables (guards against truncation).
  const fresh = new DatabaseSync(':memory:');
  fresh.exec(text);
  const names = fresh.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'contribution_%'")
    .all().map((r) => r.name).sort();
  assert.deepEqual(names, ['contribution_advices', 'contribution_contact_access', 'contribution_contacts',
    'contribution_decisions', 'contribution_items']);
  const triggers = fresh.prepare("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'contribution_%'")
    .all().map((r) => r.name);
  for (const t of ['contribution_items_content_immutable', 'contribution_items_status_guard',
    'contribution_items_no_delete', 'contribution_decisions_check', 'contribution_decisions_apply',
    'contribution_contacts_no_update', 'contribution_contacts_no_delete']) {
    assert.equal(triggers.includes(t), true, `missing trigger ${t}`);
  }
  fresh.close();
  // Every other owned file is NUL-free too.
  for (const f of ['contribution-review.mjs', 'public-intake.mjs']) {
    assert.equal(readFileSync(new URL(`./${f}`, import.meta.url)).includes(0), false, `${f} has NUL`);
  }
});
