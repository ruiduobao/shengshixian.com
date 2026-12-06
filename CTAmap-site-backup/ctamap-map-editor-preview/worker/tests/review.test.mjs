import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { createHash, randomBytes } from 'node:crypto';
import { build } from 'esbuild';
import { Miniflare } from 'miniflare';
import { baselineSql } from '../scripts/baseline-sql.mjs';
import { createWorker } from '../src/index.mjs';

const root = fileURLToPath(new URL('../', import.meta.url));
const migrations = await Promise.all(['0001_review.sql', '0002_baseline_sources.sql', '0003_boundary_overlays.sql',
  '0004_author_disposition.sql', '0005_shared_boundary_validation.sql']
  .map((file) => readFile(new URL(`../migrations/${file}`, import.meta.url), 'utf8')));
const { outputFiles: [worker] } = await build({ entryPoints: [path.join(root, 'src', 'index.mjs')],
  bundle: true, format: 'esm', write: false });
const county = '2e6a2968-aef0-5cd4-b0a1-d155a79a8a82';
const second = '2e6a2968-aef0-5cd4-b0a1-d155a79a8a83';
const entityId = '91d44128-a536-5532-9325-2d2e9bc08d7c';
const reviewKey = randomBytes(32).toString('base64url');
const rateKey = randomBytes(32).toString('base64url');
const url = 'http://127.0.0.1';
const geometry = (point = 105) => ({ type: 'Polygon', coordinates: [[
  [104, 28], [104 + (point - 104) / 10, 28], [105, 28], [105, 29], [104, 28],
]] });
const featurePath = `/api/years/2017/features/${county}`;

function rotateStart(shape) {
  const copy = structuredClone(shape);
  const rings = copy.type === 'Polygon' ? copy.coordinates : copy.coordinates[0];
  const [first, ...rest] = rings[0].slice(0, -1);
  rings[0] = [...rest, first, rest[0]];
  return copy;
}

function rectangle(west, south, east, north) {
  return { type: 'Polygon', coordinates: [[[west, south], [east, south], [east, north], [west, north], [west, south]]] };
}

function moveExteriorTip(shape, component, axis, delta) {
  const geometry = structuredClone(shape);
  const rings = geometry.type === 'Polygon' ? geometry.coordinates : geometry.coordinates[component];
  const direction = Math.sign(delta);
  const [x, y] = rings[0].reduce((tip, point) => direction * (point[axis] - tip[axis]) > 0 ? point : tip);
  const changed = axis === 0 ? [x + delta, y] : [x, y + delta];
  rings[0] = rings[0].map((point) => point[0] === x && point[1] === y ? changed : point);
  return geometry;
}

function feature(year, id, provinceCode, shape = geometry()) {
  return { type: 'Feature', id, properties: { featureId: id, year, provinceCode, entityId, name: '公开样例' }, geometry: shape };
}

async function apply(db, sql) {
  await db.batch(sql.trim().split(/;\r?\n(?=(?:CREATE|INSERT|\s*$))/).filter((part) => part.trim())
    .map((part) => db.prepare(part.trim().replace(/;$/, ''))));
}

async function fixture(t, { previousSchema = false, features, beforeAuthorDisposition, beforeBoundaryMigration } = {}) {
  const tempRoot = process.env.CTAMAP_TEST_TMP ?? path.join(root, '.wrangler');
  await mkdir(tempRoot, { recursive: true });
  const temp = await mkdtemp(path.join(tempRoot, 'review-test-'));
  let mf;
  t.after(async () => {
    await mf?.dispose();
    await rm(temp, { force: true, recursive: true });
  });
  const geojson = path.join(temp, 'authorized.geojson');
  const source = { type: 'FeatureCollection', features: features ?? [feature(2017, county, '51'), feature(2017, second, '50'), feature(2018, county, '51')] };
  await writeFile(geojson, JSON.stringify(source));
  const seedOptions = { geojson, dataset: 'authorized-test-fixture', authorizePublic: true };
  const seed = await baselineSql(seedOptions);
  const bindings = { POSTING_MODE: 'local', REVIEW_LOCAL_SECRET: reviewKey, ALLOWED_ORIGINS: 'https://preview.example.org' };
  const options = {
    modules: true, script: worker.text,
    compatibilityDate: '2026-03-17', d1Databases: { DB: 'review-test' }, d1Persist: path.join(temp, 'd1'), bindings,
  };
  mf = new Miniflare(options);
  const db = await mf.getD1Database('DB');
  for (const [index, migration] of migrations.slice(0, -1).entries()) {
    if (!(previousSchema && index === 2) && !(beforeAuthorDisposition && index === 3)) await apply(db, migration);
  }
  await apply(db, seed.sql);
  if (beforeAuthorDisposition) {
    await beforeAuthorDisposition(db);
    await apply(db, migrations[3]);
  }
  await beforeBoundaryMigration?.(db);
  await apply(db, migrations.at(-1));
  return {
    db, seed, seedOptions, source, temp, bindings,
    transport: (uri, init) => mf.dispatchFetch(uri, init),
    async restart() {
      await mf.dispose();
      mf = new Miniflare(options);
      return mf.getD1Database('DB');
    },
  };
}

async function api(transport, pathname, { method = 'GET', body, token, headers, origin, raw } = {}) {
  const requestHeaders = new Headers(headers);
  if (body !== undefined || raw !== undefined) requestHeaders.set('Content-Type', 'application/json');
  if (token) requestHeaders.set('Authorization', `Bearer ${token}`);
  if (origin) requestHeaders.set('Origin', origin);
  const res = await transport(`${url}${pathname}`, { method, headers: requestHeaders, body: raw ?? JSON.stringify(body) });
  return { status: res.status, headers: res.headers, ...(res.status === 204 ? {} : await res.json()) };
}

function create(transport, options = {}, headers) {
  return api(transport, '/api/proposals', { method: 'POST', headers, body: {
    year: 2017, featureId: county, baseVersion: 1, geometry: geometry(106), title: '校订', note: '公开证据', ...options,
  } });
}

function change(transport, id, command, body, token, headers) {
  return api(transport, `/api/proposals/${id}${command ? `/${command}` : ''}`, {
    method: command ? 'POST' : 'PATCH', body, token, headers,
  });
}

