import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { handleSession } from './session.mjs';
import { handleProposals } from './proposals.mjs';

const schema = readFileSync(new URL('./schema.sql', import.meta.url), 'utf8');
const origin = 'https://example.test';
const accounts = [
  ['alice', 'user', 0, 'a', '2099-01-01T00:00:00.000Z'],
  ['reviewer', 'reviewer', 0, 'r', '2099-01-01T00:00:00.000Z'],
  ['disabled', 'admin', 1, 'd', '2099-01-01T00:00:00.000Z'],
  ['expired', 'user', 0, 'e', '2000-01-01T00:00:00.000Z'],
];

function binding(sql) {
  return { prepare(query) { return { bind(...params) { return {
    async first() { return sql.prepare(query).get(...params) ?? null; },
    async all() { return { results: sql.prepare(query).all(...params) }; },
    async run() { return sql.prepare(query).run(...params); },
  }; } }; } };
}
function request(path, { who, body } = {}) {
  const headers = new Headers();
  if (who) headers.set('Cookie', `ctamap_session=${who.repeat(43)}`);
  if (body !== undefined) {
    headers.set('Origin', origin);
    headers.set('Content-Type', 'application/json');
  }
  return new Request(origin + path, { method: body === undefined ? 'GET' : 'POST', headers,
    body: body === undefined ? undefined : JSON.stringify(body) });
}
async function session(db, who) {
  return (await handleSession(request('/api/session', { who }), { DB: db })).json();
}
async function proposal(db, path, options = {}) {
  const response = await handleProposals(request(path, options),
    { DB: db, PUBLIC_ORIGIN: origin, PROPOSALS_POSTING_MODE: 'authenticated' },
    async () => ({ type: 'Feature', properties: { name: '原名称', code: '123' } }));
  return { status: response.status, body: await response.json() };
}
function objects(sql) {
  return sql.prepare("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").all();
}

