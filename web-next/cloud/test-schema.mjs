import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { handleSession } from './session.mjs';
import { handleProposals } from './proposals.mjs';

const schema = readFileSync(new URL('./schema.sql', import.meta.url), 'utf8');
const migration004 = readFileSync(new URL('./migrations/004_upgrade_public_clues.sql', import.meta.url), 'utf8');
const migration009 = readFileSync(new URL('./migrations/009_public_intake.sql', import.meta.url), 'utf8');
const migration010 = readFileSync(new URL('./migrations/010_contribution_review.sql', import.meta.url), 'utf8');
const origin = 'https://example.test';
const accounts = [
  ['alice', 'user', 0, 'a', '2099-01-01T00:00:00.000Z'],
  ['reviewer', 'reviewer', 0, 'r', '2099-01-01T00:00:00.000Z'],
  ['disabled', 'admin', 1, 'd', '2099-01-01T00:00:00.000Z'],
  ['expired', 'user', 0, 'e', '2000-01-01T00:00:00.000Z'],
];

function binding(sql) {
  return {
    prepare(query) { return { bind(...params) { return {
      query, params,
      async first() { return sql.prepare(query).get(...params) ?? null; },
      async all() { return { results: sql.prepare(query).all(...params) }; },
      async run() { return sql.prepare(query).run(...params); },
    }; } }; },
    async batch(statements) {
      const results = [];
      sql.exec('BEGIN');
      try {
        for (const stmt of statements) {
          const prepared = sql.prepare(stmt.query);
          if (/^\s*(SELECT|PRAGMA|WITH)\b/i.test(stmt.query)) results.push({ success: true, results: prepared.all(...stmt.params) });
          else results.push({ success: true, meta: { changes: Number(prepared.run(...stmt.params).changes) }, results: [] });
        }
        sql.exec('COMMIT');
      } catch (error) { sql.exec('ROLLBACK'); throw error; }
      return results;
    },
  };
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
    assert.deepEqual(tables, ['clue_rate_limits', 'public_clues', 'review_identity_keys', 'reviewed_attribute_applied',
      'reviewed_attribute_patches', 'reviewed_overlay_clock', 'topology_base_locks', 'topology_features',
      'topology_neighbors', 'topology_proposals', 'topology_review_events', 'web_clues', 'web_proposal_baselines',
      'web_proposals', 'web_rate_limits', 'web_review_events']);
    assert.equal(before.filter(x => x.type === 'trigger').length, 20);
    assert.deepEqual(await session(binding(sql), 'a'), { authenticated: false, role: null });
    const anonymousProposals = await proposal(binding(sql), '/api/proposals');
    assert.equal(anonymousProposals.status, 200);
    assert.deepEqual(anonymousProposals.body, { proposals: [] });
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally { sql.close(); }
});