test('approved imports are idempotent and immutable, with a year-scoped baseline and pagination', async (t) => {
  const { transport, db, seed, seedOptions, source } = await fixture(t);
  assert.equal(seed.count, 3);
  await apply(db, seed.sql);
  await assert.rejects(baselineSql({ ...seedOptions, authorizePublic: false }), /authorize-public/);
  source.features[0].geometry = geometry(107);
  await writeFile(seedOptions.geojson, JSON.stringify(source));
  await assert.rejects(apply(db, (await baselineSql(seedOptions)).sql), /immutable baseline/);
  assert.equal((await db.prepare('SELECT count(*) AS count FROM geometries').first()).count, 1);
  assert.deepEqual((await api(transport, '/api/years')).years, [2017, 2018]);
  const first = await api(transport, '/api/years/2017/features?limit=1');
  const next = await api(transport, `/api/years/2017/features?limit=1&cursor=${first.nextCursor}`);
  assert.deepEqual([...first.features, ...next.features].map((row) => row.id), [county, second]);
  assert.equal(next.nextCursor, null);
  assert.equal((await api(transport, '/api/years/2017/features?provinceCode=51')).features[0].id, county);
  const version = (await api(transport, featurePath)).version;
  assert.equal(version.feature.properties.entityId, entityId);
  assert.equal(version.baseline.dataset, 'authorized-test-fixture');
  assert.match(version.baseline.sha256, /^[a-f0-9]{64}$/);
  const otherYear = (await api(transport, `/api/years/2018/features/${county}`)).version;
  assert.notEqual(version.baseline.sha256, otherYear.baseline.sha256);
  assert.equal(version.geometrySha256, otherYear.geometrySha256);
  assert.equal((await api(transport, `/api/years/2018/features/${second}`)).status, 404);
});

test('private author capability, public intake, protected review and immutable audit survive restarts', async (t) => {
  const { db, transport, restart } = await fixture(t);
  const created = await create(transport, { geometry: undefined });
  assert.equal(created.status, 201);
  const { id } = created.proposal;
  const base = `/api/proposals/${id}`;
  const { editToken } = created;
  assert.match(editToken, /^[A-Za-z0-9_-]{43}$/);
  assert.equal((await api(transport, base)).status, 404);
  for (const suffix of ['', '?view=summary', '?revision=1']) {
    const eventPath = `${base}/events${suffix}`;
    assert.equal((await api(transport, eventPath)).status, 404);
    assert.equal((await api(transport, eventPath, { token: reviewKey })).status, 404);
    assert.equal((await api(transport, eventPath, { token: editToken })).events[0].revision, 1);
  }
  assert.equal((await api(transport, base, { token: editToken })).proposal.status, 'draft');
  const statements = [];
  const session = db.withSession('first-primary');
  const tracedWorker = createWorker();
  const trace = (uri, init) => tracedWorker.fetch(new Request(uri, init), {
    DB: { withSession: () => ({ prepare(sql) { statements.push(sql); return session.prepare(sql); } }) },
  });
  assert.equal((await api(trace, `${base}/events?view=summary`, { token: editToken })).status, 200);
  assert.ok(statements.some((sql) => /\bproposal_events\b/.test(sql)));
  for (const sql of statements) assert.doesNotMatch(sql, /\bgeometries\b|\.body\b/i);
  assert.equal((await api(transport, '/api/proposals')).proposals.length, 0);
  assert.equal((await change(transport, id, '', { revision: 1, note: 'other' }, reviewKey)).status, 404);
  assert.equal((await change(transport, id, 'submit', { revision: 1 }, editToken)).error.code, 'unchanged_geometry');
  assert.equal((await change(transport, id, '', { revision: 1, geometry: geometry(106) }, editToken)).status, 400);
  assert.equal((await change(transport, id, '', { revision: 1, geometry: geometry(106), baseVersion: 1 }, editToken)).proposal.revision, 2);
  assert.equal((await change(transport, id, 'submit', { revision: 2 }, editToken)).proposal.status, 'pending');
  assert.equal((await api(transport, '/api/proposals?year=2017&status=pending&provinceCode=51')).proposals[0].id, id);
  assert.equal((await api(transport, '/api/proposals?provinceCode=50')).proposals.length, 0);
  assert.equal((await api(transport, '/api/proposals?provinceCode=51')).proposals[0].id, id);
  assert.equal((await change(transport, id, 'accept', { revision: 3 }, editToken)).status, 403);
  assert.equal((await change(transport, id, 'reject', { revision: 3, reason: '' }, reviewKey)).status, 400);
  assert.equal((await change(transport, id, 'reject', { revision: 3, reason: '补充来源' }, reviewKey)).proposal.status, 'rejected');
  assert.equal((await change(transport, id, '', { revision: 4, note: '追加来源' }, editToken)).proposal.revision, 5);
  assert.equal((await change(transport, id, 'submit', { revision: 5 }, editToken)).proposal.rejectionReason, null);
  const accepted = await change(transport, id, 'accept', { revision: 6 }, reviewKey);
  assert.equal(accepted.proposal.acceptedVersion, 2);
  assert.equal((await change(transport, id, '', { revision: 7, title: '不能改' }, editToken)).error.code, 'invalid_transition');
  const stored = await db.prepare('SELECT author_hash FROM proposals WHERE id = ?').bind(id).first();
  assert.notEqual(stored.author_hash, editToken);
  assert.equal((await db.prepare('SELECT count(*) AS count FROM geometries').first()).count, 2);
  await restart();
  assert.equal((await api(transport, base)).proposal.status, 'accepted');
  assert.deepEqual((await api(transport, `${featurePath}/versions/1`)).version.feature.geometry, geometry());
  assert.deepEqual((await api(transport, featurePath)).version.feature.geometry, geometry(106));
  const versions = await api(transport, `${featurePath}/versions?limit=1`);
  assert.equal(versions.versions[0].version, 1);
  assert.equal(versions.versions[0].feature, undefined);
  assert.equal((await api(transport, `${featurePath}/versions?cursor=${versions.nextCursor}`)).versions[0].proposalId, id);
  const events = await api(transport, `${base}/events?limit=3`);
  const rest = await api(transport, `${base}/events?cursor=${events.nextCursor}`);
  assert.deepEqual([...events.events, ...rest.events].map((event) => event.type),
    ['created', 'updated', 'submitted', 'rejected', 'updated', 'submitted', 'accepted']);
  assert.equal(rest.events[0].reason, '补充来源');
  assert.equal(rest.events[1].note, '追加来源');
  const decision = rest.events.at(-1);
  const before = (await api(transport, `${featurePath}/versions/1`)).version;
  const after = (await api(transport, featurePath)).version;
  assert.equal(decision.actor, 'maintainer:local');
  assert.equal(decision.baseGeometrySha256, before.geometrySha256);
  assert.equal(decision.geometrySha256, after.geometrySha256);
  assert.equal(decision.acceptedVersion, after.version);
  assert.equal(after.proposalId, id);

  const fullEvents = [...events.events, ...rest.events];
  const summary = await api(transport, `${base}/events?view=summary&limit=3`);
  assert.equal(summary.nextCursor, events.nextCursor);
  const summaryRest = await api(transport, `${base}/events?view=summary&cursor=${summary.nextCursor}`);
  assert.equal(summaryRest.nextCursor, null);
  assert.deepEqual([...summary.events, ...summaryRest.events], fullEvents.map(({ feature, ...metadata }) => metadata));
  const single = await api(transport, `${base}/events?revision=4`);
  assert.deepEqual(single.events, [fullEvents[3]]);
  assert.equal(single.nextCursor, null);
  assert.equal((await api(transport, `${base}/events?revision=8`)).status, 404);
  assert.equal((await api(transport, `${base}/events?revision=0`)).status, 400);
  assert.equal((await api(transport, `${base}/events?revision=4&view=summary`)).status, 400);
});

