// Offline tests for cloud/region-events.mjs (GET /api/v1/events).
//
// All event rows below are verbatim copies of already published rows from
// changes/index.json (source ids named in each fixture). One synthetic row is
// used only as a negative fixture (no bound side, empty province) to prove the
// projection never invents an attribution. No network, no real tree writes.
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { handleRegionEvents } from './region-events.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
const BUILDER = path.join(ROOT, 'tools', 'build_region_event_index.py');
const PYTHON = process.env.CTAMAP_PYTHON || 'python';

// Verbatim published rows (see changes/index.json ids in the comment).
const FIXTURE_EVENTS = [
  // early-1950-1f99ccb7d7
  {"id":"early-1950-1f99ccb7d7","year":1950,"title":"北平改称北京","type":"更名","province":"北京市","name":"北京市","code":"110000","level":"province","source":"R1事件补编；https://beijing.tianditu.gov.cn/tuji/files/mobile/33.jpg；1949年地图已用北京市，仅关联更名后的对象","beforeName":"北平市","beforeCode":"","afterName":"北京市","afterCode":"110000","before":null,"after":{"featureId":"2ffe8b80877f0812a0a5ba3170754588020cfb7bc623cdaa65c50b890d9264bb","code":"110000","name":"北京市","level":"province","provinceCode":"110000","provinceName":"北京市","year":1950,"kind":"直辖市"}},
  // early-1951-8f3b5d8057
  {"id":"early-1951-8f3b5d8057","year":1951,"title":"撤销旅大行署区，设立旅大市。","type":"设立","province":"","name":"旅大市","code":"210200","level":"province","source":"东北人民政府1950年10月5日命令；省份待核；前身名称待核","beforeName":"","beforeCode":"","afterName":"旅大市","afterCode":"210200","before":null,"after":{"featureId":"128c5511bf4d778dcd15008409b2f95dc7634504cf7b4a3f2ce1f6ab324d02cd","code":"210200","name":"旅大市","level":"province","provinceCode":"210200","provinceName":"旅大市","year":1951,"kind":"省"}},
  // early-1952-5df3eba285
  {"id":"early-1952-5df3eba285","year":1952,"title":"恢复威海卫市","type":"更名","province":"山东省","name":"威海卫市","code":"","level":"county","source":"R1事件补编；https://mzj.weihai.gov.cn/art/2024/12/23/art_53829_1604024.html；代码待核；年度快照未检出后继","beforeName":"威海县","beforeCode":"372621","afterName":"威海卫市","afterCode":"","before":{"featureId":"e07854619e102f01b339cab93f57b6fbefc979dcedd4cd2665df4c5221078de3","code":"372621","name":"威海县","level":"county","provinceCode":"370000","provinceName":"山东省","year":1951,"kind":"县"},"after":null},
  // early-1957-ae35493268
  {"id":"early-1957-ae35493268","year":1957,"title":"北京接昌平县及通县七乡","type":"调整","province":"北京市","name":"北京市","code":"110000","level":"province","source":"R1事件补编；https://beijing.tianditu.gov.cn/tuji/files/mobile/35.jpg","beforeName":"昌平县","beforeCode":"132834","afterName":"北京市","afterCode":"110000","before":null,"after":{"featureId":"55141c889be7330823dc0f1b963cf172271297ef4525d0b9ce2b09257fd6d3a9","code":"110000","name":"北京市","level":"province","provinceCode":"110000","provinceName":"北京市","year":1957,"kind":"直辖市"}},
  // modern-EVT-2000-030
  {"id":"modern-EVT-2000-030","year":2001,"title":"巴中地区→巴中市（撤销设立）","type":"撤销设立","province":"四川省","name":"巴中市","code":"511900","level":"prefecture","source":"民政部《2000年县级以上行政区划变更情况》；http://xzqh.mca.gov.cn/description?dcpid=2000","beforeName":"巴中地区","beforeCode":"513700","afterName":"巴中市","afterCode":"511900","before":{"featureId":"94649f8501374814a809d54485983a757308b42359df0306f575efbafc284cbd","code":"513700","name":"巴中地区","level":"prefecture","provinceCode":"510000","provinceName":"四川省","year":2000,"kind":"地区"},"after":{"featureId":"4a97739f7176347c6726c1367c2b3029e418b5652f99fb9e75434a45ae019e52","code":"511900","name":"巴中市","level":"prefecture","provinceCode":"510000","provinceName":"四川省","year":2001,"kind":"地级市"}},
];

