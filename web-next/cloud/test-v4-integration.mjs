// Cross-module integration: real cloud/worker.mjs routes + real D1-shaped SQLite
// (shared tools/preview-d1.mjs adapter, transactional batch) + real schema.sql,
// accounts.sql and migrations 001-011.
//
// Scope is integration only: this file never redefines module behaviour and
// every assertion goes through HTTP-shaped Request/Response objects, exactly
// like a deployed Worker would see them.
//
// Synthetic only. No network (global fetch is hard-failed before any module
// loads), no real D1/R2/secret, no real account or admin credential: the two
// review tokens are generated per test process and never printed.
//
// Run: node --test cloud/test-v4-integration.mjs

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync, readdirSync } from 'node:fs';
import { randomBytes } from 'node:crypto';

import { createD1 } from '../tools/preview-d1.mjs';

const ORIGIN = 'https://ctamap.test';
const CLOUD_DIR = new URL('./', import.meta.url);
const read = (rel) => readFileSync(new URL(rel, CLOUD_DIR), 'utf8');

// Per-process synthetic credentials: >=32 chars, distinct, never logged.
const ADMIN_TOKEN = randomBytes(24).toString('hex');
const AGENT_TOKEN = randomBytes(24).toString('hex');

// ---------------------------------------------------------------------------
// Offline guard: every module under test must work without touching the
// network. Installed before worker.mjs is imported so no module can capture a
// live reference first.
let networkAttempts = 0;
globalThis.fetch = async (input) => {
  networkAttempts += 1;
  throw new Error(`network is forbidden in integration tests: ${String(input)}`);
};

// ---------------------------------------------------------------------------
// Fixture: fresh :memory: database built from the real DDL files.
//
// 008 is an ALTER TABLE for an *existing pre-008* account_email_codes; on a
// fresh accounts.sql database those columns already exist, so it is skipped
// only after an exact column check (its own header documents this). A dedicated
// test below still proves 008 applies correctly to a pre-008 table.

function migrationNames() {
  return readdirSync(new URL('./migrations/', CLOUD_DIR))
    .filter((name) => name.endsWith('.sql'))
    .sort();
}

function applyMigrations(sqlite, names = migrationNames()) {
  const applied = [];
  const skipped = [];
  for (const name of names) {
    if (name.startsWith('008_')) {
      const columns = sqlite.prepare("SELECT name FROM pragma_table_info('account_email_codes')").all()
        .map((row) => row.name);
      if (columns.includes('provider_message_id') && columns.includes('sent_at')) {
        skipped.push(name);
        continue;
      }
    }
    sqlite.exec(read(`migrations/${name}`));
    applied.push(name);
  }
  return { applied, skipped };
}

function openDatabase({ withAccounts = true, migrations = migrationNames() } = {}) {
  const sqlite = new DatabaseSync(':memory:');
  sqlite.exec(read('schema.sql'));
  if (withAccounts) sqlite.exec(read('accounts.sql'));
  applyMigrations(sqlite, migrations);
  return sqlite;
}

function schemaObjects(sqlite) {
  return sqlite
    .prepare("SELECT type, name, tbl_name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name")
    .all()
    .map((row) => `${row.type}:${row.name}:${row.tbl_name}`);
}

function countRows(sqlite, table) {
  return Number(sqlite.prepare(`SELECT count(*) AS n FROM ${table}`).get().n);
}

async function loadWorker() {
  return (await import(new URL('worker.mjs', CLOUD_DIR))).default;
}

const ASSETS = {
  async fetch() {
    return new Response('missing', { status: 404, headers: { 'Content-Type': 'text/plain' } });
  },
};

const DATA = { async get() { return null; } };

function makeEnv(DB, overrides = {}) {
  return {
    DB,
    CTA_ADMIN_TOKEN: ADMIN_TOKEN,
    CTA_REVIEW_AGENT_TOKEN: AGENT_TOKEN,
    PUBLIC_ORIGIN: ORIGIN,
    AUTH_ORIGIN: ORIGIN,
    ASSETS,
    DATA,
    ...overrides,
  };
}

async function makeContext(options = {}) {
  const sqlite = openDatabase(options);
  const DB = createD1(sqlite);
  const worker = await loadWorker();
  const env = makeEnv(DB, options.env || {});
  const call = (path, init = {}) => worker.fetch(new Request(ORIGIN + path, {
    method: init.method || 'GET',
    headers: { Origin: ORIGIN, ...(init.headers || {}) },
    body: init.body,
    redirect: 'manual',
  }), env, {});
  return { sqlite, DB, env, call, worker };
}

const ADMIN_HEADERS = () => ({ Authorization: `Bearer ${ADMIN_TOKEN}` });
const AGENT_HEADERS = () => ({ Authorization: `Bearer ${AGENT_TOKEN}` });

async function callJson(call, path, init = {}) {
  const response = await call(path, init);
  const text = await response.text();
  let body = null;
  if (text) {
    try { body = JSON.parse(text); } catch { body = text; }
  }
  return { status: response.status, headers: response.headers, body, text };
}

const JSON_POST = (body) => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: typeof body === 'string' ? body : JSON.stringify(body),
});

// Synthetic submission payloads. Only fixture-local values: reserved handles
// such as "admin"/"官方" are deliberately used as negative fixtures.
function syntheticContribution(overrides = {}) {
  return {
    schema: 'ctamap.contribution.v1',
    username: '合成审阅甲',
    email: 'synthetic.review.a@example.test',
    target: { year: 2024, level: 'county', province: '110000', featureId: 'SYN-FEATURE-1' },
    field: 'name',
    newValue: '合成新名称',
    reason: '合成理由：离线集成测试用，不对应任何真实区划。',
    evidence: [{ title: '合成依据', url: 'https://example.gov.cn/reference' }],
    ...overrides,
  };
}

// ---------------------------------------------------------------------------
// 1. Schema + migration chain (also the NUL-byte regression guard).