test('legacy author capabilities isolate private drafts and serialise author withdrawal with review', async (t) => {
  const legacyId = '2e6a2968-aef0-5cd4-b0a1-d155a79a8a99';
  const legacyToken = randomBytes(32).toString('base64url');
  const digest = createHash('sha256').update(`${legacyId}:${legacyToken}`).digest('hex');
  const { db, transport, restart } = await fixture(t, {
    async beforeAuthorDisposition(db) {
      await db.prepare(`INSERT INTO proposals (id, year, feature_id, author_hash, base_version, geometry_sha256,
        title, note, status, revision, last_action, last_actor, created_at, updated_at)
        SELECT ?, year, feature_id, ?, version, geometry_sha256, '旧作者私密草案', '', 'draft', 1,
          'created', 'author', '2026-01-01', '2026-01-01' FROM versions WHERE year = 2017 AND feature_id = ?`)
        .bind(legacyId, digest, county).run();
    },
  });
  const pending = await create(transport);
  const id = pending.proposal.id;
  const draftPath = `/api/proposals/${legacyId}`;
  const pendingPath = `/api/proposals/${id}`;
  assert.equal((await api(transport, `${draftPath}/summary`, { token: legacyToken })).proposal.title, '旧作者私密草案');
  assert.equal((await api(transport, `${pendingPath}/summary`, { token: legacyToken })).status, 404);
  const original = await db.prepare('SELECT * FROM proposals WHERE id = ?').bind(legacyId).first();
  const originalAudit = await db.prepare('SELECT * FROM proposal_events WHERE proposal_id = ?').bind(legacyId).first();
  const [closed, submitted] = await Promise.all([
    change(transport, legacyId, 'void', { revision: 1 }, legacyToken),
    change(transport, id, 'submit', { revision: 1 }, pending.editToken),
  ]);
  assert.equal(closed.proposal?.status, 'voided', JSON.stringify(closed));
  assert.equal(closed.proposal.revision, 2);
  assert.equal(submitted.proposal?.status, 'pending', JSON.stringify(submitted));
  assert.deepEqual(await db.prepare('SELECT * FROM proposals WHERE id = ?').bind(legacyId).first(), original);
  assert.deepEqual(await db.prepare('SELECT * FROM proposal_events WHERE proposal_id = ?').bind(legacyId).first(), originalAudit);
  for (const token of [undefined, pending.editToken, reviewKey]) {
    for (const suffix of ['', '/summary', '/events?revision=2']) {
      assert.equal((await api(transport, `${draftPath}${suffix}`, { token })).status, 404);
    }
    assert.equal((await change(transport, legacyId, 'void', { revision: 1 }, token)).status, 404);
  }
  assert.equal((await change(transport, legacyId, 'accept', { revision: 1 }, reviewKey)).status, 404);
  assert.equal((await change(transport, legacyId, 'void', { revision: 1 }, legacyToken)).status, 200);
  assert.equal((await change(transport, legacyId, '', { revision: 2, note: 'changed' }, legacyToken)).error.code, 'invalid_transition');
  const publicQueue = await api(transport, '/api/proposals?year=2017&provinceCode=51');
  assert.deepEqual(publicQueue.proposals.map((entry) => entry.id), [id]);
  const audit = await api(transport, `${draftPath}/events?revision=2`, { token: legacyToken });
  assert.equal(audit.events[0].type, 'voided');
  assert.equal(audit.events[0].actor, 'author');
  assert.deepEqual(audit.events[0].feature.geometry, geometry());
  assert.equal((await change(transport, id, 'withdraw', { revision: 2 }, legacyToken)).status, 404);

  const race = await Promise.all([
    change(transport, id, 'withdraw', { revision: 2 }, pending.editToken),
    change(transport, id, 'reject', { revision: 2, reason: '补充依据' }, reviewKey),
  ]);
  assert.deepEqual(race.map((entry) => entry.status).sort(), [200, 409]);
  if (race[0].status === 409) {
    assert.equal(race[0].error.code, 'stale_revision');
    const revised = await change(transport, id, '', { revision: 3, note: '已补充依据' }, pending.editToken);
    assert.equal(revised.proposal.status, 'rejected');
    const resubmitted = await change(transport, id, 'submit', { revision: 4 }, pending.editToken);
    assert.equal(resubmitted.proposal.status, 'pending');
    assert.equal((await change(transport, id, 'withdraw', { revision: 5 }, pending.editToken)).status, 200);
  } else {
    assert.equal(race[1].error.code, 'stale_revision');
  }
  await restart();
  assert.equal((await api(transport, pendingPath)).proposal.status, 'withdrawn');
  const reviews = (await api(transport, `${pendingPath}/events?view=summary`)).events;
  assert.equal(reviews.at(-1).type, 'withdrawn');
  assert.ok(reviews.some((event) => event.type === 'submitted'));
  if (race[0].status === 409) assert.ok(reviews.some((event) => event.reason === '补充依据'));
  assert.deepEqual((await api(transport, '/api/proposals?status=withdrawn')).proposals.map((entry) => entry.id), [id]);
  assert.deepEqual((await api(transport, '/api/proposals?status=pending')).proposals, []);
  assert.equal((await api(transport, featurePath)).version.version, 1);
});