test('004 upgrade preserves historical private clues and R2 attachment metadata without publishing them', () => {
  const sql = new DatabaseSync(':memory:');
  try {
    sql.exec(schema);
    // Model a pre-004 13d baseline database: private web_clues exists, no public_clues.
    sql.exec('DROP TRIGGER IF EXISTS web_clues_public_review_sync; DROP TABLE IF EXISTS public_clues;');
    assert.equal(sql.prepare("SELECT count(*) n FROM sqlite_master WHERE type='table' AND name='public_clues'").get().n, 0);
    sql.prepare(`INSERT INTO web_clues(
        owner,description,source,year,level,province,feature_id,name,status,review_reason,
        reviewed_by,reviewed_at,created_at,file_key,file_name,file_size,file_type
      ) VALUES(?,?,?,?,?,?,?,?, 'accepted',?,?,?,?,?,?,?,?)`).run(
      'alice', '历史私有正文', '历史来源', 1953, 'county', '110000', 'hist-1', '历史地名',
      '历史审核理由', 'reviewer', '2025-01-02T00:00:00.000Z', '2025-01-01T00:00:00.000Z',
      'clues/hist-private-token', '历史附件.pdf', 12, 'application/pdf',
    );
    const before = sql.prepare('SELECT * FROM web_clues WHERE id=1').get();

    sql.exec(migration004);
    sql.exec(migration004);
    assert.equal(sql.prepare("SELECT count(*) n FROM sqlite_master WHERE type='table' AND name='public_clues'").get().n, 1);
    assert.equal(sql.prepare('SELECT count(*) n FROM public_clues').get().n, 0,
      'historical accepted private clue must not gain a public projection');
    assert.deepEqual(sql.prepare('SELECT * FROM web_clues WHERE id=1').get(), before);

    // New direct public message kind is accepted by the upgraded schema.
    sql.prepare(`INSERT INTO public_clues(
        source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,source,
        status,created_at,published_at
      ) VALUES(? ,NULL,NULL,NULL,'clue',?,?,NULL,NULL,'accepted',?,?)`).run(
      'message:syn-upgrade', '迁移后直出留言', '合成昵称',
      '2026-12-19T00:00:00.000Z', '2026-12-19T00:00:00.000Z',
    );
    assert.equal(sql.prepare("SELECT status FROM public_clues WHERE source_key='message:syn-upgrade'").get().status, 'accepted');

    // Opt-in pending public projection still publishes only through review sync.
    sql.prepare(`INSERT INTO web_clues(id,owner,description,status,created_at)
      VALUES(2,'bob','待审私有','pending','2026-12-19T00:00:00.000Z')`).run();
    sql.prepare(`INSERT INTO public_clues(source_key,clue_id,kind,body,status,created_at)
      VALUES('clue:2',2,'clue','合成待审公开','pending','2026-12-19T00:00:00.000Z')`).run();
    sql.prepare(`UPDATE web_clues SET status='accepted',review_reason='ok',reviewed_by='reviewer',
      reviewed_at='2026-12-19T00:01:00.000Z' WHERE id=2`).run();
    assert.equal(sql.prepare("SELECT status FROM public_clues WHERE source_key='clue:2'").get().status, 'accepted');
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
    sql.exec(migration009);
    sql.exec(migration010);
    const db = binding(sql);
    assert.deepEqual(await session(db, 'a'), { authenticated: true, role: 'user' });
    assert.deepEqual(await session(db, 'r'), { authenticated: true, role: 'reviewer' });
    assert.deepEqual(await session(db, 'd'), { authenticated: false, role: null });
    assert.deepEqual(await session(db, 'e'), { authenticated: false, role: null });

    // New guest submission convention: requires username/email and writes only
    // the isolated pending queue; legacy formal columns/tables stay untouched.
    const data = { year: 1950, level: 'county', province: '110000', featureId: 'a1',
      field: 'name', newValue: '新名称', reason: '依据', source: '来源',
      username: '普通访客', email: 'guest@example.com' };
    const created = await proposal(db, '/api/proposals', { body: data });
    assert.equal(created.status, 201, JSON.stringify(created.body));
    assert.equal(typeof created.body.proposal.id, 'string');
    assert.equal(created.body.proposal.status, 'pending');
    assert.equal(sql.prepare('SELECT count(*) AS n FROM web_proposals').get().n, 0);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM web_proposal_baselines').get().n, 0);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM web_review_events').get().n, 0);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM contribution_items').get().n, 1);
    const guestId = created.body.proposal.id;

    // Legacy numeric review entries keep their authorization and audit flow.
    const legacyId = sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at)
      VALUES('alice',1950,'county','110000','a1','原名称','note','旧备注','新备注','依据','来源','pending','legacy-note','2020-01-01') RETURNING id`).get().id;
    assert.equal((await proposal(db, '/api/reviews', { who: 'a', body: { id: legacyId, decision: 'accept', reason: '' } })).status, 403);
    assert.equal((await proposal(db, '/api/reviews', { who: 'a', body: { id: guestId, decision: 'accept', reason: '' } })).status, 403);
    const reviewed = await proposal(db, '/api/reviews', { who: 'r', body: { id: legacyId, decision: 'accept', reason: '' } });
    assert.equal(reviewed.status, 200, JSON.stringify(reviewed.body));
    assert.equal(reviewed.body.proposal.status, 'accepted');
    assert.equal((await proposal(db, '/api/reviews', { who: 'r', body: { id: guestId, decision: 'accept', reason: '' } })).status, 400);
    assert.equal(sql.prepare('SELECT status FROM contribution_items WHERE id=?').get(guestId).status, 'pending');
    const before = objects(sql);
    const proposalBefore = sql.prepare('SELECT * FROM web_proposals WHERE id=?').get(legacyId);
    const eventBefore = sql.prepare('SELECT * FROM web_review_events WHERE proposal_id=?').all(legacyId);
    sql.exec(schema);
    sql.exec(schema);
    sql.exec(migration009);
    sql.exec(migration010);
    assert.deepEqual(objects(sql), before);
    for (const item of editorSchema) assert.deepEqual(before.find(x => x.type === item.type && x.name === item.name), item);
    assert.deepEqual(sql.prepare('SELECT * FROM web_proposals WHERE id=?').get(legacyId), proposalBefore);
    assert.deepEqual(sql.prepare('SELECT * FROM web_review_events WHERE proposal_id=?').all(legacyId), eventBefore);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM web_proposals').get().n, 1);
    assert.equal(sql.prepare('SELECT status FROM contribution_items WHERE id=?').get(guestId).status, 'pending');
    assert.equal(sql.prepare('SELECT editor_note FROM proposals WHERE id=7').get().editor_note, 'preserve');
    assert.equal(sql.prepare("SELECT count(*) AS n FROM users WHERE editor_note='keep-user'").get().n, 4);
    assert.equal(sql.prepare("SELECT count(*) AS n FROM sessions WHERE editor_note='keep-session'").get().n, 4);
    assert.deepEqual(await session(db, 'r'), { authenticated: true, role: 'reviewer' });
    assert.equal((await proposal(db, '/api/reviews?status=accepted')).body.proposals.length, 1);
    assert.throws(() => sql.prepare('DELETE FROM web_review_events WHERE proposal_id=?').run(legacyId));
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally { sql.close(); }
});

test('topology events enforce independent review, versions and immutable audit after reapplication', () => {
  const sql = new DatabaseSync(':memory:');
  try {
    sql.exec(schema);
    const feature = tag => ({ type: 'Feature', properties: { featureId: 'a', tag } });
    const change = JSON.stringify([{ id: 'a', version: 0, before: null, after: feature('first') }]);
    sql.prepare(`INSERT INTO topology_proposals(owner,year,level,province,reason,source,changes,neighbors,old_neighbors,created_at)
      VALUES(?,?,?,?,?,?,?,?,?,?)`).run('alice', 1950, 'county', '110000', 'reason', 'source', change, '{"a":["b"]}', '{"a":[]}', '2020');
    const event = sql.prepare('INSERT INTO topology_review_events(proposal_id,actor,action,expected_version,reason,created_at) VALUES(?,?,?,?,?,?)');
    assert.throws(() => event.run(1, 'alice', 'accept', 0, '', '2020'), /review conflict/);
    sql.exec(schema);
    event.run(1, 'reviewer', 'accept', 0, '', '2020');
    assert.equal(sql.prepare('SELECT status FROM topology_proposals WHERE id=1').get().status, 'accepted');
    assert.equal(sql.prepare('SELECT version FROM topology_features WHERE feature_id=?').get('a').version, 1);
    assert.deepEqual(JSON.parse(sql.prepare('SELECT feature FROM topology_features WHERE feature_id=?').get('a').feature), feature('first'));
    assert.equal(sql.prepare('SELECT neighbor_id FROM topology_neighbors WHERE feature_id=?').get('a').neighbor_id, 'b');
    assert.throws(() => event.run(1, 'reviewer', 'accept', 0, '', '2020'), /review conflict/);
    assert.throws(() => event.run(1, 'reviewer2', 'accept', 0, '', '2020'), /review conflict/);
    assert.throws(() => event.run(1, 'reviewer', 'revert', 0, '', '2020'), /review conflict/);
    assert.throws(() => sql.prepare('UPDATE topology_review_events SET reason=? WHERE id=1').run('changed'), /immutable event/);
    assert.throws(() => sql.exec('DELETE FROM topology_review_events'), /immutable event/);
    assert.throws(() => sql.prepare('UPDATE topology_proposals SET changes=? WHERE id=1').run('[]'), /immutable content/);
    assert.throws(() => sql.prepare('UPDATE topology_proposals SET owner=? WHERE id=1').run('bob'), /immutable content/);
    sql.exec(schema);
    event.run(1, 'reviewer', 'revert', 1, '', '2020');
    assert.equal(sql.prepare('SELECT status FROM topology_proposals WHERE id=1').get().status, 'pending');
    assert.equal(sql.prepare('SELECT version FROM topology_proposals WHERE id=1').get().version, 2);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM topology_features').get().n, 0);
    assert.equal(sql.prepare('SELECT count(*) AS n FROM topology_neighbors').get().n, 0);
    assert.throws(() => event.run(1, 'reviewer', 'revert', 2, '', '2020'), /review conflict/);
    event.run(1, 'reviewer2', 'accept', 2, '', '2020');
    assert.equal(sql.prepare('SELECT status FROM topology_proposals WHERE id=1').get().status, 'accepted');
    assert.equal(sql.prepare('SELECT version FROM topology_proposals WHERE id=1').get().version, 3);
    assert.equal(sql.prepare('SELECT version FROM topology_features WHERE feature_id=?').get('a').version, 1);
    assert.deepEqual(JSON.parse(sql.prepare('SELECT feature FROM topology_features WHERE feature_id=?').get('a').feature), feature('first'));
    assert.equal(sql.prepare('SELECT neighbor_id FROM topology_neighbors WHERE feature_id=?').get('a').neighbor_id, 'b');
    assert.deepEqual(sql.prepare('SELECT action,expected_version FROM topology_review_events ORDER BY id').all().map(r => ({ ...r })),
      [{ action: 'accept', expected_version: 0 }, { action: 'revert', expected_version: 1 }, { action: 'accept', expected_version: 2 }]);
    assert.throws(() => sql.exec('DELETE FROM topology_review_events'), /immutable event/);
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally { sql.close(); }
});

test('topology accept/revert/reaccept restores base rows, previous versions and neighbors', () => {
  const sql = new DatabaseSync(':memory:');
  try {
    sql.exec(schema);
    const feature = (id, tag) => ({ type: 'Feature', properties: { featureId: id, tag } });
    const addProposal = (owner, changes, neighbors = {}, old = {}) => Number(sql.prepare(
      `INSERT INTO topology_proposals(owner,year,level,province,reason,source,changes,neighbors,old_neighbors,created_at)
       VALUES(?,?,?,?,?,?,?,?,?,?)`).run(owner, 1950, 'county', '110000', 'reason', 'source',
       JSON.stringify(changes), JSON.stringify(neighbors), JSON.stringify(old), '2020').lastInsertRowid);
    const review = (id, actor, action, expected) => sql.prepare(
      'INSERT INTO topology_review_events(proposal_id,actor,action,expected_version,reason,created_at) VALUES(?,?,?,?,?,?)'
    ).run(id, actor, action, expected, '', '2020');
    const featureRow = id => sql.prepare('SELECT feature,version FROM topology_features WHERE feature_id=?').get(id) ?? null;
    const neighborRows = () => sql.prepare('SELECT feature_id,neighbor_id FROM topology_neighbors ORDER BY feature_id,neighbor_id').all().map(r => ({ ...r }));

    // Seed a feature already at version 2 and a feature that only exists in the base (version 0).
    sql.prepare('INSERT INTO topology_features(year,level,province,feature_id,feature,version) VALUES(1950,\'county\',\'110000\',?,?,2)')
      .run('c', JSON.stringify(feature('c', 'old')));
    sql.prepare('INSERT INTO topology_neighbors(year,level,province,feature_id,neighbor_id) VALUES(1950,\'county\',\'110000\',?,?)').run('c', 'x');
    sql.prepare('INSERT INTO topology_neighbors(year,level,province,feature_id,neighbor_id) VALUES(1950,\'county\',\'110000\',?,?)').run('d', 'x');

    const mixed = addProposal('alice', [
      { id: 'c', version: 2, before: feature('c', 'old'), after: feature('c', 'new') },
      { id: 'd', version: 0, before: feature('d', 'base'), after: feature('d', 'replaced') },
    ], { c: ['d'], d: ['c'] }, { c: ['x'], d: ['x'] });

    assert.throws(() => review(mixed, 'alice', 'accept', 0), /review conflict/);
    review(mixed, 'reviewer', 'accept', 0);
    assert.equal(featureRow('c').version, 3);
    assert.deepEqual(JSON.parse(featureRow('c').feature), feature('c', 'new'));
    assert.equal(featureRow('d').version, 1);
    assert.deepEqual(JSON.parse(featureRow('d').feature), feature('d', 'replaced'));
    assert.deepEqual(neighborRows(), [{ feature_id: 'c', neighbor_id: 'd' }, { feature_id: 'd', neighbor_id: 'c' }]);

    // A stale proposal based on the pre-accept version conflicts during accept without leaving an event.
    const stale = addProposal('bob', [
      { id: 'c', version: 2, before: feature('c', 'old'), after: feature('c', 'stale') },
    ], { c: ['d'] }, { c: ['d'] });
    assert.throws(() => review(stale, 'reviewer', 'accept', 0), /version conflict/);
    assert.equal(sql.prepare('SELECT status,version FROM topology_proposals WHERE id=?').get(stale).status, 'pending');
    assert.equal(sql.prepare('SELECT count(*) AS n FROM topology_review_events WHERE proposal_id=?').get(stale).n, 0);

    // Revert: c returns to before/version 2, d returns to the base by deleting its row, neighbors restored.
    review(mixed, 'reviewer', 'revert', 1);
    assert.equal(sql.prepare('SELECT status,version FROM topology_proposals WHERE id=?').get(mixed).status, 'pending');
    assert.equal(sql.prepare('SELECT version FROM topology_proposals WHERE id=?').get(mixed).version, 2);
    assert.equal(featureRow('c').version, 2);
    assert.deepEqual(JSON.parse(featureRow('c').feature), feature('c', 'old'));
    assert.equal(featureRow('d'), null);
    assert.deepEqual(neighborRows(), [{ feature_id: 'c', neighbor_id: 'x' }, { feature_id: 'd', neighbor_id: 'x' }]);
    assert.throws(() => review(mixed, 'reviewer', 'revert', 2), /review conflict/);

    // Reaccept succeeds because f.version matches c.version again (absent row counts as 0).
    review(mixed, 'reviewer2', 'accept', 2);
    assert.equal(sql.prepare('SELECT status,version FROM topology_proposals WHERE id=?').get(mixed).status, 'accepted');
    assert.equal(sql.prepare('SELECT version FROM topology_proposals WHERE id=?').get(mixed).version, 3);
    assert.equal(featureRow('c').version, 3);
    assert.deepEqual(JSON.parse(featureRow('c').feature), feature('c', 'new'));
    assert.equal(featureRow('d').version, 1);
    assert.deepEqual(JSON.parse(featureRow('d').feature), feature('d', 'replaced'));
    assert.deepEqual(neighborRows(), [{ feature_id: 'c', neighbor_id: 'd' }, { feature_id: 'd', neighbor_id: 'c' }]);

    // A newer accepted proposal stacks on top; reverting the older one conflicts until the stack unwinds.
    const newer = addProposal('bob', [
      { id: 'c', version: 3, before: feature('c', 'new'), after: feature('c', 'newer') },
    ], { c: ['d'] }, { c: ['d'] });
    review(newer, 'reviewer', 'accept', 0);
    assert.equal(featureRow('c').version, 4);
    assert.throws(() => review(mixed, 'reviewer', 'revert', 3), /version conflict/);
    assert.equal(featureRow('c').version, 4);
    review(newer, 'reviewer', 'revert', 1);
    assert.equal(featureRow('c').version, 3);
    assert.deepEqual(JSON.parse(featureRow('c').feature), feature('c', 'new'));
    review(mixed, 'reviewer', 'revert', 3);
    assert.equal(featureRow('c').version, 2);
    assert.deepEqual(JSON.parse(featureRow('c').feature), feature('c', 'old'));
    assert.equal(featureRow('d'), null);
    review(mixed, 'reviewer2', 'accept', 4);
    assert.equal(featureRow('c').version, 3);
    assert.equal(featureRow('d').version, 1);

    // Reject -> revert changes status only; the pending proposal can later be accepted.
    const rejectable = addProposal('alice', [
      { id: 'd', version: 1, before: feature('d', 'replaced'), after: feature('d', 'second') },
    ], { d: ['c'] }, { d: ['c'] });
    assert.equal(sql.prepare('SELECT count(*) AS n FROM topology_features WHERE feature_id=?').get('d').n, 1);
    assert.throws(() => review(rejectable, 'alice', 'reject', 0), /review conflict/);
    review(rejectable, 'reviewer', 'reject', 0);
    assert.equal(sql.prepare('SELECT status,version FROM topology_proposals WHERE id=?').get(rejectable).status, 'rejected');
    review(rejectable, 'reviewer', 'revert', 1);
    assert.equal(sql.prepare('SELECT status,version FROM topology_proposals WHERE id=?').get(rejectable).status, 'pending');
    assert.equal(sql.prepare('SELECT version FROM topology_proposals WHERE id=?').get(rejectable).version, 2);
    assert.deepEqual(JSON.parse(featureRow('d').feature), feature('d', 'replaced'));
    review(rejectable, 'reviewer2', 'accept', 2);
    assert.equal(featureRow('d').version, 2);
    assert.deepEqual(JSON.parse(featureRow('d').feature), feature('d', 'second'));

    assert.throws(() => sql.exec('DELETE FROM topology_review_events'), /immutable event/);
    assert.throws(() => sql.prepare('UPDATE topology_proposals SET neighbors=? WHERE id=?').run('{}', mixed), /immutable content/);
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally { sql.close(); }
});