// Verbatim published row where the bound before side carries a code the
// declared `beforeCode` text does not (early-1973-c0015294e7).
const BOUND_DIVERGENT_EVENT = {"id":"early-1973-c0015294e7","year":1973,"title":"淮南市向阳区、东风区、红旗区、红卫区更名为田家庵区、大通区、八公山区、谢家集区。","type":"更名","province":"安徽省","name":"田家庵区","code":"340402","level":"county","source":"安徽省革命委员会1972年7月25日批准","beforeName":"红卫区","beforeCode":"","afterName":"田家庵区","afterCode":"340402","before":{"featureId":"5e0bdc2f671627bd8a7aa4f6198f5ba540c2934b842fc4053917fa894a147acb","code":"340404","name":"红卫区","level":"county","provinceCode":"340000","provinceName":"安徽省","year":1972,"kind":"市辖区"},"after":{"featureId":"fa30d65141b21e5fc6aab87e69dc983749d542d91a008fa8edf7eeb866671df1","code":"340402","name":"田家庵区","level":"county","provinceCode":"340000","provinceName":"安徽省","year":1973,"kind":"市辖区"}};

// Negative-only synthetic row: no bound side, no province, no code. It must
// never be attributed to a province or matched by any code/featureId query.
const UNATTRIBUTED_ROW = {
  id: 'synthetic-unbound-0001', year: 1960, title: '未绑定负例', type: '调整',
  province: '', name: '未绑定实体的名称', code: '', level: 'county',
  source: '负例构造，非公开记录', beforeName: '', beforeCode: '', afterName: '', afterCode: '',
  before: null, after: null,
};

const ALL_FIXTURE = [...FIXTURE_EVENTS, UNATTRIBUTED_ROW];

function tempRoot(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-region-events-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function buildIndexFixture(t, events) {
  const dir = tempRoot(t);
  const input = path.join(dir, 'changes.json');
  fs.writeFileSync(input, JSON.stringify(events), 'utf8');
  const out = path.join(dir, 'built');
  const result = spawnSync(PYTHON, ['-B', '-X', 'utf8', BUILDER, '--changes-index', input, '--out', out, '--json'], {
    cwd: ROOT, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024,
  });
  assert.equal(result.status, 0, `builder failed: ${result.stderr || result.stdout}`);
  const v1 = path.join(out, 'v1');
  const index = JSON.parse(fs.readFileSync(path.join(v1, 'index.json'), 'utf8'));
  const shards = new Map();
  for (const shard of index.shards) {
    shards.set(shard.file, fs.readFileSync(path.join(v1, shard.file)));
  }
  return { index, shards };
}

function hashObject(bytes) {
  return { arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) };
}

function bytesEnv(t, events, { withIndex = true, corruptShard = false } = {}) {
  const { index, shards } = buildIndexFixture(t, events);
  const objects = new Map();
  objects.set('changes/index.json', Buffer.from(JSON.stringify(events), 'utf8'));
  if (withIndex) {
    objects.set('region-events/v1/index.json', Buffer.from(JSON.stringify(index), 'utf8'));
    for (const [file, bytes] of shards) {
      let value = bytes;
      if (corruptShard && file.endsWith('00.json')) {
        value = Buffer.from(bytes);
        value[0] = value[0] === 0x7b ? 0x5b : 0x7b;
      }
      objects.set(`region-events/v1/${file}`, value);
    }
  }
  const DATA = { get: async (key) => (objects.has(key) ? hashObject(objects.get(key)) : null) };
  return { env: { DATA }, index };
}