test('parallel approvals and edit/review races stay atomic and stale geometry never overwrites the official version', async (t) => {
  const { transport, db } = await fixture(t);
  const first = await create(transport, { geometry: geometry(106) });
  const secondProposal = await create(transport, { geometry: geometry(107) });
  for (const item of [first, secondProposal]) {
    assert.equal((await change(transport, item.proposal.id, 'submit', { revision: 1 }, item.editToken)).status, 200);
  }
  const results = await Promise.all([first, secondProposal].map((item) =>
    change(transport, item.proposal.id, 'accept', { revision: 2 }, reviewKey)));
  const winner = results.find((item) => item.status === 200);
  const index = results.findIndex((item) => item.status === 409);
  const loser = [first, secondProposal][index];
  assert.ok(winner && loser);
  assert.equal(results[index].error.code, 'stale_base');
  assert.equal((await db.prepare("SELECT count(*) AS count FROM proposal_events WHERE action = 'accepted'").first()).count, 1);
  assert.equal((await api(transport, `${featurePath}/versions`)).versions.length, 2);
  assert.equal((await create(transport)).error.code, 'stale_base');
  const staleNote = await change(transport, loser.proposal.id, '', {
    revision: 2, expectedCurrentVersion: 1, note: '旧基准上的修改',
  }, loser.editToken);
  assert.equal(staleNote.error.code, 'stale_base');
  assert.equal(staleNote.error.details.currentVersion, 2);
  assert.equal((await api(transport, `/api/proposals/${loser.proposal.id}`)).proposal.note, '公开证据');
  const failures = await change(transport, loser.proposal.id, '', { revision: 1, baseVersion: 2, geometry: geometry(109) }, loser.editToken);
  assert.equal(failures.error.code, 'stale_revision');
  assert.equal((await db.prepare('SELECT count(*) AS count FROM geometries').first()).count, 3);
  assert.equal((await change(transport, loser.proposal.id, '', {
    revision: 2, baseVersion: 2, geometry: geometry(108),
  }, loser.editToken)).proposal.revision, 3);
  const race = await Promise.all([
    change(transport, loser.proposal.id, '', { revision: 3, note: '更新证据' }, loser.editToken),
    change(transport, loser.proposal.id, 'accept', { revision: 3 }, reviewKey),
  ]);
  assert.deepEqual(race.map((item) => item.status).sort(), [200, 409]);
  const latest = (await api(transport, featurePath)).version;
  assert.equal(latest.version, race[1].status === 200 ? 3 : 2);
  assert.equal((await api(transport, `/api/years/2018/features/${county}`)).version.version, 1);
});

test('local intake refuses supplied baselines, oversized and invalid payloads, and caps concurrent intake across forged forwarded IPs', async (t) => {
  const { transport } = await fixture(t);
  assert.equal((await create(transport, { baseFeature: feature(2017, county, '51') })).status, 400);
  assert.equal((await create(transport, { year: 2018, featureId: second })).status, 404);
  assert.equal((await create(transport, { geometry: { type: 'Polygon', coordinates: [[[105, 30], [106, 30], [106, 31], [99, 2]]] } })).status, 400);
  assert.equal((await api(transport, '/api/proposals', { method: 'POST', raw: `{"title":"${'x'.repeat(82000)}"}` })).status, 413);
  assert.equal((await api(transport, '/api/proposals', { method: 'POST', body: {}, origin: 'https://wrong.example' })).error.code, 'origin_denied');
  const config = await api(transport, '/api/config', { origin: 'https://preview.example.org' });
  assert.equal(config.headers.get('Access-Control-Allow-Origin'), 'https://preview.example.org');
  assert.equal(config.reviewMode, 'local-bearer');
  assert.equal(config.turnstileSiteKey, null);
  assert.equal((await create(transport, { turnstileToken: 'injected' })).status, 400);
  const posts = await Promise.all(Array.from({ length: 9 }, (_, index) => create(transport, {}, {
    'X-Forwarded-For': `198.51.100.${index + 1}`, 'CF-Connecting-IP': `198.51.100.${index + 1}`,
  })));
  assert.equal(posts.filter((item) => item.status === 201).length, 6);
  assert.equal(posts.filter((item) => item.status === 429).length, 3);
  assert.ok(Number(posts.find((item) => item.status === 429).headers.get('Retry-After')) > 0);
});

test('explicit public demo catalog retains attribution, original checksum, and both province selections', async (t) => {
  const { transport, db } = await fixture(t);
  const catalog = fileURLToPath(new URL('../../assets/catalog/demo/index.json', import.meta.url));
  const dataset = 'open-boundaries-preview-v1';
  const { sql, count } = await baselineSql({ catalog, dataset, authorizePublic: true });
  assert.equal(count, 12);
  await apply(db, sql);
  await apply(db, sql);
  for (const [year, expectedCount] of [[2017, 4], [2026, 2]]) {
    for (const code of ['110000', '310000']) {
      const list = await api(transport, `/api/years/${year}/features?provinceCode=${code}`);
      assert.equal(list.features.length, expectedCount);
      const current = (await api(transport, `/api/years/${year}/features/${list.features[0].id}`)).version;
      const { source, sourceSha256 } = current.baseline;
      assert.equal(current.baseline.dataset, dataset);
      const inputs = year === 2017 ? [source] : source.inputs;
      assert.ok(inputs.length);
      for (const input of inputs) {
        assert.match(input.inputSha256, /^[a-f0-9]{64}$/);
        assert.notEqual(sourceSha256, input.inputSha256);
      }
      assert.match(source.license, /Open Database License/);
      assert.ok(current.feature.properties.entityId);
    }
  }
});