test('migrations build every new table, are idempotent, and contain no NUL bytes', () => {
  for (const name of migrationNames()) {
    const raw = read(`migrations/${name}`);
    assert.equal(raw.includes('\u0000'), false, `${name} must not contain NUL bytes`);
  }
  for (const name of ['schema.sql', 'accounts.sql', 'clues.sql']) {
    assert.equal(read(name).includes('\u0000'), false, `${name} must not contain NUL bytes`);
  }

  const sqlite = openDatabase();
  try {
    // 009/010/011 are the additive trio this feature depends on; a second
    // application must be a no-op (a silently-aborted CREATE is the failure
    // mode a NUL byte or a bad guard would hide).
    const before = schemaObjects(sqlite);
    for (const name of ['009_public_intake.sql', '010_contribution_review.sql', '011_guest_messages.sql']) {
      sqlite.exec(read(`migrations/${name}`));
    }
    assert.deepEqual(schemaObjects(sqlite), before, 're-applying 009/010/011 must not change the schema');

    const required = [
      'contribution_contacts', 'contribution_contact_access', 'contribution_items',
      'contribution_advices', 'contribution_decisions',
      'public_intake_proposals',
      'guest_message_contacts', 'guest_public_replies', 'guest_clue_replies',
      'guest_reply_mail_outbox', 'public_clues', 'web_clues',
    ];
    for (const table of required) {
      assert.equal(countRows(sqlite,
        `(SELECT 1 FROM sqlite_master WHERE type='table' AND name='${table}')`), 1,
      `missing table ${table}`);
    }
    assert.equal(sqlite.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally {
    sqlite.close();
  }
});

test('008 applies to a genuine pre-008 account table and then becomes a no-op', () => {
  const sqlite = new DatabaseSync(':memory:');
  try {
    // Model the pre-008 shape: no provider_message_id / sent_at columns.
    sqlite.exec(`CREATE TABLE account_email_codes (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      email TEXT NOT NULL, code_hash TEXT NOT NULL, expires_at TEXT NOT NULL,
      consumed_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);`);
    const columns = () => sqlite.prepare("SELECT name FROM pragma_table_info('account_email_codes')").all()
      .map((row) => row.name);
    assert.deepEqual(columns().filter((n) => /provider_message_id|sent_at/.test(n)), []);
    sqlite.exec(read('migrations/008_account_email_code_send_metadata.sql'));
    assert.ok(columns().includes('provider_message_id'));
    assert.ok(columns().includes('sent_at'));
    // Historical rows keep NULL metadata (no backfilled send claim).
    sqlite.prepare(`INSERT INTO account_email_codes(email,code_hash,expires_at,created_at)
      VALUES('legacy@example.test','h','2099-01-01T00:00:00.000Z','2020-01-01T00:00:00.000Z')`).run();
    const row = sqlite.prepare('SELECT provider_message_id, sent_at FROM account_email_codes').get();
    assert.equal(row.provider_message_id, null);
    assert.equal(row.sent_at, null);
  } finally {
    sqlite.close();
  }
});

// ---------------------------------------------------------------------------
// 2. Login-free public submissions require username + email everywhere.

test('public submissions without username/email are rejected on every route', async () => {
  const { sqlite, call } = await makeContext();
  try {
    // Public board (JSON) — table driven so a regression in one path is visible.
    const boardCases = [
      [{ body: '缺少两项联系方式的留言' }, 'missing both'],
      [{ body: '缺邮箱', username: '合成留言者' }, 'missing email'],
      [{ body: '缺用户名', email: 'synthetic.board@example.test' }, 'missing username'],
      [{ body: '邮箱格式非法', username: '合成留言者', email: 'not-an-email' }, 'invalid email'],
    ];
    for (const [payload, label] of boardCases) {
      const res = await callJson(call, '/api/clues/public', JSON_POST(payload));
      assert.equal(res.status, 400, label);
      assert.equal(typeof res.body.error, 'string');
      // The rejected value must never be echoed back.
      assert.equal(res.text.includes('not-an-email'), false, label);
    }
    // Impersonation-shaped handle is refused, not silently accepted.
    const impersonation = await callJson(call, '/api/clues/public', JSON_POST({
      body: '冒充官方', username: '官方管理员', email: 'synthetic.board@example.test',
    }));
    assert.equal(impersonation.status, 400);
    assert.equal(countRows(sqlite, 'public_clues'), 0, 'no rejected submission may be stored');
    assert.equal(countRows(sqlite, 'guest_message_contacts'), 0);

    // Private clue (multipart) — contact is mandatory for guests too.
    for (const missing of [['username', 'email'], ['email'], ['username']]) {
      const form = new FormData();
      form.set('description', '私密线索：缺少联系方式时不得入库');
      if (!missing.includes('username')) form.set('username', '合成私密提交者');
      if (!missing.includes('email')) form.set('email', 'synthetic.private@example.test');
      const res = await callJson(call, '/api/clues', { method: 'POST', body: form });
      assert.equal(res.status, 400, `private clue missing ${missing.join('+')}`);
    }
    assert.equal(countRows(sqlite, 'web_clues'), 0);
    assert.equal(countRows(sqlite, 'guest_message_contacts'), 0);

    // Anonymous contribution API.
    const noContact = syntheticContribution({ username: undefined, email: undefined });
    const intake = await callJson(call, '/api/v1/contributions', JSON_POST(noContact));
    assert.equal(intake.status, 400);
    assert.equal(intake.body.code, 'invalid_username');
    assert.equal(countRows(sqlite, 'contribution_items'), 0);

    // Editor proposal route (real worker wiring, real lookupFeature mock absent
    // -> validation must already fail before any R2 read is attempted).
    const proposal = await callJson(call, '/api/proposals', JSON_POST({
      year: 2024, level: 'county', province: '110000', featureId: 'SYN-FEATURE-1',
      field: 'name', newValue: '合成新名称', reason: '合成理由', source: '合成来源',
    }));
    assert.equal(proposal.status, 400);

    // Topology submission.
    const topology = await callJson(call, '/api/topology', JSON_POST({
      year: 2024, level: 'county', province: '110000', selectedId: 'SYN-FEATURE-1',
      ops: [], versions: {}, reason: '合成理由', source: '合成来源',
    }));
    assert.equal(topology.status, 400);
    assert.equal(countRows(sqlite, 'contribution_items'), 0);
  } finally {
    sqlite.close();
  }
});

// ---------------------------------------------------------------------------
// 3. Valid submission lands, public projection never carries the email.

test('valid public message is accepted and the public list never exposes email', async () => {
  const { sqlite, DB, call } = await makeContext();
  try {
    const created = await callJson(call, '/api/clues/public', JSON_POST({
      body: '合成公开留言正文（不含任何真实信息）',
      username: '合成留言甲',
      email: 'synthetic.message.a@example.test',
    }));
    assert.equal(created.status, 201);
    assert.match(created.body.sourceKey, /^message:[0-9a-f-]{36}$/);

    // Stored privately, readable only by the admin gate.
    const contact = sqlite.prepare("SELECT * FROM guest_message_contacts WHERE target_kind='public_message'").all();
    assert.equal(contact.length, 1);
    assert.equal(contact[0].username, '合成留言甲');
    assert.equal(contact[0].email, 'synthetic.message.a@example.test');

    const publicList = await callJson(call, '/api/clues/public');
    assert.equal(publicList.status, 200);
    assert.equal(publicList.body.items.length, 1);
    const item = publicList.body.items[0];
    assert.equal(item.body, '合成公开留言正文（不含任何真实信息）');
    assert.equal(item.author, '合成留言甲');
    // No contact fields, and the raw email string does not appear anywhere.
    for (const key of ['email', 'username', 'contact', 'owner', 'ip', 'userAgent']) {
      assert.equal(Object.hasOwn(item, key), false, `public item exposes ${key}`);
    }
    assert.equal(publicList.text.includes('synthetic.message.a@example.test'), false);
    assert.equal(publicList.text.includes('example.test'), false);

    // Threaded projection (used by the board UI) is equally clean.
    const threaded = await callJson(call, '/api/clues/public?threads=1');
    assert.equal(threaded.status, 200);
    assert.equal(threaded.text.includes('synthetic.message.a@example.test'), false);

    // Admin list is the only place the contact appears.
    const admin = await callJson(call, '/api/admin/messages?limit=50', { headers: ADMIN_HEADERS() });
    assert.equal(admin.status, 200);
    assert.equal(admin.body.items[0].email, 'synthetic.message.a@example.test');
    assert.equal(admin.body.items[0].username, '合成留言甲');
    assert.equal(countRows(sqlite, 'public_clues'), 1);
    assert.equal(DB.batch && typeof DB.batch, 'function');
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 4. Anonymous / agent callers never reach an admin decision.

test('anonymous and agent credentials cannot use admin, contact or decision routes', async () => {
  const { sqlite, call } = await makeContext();
  try {
    const created = await callJson(call, '/api/clues/public', JSON_POST({
      body: '合成留言：用于权限边界测试', username: '合成留言乙', email: 'synthetic.message.b@example.test',
    }));
    assert.equal(created.status, 201);

    const denied = [
      ['/api/admin/messages', {}],
      ['/api/admin/messages', AGENT_HEADERS()],
      ['/api/admin/messages/mail-retry', { method: 'POST', headers: { ...AGENT_HEADERS() } }],
      [`/api/admin/messages/${encodeURIComponent(created.body.sourceKey)}/reply`, {
        method: 'POST', headers: { ...AGENT_HEADERS(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ body: 'Agent 不得回复' }),
      }],
      ['/api/admin/contributions', {}],
      ['/api/admin/contributions', AGENT_HEADERS()],
    ];
    for (const [path, init] of denied) {
      const res = await callJson(call, path, init);
      assert.ok(res.status === 401 || res.status === 403, `${path} must be denied, got ${res.status}`);
      assert.equal(res.text.includes('synthetic.message.b@example.test'), false, `${path} leaked contact`);
    }
    // Nothing was written by the denied calls.
    assert.equal(countRows(sqlite, 'guest_public_replies'), 0);
    assert.equal(countRows(sqlite, 'guest_reply_mail_outbox'), 0);

    // The admin token is itself scoped: it cannot read or use agent routes.
    const agentOnly = [
      ['/api/v1/review-queue', ADMIN_HEADERS()],
      ['/api/v1/review-queue/anything/advice', {
        method: 'POST', headers: { ...ADMIN_HEADERS(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ advice: 'support', confidence: 0.5, rationale: '合成' }),
      }],
    ];
    for (const [path, init] of agentOnly) {
      const res = await callJson(call, path, init);
      assert.ok(res.status === 401 || res.status === 403, `${path} must reject the admin token`);
    }
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 5. Agent advice is protected and can never decide.

test('protected AI advice needs the agent token and moves pending to advised at version 0', async () => {
  const { sqlite, call } = await makeContext();
  try {
    const receipt = await callJson(call, '/api/v1/contributions', JSON_POST(syntheticContribution()));
    assert.equal(receipt.status, 201);
    assert.equal(receipt.body.status, 'pending');

    // The public receipt id is the 009 ledger id; the review queue id is the
    // internal contribution id. They are deliberately independent.
    const ledgerId = receipt.body.id;
    assert.match(ledgerId, /^[0-9a-f-]{36}$/);
    const queue = await callJson(call, '/api/v1/review-queue', { headers: AGENT_HEADERS() });
    assert.equal(queue.status, 200);
    assert.equal(queue.body.items.length, 1);
    const itemId = queue.body.items[0].id;
    assert.match(itemId, /^q-[0-9a-f-]{36}$/);
    assert.equal(itemId, `q-${ledgerId}`);

    // Anonymous / admin / wrong-token advice attempts are all refused.
    const adviceBody = { advice: 'support', confidence: 0.71, rationale: '合成建议理由（离线）。' };
    for (const init of [
      JSON_POST(adviceBody),
      { ...JSON_POST(adviceBody), headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() } },
      { ...JSON_POST(adviceBody), headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${'x'.repeat(48)}` } },
    ]) {
      const denied = await callJson(call, `/api/v1/review-queue/${itemId}/advice`, init);
      assert.ok(denied.status === 401 || denied.status === 403, `advice must be protected, got ${denied.status}`);
    }
    assert.equal(countRows(sqlite, 'contribution_advices'), 0);

    const advice = await callJson(call, `/api/v1/review-queue/${itemId}/advice`, {
      ...JSON_POST(adviceBody), headers: { 'Content-Type': 'application/json', ...AGENT_HEADERS() },
    });
    assert.equal(advice.status, 201);
    assert.equal(advice.body.advice.advice, 'support');
    assert.equal(advice.body.item.status, 'advised');
    // Advice is not a decision: version stays 0 and no decision row exists.
    assert.equal(advice.body.item.version, 0);
    assert.equal(countRows(sqlite, 'contribution_decisions'), 0);

    const row = sqlite.prepare('SELECT status, version FROM contribution_items WHERE id=?').get(itemId);
    assert.equal(row.status, 'advised');
    assert.equal(row.version, 0);

    // An agent still cannot decide even with a valid agent token.
    const agentDecision = await callJson(call, `/api/admin/contributions/${itemId}/decision`, {
      ...JSON_POST({ decision: 'approve', version: 0, reason: 'Agent 不得决定。' }),
      headers: { 'Content-Type': 'application/json', ...AGENT_HEADERS() },
    });
    assert.ok(agentDecision.status === 401 || agentDecision.status === 403);
    assert.equal(countRows(sqlite, 'contribution_decisions'), 0);

    // Advice payloads can never leak the private contact back into the queue.
    const detail = await callJson(call, `/api/v1/review-queue/${itemId}`, { headers: AGENT_HEADERS() });
    assert.equal(detail.status, 200);
    assert.equal(detail.text.includes('synthetic.review.a@example.test'), false);
    assert.equal(detail.text.includes('合成审阅甲'), false);
    assert.deepEqual(Object.keys(detail.body).sort(), ['advices', 'item']);
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 6. Admin CAS approval + timeline; the 009 ledger never claims adoption.

test('admin approval is version-locked, appends a timeline, and never publishes', async () => {
  const { sqlite, call } = await makeContext();
  try {
    const receipt = await callJson(call, '/api/v1/contributions', JSON_POST(syntheticContribution({
      target: { year: 2024, level: 'county', province: '110000', featureId: 'SYN-FEATURE-CAS' },
      field: 'code', newValue: '999999', reason: '合成理由：代码纠正（离线）。',
    })));
    assert.equal(receipt.status, 201);
    const ledgerId = receipt.body.id;
    const queue = await callJson(call, '/api/v1/review-queue', { headers: AGENT_HEADERS() });
    const itemId = queue.body.items[0].id;

    // Advice first, so the decision starts from status 'advised'.
    await callJson(call, `/api/v1/review-queue/${itemId}/advice`, {
      ...JSON_POST({ advice: 'insufficient', confidence: 0.4, rationale: '合成：证据不足。' }),
      headers: { 'Content-Type': 'application/json', ...AGENT_HEADERS() },
    });

    const approve = await callJson(call, `/api/admin/contributions/${itemId}/decision`, {
      ...JSON_POST({ decision: 'approve', version: 0, reason: '合成管理员批准（离线）。' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(approve.status, 200);
    assert.equal(approve.body.item.status, 'approved');
    assert.equal(approve.body.item.version, 1);

    // Formal proposal/topology/overlay tables stay byte-identical (all empty).
    for (const table of [
      'web_proposals', 'web_review_events', 'topology_features', 'topology_proposals',
      'topology_neighbors', 'reviewed_attribute_patches', 'reviewed_attribute_applied',
      'reviewed_overlay_clock', 'web_proposal_baselines',
    ]) {
      assert.equal(countRows(sqlite, table), 0, `${table} must stay untouched by a review decision`);
    }
    // 009 mirrors 'triaged' (reviewed), never 'adopted' (published).
    const ledger = sqlite.prepare('SELECT status, triage_note FROM public_intake_proposals WHERE id=?').get(ledgerId);
    assert.equal(ledger.status, 'triaged');
    assert.equal(ledger.triage_note, '合成管理员批准（离线）。');

    // `approved` is a review state; the reply/mail and publication side effects
    // never happen here.
    assert.equal(countRows(sqlite, 'guest_reply_mail_outbox'), 0);

    // Detail timeline: decisions carry the optimistic-lock contract.
    const detail = await callJson(call, `/api/admin/contributions/${itemId}`, { headers: ADMIN_HEADERS() });
    assert.equal(detail.status, 200);
    assert.equal(detail.body.item.version, 1);
    assert.equal(detail.body.item.status, 'approved');
    // The internal id and the original public receipt id are both recoverable.
    assert.equal(detail.body.item.legacyIntakeId, ledgerId);
    assert.equal(detail.body.decisions.length, 1);
    const [decision] = detail.body.decisions;
    assert.equal(decision.decision, 'approve');
    assert.equal(decision.expectedVersion, 0);
    assert.equal(decision.previousStatus, 'advised');
    assert.equal(decision.newStatus, 'approved');
    assert.equal(decision.actorRole, 'admin');
    assert.equal(detail.body.advices.length, 1);
    assert.equal(detail.body.item.adviceCount, 1);
    // Contact is only exposed by the dedicated audited endpoint, never here.
    assert.equal(detail.text.includes('synthetic.review.a@example.test'), false);
    assert.equal(detail.body.contactStatus, 'present');

    const contact = await callJson(call, `/api/admin/contributions/${itemId}/contact`, { headers: ADMIN_HEADERS() });
    assert.equal(contact.status, 200);
    assert.equal(contact.body.contact.email, 'synthetic.review.a@example.test');
    assert.equal(countRows(sqlite, 'contribution_contact_access'), 1);

    // Revert is a legal, versioned transition back to pending.
    const revert = await callJson(call, `/api/admin/contributions/${itemId}/decision`, {
      ...JSON_POST({ decision: 'revert', version: 1, reason: '合成管理员撤回（离线）。' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(revert.status, 200);
    assert.equal(revert.body.item.status, 'pending');
    assert.equal(revert.body.item.version, 2);
    assert.equal(
      sqlite.prepare('SELECT status FROM public_intake_proposals WHERE id=?').get(ledgerId).status,
      'pending',
    );

    // Timeline now holds all three rows in order, and stays append-only.
    const after = await callJson(call, `/api/admin/contributions/${itemId}`, { headers: ADMIN_HEADERS() });
    assert.deepEqual(after.body.decisions.map((d) => [d.decision, d.expectedVersion, d.newStatus]), [
      ['approve', 0, 'approved'],
      ['revert', 1, 'pending'],
    ]);
    assert.equal(after.body.item.version, 2);
    // History is frozen at the database boundary too.
    assert.throws(
      () => sqlite.prepare('DELETE FROM contribution_decisions WHERE item_id=?').run(itemId),
      /immutable decision/,
    );
    assert.throws(
      () => sqlite.prepare('UPDATE contribution_decisions SET reason=? WHERE item_id=?').run('改动历史', itemId),
      /immutable decision/,
    );
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 7. Duplicate / racing decisions are refused and change nothing.

test('repeat and stale decisions are refused with 409 and leave state intact', async () => {
  const { sqlite, call } = await makeContext();
  try {
    const receipt = await callJson(call, '/api/v1/contributions', JSON_POST(syntheticContribution({
      target: { year: 2024, level: 'county', province: '110000', featureId: 'SYN-FEATURE-DUP' },
    })));
    assert.equal(receipt.status, 201);
    const queue = await callJson(call, '/api/v1/review-queue', { headers: AGENT_HEADERS() });
    const itemId = queue.body.items[0].id;

    const first = await callJson(call, `/api/admin/contributions/${itemId}/decision`, {
      ...JSON_POST({ decision: 'approve', version: 0, reason: '合成首次批准。' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(first.status, 200);
    assert.equal(first.body.item.version, 1);

    // Same version replayed: optimistic lock refuses it.
    const stale = await callJson(call, `/api/admin/contributions/${itemId}/decision`, {
      ...JSON_POST({ decision: 'approve', version: 0, reason: '合成重复批准。' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(stale.status, 409);
    assert.equal(stale.body.code, 'version_conflict');
    assert.equal(stale.body.currentVersion, 1);
    assert.equal(stale.body.currentStatus, 'approved');

    // Current version but illegal transition (approved + approve again).
    const illegal = await callJson(call, `/api/admin/contributions/${itemId}/decision`, {
      ...JSON_POST({ decision: 'approve', version: 1, reason: '合成非法重复批准。' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(illegal.status, 409);
    assert.equal(illegal.body.code, 'transition_conflict');

    assert.equal(countRows(sqlite, 'contribution_decisions'), 1, 'refused decisions must not append');
    const item = sqlite.prepare('SELECT status, version FROM contribution_items WHERE id=?').get(itemId);
    assert.equal(item.status, 'approved');
    assert.equal(item.version, 1);

    // Direct database-level bypass is also blocked by the trigger contract.
    assert.throws(
      () => sqlite.prepare(`INSERT INTO contribution_decisions(
        item_id, actor_role, actor_self, decision, expected_version, previous_status, new_status, reason, created_at
      ) VALUES(?, 'admin', 0, 'approve', 0, 'approved', 'approved', '绕过应用层', '2026-01-01T00:00:00.000Z')`).run(itemId),
      /version conflict/,
    );
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 8. A failed batch leaves nothing half-written (contact + item + ledger).

test('forced batch failure rolls back the whole contribution transaction', async () => {
  const { sqlite, call } = await makeContext();
  try {
    sqlite.exec(`CREATE TRIGGER fixture_abort_item BEFORE INSERT ON contribution_items
      WHEN NEW.reason LIKE '%FIXTURE-BATCH-ABORT%'
      BEGIN SELECT RAISE(ABORT, 'fixture forced failure'); END;`);

    const attempted = await callJson(call, '/api/v1/contributions', JSON_POST(syntheticContribution({
      username: '合成回滚甲', email: 'synthetic.rollback.a@example.test',
      reason: 'FIXTURE-BATCH-ABORT 合成理由。',
    })));
    assert.ok(attempted.status >= 400, `forced failure must not be a success, got ${attempted.status}`);

    // contact + 009 ledger + queue item are written in one batch: all or none.
    assert.equal(countRows(sqlite, 'contribution_items'), 0);
    assert.equal(countRows(sqlite, 'contribution_contacts'), 0, 'private contact must roll back with the item');
    assert.equal(countRows(sqlite, 'public_intake_proposals'), 0, '009 ledger must roll back with the item');

    // The same payload succeeds once the fixture fault is removed, proving the
    // rollback (not a validation error) was the cause.
    sqlite.exec('DROP TRIGGER fixture_abort_item');
    const ok = await callJson(call, '/api/v1/contributions', JSON_POST(syntheticContribution({
      username: '合成回滚甲', email: 'synthetic.rollback.a@example.test',
      reason: 'FIXTURE-BATCH-ABORT 合成理由。',
    })));
    assert.equal(ok.status, 201);
    assert.equal(countRows(sqlite, 'contribution_items'), 1);
    assert.equal(countRows(sqlite, 'public_intake_proposals'), 1);
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 9. Guest replies: admin-only, idempotent, queued — never actually sent.

test('admin reply queues mail without sending and replays idempotently', async () => {
  const { sqlite, call } = await makeContext();
  try {
    const created = await callJson(call, '/api/clues/public', JSON_POST({
      body: '合成留言：等待管理员回复', username: '合成回复甲', email: 'synthetic.reply.a@example.test',
    }));
    assert.equal(created.status, 201);
    const sourceKey = created.body.sourceKey;

    const replyBody = { body: '合成管理员回复正文（离线）', idempotencyKey: 'synthetic-reply-key-1' };
    const reply = await callJson(call, `/api/admin/messages/${encodeURIComponent(sourceKey)}/reply`, {
      ...JSON_POST(replyBody), headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(reply.status, 201);
    assert.match(reply.body.replySourceKey, /^reply:[0-9a-f-]{36}$/);
    assert.equal(reply.body.idempotentReplay, false);
    // Delivery is explicitly NOT configured: the row is durably queued instead.
    assert.equal(reply.body.mailQueued, true);
    assert.equal(reply.body.mail.status, 'pending');
    assert.equal(reply.body.mail.attemptCount, 0);

    // Same key + same body replays; different body under the same key conflicts.
    const replay = await callJson(call, `/api/admin/messages/${encodeURIComponent(sourceKey)}/reply`, {
      ...JSON_POST(replyBody), headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(replay.status, 200);
    assert.equal(replay.body.idempotentReplay, true);
    assert.equal(replay.body.replySourceKey, reply.body.replySourceKey);
    const conflict = await callJson(call, `/api/admin/messages/${encodeURIComponent(sourceKey)}/reply`, {
      ...JSON_POST({ body: '另一个不同的回复正文', idempotencyKey: 'synthetic-reply-key-1' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(conflict.status, 409);
    assert.equal(countRows(sqlite, 'guest_public_replies'), 1);

    // Exactly one outbox row, still pending, and it stores no recipient address
    // (the destination is resolved from the private contact table at send time).
    assert.equal(countRows(sqlite, 'guest_reply_mail_outbox'), 1);
    const outbox = sqlite.prepare('SELECT * FROM guest_reply_mail_outbox').get();
    assert.equal(outbox.status, 'pending');
    assert.equal(outbox.attempt_count, 0);
    assert.equal(outbox.provider_message_id, null);
    assert.equal(outbox.ref, reply.body.replySourceKey);
    const outboxColumns = sqlite.prepare("SELECT name FROM pragma_table_info('guest_reply_mail_outbox')")
      .all().map((row) => row.name);
    for (const forbidden of ['email', 'username', 'recipient', 'to']) {
      assert.equal(outboxColumns.includes(forbidden), false, `outbox must not store ${forbidden}`);
    }
    assert.equal(JSON.stringify(Object.assign({}, outbox)).includes('synthetic.reply.a@example.test'), false);

    // The retry endpoint is reachable but performs no send while unconfigured,
    // and it is never the path that silently "succeeds" a real delivery.
    const retry = await callJson(call, '/api/admin/messages/mail-retry', {
      method: 'POST', headers: { ...ADMIN_HEADERS() },
    });
    assert.equal(retry.status, 200);
    assert.equal(retry.body.attempted, false);
    assert.equal(retry.body.reason, 'transport_unconfigured');
    assert.equal(sqlite.prepare('SELECT status FROM guest_reply_mail_outbox').get().status, 'pending');
    assert.equal(networkAttempts, 0, 'no transport/network call may happen');

    // The reply is a real public thread row (intended), the contact is not.
    const publicList = await callJson(call, '/api/clues/public?threads=1');
    assert.equal(publicList.status, 200);
    assert.equal(publicList.text.includes(reply.body.replySourceKey), true);
    assert.equal(publicList.text.includes('synthetic.reply.a@example.test'), false);

    // A reply that fails inside the outbox statement rolls back both rows.
    sqlite.exec(`CREATE TRIGGER fixture_abort_outbox BEFORE INSERT ON guest_reply_mail_outbox
      BEGIN SELECT RAISE(ABORT,'fixture outbox failure'); END;`);
    const before = countRows(sqlite, 'guest_public_replies');
    const failed = await callJson(call, `/api/admin/messages/${encodeURIComponent(sourceKey)}/reply`, {
      ...JSON_POST({ body: '合成将因 outbox 失败的回复', idempotencyKey: 'synthetic-reply-key-2' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.ok(failed.status >= 500, `outbox failure must fail closed, got ${failed.status}`);
    assert.equal(countRows(sqlite, 'guest_public_replies'), before, 'reply row must roll back with the outbox');
    sqlite.exec('DROP TRIGGER fixture_abort_outbox');
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 10. Private clues stay private; admin private replies never reach the board.

test('public users cannot read private clues or private admin replies', async () => {
  const { sqlite, call } = await makeContext();
  try {
    const form = new FormData();
    form.set('description', '合成私密线索正文：只能管理员看到');
    form.set('username', '合成私密乙');
    form.set('email', 'synthetic.private.b@example.test');
    const made = await callJson(call, '/api/clues', { method: 'POST', body: form });
    assert.equal(made.status, 201);
    const clueId = made.body.id;

    // Contact stored privately, description never projected.
    assert.equal(sqlite.prepare("SELECT email FROM guest_message_contacts WHERE target_kind='private_clue'").get().email,
      'synthetic.private.b@example.test');

    const publicBoard = await callJson(call, '/api/clues/public?threads=1');
    assert.equal(publicBoard.status, 200);
    assert.equal(publicBoard.text.includes('合成私密线索正文'), false);
    assert.equal(publicBoard.body.items.length, 0);

    // Every private read path needs auth; none of them answers anonymously.
    for (const path of ['/api/clues', '/api/clues?review=1', `/api/clues/${clueId}/file`]) {
      const res = await callJson(call, path);
      assert.equal(res.status, 401, `${path} must require auth`);
      assert.equal(res.text.includes('合成私密线索正文'), false, `${path} leaked the description`);
    }
    // A forged session cookie does not authenticate either.
    const forged = await callJson(call, '/api/clues', { headers: { Cookie: `ctamap_session=${'a'.repeat(43)}` } });
    assert.equal(forged.status, 401);
    assert.equal(forged.text.includes('合成私密线索正文'), false);

    // Admin-only private listing (agent is refused), then a private reply.
    const adminPrivate = await callJson(call, '/api/admin/messages?kind=private&limit=10', { headers: ADMIN_HEADERS() });
    assert.equal(adminPrivate.status, 200);
    assert.equal(adminPrivate.body.items.length, 1);
    assert.equal(adminPrivate.body.items[0].email, 'synthetic.private.b@example.test');
    const agentPrivate = await callJson(call, '/api/admin/messages?kind=private&limit=10', { headers: AGENT_HEADERS() });
    assert.equal(agentPrivate.status, 403);

    const privateReply = await callJson(call, `/api/admin/messages/private/${clueId}/reply`, {
      ...JSON_POST({ body: '合成私密回复正文', idempotencyKey: 'synthetic-private-1' }),
      headers: { 'Content-Type': 'application/json', ...ADMIN_HEADERS() },
    });
    assert.equal(privateReply.status, 201);
    assert.match(privateReply.body.replyId, /^private-reply:[0-9a-f-]{36}$/);
    assert.equal(privateReply.body.mailQueued, true);

    // The private reply lives only in guest_clue_replies, never in public_clues.
    assert.equal(countRows(sqlite, 'guest_clue_replies'), 1);
    const boardAfter = await callJson(call, '/api/clues/public?threads=1');
    assert.equal(boardAfter.text.includes('合成私密回复正文'), false);
    assert.equal(boardAfter.body.items.length, 0);
    // Private reply mail is queued (not sent) with no address in the outbox.
    const outbox = sqlite.prepare("SELECT * FROM guest_reply_mail_outbox WHERE target_kind='private_clue'").get();
    assert.equal(outbox.status, 'pending');
    assert.equal(JSON.stringify(Object.assign({}, outbox)).includes('synthetic.private.b@example.test'), false);
    // Private clue rows are not rewritten by the reply either.
    assert.equal(sqlite.prepare('SELECT status FROM web_clues WHERE id=?').get(clueId).status, 'pending');
    assert.equal(networkAttempts, 0);
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 11. Retired login surface.

test('retired login: /login/ and /api/auth/* answer 404 for GET and POST', async () => {
  const { sqlite, call } = await makeContext();
  try {
    for (const method of ['GET', 'POST', 'HEAD']) {
      const page = await call('/login/', { method });
      assert.equal(page.status, 404, `/login/ ${method}`);
      // HEAD must not carry a body; GET/POST answer the plain 404 page, never
      // an SPA shell and never an account session redirect.
      assert.equal(page.headers.get('location'), null, `/login/ ${method} must not redirect`);
      if (method === 'HEAD') continue;
      const body = await page.text();
      assert.match(body, /404/);
      assert.equal(/<script|main\.js|vite|ctamap_session/i.test(body), false,
        `/login/ ${method} must not render the SPA shell`);
      assert.equal(/登录|账号|密码/.test(body), false, `/login/ ${method} must not offer a login form`);
    }
    // The legacy page aliases that used to serve login are gone too: they now
    // answer the plain HTML 404 page (no redirect, no form, no SPA shell).
    for (const path of ['/login', '/auth/login']) {
      for (const method of ['GET', 'POST']) {
        const res = await callJson(call, path, { method });
        assert.equal(res.status, 404, `${method} ${path} must be retired`);
        assert.equal(res.headers.get('location'), null, `${method} ${path} must not redirect`);
        assert.equal(typeof res.body, 'string', `${path} answers HTML, not JSON`);
        assert.match(res.body, /404/);
        assert.equal(/<script|<form|main\.js|vite/i.test(res.body), false,
          `${method} ${path} must not serve a login form or the SPA shell`);
      }
    }
    // /api/auth/* is retired at the API layer: JSON 404, never a handler.
    for (const path of ['/api/auth/login', '/api/auth/session', '/api/auth/callback/github', '/api/auth']) {
      for (const method of ['GET', 'POST']) {
        const res = await callJson(call, path, { method });
        assert.equal(res.status, 404, `${method} ${path} must be retired`);
        assert.equal(typeof res.body.error, 'string', `${method} ${path} must answer JSON`);
        assert.equal(res.body.error, '接口不存在');
        assert.equal(Object.hasOwn(res.body, 'url'), false, `${method} ${path} must not redirect to a provider`);
        assert.equal(Object.hasOwn(res.body, 'state'), false);
      }
    }
    // No account/session row was created by any of the probes.
    assert.equal(countRows(sqlite, 'account_sessions'), 0);
  } finally { sqlite.close(); }
});

// 11b. /api/session is part of the retired login surface: the legacy role
// probe must not survive as a session entry point. Asserted as 404 so a
// half-retired surface (auth gone but /api/session still answering) fails.

test('retired login: /api/session is a 404 entry point for GET and POST', async () => {
  const { sqlite, call } = await makeContext();
  try {
    for (const method of ['GET', 'POST', 'HEAD']) {
      const res = await callJson(call, '/api/session', { method });
      assert.equal(res.status, 404, `/api/session ${method} must be retired`);
      if (method === 'HEAD') continue;
      assert.equal(res.body.error, '接口不存在', `/api/session ${method} must answer the generic API 404`);
      // Never a role claim, never a session cookie, never a legacy identity.
      for (const field of ['authenticated', 'role', 'user', 'userId', 'session']) {
        assert.equal(Object.hasOwn(res.body, field), false, `/api/session ${method} leaked ${field}`);
      }
      assert.equal(res.headers.get('set-cookie'), null, `/api/session ${method} must not mint a session`);
    }
    assert.equal(countRows(sqlite, 'account_sessions'), 0);
    assert.equal(networkAttempts, 0);
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 12. Fail-closed administration: unconfigured or shared tokens grant nothing.

test('unconfigured or colliding review tokens fail closed on every admin surface', async () => {
  const sqlite = openDatabase();
  try {
    const DB = createD1(sqlite);
    const worker = await loadWorker();
    const bodies = [
      makeEnv(DB, { CTA_ADMIN_TOKEN: '', CTA_REVIEW_AGENT_TOKEN: '' }),
      { ...makeEnv(DB), CTA_ADMIN_TOKEN: 'short', CTA_REVIEW_AGENT_TOKEN: 'alsoshort' },
      // Identical tokens for both roles make the configuration ambiguous.
      { ...makeEnv(DB), CTA_ADMIN_TOKEN: 'c'.repeat(48), CTA_REVIEW_AGENT_TOKEN: 'c'.repeat(48) },
    ];
    for (const env of bodies) {
      for (const [path, headers] of [
        ['/api/admin/messages', { Authorization: `Bearer ${ADMIN_TOKEN}` }],
        ['/api/admin/contributions', { Authorization: `Bearer ${ADMIN_TOKEN}` }],
        ['/api/v1/review-queue', { Authorization: `Bearer ${AGENT_TOKEN}` }],
      ]) {
        const res = await worker.fetch(new Request(ORIGIN + path, { headers }), env, {});
        const text = await res.text();
        assert.ok(res.status === 401 || res.status === 403,
          `${path} with invalid config must be denied, got ${res.status}`);
        assert.equal(text.includes('synthetic'), false);
      }
    }
    // Loopback HTTP is tolerated by the gate only for test hosts; a non-https
    // public origin still denies (checked directly at the gate surface).
    const { hasReviewAccess } = await import(new URL('guest-access.mjs', CLOUD_DIR));
    assert.equal(
      await hasReviewAccess(new Request('http://ctamap.test/api/admin/messages', { headers: ADMIN_HEADERS() }),
        makeEnv(DB), 'admin'),
      false,
    );
    assert.equal(networkAttempts, 0);
  } finally { sqlite.close(); }
});

// ---------------------------------------------------------------------------
// 13. Static page surface: retired pages and admin HTML are not publicly served.

test('public static surface never serves admin pages or module sources', async () => {
  const { sqlite, call } = await makeContext();
  try {
    for (const path of ['/admin/', '/api/admin', '/server/worker.mjs', '/cloud/schema.sql', '/src/main.js']) {
      const res = await call(path, { method: 'GET', headers: { Accept: 'text/html' } });
      // Admin HTML fail-closes (503 without the owner-authentication service)
      // and module/source paths are plain 403/404. None may serve real content.
      assert.ok([403, 404, 405, 503].includes(res.status), `${path} must not be public, got ${res.status}`);
      const text = await res.text();
      assert.equal(/CREATE TABLE|export default|import \{|root:|homedir/.test(text), false,
        `${path} must not leak sources`);
      assert.equal(/<(?:script|link)[^>]*(?:assets|vite)/i.test(text), false, `${path} must not serve the SPA shell`);
    }
    // Anonymous public read of the board stays cacheable JSON, no credentials.
    const board = await call('/api/clues/public');
    assert.equal(board.status, 200);
    assert.equal(board.headers.get('Access-Control-Allow-Origin'), '*');
    assert.equal(board.headers.get('access-control-allow-credentials'), null);
  } finally { sqlite.close(); }
});

test('integration ran fully offline', () => {
  assert.equal(networkAttempts, 0, 'no test may reach the network');
  // Both synthetic tokens are >=32 chars and distinct (never printed).
  assert.equal(ADMIN_TOKEN.length >= 32, true);
  assert.equal(AGENT_TOKEN.length >= 32, true);
  assert.notEqual(ADMIN_TOKEN, AGENT_TOKEN);
});

// ---------------------------------------------------------------------------
// 14. Public intake exposes the 009 ledger receipt. Admin detail links the
// internal review item to that receipt through legacyIntakeId.

test('public intake exposes the ledger receipt and reserves its q-id for review', async () => {
  const { sqlite, call } = await makeContext();
  try {
    const receipt = await callJson(call, '/api/v1/contributions', JSON_POST(syntheticContribution({
      target: { year: 2024, level: 'county', province: '110000', featureId: 'SYN-FEATURE-ID' },
    })));
    assert.equal(receipt.status, 201);
    const ledgerId = receipt.body.id;

    // Public receipt read by the id the public endpoint returned.
    const byLedger = await callJson(call, `/api/v1/contributions/${ledgerId}`);
    assert.equal(byLedger.status, 200);
    assert.equal(byLedger.body.id, ledgerId);
    assert.equal(byLedger.body.status, 'pending');
    // Safe field set only: no contact, no internal pseudonym, no queue id.
    for (const key of ['username', 'email', 'contact', 'subject_id', 'subjectId', 'legacyIntakeId', 'origin']) {
      assert.equal(Object.hasOwn(byLedger.body, key), false, `receipt exposes ${key}`);
    }
    assert.equal(byLedger.text.includes('synthetic.review.a@example.test'), false);
    assert.equal(byLedger.text.includes('合成审阅甲'), false);

    // Public-intake items use the ledger receipt on the public route.
    const qId = sqlite.prepare('SELECT id FROM contribution_items').get().id;
    assert.match(qId, /^q-[0-9a-f-]{36}$/);
    const byQ = await callJson(call, `/api/v1/contributions/${qId}`);
    assert.equal(byQ.status, 404);
    assert.equal(byQ.body.code, 'not_found');
    assert.equal(byQ.text.includes('合成新名称'), false);

    // Both ids resolve to the same logical item, and the join is explicit.
    const queue = await callJson(call, '/api/v1/review-queue', { headers: AGENT_HEADERS() });
    assert.equal(queue.body.items[0].id, qId);
    const detail = await callJson(call, `/api/admin/contributions/${qId}`, { headers: ADMIN_HEADERS() });
    assert.equal(detail.status, 200);
    assert.equal(detail.body.item.legacyIntakeId, ledgerId);
    assert.equal(detail.body.item.id, qId);
    assert.equal(`q-${detail.body.item.legacyIntakeId}`, qId);
  } finally { sqlite.close(); }
});

test('editor q-id returns only the minimal public receipt', async () => {
  const { sqlite, DB, call } = await makeContext();
  try {
    // Use the real queue entry point shared by the editor routes. This fixture
    // exercises the receipt without native feature data.
    const { enqueueContribution } = await import('./contribution-review.mjs');
    const input = {
      kind: 'attribute',
      origin: 'editor',
      username: '合成编辑回执用户',
      email: 'editor-receipt@example.test',
      target: { year: 2024, level: 'county', province: '110000', featureId: 'SYN-EDITOR-RECEIPT' },
      field: 'name',
      newValue: '合成编辑回执正文',
      reason: '合成编辑回执理由',
      evidence: [{ title: '合成编辑回执依据' }],
      baseline: { oldValue: '合成旧名称' },
    };
    const item = await enqueueContribution(DB, input);
    assert.match(item.id, /^q-[0-9a-f-]{36}$/);

    const receipt = await callJson(call, `/api/v1/contributions/${item.id}`);
    assert.equal(receipt.status, 200);
    assert.deepEqual(receipt.body, {
      id: item.id,
      status: 'pending',
      kind: 'attribute',
      version: 0,
      createdAt: item.createdAt,
      updatedAt: item.updatedAt,
    });
    for (const value of [input.username, input.email, input.target.featureId, input.newValue,
      input.reason, input.evidence[0].title, input.baseline.oldValue]) {
      assert.equal(receipt.text.includes(value), false, 'editor receipt leaked a private fixture value');
    }
  } finally { sqlite.close(); }
});