test('empty database: complete collaboration schema, idempotence, no fabricated accounts', async () => {
  const sql = new DatabaseSync(':memory:');
  try {
    sql.exec(schema);
    const before = objects(sql);
    sql.exec(schema);
    assert.deepEqual(objects(sql), before);
    const tables = before.filter(x => x.type === 'table').map(x => x.name).sort();
    assert.deepEqual(tables, ['topology_base_locks', 'topology_features', 'topology_neighbors',
      'topology_proposals', 'topology_review_events', 'web_proposals', 'web_rate_limits', 'web_review_events']);
    assert.equal(before.filter(x => x.type === 'trigger').length, 10);
    assert.deepEqual(await session(binding(sql), 'a'), { authenticated: false, role: null });
    assert.equal((await proposal(binding(sql), '/api/proposals')).status, 401);
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally { sql.close(); }
});

test('existing editor accounts and collaboration data survive repeated migration and work in real handlers', async () => {
  const sql = new DatabaseSync(':memory:');
  try {
    // These fixture tables model only the columns consumed by session.mjs;
    // extra editor columns establish that migration must leave ownership intact.
    sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY, role TEXT NOT NULL, disabled INTEGER NOT NULL, editor_note TEXT);
      CREATE TABLE sessions(hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at TEXT NOT NULL, editor_note TEXT);
      CREATE TABLE proposals(id INTEGER PRIMARY KEY, editor_note TEXT);
      INSERT INTO proposals VALUES(7,'preserve');`);
    for (const [id, role, disabled, char, expires] of accounts) {
      sql.prepare('INSERT INTO users VALUES(?,?,?,?)').run(id, role, disabled, 'keep-user');
      sql.prepare('INSERT INTO sessions VALUES(?,?,?,?)').run(createHash('sha256').update(char.repeat(43)).digest('hex'), id, expires, 'keep-session');
    }
    const editorSchema = objects(sql);
    sql.exec(schema);
    const db = binding(sql);
    assert.deepEqual(await session(db, 'a'), { authenticated: true, role: 'user' });
    assert.deepEqual(await session(db, 'r'), { authenticated: true, role: 'reviewer' });
    assert.deepEqual(await session(db, 'd'), { authenticated: false, role: null });
    assert.deepEqual(await session(db, 'e'), { authenticated: false, role: null });
    const data = { year: 1950, level: 'county', province: '110000', featureId: 'a1',
      field: 'name', newValue: '新名称', reason: '依据', source: '来源' };
    const created = await proposal(db, '/api/proposals', { who: 'a', body: data });
    assert.equal(created.status, 201, JSON.stringify(created.body));
    const id = created.body.proposal.id;
    assert.equal((await proposal(db, '/api/reviews', { who: 'a', body: { id, decision: 'accept', reason: '' } })).status, 403);
    const reviewed = await proposal(db, '/api/reviews', { who: 'r', body: { id, decision: 'accept', reason: '' } });
    assert.equal(reviewed.status, 200, JSON.stringify(reviewed.body));
    assert.equal(reviewed.body.proposal.status, 'accepted');
    const before = objects(sql);
    const proposalBefore = sql.prepare('SELECT * FROM web_proposals WHERE id=?').get(id);
    const eventBefore = sql.prepare('SELECT * FROM web_review_events WHERE proposal_id=?').all(id);
    sql.exec(schema);
    sql.exec(schema);
    assert.deepEqual(objects(sql), before);
    for (const item of editorSchema) assert.deepEqual(before.find(x => x.type === item.type && x.name === item.name), item);
    assert.deepEqual(sql.prepare('SELECT * FROM web_proposals WHERE id=?').get(id), proposalBefore);
    assert.deepEqual(sql.prepare('SELECT * FROM web_review_events WHERE proposal_id=?').all(id), eventBefore);
    assert.equal(sql.prepare('SELECT editor_note FROM proposals WHERE id=7').get().editor_note, 'preserve');
    assert.equal(sql.prepare("SELECT count(*) AS n FROM users WHERE editor_note='keep-user'").get().n, 4);
    assert.equal(sql.prepare("SELECT count(*) AS n FROM sessions WHERE editor_note='keep-session'").get().n, 4);
    assert.deepEqual(await session(db, 'r'), { authenticated: true, role: 'reviewer' });
    assert.equal((await proposal(db, '/api/reviews?status=accepted')).body.proposals.length, 1);
    assert.throws(() => sql.prepare('DELETE FROM web_review_events WHERE proposal_id=?').run(id));
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally { sql.close(); }
});

test('topology events enforce independent review, versions and immutable audit after reapplication', () => {
  const sql = new DatabaseSync(':memory:');
  try {
    sql.exec(schema);
    const change = JSON.stringify([{ id: 'a', version: 0, before: null, after: { type: 'Feature' } }]);
    sql.prepare(`INSERT INTO topology_proposals(owner,year,level,province,reason,source,changes,neighbors,old_neighbors,created_at)
      VALUES(?,?,?,?,?,?,?,?,?,?)`).run('alice', 1950, 'county', '110000', 'reason', 'source', change, '{"a":["b"]}', '{"a":[]}', '2020');
    const event = sql.prepare('INSERT INTO topology_review_events(proposal_id,actor,action,expected_version,reason,created_at) VALUES(?,?,?,?,?,?)');
    assert.throws(() => event.run(1, 'alice', 'accept', 0, '', '2020'));
    sql.exec(schema);
    event.run(1, 'reviewer', 'accept', 0, '', '2020');
    assert.equal(sql.prepare('SELECT status FROM topology_proposals WHERE id=1').get().status, 'accepted');
    assert.equal(sql.prepare('SELECT version FROM topology_features WHERE feature_id=?').get('a').version, 1);
    assert.equal(sql.prepare('SELECT neighbor_id FROM topology_neighbors WHERE feature_id=?').get('a').neighbor_id, 'b');
    assert.throws(() => event.run(1, 'reviewer', 'accept', 0, '', '2020'));
    assert.throws(() => sql.exec('DELETE FROM topology_review_events'));
    sql.exec(schema);
    event.run(1, 'reviewer', 'revert', 1, '', '2020');
    assert.equal(sql.prepare('SELECT status FROM topology_proposals WHERE id=1').get().status, 'pending');
    assert.equal(sql.prepare('SELECT version FROM topology_features WHERE feature_id=?').get('a').version, 2);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM topology_neighbors').get().n, 0);
  } finally { sql.close(); }
});