test('province overlays verify cached bytes, migrate existing approvals, and invalidate only the changed scope', async (t) => {
  const { transport, db, restart, temp } = await fixture(t, { previousSchema: true });
  const catalog = fileURLToPath(new URL('../../assets/catalog/demo/index.json', import.meta.url));
  const manifest = JSON.parse(await readFile(catalog, 'utf8'));
  const year = manifest.years.find((entry) => entry.year === 2017);
  const province = year.provinces.find((entry) => entry.code === '110000');
  const bytes = await readFile(path.join(path.dirname(catalog), province.url));
  const [a, b] = JSON.parse(bytes).features.sort((one, two) => one.id.localeCompare(two.id));
  const { sql } = await baselineSql({ catalog, dataset: 'open-boundaries-preview-v1', authorizePublic: true });
  await apply(db, sql);

  async function accept(featureId, baseVersion, shape) {
    const created = await create(transport, { featureId, baseVersion, geometry: shape });
    assert.equal(created.status, 201);
    const { id } = created.proposal;
    assert.equal((await change(transport, id, 'submit', { revision: 1 }, created.editToken)).status, 200);
    const decision = await change(transport, id, 'accept', { revision: 2 }, reviewKey);
    assert.equal(decision.status, 200, JSON.stringify(decision.error));
    return id;
  }

  const aEdited = rotateStart(a.geometry);
  const aId = await accept(a.id, 1, aEdited);
  const bId = await accept(b.id, 1, rotateStart(b.geometry));
  await apply(db, migrations[2]);
  const endpoint = '/api/years/2017/changes?provinceCode=110000&limit=1';
  const first = await api(transport, endpoint);
  assert.equal(first.status, 200);
  assert.deepEqual(first.baseline, { sha256: createHash('sha256').update(bytes).digest('hex'), count: province.count });
  assert.equal(first.changes.length, 1);
  assert.deepEqual(first.changes[0], { featureId: a.id, version: 2, proposalId: aId,
    geometry: aEdited, geometrySha256: createHash('sha256').update(JSON.stringify(aEdited)).digest('hex') });
  assert.equal((await api(transport, '/api/years/2017/changes?provinceCode=310000')).changes.length, 0);
  assert.equal((await api(transport, '/api/years/2017/changes')).status, 400);
  assert.equal((await api(transport, '/api/years/2017/changes?provinceCode=990000')).status, 404);
  assert.equal((await api(transport, `/api/years/2026/changes?provinceCode=110000&cursor=${first.nextCursor}`)).status, 400);
  assert.equal((await api(transport, `/api/years/2017/changes?provinceCode=310000&cursor=${first.nextCursor}`)).status, 400);

  await apply(db, sql);
  await accept(county, 1, geometry(108));
  const secondPage = await api(transport, `${endpoint}&cursor=${first.nextCursor}`);
  assert.equal(secondPage.revision, first.revision);
  assert.equal(secondPage.baseline, null);
  assert.equal(secondPage.nextCursor, null);
  assert.equal(secondPage.changes[0].proposalId, bId);
  assert.equal(secondPage.changes[0].featureId, b.id);

  const aCurrent = await accept(a.id, 2, a.geometry);
  const stale = await api(transport, `${endpoint}&cursor=${first.nextCursor}`);
  assert.equal(stale.status, 409);
  assert.equal(stale.error.code, 'changes_revision_conflict');
  assert.equal(stale.changes, undefined);
  const reopened = await restart();
  const latest = await api(transport, endpoint);
  assert.equal(latest.revision, stale.error.details.revision);
  assert.equal(latest.changes[0].version, 3);
  assert.equal(latest.changes[0].proposalId, aCurrent);
  assert.deepEqual(latest.changes[0].geometry, a.geometry);
  assert.equal((await api(transport, `${endpoint}&cursor=${latest.nextCursor}`)).changes[0].featureId, b.id);

  const otherSource = path.join(temp, 'second-source.geojson');
  const third = '2e6a2968-aef0-5cd4-b0a1-d155a79a8a84';
  await writeFile(otherSource, JSON.stringify({ type: 'FeatureCollection', features: [feature(2017, third, '310000')] }));
  const add = await baselineSql({ geojson: otherSource, dataset: 'second-source', authorizePublic: true });
  await apply(reopened, add.sql);
  assert.equal((await api(transport, '/api/years/2017/changes?provinceCode=310000')).error.code, 'baseline_unavailable');
  assert.equal((await api(transport, '/api/years/2017/features?provinceCode=310000')).features.length, 5);
});

test('topology checks reject bad proposals at create, edit, submit and accept without rewriting history', async (t) => {
  const { transport, db } = await fixture(t);
  const polygon = (...rings) => ({ type: 'Polygon', coordinates: rings });
  const square = (x, y, size) => [[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]];
  const crossing = polygon([[102, 28], [104, 30], [102, 30], [104, 28], [102, 28]]);
  const outsideHole = polygon(square(100, 26, 4), square(105, 28, 1));
  const degenerate = polygon([[102, 28], [103, 28], [104, 28], [102, 28]]);
  const nestedHoles = polygon(square(100, 26, 6), square(101, 27, 4), square(102, 28, 1));
  for (const shape of [crossing, outsideHole, degenerate, nestedHoles]) {
    const response = await create(transport, { geometry: shape });
    assert.equal(response.status, 400);
    assert.equal(response.error.code, 'invalid_geometry');
  }
  const touching = { type: 'MultiPolygon', coordinates: [[square(100, 26, 2)], [square(102, 28, 2)]] };
  const draft = await create(transport, { geometry: touching });
  assert.equal(draft.status, 201);
  const { id } = draft.proposal;
  const badEdit = await change(transport, id, '', { revision: 1, baseVersion: 1, geometry: crossing }, draft.editToken);
  assert.equal(badEdit.error.code, 'invalid_geometry');
  assert.equal((await api(transport, `/api/proposals/${id}`, { token: draft.editToken })).proposal.revision, 1);

  // Reproduce a structurally valid draft saved by an older worker.
  const body = JSON.stringify(crossing);
  const hash = createHash('sha256').update(body).digest('hex');
  await db.prepare('INSERT INTO geometries (sha256, body) VALUES (?, ?)').bind(hash, body).run();
  await db.prepare("UPDATE proposals SET geometry_sha256 = ?, revision = 2, last_action = 'updated' WHERE id = ?").bind(hash, id).run();
  assert.equal((await change(transport, id, 'submit', { revision: 2 }, draft.editToken)).error.code, 'invalid_geometry');
  await db.prepare("UPDATE proposals SET revision = 3, last_action = 'submitted', status = 'pending' WHERE id = ?").bind(id).run();
  assert.equal((await change(transport, id, 'accept', { revision: 3 }, reviewKey)).error.code, 'invalid_geometry');
  assert.equal((await change(transport, id, 'reject', { revision: 3, reason: '边界自交' }, reviewKey)).status, 200);
  const history = await api(transport, `/api/proposals/${id}/events`);
  assert.deepEqual(history.events.map((event) => event.type), ['created', 'updated', 'submitted', 'rejected']);
  assert.equal(history.events.at(-1).geometrySha256, hash);
  assert.equal((await api(transport, featurePath)).version.version, 1);
});