function assetsEnv(objects) {
  return {
    ASSETS: {
      fetch: async (request) => {
        const url = new URL(request.url);
        const key = url.pathname.replace(/^\/+/, '');
        if (!objects.has(key)) return new Response('not found', { status: 404 });
        return new Response(objects.get(key), { status: 200, headers: { 'content-type': 'application/json' } });
      },
    },
  };
}

async function call(env, query, init = {}) {
  const url = `https://example.test/api/v1/events${query ? `?${query}` : ''}`;
  const response = await handleRegionEvents(new Request(url, init), env);
  let body = null;
  try { body = await response.json(); } catch { /* non-JSON body */ }
  return { response, body };
}

test('code query matches a literal published code and labels the side and side years', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const { response, body } = await call(env, 'code=511900');
  assert.equal(response.status, 200);
  assert.equal(body.page.complete, true);
  assert.equal(body.events.length, 1);
  const event = body.events[0];
  assert.equal(event.id, 'modern-EVT-2000-030');
  assert.equal(event.code, '511900');
  assert.equal(event.year, 2001);
  assert.equal(event.match.codeSide, 'subject');
  assert.deepEqual(event.match.codeSides, ['subject', 'after-bound', 'after-declared']);
  assert.deepEqual(event.match.sideYears, { before: 2000, after: 2001 });
  assert.equal(event.when.calendarDate, null);
  assert.equal(event.before.year, 2000);
  assert.equal(event.after.year, 2001);
});

test('code query by a pre-change code hits the before side only, with its own year', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const { body } = await call(env, 'code=513700');
  assert.equal(body.events.length, 1);
  assert.equal(body.events[0].id, 'modern-EVT-2000-030');
  assert.equal(body.events[0].match.codeSide, 'before-bound');
  assert.deepEqual(body.events[0].match.codeSides, ['before-bound', 'before-declared']);
  assert.deepEqual(body.events[0].match.sides, ['before']);
  assert.equal(body.events[0].before.year, 2000);
});

test('code query matches a declared beforeCode even when the side is unbound, labelled declared', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const { body } = await call(env, 'code=132834');
  assert.equal(body.events.length, 1);
  assert.equal(body.events[0].id, 'early-1957-ae35493268');
  assert.equal(body.events[0].match.codeSide, 'before-declared');
  assert.equal(body.events[0].before, null);
});

test('name query finds current and former names, and never matches a substring', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const current = await call(env, 'name=巴中市');
  assert.equal(current.body.events.length, 1);
  assert.equal(current.body.events[0].match.nameMatch, 'subject');

  const former = await call(env, 'name=巴中地区');
  assert.equal(former.body.events.length, 1);
  assert.equal(former.body.events[0].id, 'modern-EVT-2000-030');
  assert.equal(former.body.events[0].match.nameMatch, 'before-declared');

  const partial = await call(env, 'name=巴中');
  assert.equal(partial.response.status, 200);
  assert.equal(partial.body.events.length, 0);
  assert.equal(partial.body.absence.matchedInPublishedIndex, 0);
  assert.equal(partial.body.absence.provenNoAdministrativeChange, false);
});


test('bound-side code/name stays searchable when the declared text is empty', async (t) => {
  const { env } = bytesEnv(t, [...FIXTURE_EVENTS, BOUND_DIVERGENT_EVENT]);
  const byBoundCode = await call(env, 'code=340404');
  assert.equal(byBoundCode.body.events.length, 1);
  const event = byBoundCode.body.events[0];
  assert.equal(event.id, 'early-1973-c0015294e7');
  assert.equal(event.match.codeSide, 'before-bound');
  assert.equal(event.beforeCode, null);
  assert.equal(event.before.code, '340404');
  assert.equal(event.match.sideYears.before, 1972);

  const bySubjectCode = await call(env, 'code=340402');
  assert.equal(bySubjectCode.body.events.length, 1);
  assert.equal(bySubjectCode.body.events[0].id, 'early-1973-c0015294e7');
  assert.ok(bySubjectCode.body.events[0].match.codeSides.includes('subject'));

  const byName = await call(env, 'name=红卫区');
  assert.equal(byName.body.events.length, 1);
  assert.ok(byName.body.events[0].match.nameMatches.includes('before-declared'));
});

