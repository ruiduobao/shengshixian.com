// Persistent normal-repo admin/owner regression tests (synthetic, in-memory only).
// Relative imports match a normal checkout; no production data, secrets, network,
// or mock replacement of the implementation. Fake R2 is an in-memory bucket stub
// used only as the existing DATA binding while running the real worker + verifier.
import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import worker from './worker.mjs';
import * as updatesMod from './native-feature-updates.mjs';

const ORIGIN = 'https://example.test';
const FAR = '2099-01-01T00:00:00.000Z';
const SEARCH_KEY = ['packages', '1950', 'search.json'].join('/');
const sha = (value) => createHash('sha256').update(value).digest('hex');
const bytesOf = (text) => Buffer.byteLength(text, 'utf8');
const canonicalStable = (value) => {
  if (Array.isArray(value)) return `[${value.map(canonicalStable).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    const keys = Object.keys(value).filter((k) => value[k] !== undefined).sort();
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalStable(value[k])}`).join(',')}}`;
  }
  return JSON.stringify(value === undefined ? null : value);
};
const readSql = (rel) => readFileSync(new URL(`./${rel}`, import.meta.url), 'utf8').replace(/\r\n/g, '\n');
const accountsSql = readSql('accounts.sql');
const schemaSql = readSql('schema.sql');
const migrationSql = readSql('migrations/006_upgrade_admin_publish_jobs.sql');

const OWNER_GH = '910000001';
const OTHER_GH = '910000002';
const OWNER_TOKEN = 'a'.repeat(43);
const OTHER_TOKEN = 'b'.repeat(43);
const OWNER_PASSWORD = ['synthetic', 'owner', 'pass', '2026'].join('-');
const OWNER_ACCOUNT_ID = `github:${sha('github\x00' + OWNER_GH)}`;
const OTHER_ACCOUNT_ID = `github:${sha('github\x00' + OTHER_GH)}`;
const ownerSource = readFileSync(new URL('./owner-admin.mjs', import.meta.url), 'utf8');
const SECRET_FIELD = /const OWNER_SECRET_FIELD = '([^']+)'/.exec(ownerSource)?.[1];
assert.ok(SECRET_FIELD, 'owner secret field name extracted from owner-admin.mjs');

function makeDb(sql) {
  const state = { batches: [] };
  const stmt = (q, params) => ({
    __query: q, __params: params,
    async first() { return sql.prepare(q).get(...params) ?? null; },
    async all() { return { results: sql.prepare(q).all(...params) }; },
    async run() { const info = sql.prepare(q).run(...params); return { success: true, results: [], meta: { changes: Number(info.changes) } }; },
  });
  return {
    state,
    prepare(q) {
      const bind = (...params) => stmt(q, params);
      return { bind, first: () => stmt(q, []).first(), all: () => stmt(q, []).all(), run: () => stmt(q, []).run() };
    },
    async batch(statements) {
      const qs = [];
      sql.exec('BEGIN');
      try {
        const out = [];
        for (const s of statements) {
          const q = s.__query; const params = s.__params || [];
          qs.push(q);
          if (/\bRETURNING\b/i.test(q)) {
            const rows = sql.prepare(q).all(...params);
            out.push({ results: rows, success: true, meta: { changes: rows.length } });
          } else {
            const info = sql.prepare(q).run(...params);
            out.push({ results: [], success: true, meta: { changes: Number(info.changes) } });
          }
        }
        sql.exec('COMMIT');
        state.batches.push(qs);
        return out;
      } catch (error) {
        try { sql.exec('ROLLBACK'); } catch { /* ignore */ }
        throw error;
      }
    },
  };
}

function freshDb() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(accountsSql); sql.exec(schemaSql); sql.exec(migrationSql); sql.exec(migrationSql);
  return { sql, db: makeDb(sql) };
}

function seedAccounts(sql) {
  const now = new Date().toISOString();
  const user = (id, name) => sql.prepare(
    'INSERT OR IGNORE INTO account_users(id,name,created_at,updated_at,disabled) VALUES(?,?,?,?,0)',
  ).run(id, name, now, now);
  const session = (token, id) => sql.prepare(
    'INSERT INTO account_sessions(hash,user_id,created_at,expires_at,revoked_at) VALUES(?,?,?,?,NULL)',
  ).run(sha(token), id, now, FAR);
  user(OWNER_ACCOUNT_ID, 'synthetic-owner');
  sql.prepare('INSERT INTO account_identities(provider,subject,user_id,created_at) VALUES(?,?,?,?)')
    .run('github', OWNER_GH, OWNER_ACCOUNT_ID, now);
  session(OWNER_TOKEN, OWNER_ACCOUNT_ID);
  user(OTHER_ACCOUNT_ID, 'synthetic-other');
  sql.prepare('INSERT INTO account_identities(provider,subject,user_id,created_at) VALUES(?,?,?,?)')
    .run('github', OTHER_GH, OTHER_ACCOUNT_ID, now);
  session(OTHER_TOKEN, OTHER_ACCOUNT_ID);
}

class FakeR2 {
  constructor() { this.entries = new Map(); }
  put(key, value) { this.entries.set(key, Buffer.from(typeof value === 'string' ? value : JSON.stringify(value), 'utf8')); }
  putAll(obj) { for (const [k, v] of Object.entries(obj)) this.put(k, v); }
  async get(key) {
    const bytes = this.entries.get(key);
    if (bytes === undefined) return null;
    return {
      size: bytes.length,
      async arrayBuffer() { return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength); },
      async text() { return bytes.toString('utf8'); },
    };
  }
}

function feature(id = 'a1', code = '110101', name = '原名称', ring = [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]) {
  return {
    type: 'Feature',
    properties: {
      featureId: id, code, name, level: 'county', provinceCode: '110000',
      provinceName: '合成省', year: 1950, kind: 'normal',
    },
    geometry: { type: 'Polygon', coordinates: [structuredClone(ring)] },
  };
}

function fallbackRows(name) {
  return [
    { featureId: 'a1', code: '110101', name, level: 'county', provinceCode: '110000', provinceName: '合成省', year: 1950, kind: 'normal' },
    { featureId: 'a2', code: '110102', name: '原二号', level: 'county', provinceCode: '110000', provinceName: '合成省', year: 1950, kind: 'normal' },
  ];
}

function buildBaseRoot() {
  const a1 = feature('a1', '110101', '原名称');
  const a2 = feature('a2', '110102', '原二号');
  const shardText = JSON.stringify({ type: 'FeatureCollection', features: [a1, a2] });
  const shardKey = 'native-features/shards/1950/county/110000.json';
  const yearIndex = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false, year: 1950,
    levels: { county: { 110000: { key: shardKey, bytes: bytesOf(shardText), sha256: sha(shardText), features: 2 } } },
  };
  const yearIndexText = JSON.stringify(yearIndex);
  const yearIndexKey = ['native', 'features'].join('-') + '/index/1950.json';
  const scope = 'five-prefecture-layer-overlay';
  const overlay = { kind: scope, notNationwide: true, years: [1950], levels: ['province', 'prefecture', 'county'] };
  const coverage = { mode: scope, complete: false, fullCoverage: false, notNationwide: true, years: [1950], levels: ['province', 'prefecture', 'county'], provinces: ['110000'] };
  const root = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    version: 'fixture-root', scope, fullCoverage: false, overlay, coverage,
    years: { '1950': { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) } },
  };
  const rootText = JSON.stringify(root);
  const rootKey = 'native-features/index.json';
  const manifest = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    version: 'fixture-root', scope, fullCoverage: false, overlay, coverage,
    entryIndex: { key: rootKey, bytes: bytesOf(rootText), sha256: sha(rootText) },
    baselineDependency: { stateSha256: 'a'.repeat(64), journalSha256: 'b'.repeat(64) },
  };
  const manifestText = JSON.stringify(manifest);
  const rootSha = sha(rootText); const manifestSha = sha(manifestText);
  return {
    a1, a2,
    entries: {
      [rootKey]: rootText, '.native-features-manifest.json': manifestText,
      [yearIndexKey]: yearIndexText, [shardKey]: shardText,
    },
    rootSha, manifestSha,
    versionId: sha(`manifest:${manifestSha}:root:${rootSha}`),
  };
}

async function addVersion(data, baseMeta, {
  targets, parentVersion = null, generation = 1, publication = null,
} = {}) {
  const nextById = new Map();
  const patchItems = [];
  const objects = {};
  for (const target of targets) {
    const next = structuredClone(target.after);
    nextById.set(target.featureId, next);
    const bbox = target.bbox;
    const baseSha = await updatesMod.featureSha256(target.before);
    const nextSha = await updatesMod.featureSha256(next);
    const patch = {
      schema: 'ctamap-native-feature-patch-v1', sourceTable: 'T1950_county', year: 1950, level: 'county',
      featureId: target.featureId, sourceFid: { base: target.fid, next: target.fid }, baseFeatureSha256: baseSha,
      from: { provinceCode: '110000', bbox, featureSha256: baseSha },
      to: { provinceCode: '110000', bbox, featureSha256: nextSha, feature: next },
    };
    const patchText = JSON.stringify(patch);
    const patchSha = sha(patchText);
    const patchKey = `native-features/patches/1950/county/${patchSha}.json`;
    objects[patchKey] = patchText;
    patchItems.push({
      patchId: patchSha, key: patchKey, bytes: bytesOf(patchText), sha256: patchSha,
      featureId: target.featureId, sourceTable: 'T1950_county', sourceFid: { base: target.fid, next: target.fid },
      fromProvince: '110000', toProvince: '110000', oldBBox: bbox, newBBox: bbox, op: 'update',
      baseFeatureSha256: baseSha, review: { fixture: true },
    });
  }
  const manifest = {
    schema: 'ctamap-native-feature-update-manifest-v1', year: 1950, level: 'county',
    base: { baseVersion: baseMeta.versionId, rootIndexSha256: baseMeta.rootSha, manifestSha256: baseMeta.manifestSha },
    patches: patchItems,
  };
  const manifestText = JSON.stringify(manifest);
  const manifestSha = sha(manifestText);
  const manifestKey = ['native-features', 'updates', 'manifests', '1950', 'county'].join('/') + '/' + manifestSha + '.json';
  objects[manifestKey] = manifestText;
  const version = {
    schema: 'ctamap-native-feature-updates-v1', baseVersion: baseMeta.versionId, parentVersion,
    scopes: { '1950/county': { key: manifestKey, bytes: bytesOf(manifestText), sha256: manifestSha } },
  };
  if (publication) {
    const items = patchItems.map((item) => ({ featureId: item.featureId, patchId: item.patchId, sha256: item.sha256 }))
      .sort((a, b) => (a.featureId < b.featureId ? -1 : a.featureId > b.featureId ? 1 : a.patchId < b.patchId ? -1 : a.patchId > b.patchId ? 1 : a.sha256 < b.sha256 ? -1 : a.sha256 > b.sha256 ? 1 : 0));
    version.publication = {
      schema: 'ctamap.native-publication-binding.v1',
      job_id: publication.job_id, job_version: publication.job_version,
      export_digest_sha256: publication.export_digest_sha256,
      base_root_version: publication.base_root_version,
      base_active_version: publication.base_active_version,
      parent_version: parentVersion,
      scope_key: '1950/county',
      manifest_sha256: manifestSha,
      patch_collection_sha256: sha(canonicalStable(items)),
    };
  }
  const versionText = JSON.stringify(version);
  const versionSha = sha(versionText);
  const versionKey = `native-features/updates/versions/${versionSha}.json`;
  objects[versionKey] = versionText;
  data.putAll(objects);
  const currentText = JSON.stringify({
    schema: 'ctamap-native-feature-updates-v1', generation, version: versionSha,
    baseVersion: baseMeta.versionId, parentVersion,
    scopes: version.scopes, activatedVersions: [baseMeta.versionId, versionSha],
  });
  data.put('native-features/updates/current.json', currentText);
  const rows = fallbackRows(nextById.get('a1')?.properties.name ?? '原名称');
  if (nextById.has('a2')) rows[1].name = nextById.get('a2').properties.name;
  data.put(SEARCH_KEY, JSON.stringify({ results: rows }));
  return { versionSha, versionKey, versionDoc: version, manifestSha };
}

function makeEnv(db, data, extra = {}) {
  return {
    AUTH_ORIGIN: ORIGIN, PUBLIC_ORIGIN: ORIGIN,
    OWNER_ADMIN_GITHUB_ID: OWNER_GH, OWNER_ADMIN_PASSWORD: OWNER_PASSWORD,
    DB: db, DATA: data, ADMIN_PUBLISH_QUEUE_ENABLED: 'true',
    ASSETS: { async fetch() {
      return new Response('<!doctype html><html><body><div id="app"></div><script type="module" src="/assets/main.js"></script></body></html>',
        { status: 200, headers: { 'Content-Type': 'text/html' } });
    } },
    ...extra,
  };
}

function req(path, { method = 'GET', token, ownerCookie, body, headers = {}, origin = ORIGIN } = {}) {
  const h = new Headers(headers);
  const cookies = [];
  if (token) cookies.push('ctamap_auth=' + token);
  if (ownerCookie) cookies.push(`ctamap_owner_admin=${ownerCookie}`);
  if (cookies.length) h.set('Cookie', cookies.join('; '));
  if (method === 'POST') {
    if (!h.has('Origin')) h.set('Origin', origin);
    if (body !== undefined && !h.has('Content-Type')) h.set('Content-Type', 'application/json');
  }
  return new Request(`${origin}${path}`, { method, headers: h, body: body === undefined ? undefined : JSON.stringify(body) });
}

async function call(env, path, opts = {}) {
  const res = await worker.fetch(req(path, opts), env, {});
  const text = await res.text();
  let data = null; try { data = JSON.parse(text); } catch { /* html */ }
  return { status: res.status, data, text, headers: res.headers };
}

async function elevate(env) {
  const res = await worker.fetch(req('/api/owner-admin/verify', {
    method: 'POST', token: OWNER_TOKEN, body: { [SECRET_FIELD]: OWNER_PASSWORD },
  }), env, {});
  assert.equal(res.status, 200);
  const raw = res.headers.get('Set-Cookie') || '';
  const match = /ctamap_owner_admin=([^;]+)/.exec(raw);
  assert.ok(match);
  return match[1];
}

test('worker owner/admin 401/403 gates, www login apex 302, and legacy notify retry route', async () => {
  const { sql, db } = freshDb();
  seedAccounts(sql);
  const env = makeEnv(db, new FakeR2());
  const cookie = await elevate(env);

  let r = await call(env, '/admin');
  assert.equal(r.status, 401);
  r = await call(env, '/admin', { token: OTHER_TOKEN });
  assert.equal(r.status, 403);
  r = await call(env, '/admin', { token: OWNER_TOKEN });
  assert.equal(r.status, 200);
  assert.ok(r.text.includes('id="app"'));
  r = await call(env, '/admin', { token: OWNER_TOKEN, ownerCookie: cookie });
  assert.equal(r.status, 200);

  r = await call(env, '/api/admin/publish?status=all');
  assert.equal(r.status, 401);
  r = await call(env, '/api/admin/publish?status=all', { token: OTHER_TOKEN });
  assert.equal(r.status, 403);
  r = await call(env, '/api/admin/publish?status=all', { token: OWNER_TOKEN });
  assert.equal(r.status, 403);
  r = await call(env, '/api/admin/publish?status=all', { token: OWNER_TOKEN, ownerCookie: cookie });
  assert.equal(r.status, 200);
  assert.equal(r.data.owner, true);

  r = await call(env, '/api/owner-admin/session', { token: OWNER_TOKEN, ownerCookie: cookie });
  assert.equal(r.status, 200);
  assert.equal(r.data.elevated, true);

  r = await call(env, '/api/clues/owner-notifications/retry', { method: 'POST', token: OTHER_TOKEN, body: {} });
  assert.equal(r.status, 403);
  r = await call(env, '/api/clues/owner-notifications/retry', { method: 'POST', token: OWNER_TOKEN, body: {} });
  assert.equal(r.status, 403);
  r = await call(env, '/api/clues/owner-notifications/retry', { method: 'POST', token: OWNER_TOKEN, ownerCookie: cookie, body: {} });
  assert.equal(r.status, 200);
  assert.ok(Object.hasOwn(r.data || {}, 'retry'));

  // Current production www login bounce stays 302 to apex while existing public routes remain.
  const apex = 'https://shengshixian.com';
  const www = 'https://www.shengshixian.com';
  const prodEnv = makeEnv(db, new FakeR2(), { AUTH_ORIGIN: apex, PUBLIC_ORIGIN: www });
  r = await call(prodEnv, '/login/?returnTo=%2Fclues%2F', { origin: www });
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('Location'), `${apex}/login/?returnTo=%2Fclues%2F`);
  r = await call(prodEnv, '/login/?returnTo=%2Fclues%2F', { origin: apex });
  assert.equal(r.status, 200);
  sql.close();
});

function insertWebProposal(sql, { newValue = '凭证批属性' } = {}) {
  const info = sql.prepare(`INSERT INTO web_proposals(
    owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,version,dedupe_key,created_at
  ) VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',0,?,?)`).run(
    'other-user', 1950, 'county', '110000', 'a1', '原名称', 'name', '原名称', newValue,
    '合成审核依据', '合成审核来源', `synthetic-${Math.random().toString(36).slice(2, 12)}`, '2026-12-20T00:00:00.000Z',
  );
  const id = Number(info.lastInsertRowid);
  const base = buildBaseRoot();
  sql.prepare(`INSERT INTO web_proposal_baselines(
    proposal_id,base_ref,base_identity_ref,base_source,base_precision,base_root_version,base_active_version,
    base_geo_version,base_attr_version,created_at
  ) VALUES(?,?,?,'native','native',?,?,0,0,'2026-12-20T00:00:00.000Z')`).run(
    id, sha(canonicalStable(base.a1)), 'b'.repeat(64), base.versionId, base.versionId,
  );
  return { id, base };
}