test('cross-province seams block new overlaps and gaps, and unknown exterior and enclaves stay fixed', async (t) => {
  const base = rectangle(104, 28, 105, 29);
  const { transport } = await fixture(t, { features: [
    feature(2017, county, '51', base), feature(2017, second, '50', rectangle(105, 28, 106, 29)),
  ] });
  const island = rectangle(104, 27, 104.1, 27.1).coordinates;
  const hole = rectangle(104.1, 28.1, 104.2, 28.2).coordinates[0];
  const cases = [
    [rectangle(104, 28, 105.1, 29), 'shared_boundary_overlap'],
    [rectangle(104, 28, 104.9, 29), 'shared_boundary_gap'],
    [rectangle(103.9, 28, 105, 29), 'unverified_outer_boundary'],
    [{ type: 'MultiPolygon', coordinates: [base.coordinates, island] }, 'unverified_outer_boundary'],
    [{ type: 'Polygon', coordinates: [base.coordinates[0], hole] }, 'unverified_outer_boundary'],
  ];
  for (const [shape, expected] of cases) {
    const draft = await create(transport, { geometry: shape });
    assert.equal(draft.status, 201);
    const submitted = await change(transport, draft.proposal.id, 'submit', { revision: 1 }, draft.editToken);
    assert.equal(submitted.status, 409);
    assert.equal(submitted.error.code, expected);
    if (expected.startsWith('shared_boundary')) assert.equal(submitted.error.details.neighborFeatureId, second);
    const path = `/api/proposals/${draft.proposal.id}/events`;
    assert.deepEqual((await api(transport, path, { token: draft.editToken })).events.map((event) => event.type), ['created']);
  }
  const equivalent = await create(transport, { geometry: rotateStart(base) });
  const submitted = await change(transport, equivalent.proposal.id, 'submit', { revision: 1 }, equivalent.editToken);
  assert.equal(submitted.status, 200);
  assert.equal(submitted.topology.outerBoundary, 'protected');
  assert.equal((await change(transport, equivalent.proposal.id, 'accept', { revision: 2 }, reviewKey)).status, 200);
});

test('reducing legacy overlaps is allowed, but concurrent neighboring approvals are checked atomically', async (t) => {
  const base = rectangle(104, 28, 105.2, 29);
  const { transport, db, bindings } = await fixture(t, { features: [
    feature(2017, county, '51', base), feature(2017, second, '50', rectangle(105, 28, 106, 29)),
  ] });
  const shiftedOverlap = rectangle(104, 28, 105.05, 29);
  shiftedOverlap.coordinates[0].splice(2, 0, [105.25, 28.1], [105.05, 28.2]);
  const shifted = await create(transport, { geometry: shiftedOverlap });
  assert.equal((await change(transport, shifted.proposal.id, 'submit', { revision: 1 }, shifted.editToken)).error.code,
    'shared_boundary_overlap');

  const first = await create(transport, { geometry: rectangle(104, 28, 105.05, 29) });
  const neighbor = await create(transport, { featureId: second, geometry: rectangle(105.15, 28, 106, 29) });
  for (const item of [first, neighbor]) {
    assert.equal((await change(transport, item.proposal.id, 'submit', { revision: 1 }, item.editToken)).status, 200);
  }
  const worker = createWorker();
  const session = db.withSession('first-primary');
  const interleaved = (uri, init) => worker.fetch(new Request(uri, init), { ...bindings, DB: {
    withSession: () => ({
      batch: (statements) => session.batch(statements),
      prepare(sql) {
        const statement = session.prepare(sql);
        if (!sql.startsWith('UPDATE proposals SET status')) return statement;
        return { bind: (...args) => ({ first: async () => {
          const accepted = await change(transport, neighbor.proposal.id, 'accept', { revision: 2 }, reviewKey);
          assert.equal(accepted.status, 200, JSON.stringify(accepted.error));
          return statement.bind(...args).first();
        } }) };
      },
    }),
  } });
  const conflict = await change(interleaved, first.proposal.id, 'accept', { revision: 2 }, reviewKey);
  assert.equal(conflict.error?.code, 'boundary_neighborhood_changed');
  const rerun = await change(transport, first.proposal.id, 'accept', { revision: 2 }, reviewKey);
  assert.equal(rerun.error?.code, 'shared_boundary_gap');
  assert.equal(rerun.error.details.neighborVersion, 2);
  assert.equal((await api(transport, featurePath)).version.version, 1);
  assert.deepEqual((await api(transport, `/api/proposals/${first.proposal.id}/events`)).events.map((event) => event.type),
    ['created', 'submitted']);
});

test('verified inland demo permits exposed edits and rechecks nearby gaps after a neighbor is imported', async (t) => {
  const { transport, db, temp } = await fixture(t);
  const catalog = fileURLToPath(new URL('../../assets/catalog/demo/index.json', import.meta.url));
  await apply(db, (await baselineSql({ catalog, dataset: 'open-boundaries-preview-v1', authorizePublic: true })).sql);
  const inlandId = '69ab78dd-a4c1-5a34-88ae-d5ba14a40b67';
  const { version } = await api(transport, `/api/years/2017/features/${inlandId}`);
  const ring = version.feature.geometry.coordinates[0];
  const [x, y] = ring.reduce((min, point) => point[0] < min[0] ? point : min);
  const edit = (dx) => ({ type: 'Polygon', coordinates: [ring.map((point) =>
    point[0] === x && point[1] === y ? [x + dx, y] : point)] });
  const ordinary = await create(transport, { featureId: inlandId, geometry: edit(-0.0001) });
  const submitted = await change(transport, ordinary.proposal.id, 'submit', { revision: 1 }, ordinary.editToken);
  assert.equal(submitted.status, 200, JSON.stringify(submitted.error));
  assert.equal(submitted.topology.outerBoundary, 'inland-demo');
  assert.match(submitted.topology.notice, /未加载的邻区和国界/);
  assert.equal((await change(transport, ordinary.proposal.id, 'accept', { revision: 2 }, reviewKey)).status, 200);
  const disputed = await create(transport, { featureId: inlandId, baseVersion: 2, geometry: edit(0.0001) });
  assert.equal((await change(transport, disputed.proposal.id, 'submit', { revision: 1 }, disputed.editToken)).status, 200);

  const newNeighbor = '2e6a2968-aef0-5cd4-b0a1-d155a79a8a86';
  const geojson = path.join(temp, 'additional-neighbor.geojson');
  const border = rectangle(x - 0.005, y - 0.002, x - 0.0003, y + 0.002);
  await writeFile(geojson, JSON.stringify({ type: 'FeatureCollection', features: [feature(2017, newNeighbor, '13', border)] }));
  await apply(db, (await baselineSql({ geojson, dataset: 'neighbor-test', authorizePublic: true })).sql);
  const conflict = await change(transport, disputed.proposal.id, 'accept', { revision: 2 }, reviewKey);
  assert.equal(conflict.error?.code, 'shared_boundary_gap');
  assert.equal(conflict.error.details.neighborFeatureId, newNeighbor);
  const gapRepair = await create(transport, { featureId: inlandId, baseVersion: 2, geometry: edit(-0.0002) });
  const repairSubmission = await change(transport, gapRepair.proposal.id, 'submit', { revision: 1 }, gapRepair.editToken);
  assert.equal(repairSubmission.status, 200, JSON.stringify(repairSubmission.error));
  assert.equal(repairSubmission.topology.nearbyFeatureCount, 1);
  assert.equal((await change(transport, gapRepair.proposal.id, 'accept', { revision: 2 }, reviewKey)).status, 200);

  // An isolated new component outside the approved inland extent cannot use the demo exception.
  const remote = { type: 'MultiPolygon', coordinates: [edit(-0.0002).coordinates, rectangle(115, 39, 115.1, 39.1).coordinates] };
  const outside = await create(transport, { featureId: inlandId, baseVersion: 3, geometry: remote });
  assert.equal((await change(transport, outside.proposal.id, 'submit', { revision: 1 }, outside.editToken)).error.code,
    'unverified_outer_boundary');
});