test('featureId query only returns events whose bound side carries that exact id', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const { body } = await call(env, 'featureId=94649f8501374814a809d54485983a757308b42359df0306f575efbafc284cbd');
  assert.equal(body.events.length, 1);
  assert.equal(body.events[0].id, 'modern-EVT-2000-030');
  assert.deepEqual(body.events[0].match.sides, ['before']);

  const unknown = await call(env, 'featureId=ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff');
  assert.equal(unknown.body.events.length, 0);
});

test('province query accepts a six digit code or an exact name and filters both sides consistently', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const byCode = await call(env, 'province=510000');
  const byName = await call(env, 'province=四川省');
  assert.deepEqual(byCode.body.events.map((e) => e.id), ['modern-EVT-2000-030']);
  assert.deepEqual(byName.body.events.map((e) => e.id), ['modern-EVT-2000-030']);

  const beijing = await call(env, 'province=110000&fromYear=1950&toYear=1957');
  assert.deepEqual(beijing.body.events.map((e) => e.id), ['early-1950-1f99ccb7d7', 'early-1957-ae35493268']);
});

test('the synthetic unattributed row stays unstated and matches no code/province/featureId query', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const byName = await call(env, 'name=未绑定实体的名称');
  assert.equal(byName.body.events.length, 1);
  const event = byName.body.events[0];
  assert.equal(event.provinceCode, null);
  assert.equal(event.provinceCodeSource, 'unstated');
  assert.equal(event.before, null);
  assert.equal(event.after, null);

  for (const query of ['code=110000', 'province=110000', 'province=北京市', 'featureId=deadbeef']) {
    const { body } = await call(env, query);
    assert.equal(body.events.some((e) => e.id === 'synthetic-unbound-0001'), false, query);
  }
});

test('year and range filters are inclusive and report requested years without published events', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const exact = await call(env, 'year=1951');
  assert.deepEqual(exact.body.events.map((e) => e.id), ['early-1951-8f3b5d8057']);

  const range = await call(env, 'fromYear=1950&toYear=1952');
  assert.deepEqual(range.body.events.map((e) => e.id), ['early-1950-1f99ccb7d7', 'early-1951-8f3b5d8057', 'early-1952-5df3eba285']);

  const empty1965 = await call(env, 'year=1965');
  assert.equal(empty1965.body.events.length, 0);
  assert.deepEqual(empty1965.body.coverage.requestedYearsWithoutPublishedEvents, [1965]);
  assert.deepEqual(empty1965.body.absence.indexScope.requestedYearsWithoutPublishedEvents, [1965]);
  assert.equal(empty1965.body.absence.provenNoAdministrativeChange, false);
});


test('a code prefix or fragment never matches a published code', async (t) => {
  const { env } = bytesEnv(t, [...FIXTURE_EVENTS, BOUND_DIVERGENT_EVENT]);
  for (const query of ['code=340400', 'code=34040', 'code=110', 'code=3404']) {
    const { response, body } = await call(env, query);
    if (response.status === 400) continue; // malformed (not six digits) is rejected outright
    assert.equal(response.status, 200, query);
    assert.equal(body.events.length, 0, query);
    assert.equal(body.absence.provenNoAdministrativeChange, false, query);
  }
  // six-digit but absent -> explicit absence, never "0 changes happened"
  const absent = await call(env, 'code=999999');
  assert.equal(absent.response.status, 200);
  assert.equal(absent.body.events.length, 0);
  assert.equal(absent.body.page.complete, true);
  assert.equal(absent.body.page.candidateCount, 0);
  assert.equal(absent.body.absence.provenNoAdministrativeChange, false);
  assert.equal(absent.body.absence.matchedInPublishedIndex, 0);
});