test('single target publish: reissue revoke, fixed command export, real readback proof, duplicate/CAS guard', async () => {
  const { sql, db } = freshDb();
  seedAccounts(sql);
  const data = new FakeR2();
  const { id: proposalId, base } = insertWebProposal(sql);
  data.putAll(base.entries);
  data.put(SEARCH_KEY, JSON.stringify({ results: fallbackRows('原名称') }));
  const env = makeEnv(db, data);
  const cookie = await elevate(env);

  let r = await call(env, '/api/admin/publish/decision', {
    method: 'POST', token: OWNER_TOKEN, ownerCookie: cookie, body: { id: proposalId, version: 0, decision: 'approve' },
  });
  assert.equal(r.status, 200, r.text);

  r = await call(env, '/api/admin/publish/credential', {
    method: 'POST', token: OWNER_TOKEN, ownerCookie: cookie, body: { id: proposalId, version: 1 },
  });
  assert.equal(r.status, 200, r.text);
  const firstToken = r.data.credential.token;
  r = await call(env, '/api/admin/publish/credential', {
    method: 'POST', token: OWNER_TOKEN, ownerCookie: cookie, body: { id: proposalId, version: 1 },
  });
  assert.equal(r.status, 200, r.text);
  const token = r.data.credential.token;
  assert.notEqual(token, firstToken);

  r = await call(env, `/api/admin/publish/export?id=${proposalId}&version=1`, { headers: { Authorization: `Bearer ${firstToken}` } });
  assert.equal(r.status, 401);
  assert.equal(r.data.code, 'credential_revoked');

  r = await call(env, `/api/admin/publish/export?id=${proposalId}&version=1`, { headers: { Authorization: `Bearer ${token}` } });
  assert.equal(r.status, 200, r.text);
  const exported = r.data;
  assert.equal(exported.provenance.auth, 'job-version-credential');
  assert.ok(exported.job.local_command_text.includes('--credential-stdin'));
  assert.ok(!exported.job.local_command_text.includes('--task'));
  assert.ok(!exported.job.local_command_text.includes(token));
  assert.equal(Object.hasOwn(exported, 'signed_task'), false);

  const next = structuredClone(base.a1);
  next.properties.name = '凭证批属性';
  const upd = await addVersion(data, base, {
    targets: [{ featureId: 'a1', fid: 1, before: base.a1, after: next, bbox: [0, 0, 1, 1] }],
    publication: {
      job_id: exported.job.job_id, job_version: exported.job.version,
      export_digest_sha256: exported.export_digest_sha256,
      base_root_version: exported.base.root_version, base_active_version: exported.base.active_version,
    },
  });

  r = await call(env, '/api/admin/publish/readback', {
    method: 'POST', headers: { Authorization: `Bearer ${token}` },
    body: { id: proposalId, version: 1, status: 'published' },
  });
  assert.equal(r.status, 200, r.text);
  assert.equal(r.data.item.status, 'published');
  const proof = r.data.item.verification;
  assert.equal(proof.ok, true);
  assert.equal(proof.generation, 1);
  assert.equal(proof.activeVersion, upd.versionSha);
  assert.equal(proof.publicationBinding.job_id, exported.job.job_id);
  assert.equal(proof.publicationBinding.export_digest_sha256, exported.export_digest_sha256);
  assert.deepEqual(proof.features.map((f) => f.feature_id), ['a1']);
  assert.equal(proof.features[0].fields.name, '凭证批属性');
  assert.deepEqual(Object.keys(proof.features[0].fields).sort(), ['code', 'featureId', 'kind', 'level', 'name', 'provinceCode', 'provinceName', 'year']);
  assert.equal(sql.prepare('SELECT COUNT(*) n FROM admin_publish_publications').get().n, 1);
  const jobRow = sql.prepare('SELECT status,version FROM admin_publish_jobs WHERE proposal_id=?').get(proposalId);
  assert.equal(jobRow.status, 'published');
  assert.equal(jobRow.version, 2);
  assert.ok(db.state.batches.some((qs) =>
    qs.some((q) => /UPDATE admin_publish_jobs/i.test(q))
    && qs.some((q) => /INSERT INTO admin_publish_job_events/i.test(q))
    && qs.some((q) => /INSERT INTO admin_publish_publications/i.test(q))));

  // Replay/duplicate guard.
  r = await call(env, '/api/admin/publish/readback', {
    method: 'POST', headers: { Authorization: `Bearer ${token}` },
    body: { id: proposalId, version: 1, status: 'published' },
  });
  assert.equal(r.status, 409);
  assert.equal(sql.prepare('SELECT COUNT(*) n FROM admin_publish_publications').get().n, 1);
  assert.throws(() => sql.prepare(`INSERT INTO admin_publish_publications(
    job_id,proposal_id,proposal_kind,job_version,export_digest_sha256,
    expected_base_root_version,expected_base_active_version,root_version,active_version,generation,
    search_row_hash,feature_hash,geometry_sha256,update_manifest_sha256,parent_version,scope_key,
    patch_collection_sha256,version_publication_json,fields_json,search_json,readback_sha256,created_at
  ) VALUES('other-job',999,'web_proposal',1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`).run(
    '1'.repeat(64), '2'.repeat(64), '3'.repeat(64), proof.rootVersion, proof.activeVersion, proof.generation,
    '4'.repeat(64), '5'.repeat(64), '6'.repeat(64), '8'.repeat(64), null, '1950/county',
    '9'.repeat(64), '{}', '[]', '[]', '7'.repeat(64), '2026-12-20T00:00:00.000Z',
  ), /unique|constraint/i);
  sql.close();
});