test('demo exception applies to changed areas in the city and protects existing detached components outside it', async (t) => {
  const { transport, db } = await fixture(t);
  const catalog = fileURLToPath(new URL('../../assets/catalog/demo/index.json', import.meta.url));
  await apply(db, (await baselineSql({ catalog, dataset: 'open-boundaries-preview-v1', authorizePublic: true })).sql);
  const featureId = 'ed79cb6a-ab52-56a3-b672-bc1fa2a24304';
  const { version } = await api(transport, `/api/years/2026/features/${featureId}`);
  const base = version.feature.geometry;
  const city = await create(transport, { year: 2026, featureId, geometry: moveExteriorTip(base, 0, 1, -0.0001) });
  const allowed = await change(transport, city.proposal.id, 'submit', { revision: 1 }, city.editToken);
  assert.equal(allowed.status, 200, JSON.stringify(allowed.error));
  assert.equal(allowed.topology.outerBoundary, 'inland-demo');
  const detached = await create(transport, { year: 2026, featureId, geometry: moveExteriorTip(base, 2, 1, -0.0001) });
  const blocked = await change(transport, detached.proposal.id, 'submit', { revision: 1 }, detached.editToken);
  assert.equal(blocked.error?.code, 'unverified_outer_boundary');
});

test('six genuine area edits across all four public demo shards submit and reach current version', async (t) => {
  const { transport, db } = await fixture(t);
  const catalog = fileURLToPath(new URL('../../assets/catalog/demo/index.json', import.meta.url));
  const { sql, count } = await baselineSql({ catalog, dataset: 'open-boundaries-preview-v1', authorizePublic: true });
  await apply(db, sql);
  const edits = [
    [2017, '海淀区', '69ab78dd-a4c1-5a34-88ae-d5ba14a40b67', 0, 0, -0.0001],
    [2017, '朝阳区', '1c042943-d2f6-571a-82e2-463f755f267e', 0, 0, 0.0001],
    [2017, '徐汇区', '363c9854-6eb2-57ff-a9f8-2ebdc6f7aa36', 0, 1, -0.0001],
    [2017, '普陀区', 'ff7c42dc-fec0-5b47-8fad-5ef1b56e40e8', 0, 0, -0.0001],
    [2026, '西城区', 'ed79cb6a-ab52-56a3-b672-bc1fa2a24304', 0, 1, -0.0001],
    [2026, '静安区', 'ab635dc9-bd85-5953-be6f-1f446d12fef0', 1, 1, 0.0001],
  ];
  assert.equal(edits.length, count / 2);
  for (const [year, name, featureId, component, axis, delta] of edits) {
    const description = `${year} ${name}`;
    const path = `/api/years/${year}/features/${featureId}`;
    const base = (await api(transport, path)).version;
    assert.equal(base.feature.properties.name, name);
    const candidate = moveExteriorTip(base.feature.geometry, component, axis, delta);
    const draft = await create(transport, { year, featureId, geometry: candidate });
    assert.equal(draft.status, 201, `${description} ${JSON.stringify(draft.error)}`);
    const submitted = await change(transport, draft.proposal.id, 'submit', { revision: 1 }, draft.editToken);
    assert.equal(submitted.status, 200, `${description} ${JSON.stringify(submitted.error)}`);
    assert.equal(submitted.topology.outerBoundary, 'inland-demo');
    const accepted = await change(transport, draft.proposal.id, 'accept', { revision: 2 }, reviewKey);
    assert.equal(accepted.status, 200, `${description} ${JSON.stringify(accepted.error)}`);
    const current = (await api(transport, path)).version;
    assert.equal(current.version, 2);
    assert.deepEqual(current.feature.geometry, candidate);
  }
});