test('coverage reports the full missing-year set, not just the requested year', async (t) => {
  const { env } = bytesEnv(t, FIXTURE_EVENTS);
  const { body } = await call(env, 'province=110000');
  assert.deepEqual(body.coverage.eventYears.missingYears,
    Array.from({ length: 2026 - 1949 + 1 }, (_, i) => 1949 + i)
      .filter((year) => ![1950, 1951, 1952, 1957, 2001].includes(year)));
  assert.deepEqual(body.coverage.requestedYearsWithoutPublishedEvents, []);
  assert.ok(body.resultNotice.includes('year'));
});

test('unknown or pre-1949 years are rejected rather than silently widened', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  for (const query of ['year=2027', 'year=2028', 'fromYear=1948&toYear=1955', 'toYear=1900', 'year=abcd']) {
    const { response } = await call(env, query);
    assert.equal(response.status, 400, query);
  }
  const y1949 = await call(env, 'fromYear=1949&toYear=1950');
  assert.equal(y1949.response.status, 200);
  assert.equal(y1949.body.events.length, 1);
  assert.deepEqual(y1949.body.coverage.requestedYearsWithoutPublishedEvents, [1949]);
});

test('level and type narrow without satisfying the selector requirement', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const mixed = await call(env, 'level=prefecture&fromYear=1949&toYear=2026');
  assert.deepEqual(mixed.body.events.map((e) => e.id), ['modern-EVT-2000-030']);
  const typed = await call(env, 'type=更名&fromYear=1949&toYear=2026');
  assert.deepEqual(typed.body.events.map((e) => e.id), ['early-1950-1f99ccb7d7', 'early-1952-5df3eba285']);
  for (const query of ['level=province', 'type=更名', 'limit=5']) {
    const { response } = await call(env, query);
    assert.equal(response.status, 400, query);
  }
});

test('cursor pagination walks a stable order without gaps or duplicates and is query-bound', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const seen = [];
  let cursor = null;
  let pages = 0;
  let guard = 0;
  do {
    const query = `province=110000&fromYear=1949&toYear=2026&limit=1${cursor ? `&cursor=${cursor}` : ''}`;
    const { response, body } = await call(env, query);
    assert.equal(response.status, 200);
    pages += 1;
    seen.push(...body.events.map((e) => e.id));
    cursor = body.page.nextCursor;
    assert.equal(body.page.returned, cursor === null ? body.page.returned : 1);
    guard += 1;
    assert.ok(guard < 10, 'pagination must terminate');
  } while (cursor);
  assert.deepEqual(seen, ['early-1950-1f99ccb7d7', 'early-1957-ae35493268']);
  assert.equal(pages, 2);

  const first = await call(env, 'province=110000&limit=1');
  const goodCursor = first.body.page.nextCursor;
  assert.ok(goodCursor);
  // Same cursor against a different query must fail loudly, not skip rows.
  const mismatched = await call(env, `code=110000&limit=1&cursor=${encodeURIComponent(goodCursor)}`);
  assert.equal(mismatched.response.status, 400);
  assert.equal(mismatched.body.code, 'invalid_cursor');

  // Tampered / non-canonical cursors are rejected.
  for (const bad of ['not-a-cursor', 'eyJ2IjoyfQ', `${goodCursor}x`]) {
    const { response } = await call(env, `province=110000&limit=1&cursor=${encodeURIComponent(bad)}`);
    assert.equal(response.status, 400, bad);
  }
});