function insertTopoProposal(sql, { changes, neighbors, oldNeighbors }) {
  sql.prepare('INSERT OR REPLACE INTO topology_base_locks(year,level,province,base_hash) VALUES(?,?,?,?)')
    .run(1950, 'county', '110000', '9'.repeat(64));
  const info = sql.prepare(`INSERT INTO topology_proposals(owner,year,level,province,reason,source,changes,neighbors,old_neighbors,created_at)
    VALUES(?,?,?,?,?,?,?,?,?,'2026-12-20T00:00:00.000Z')`).run(
    'other-user', 1950, 'county', '110000', '拓扑审核依据', '拓扑审核来源',
    JSON.stringify(changes), JSON.stringify(neighbors), JSON.stringify(oldNeighbors),
  );
  return Number(info.lastInsertRowid);
}

test('multi-target adjacent batch: whole-batch scope rejection, two-target proof, publication fields/search', async () => {
  const { sql, db } = freshDb();
  seedAccounts(sql);
  const data = new FakeR2();
  const base = buildBaseRoot();
  data.putAll(base.entries);
  data.put(SEARCH_KEY, JSON.stringify({ results: fallbackRows('原名称') }));
  const env = makeEnv(db, data);
  const cookie = await elevate(env);
  const nextA1 = structuredClone(base.a1);
  nextA1.properties.name = '批一';
  nextA1.geometry = feature('a1', '110101', '批一', [[0, 0], [1.1, 0], [1.1, 1], [0, 1], [0, 0]]).geometry;
  const nextA2 = structuredClone(base.a2);
  nextA2.properties.name = '批二';
  nextA2.geometry = feature('a2', '110102', '批二', [[1, 0], [2, 0], [2, 1], [1, 1], [1, 0]]).geometry;
  const changes = [
    { id: 'a1', version: 0, before: base.a1, after: nextA1 },
    { id: 'a2', version: 0, before: base.a2, after: nextA2 },
  ];
  const neighbors = { a1: ['a2'], a2: ['a1'] };
  // Missing neighbor coverage must be rejected whole-batch before any job is created.
  const badId = insertTopoProposal(sql, { changes, neighbors: { a1: ['a2'] }, oldNeighbors: neighbors });
  let r = await call(env, '/api/admin/publish/decision', {
    method: 'POST', token: OWNER_TOKEN, ownerCookie: cookie,
    body: { id: `topology:${badId}`, version: 0, decision: 'approve' },
  });
  assert.equal(r.status, 409);
  assert.equal(r.data.code, 'neighbors_invalid');
  assert.equal(sql.prepare('SELECT COUNT(*) n FROM admin_publish_jobs WHERE proposal_id=?').get(badId).n, 0);
  assert.equal(sql.prepare('SELECT status FROM topology_proposals WHERE id=?').get(badId).status, 'pending');

  const propId = insertTopoProposal(sql, { changes, neighbors, oldNeighbors: neighbors });
  r = await call(env, '/api/admin/publish/decision', {
    method: 'POST', token: OWNER_TOKEN, ownerCookie: cookie,
    body: { id: `topology:${propId}`, version: 0, decision: 'approve' },
  });
  assert.equal(r.status, 200, r.text);
  r = await call(env, '/api/admin/publish/credential', {
    method: 'POST', token: OWNER_TOKEN, ownerCookie: cookie, body: { id: `topology:${propId}`, version: 1 },
  });
  assert.equal(r.status, 200, r.text);
  const token = r.data.credential.token;
  r = await call(env, `/api/admin/publish/export?id=${encodeURIComponent(`topology:${propId}`)}&version=1`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  assert.equal(r.status, 200, r.text);
  const exported = r.data;
  assert.deepEqual(exported.feature_ids, ['a1', 'a2']);
  assert.equal(exported.targets.length, 2);
  assert.equal(exported.base.features.length, 2);
  assert.equal(exported.geometry_before.features.length, 2);

  const upd = await addVersion(data, base, {
    targets: [
      { featureId: 'a1', fid: 1, before: base.a1, after: nextA1, bbox: [0, 0, 1.1, 1] },
      { featureId: 'a2', fid: 2, before: base.a2, after: nextA2, bbox: [1, 0, 2, 1] },
    ],
    publication: {
      job_id: exported.job.job_id, job_version: exported.job.version,
      export_digest_sha256: exported.export_digest_sha256,
      base_root_version: exported.base.root_version, base_active_version: exported.base.active_version,
    },
  });
  r = await call(env, '/api/admin/publish/readback', {
    method: 'POST', headers: { Authorization: `Bearer ${token}` },
    body: { id: `topology:${propId}`, version: 1, status: 'published' },
  });
  assert.equal(r.status, 200, r.text);
  const proof = r.data.item.verification;
  assert.equal(proof.ok, true);
  assert.equal(proof.activeVersion, upd.versionSha);
  assert.deepEqual(proof.features.map((f) => f.feature_id), ['a1', 'a2']);
  const pub = sql.prepare('SELECT * FROM admin_publish_publications WHERE proposal_id=?').get(propId);
  assert.ok(pub);
  assert.equal(JSON.parse(pub.fields_json).length, 2);
  assert.equal(JSON.parse(pub.search_json).length, 2);
  assert.equal(proof.publicationBinding.job_id, exported.job.job_id);
  assert.equal(proof.publicationBinding.export_digest_sha256, exported.export_digest_sha256);
  assert.ok(proof.features.every((f) => Object.keys(f.fields).length === 8 && Object.keys(f.search_fields).length === 8));
  sql.close();
});

test('legacy version without publication remains readable', async () => {
  const base = buildBaseRoot();
  const data = new FakeR2();
  const legacyVersion = {
    schema: 'ctamap-native-feature-updates-v1', baseVersion: base.versionId, parentVersion: null, scopes: {},
  };
  const versionText = JSON.stringify(legacyVersion);
  const versionSha = sha(versionText);
  data.putAll(base.entries);
  data.put(`native-features/updates/versions/${versionSha}.json`, versionText);
  data.put('native-features/updates/current.json', JSON.stringify({
    schema: 'ctamap-native-feature-updates-v1', generation: 1, version: versionSha,
    baseVersion: base.versionId, parentVersion: null, scopes: {}, activatedVersions: [base.versionId, versionSha],
  }));
  const activation = await updatesMod.loadActivation({ bucket: data, baseVersion: base.versionId });
  assert.equal(activation.activeVersion, versionSha);
  assert.equal(activation.baseVersion, base.versionId);
  assert.equal(activation.parentVersion, null);
});

test('1999 phase baseline read stays on phase root after admin overlay additions', async () => {
  const pFeature = feature('macau-phase-820000', '820000', '澳门地区', [[113.5, 22.1], [113.6, 22.1], [113.6, 22.2], [113.5, 22.2], [113.5, 22.1]]);
  pFeature.properties = {
    ...pFeature.properties, level: 'prefecture', provinceCode: '820000', provinceName: '澳门',
    year: 1999, kind: '不统计',
  };
  const shardKey = ['native-features', 'shards', '1999', 'prefecture', '820000.json'].join('/');
  const shardText = JSON.stringify({ type: 'FeatureCollection', features: [pFeature] });
  const yearIndexKey = ['native-features', 'index', '1999.json'].join('/');
  const yearIndexText = JSON.stringify({
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false, year: 1999,
    levels: { prefecture: { 820000: { key: shardKey, bytes: bytesOf(shardText), sha256: sha(shardText), features: 1 } } },
  });
  const phaseDoc = {
    schemaVersion: 1, format: 'ctamap-native-features', precision: 'native', simplified: false,
    version: 'phase-fixture', schema: 'ctamap-native-features-phase-v1', phase: '1999-fixture',
    scope: 'five-prefecture-layer-overlay', year: 1999,
    yearIndex: { key: yearIndexKey, bytes: bytesOf(yearIndexText), sha256: sha(yearIndexText) },
    coverage: {
      mode: 'five-prefecture-layer-overlay', complete: false, fullCoverage: false, notNationwide: true,
      years: [1999], levels: ['prefecture'], provinces: ['820000'], scopeIds: ['1999/prefecture/820000'],
    },
    completeScopeIds: [],
  };
  const phaseText = JSON.stringify(phaseDoc);
  const data = new FakeR2();
  data.putAll({
    'native-features/phase.json': phaseText,
    [yearIndexKey]: yearIndexText,
    [shardKey]: shardText,
  });
  const { sql, db } = freshDb();
  seedAccounts(sql);
  const env = makeEnv(db, data, {
    NATIVE_FEATURES_PHASE_ROOT_SHA256: sha(phaseText),
    NATIVE_FEATURES_PHASE_ROOT_KEY: 'native-features/phase.json',
  });
  const r = await call(env, '/api/native-features?year=1999&level=prefecture&province=820000');
  assert.equal(r.status, 200, r.text.slice(0, 240));
  assert.ok(r.text.includes('澳门地区'));
  const meta = await call(env, '/api/native-features-meta?year=1999&level=prefecture');
  assert.equal(meta.status, 200, meta.text.slice(0, 240));
  assert.ok(meta.text.includes('820000'));
  sql.close();
});