test('boundary migration records the newest accepted geometry before indexing and later arrivals increment only their year', async (t) => {
  const later = rectangle(105.2, 28, 106, 29);
  const { db } = await fixture(t, { features: [
    feature(2017, county, '51', rectangle(104, 28, 105.2, 29)), feature(2017, second, '50', rectangle(105, 28, 106, 29)),
    feature(2018, county, '51'),
  ], beforeBoundaryMigration: async (legacyDb) => {
    const body = JSON.stringify(later);
    const hash = createHash('sha256').update(body).digest('hex');
    const at = '2026-01-01T00:00:00.000Z';
    await legacyDb.batch([
      legacyDb.prepare('INSERT INTO geometries VALUES (?, ?)').bind(hash, body),
      legacyDb.prepare(`INSERT INTO proposals (id, year, feature_id, author_hash, base_version, geometry_sha256,
        title, note, status, revision, last_action, last_actor, created_at, updated_at)
        VALUES ('legacy', 2017, ?, ?, 1, ?, 'old update', '', 'draft', 1, 'created', 'author', ?, ?)`)
        .bind(second, 'a'.repeat(64), hash, at, at),
      legacyDb.prepare("UPDATE proposals SET status='pending', revision=2, last_action='submitted' WHERE id='legacy'"),
      legacyDb.prepare(`UPDATE proposals SET status='accepted', revision=3, accepted_version=2,
        last_action='accepted', last_actor='maintainer:test' WHERE id='legacy'`),
    ]);
  } });
  assert.deepEqual(await db.prepare('SELECT version, west FROM current_boundary_bounds WHERE year = 2017 AND feature_id = ?')
    .bind(second).first(), { version: 2, west: 105.2 });
  await db.prepare(`INSERT INTO features (year, id, province_code, properties, dataset, source_sha256, baseline_sha256, geometry_sha256)
    SELECT 2018, ?, province_code, properties, dataset, source_sha256, baseline_sha256, geometry_sha256
    FROM features WHERE year = 2017 AND id = ?`).bind(second, second).run();
  assert.deepEqual((await db.prepare('SELECT year, revision FROM boundary_validation_years ORDER BY year').all()).results,
    [{ year: 2017, revision: 1 }, { year: 2018, revision: 2 }]);
});

test('IP quota requires provider request metadata, rejects forwarded identities, and enforces the fixed window', async (t) => {
  const { db } = await fixture(t);
  const worker = createWorker({ clock: () => Date.UTC(2026, 0, 1) });
  const env = { DB: db, POSTING_MODE: 'ip-quota', RATE_LIMIT_SECRET: rateKey, REVIEW_LOCAL_SECRET: reviewKey };
  const untrusted = await create((uri, init) => worker.fetch(new Request(uri, init), env), {}, {
    'CF-Connecting-IP': '192.0.2.44', 'X-Forwarded-For': '198.51.100.2',
  });
  assert.equal(untrusted.status, 503);
  const post = (index, body) => create((uri, init) => {
    const request = new Request(uri, init);
    request.headers.set('CF-Connecting-IP', `2001:db8::${index + 1}`);
    request.headers.set('X-Forwarded-For', `198.51.100.${index + 1}`);
    Object.defineProperty(request, 'cf', { value: {} });
    return worker.fetch(request, env);
  }, body);
  assert.equal((await post(0, { turnstileToken: 'forged' })).status, 400);
  const responses = await Promise.all([1, 2, 3, 4].map((index) => post(index)));
  assert.equal(responses.filter((response) => response.status === 201).length, 3);
  assert.equal(responses.filter((response) => response.status === 429).length, 1);
});

test('production accepts only verified Turnstile and Access, and ignores loopback maintainer credentials', async (t) => {
  const { db } = await fixture(t);
  const now = Date.UTC(2026, 0, 1);
  const pair = await crypto.subtle.generateKey({ name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048,
    publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }, true, ['sign', 'verify']);
  const jwk = { ...await crypto.subtle.exportKey('jwk', pair.publicKey), kid: 'test-key' };
  const issuer = 'https://example.cloudflareaccess.com';
  const env = { DB: db, POSTING_MODE: 'turnstile', TURNSTILE_SECRET: 'test', TURNSTILE_HOSTNAMES: 'preview.example.org',
    TURNSTILE_SITE_KEY: 'site-key', RATE_LIMIT_SECRET: rateKey, REVIEW_LOCAL_SECRET: reviewKey,
    ACCESS_ISSUER: issuer, ACCESS_AUD: 'test-app', ACCESS_MAINTAINERS: 'editor@example.org' };
  const tokens = new Set(['fresh', 'incorrect-host']);
  const worker = createWorker({ clock: () => now, fetchUpstream: async (uri, init) => {
    if (uri === `${issuer}/cdn-cgi/access/certs`) return Response.json({ keys: [jwk] });
    assert.equal(uri, 'https://challenges.cloudflare.com/turnstile/v0/siteverify');
    const token = init.body.get('response');
    assert.equal(init.body.get('remoteip'), '192.0.2.44');
    return Response.json({ success: tokens.delete(token), action: 'ctamap_proposal',
      hostname: token === 'incorrect-host' ? 'elsewhere.example.org' : 'preview.example.org' });
  } });
  const transport = (uri, init) => {
    const request = new Request(uri, init);
    request.headers.set('CF-Connecting-IP', '192.0.2.44');
    Object.defineProperty(request, 'cf', { value: {} });
    return worker.fetch(request, env);
  };
  assert.equal((await api(transport, '/api/config')).turnstileSiteKey, 'site-key');
  assert.equal((await create(transport, { turnstileToken: 'fake' })).error.code, 'challenge_failed');
  assert.equal((await create(transport, { turnstileToken: 'incorrect-host' })).error.code, 'challenge_failed');
  const item = await create(transport, { turnstileToken: 'fresh' });
  assert.equal(item.status, 201);
  assert.equal((await create(transport, { turnstileToken: 'fresh' })).error.code, 'challenge_failed');
  assert.equal((await change(transport, item.proposal.id, 'submit', { revision: 1 }, item.editToken)).status, 200);
  assert.equal((await change(transport, item.proposal.id, 'accept', { revision: 2 }, reviewKey)).status, 403);
  const segment = (value) => Buffer.from(JSON.stringify(value)).toString('base64url');
  async function jwt(extra) {
    const claims = { sub: '1234', iss: issuer, email: 'editor@example.org', aud: ['test-app'], exp: now / 1000 + 60, ...extra };
    const unsigned = `${segment({ alg: 'RS256', kid: 'test-key' })}.${segment(claims)}`;
    const signature = await crypto.subtle.sign('RSASSA-PKCS1-v1_5', pair.privateKey, Buffer.from(unsigned));
    return `${unsigned}.${Buffer.from(signature).toString('base64url')}`;
  }
  const valid = await jwt();
  const tampered = `${valid.slice(0, valid.lastIndexOf('.') + 1)}${'A'.repeat(342)}`;
  for (const assertion of [tampered, await jwt({ aud: ['other'] }), await jwt({ email: 'other@example.org' }), await jwt({ exp: now / 1000 })]) {
    assert.equal((await change(transport, item.proposal.id, 'accept', { revision: 2 }, null, { 'Cf-Access-Jwt-Assertion': assertion })).status, 403);
  }
  assert.equal((await change(transport, item.proposal.id, 'accept', { revision: 2 }, null, { 'Cf-Access-Jwt-Assertion': valid })).status, 200);
});