test('a cursor is bound to the content digest, so a revised index invalidates it', async (t) => {
  const objectsA = new Map();
  objectsA.set('changes/index.json', Buffer.from(JSON.stringify(FIXTURE_EVENTS), 'utf8'));
  const first = await call(assetsEnv(objectsA), 'province=110000&limit=1');
  assert.equal(first.body.page.hasMore, true);
  const oldCursor = first.body.page.nextCursor;

  // Same row count, revised content: the old cursor must not resume.This is
  // the degraded-mode analogue of an index rebuild of equal length.
  const revised = FIXTURE_EVENTS.map((event) => ({ ...event }));
  revised[1] = { ...revised[1], title: '差异标题（修订版）' };
  const objectsB = new Map();
  objectsB.set('changes/index.json', Buffer.from(JSON.stringify(revised), 'utf8'));
  const stale = await call(assetsEnv(objectsB), `province=110000&limit=1&cursor=${encodeURIComponent(oldCursor)}`);
  assert.equal(stale.response.status, 400);
  assert.equal(stale.body.code, 'invalid_cursor');

  // Indexed mode binds the cursor to the source digest too.
  const { env: envA, index: indexA } = bytesEnv(t, ALL_FIXTURE);
  const pageA = await call(envA, 'province=110000&limit=1');
  assert.equal(pageA.body.page.hasMore, true);
  const cursorA = pageA.body.page.nextCursor;
  const { env: envB } = bytesEnv(t, [...FIXTURE_EVENTS, {
    id: 'early-1950-alt-000001', year: 1950, title: '等长替换负例', type: '调整',
    province: '北京市', name: '北京市', code: '110000', level: 'province', source: '负例替换',
    beforeName: '', beforeCode: '', afterName: '北京市', afterCode: '110000',
    before: null, after: null,
  }]);
  assert.ok(indexA.version);
  const staleIndexed = await call(envB, `province=110000&limit=1&cursor=${encodeURIComponent(cursorA)}`);
  assert.equal(staleIndexed.response.status, 400);
  assert.equal(staleIndexed.body.code, 'invalid_cursor');
});

test('degraded mode reads only the published static changes index and declares its bounds', async (t) => {
  const objects = new Map();
  objects.set('changes/index.json', Buffer.from(JSON.stringify(FIXTURE_EVENTS), 'utf8'));
  const env = assetsEnv(objects);
  const { response, body } = await call(env, 'code=511900');
  assert.equal(response.status, 200);
  assert.equal(body.coverage.mode, 'degraded');
  assert.equal(body.coverage.degraded, true);
  assert.equal(body.coverage.indexVersion, null);
  assert.equal(body.events.length, 1);
  assert.equal(body.events[0].id, 'modern-EVT-2000-030');
  assert.ok(body.coverage.notes.some((note) => note.includes('退化模式')));

  // Degraded pagination still uses a bound cursor.
  const page1 = await call(env, 'province=110000&limit=1');
  assert.equal(page1.body.page.hasMore, true);
  const page2 = await call(env, `province=110000&limit=1&cursor=${encodeURIComponent(page1.body.page.nextCursor)}`);
  assert.equal(page2.body.events.length, 1);
  assert.notEqual(page2.body.events[0].id, page1.body.events[0].id);
});

test('missing source is 503, never an empty 200 claiming zero events', async () => {
  const { response, body } = await call({}, 'code=110000');
  assert.equal(response.status, 503);
  assert.equal(body.ok, false);
  assert.equal(body.code, 'event_index_unavailable');
  assert.equal(body.events, undefined);
});

test('ASSETS takes precedence and a corrupt shard fails closed', async (t) => {
  const { index, shards } = buildIndexFixture(t, ALL_FIXTURE);
  const objects = new Map();
  objects.set('region-events/v1/index.json', Buffer.from(JSON.stringify(index), 'utf8'));
  for (const [file, bytes] of shards) objects.set(`region-events/v1/${file}`, bytes);
  const assetsResult = await call(assetsEnv(objects), 'code=511900');
  assert.equal(assetsResult.response.status, 200);
  assert.equal(assetsResult.body.coverage.mode, 'indexed');

  // Flipping one byte in a shard must fail closed, never serve a corrupt row.
  const corrupt = new Map(objects);
  const firstKey = [...corrupt.keys()].find((key) => key.endsWith('shards/00.json'));
  const damaged = Buffer.from(corrupt.get(firstKey));
  damaged[damaged.length - 2] = damaged[damaged.length - 2] === 0x7d ? 0x5d : 0x7d;
  corrupt.set(firstKey, damaged);
  const corrupted = await call(assetsEnv(corrupt), 'code=511900');
  assert.equal(corrupted.response.status, 503);
  assert.equal(corrupted.body.ok, false);
  assert.equal(corrupted.body.code, 'event_index_corrupt');
});

test('parameter hygiene: duplicates, unknown keys, malformed values and wrong methods', async (t) => {
  const { env } = bytesEnv(t, ALL_FIXTURE);
  const cases = [
    ['code=110000&code=110000', 400],
    ['code=110000&foo=1', 400],
    ['code=11000', 400],
    ['code=1100000', 400],
    ['name=', 400],
    ['name=%20%20', 400],
    ['province=11', 400],
    ['featureId=a b', 400],
    ['year=1950&fromYear=1949', 400],
    ['fromYear=1960&toYear=1950', 400],
    ['limit=0', 400],
    ['limit=101', 400],
    ['limit=abc', 400],
  ];
  for (const [query, status] of cases) {
    const { response } = await call(env, query);
    assert.equal(response.status, status, query);
  }
  const post = await call(env, 'code=110000', { method: 'POST' });
  assert.equal(post.response.status, 405);
  assert.equal(post.response.headers.get('allow'), 'GET');

  const page = await call(env, 'code=110000&limit=100');
  assert.equal(page.response.status, 200);
  assert.equal(page.response.headers.get('x-ctamap-event-mode'), 'indexed');
});

test('unknown route paths return 404 from the handler itself', async () => {
  const response = await handleRegionEvents(new Request('https://example.test/api/v1/other?code=110000'), {});
  assert.equal(response.status, 404);
});

test('response never leaks unpublished/unattributed province values for the real rows', async (t) => {
  const { env } = bytesEnv(t, FIXTURE_EVENTS);
  const { body } = await call(env, 'year=1951');
  const row = body.events.find((e) => e.id === 'early-1951-8f3b5d8057');
  assert.ok(row);
  // province text was empty on the published event; the code comes from the
  // bound after side only, with provenance recorded.
  assert.equal(row.province, null);
  assert.equal(row.provinceCode, '210200');
  assert.equal(row.provinceCodeSource, 'bound-side');
  assert.equal(row.provinceName, '旅大市');
});

test('the source builder rejects leaked private paths and non-array input', (t) => {
  const dir = tempRoot(t);
  const leaky = path.join(dir, 'leaky.json');
  fs.writeFileSync(leaky, JSON.stringify([
    { ...FIXTURE_EVENTS[0], source: 'seen at D:\\private\\file.xlsx' },
  ]), 'utf8');
  const leakResult = spawnSync(PYTHON, ['-B', '-X', 'utf8', BUILDER, '--changes-index', leaky, '--out', path.join(dir, 'out1')], {
    cwd: ROOT, encoding: 'utf8',
  });
  assert.notEqual(leakResult.status, 0);
  assert.match(leakResult.stdout, /source_leak/);

  const notArray = path.join(dir, 'obj.json');
  fs.writeFileSync(notArray, JSON.stringify({ rows: [] }), 'utf8');
  const shapeResult = spawnSync(PYTHON, ['-B', '-X', 'utf8', BUILDER, '--changes-index', notArray, '--out', path.join(dir, 'out2')], {
    cwd: ROOT, encoding: 'utf8',
  });
  assert.notEqual(shapeResult.status, 0);
  assert.match(shapeResult.stdout, /source_invalid/);
});
