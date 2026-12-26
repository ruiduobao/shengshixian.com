// Real-published-data checks for GET /api/v1/events.
//
// Requires two explicit paths (never discovered implicitly, never written):
//   CTAMAP_REGION_EVENT_INDEX_DIR   directory holding v1/index.json + v1/shards/
//   CTAMAP_REGION_EVENT_CHANGES     published changes/index.json
// Without them every test here is skipped, so `node --test` over the tree
// stays data-independent. No network, no real tree writes (temp dirs only).
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { handleRegionEvents } from './region-events.mjs';

const INDEX_DIR = process.env.CTAMAP_REGION_EVENT_INDEX_DIR || '';
const CHANGES = process.env.CTAMAP_REGION_EVENT_CHANGES || '';
const enabled = Boolean(INDEX_DIR && CHANGES
  && fs.existsSync(path.join(INDEX_DIR, 'v1', 'index.json'))
  && fs.existsSync(CHANGES));

function bytesObject(buffer) {
  return { arrayBuffer: async () => buffer.buffer.slice(buffer.byteOffset, buffer.byteOffset + buffer.byteLength) };
}

function loadIndexedEnv(indexDir) {
  const root = path.join(indexDir, 'v1');
  const objects = new Map();
  objects.set('region-events/v1/index.json', fs.readFileSync(path.join(root, 'index.json')));
  const index = JSON.parse(objects.get('region-events/v1/index.json').toString('utf8'));
  for (const shard of index.shards) {
    objects.set(`region-events/v1/${shard.file}`, fs.readFileSync(path.join(root, shard.file)));
  }
  return {
    index,
    env: {
      DATA: {
        get: async (key) => (objects.has(key) ? bytesObject(objects.get(key)) : null),
      },
    },
    objects,
  };
}

function assetsEnvFromMap(objects) {
  return {
    ASSETS: {
      fetch: async (request) => {
        const key = new URL(request.url).pathname.replace(/^\/+/, '');
        if (!objects.has(key)) return new Response('not found', { status: 404 });
        return new Response(objects.get(key), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        });
      },
    },
  };
}

async function call(env, query) {
  const url = `https://example.test/api/v1/events${query ? `?${query}` : ''}`;
  const response = await handleRegionEvents(new Request(url), env);
  return { response, body: await response.json() };
}

test('real index: code query for a published prefecture event', { skip: !enabled }, async () => {
  const { env, index } = loadIndexedEnv(INDEX_DIR);
  assert.equal(index.source.eventCount, index.rowCount);
  const { response, body } = await call(env, 'code=511900');
  assert.equal(response.status, 200);
  assert.equal(body.coverage.mode, 'indexed');
  assert.ok(body.events.some((event) => event.id === 'modern-EVT-2000-030'));
  for (const event of body.events) {
    assert.equal(event.year, event.when.year);
    assert.equal(event.when.calendarDate, null);
  }
});

test('real index: page through every event with limit=100 and verify totals', { skip: !enabled }, async () => {
  const { env, index } = loadIndexedEnv(INDEX_DIR);
  const seen = new Set();
  let cursor = null;
  let pages = 0;
  let shardReadsTotal = 0;
  let sumScanned = 0;
  do {
    const query = `fromYear=1949&toYear=2026&limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`;
    const { response, body } = await call(env, query);
    assert.equal(response.status, 200, `page ${pages}`);
    for (const event of body.events) {
      assert.equal(seen.has(event.id), false, `duplicate event ${event.id}`);
      seen.add(event.id);
    }
    shardReadsTotal += body.page.shardReads;
    sumScanned += body.page.scanned;
    cursor = body.page.nextCursor;
    pages += 1;
    assert.ok(pages <= 40, `pagination did not terminate: ${pages}`);
    if (cursor === null) assert.equal(body.page.complete, true);
  } while (cursor);
  assert.equal(seen.size, index.rowCount);
  // Bounded reads: 10 shards total, so a full walk must not exceed ~2 per page.
  assert.ok(shardReadsTotal <= 10 + pages, `shard reads unbounded: ${shardReadsTotal} over ${pages} pages`);
  assert.ok(sumScanned >= index.rowCount);
});

test('real index: name alias query folds into the same event', { skip: !enabled }, async () => {
  const { env } = loadIndexedEnv(INDEX_DIR);
  const former = await call(env, 'name=巴中地区');
  const current = await call(env, 'name=巴中市');
  assert.ok(former.body.events.some((event) => event.id === 'modern-EVT-2000-030'));
  assert.ok(current.body.events.some((event) => event.id === 'modern-EVT-2000-030'));
  const event = former.body.events.find((item) => item.id === 'modern-EVT-2000-030');
  assert.ok(event.match.nameMatches.includes('before-declared'));
});


test('real index: bound before code is found even when beforeCode text is empty', { skip: !enabled }, async () => {
  const { env } = loadIndexedEnv(INDEX_DIR);
  const { body } = await call(env, 'code=340404');
  const event = body.events.find((item) => item.id === 'early-1973-c0015294e7');
  assert.ok(event, 'bound before code 340404 must resolve');
  assert.equal(event.beforeCode, null);
  assert.equal(event.before.code, '340404');
  assert.equal(event.match.codeSide, 'before-bound');
});

test('real index: a missing year is explicit, and 1949 baseline never appears', { skip: !enabled }, async () => {
  const { env, index } = loadIndexedEnv(INDEX_DIR);
  assert.deepEqual(index.coverage.eventYears.missingYears, [1949]);
  const q1949 = await call(env, 'year=1949');
  assert.equal(q1949.response.status, 200);
  assert.equal(q1949.body.events.length, 0);
  assert.deepEqual(q1949.body.coverage.requestedYearsWithoutPublishedEvents, [1949]);
  assert.equal(q1949.body.absence.provenNoAdministrativeChange, false);
});

test('real degraded mode matches indexed mode for the same query', { skip: !enabled }, async () => {
  const raw = fs.readFileSync(CHANGES);
  const state = JSON.parse(raw.toString('utf8'));
  // Use the small real slice that includes modern-EVT-2000-030 and early rows.
  const ids = new Set(['early-1950-1f99ccb7d7', 'early-1951-8f3b5d8057', 'early-1952-5df3eba285',
    'early-1957-ae35493268', 'modern-EVT-2000-030']);
  const slice = state.filter((row) => ids.has(row.id));
  const objects = new Map();
  objects.set('changes/index.json', Buffer.from(JSON.stringify(slice), 'utf8'));
  const env = assetsEnvFromMap(objects);
  const { response, body } = await call(env, 'province=四川省');
  assert.equal(response.status, 200);
  assert.equal(body.coverage.mode, 'degraded');
  assert.deepEqual(body.events.map((event) => event.id), ['modern-EVT-2000-030']);

  // Same-length revised content invalidates an old degraded cursor.
  const page1 = await call(env, 'province=110000&limit=1');
  assert.equal(page1.body.page.hasMore, true);
  const revised = slice.map((row) => ({ ...row }));
  revised[0] = { ...revised[0], title: `${revised[0].title}（修订）` };
  const revisedBytes = Buffer.from(JSON.stringify(revised), 'utf8');
  assert.notEqual(revisedBytes.toString('utf8'), JSON.stringify(slice));
  const revisedEnv = assetsEnvFromMap(new Map([['changes/index.json', revisedBytes]]));
  const stale = await call(revisedEnv, `province=110000&limit=1&cursor=${encodeURIComponent(page1.body.page.nextCursor)}`);
  assert.equal(stale.response.status, 400);
  assert.equal(stale.body.code, 'invalid_cursor');
});

test('real degraded mode scans the whole published changes index within bounds', { skip: !enabled }, async () => {
  const objects = new Map([['changes/index.json', fs.readFileSync(CHANGES)]]);
  const env = assetsEnvFromMap(objects);
  const total = JSON.parse(fs.readFileSync(CHANGES, 'utf8')).length;
  const seen = new Set();
  let cursor = null;
  let pages = 0;
  do {
    const query = `fromYear=1949&toYear=2026&limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`;
    const { response, body } = await call(env, query);
    assert.equal(response.status, 200);
    for (const event of body.events) {
      assert.equal(seen.has(event.id), false, `duplicate ${event.id}`);
      seen.add(event.id);
    }
    cursor = body.page.nextCursor;
    pages += 1;
    assert.ok(pages <= Math.ceil(total / 100) + 2, `degraded pagination did not terminate: ${pages}`);
  } while (cursor);
  assert.equal(seen.size, total);
});

test('real index: version swap invalidates an in-flight indexed cursor', { skip: !enabled }, async () => {
  const { env, objects, index } = loadIndexedEnv(INDEX_DIR);
  const page1 = await call(env, 'province=110000&limit=1');
  assert.equal(page1.body.page.hasMore, true);
  const cursor = page1.body.page.nextCursor;

  // Build an alternated copy that keeps the same row count and shard layout
  // but a different source digest; only index.json version/sha change.
  const alt = new Map(objects);
  const altIndex = JSON.parse(JSON.stringify(index));
  altIndex.version = `${index.version}-rev`;
  altIndex.source.sha256 = '0'.repeat(64);
  alt.set('region-events/v1/index.json', Buffer.from(JSON.stringify(altIndex), 'utf8'));
  const altEnv = assetsEnvFromMap(alt);
  const stale = await call(altEnv, `province=110000&limit=1&cursor=${encodeURIComponent(cursor)}`);
  assert.equal(stale.response.status, 400);
  assert.equal(stale.body.code, 'invalid_cursor');

  // The fresh query on the revised index still works.
  const fresh = await call(altEnv, 'province=110000&limit=1');
  assert.equal(fresh.response.status, 200);
  assert.equal(fresh.body.page.returned, 1);
});

test('real index: shard read budget is respected for a sparse province query', { skip: !enabled }, async () => {
  const { env } = loadIndexedEnv(INDEX_DIR);
  const { body } = await call(env, 'province=130000&limit=100');
  assert.equal(body.page.limit, 100);
  assert.ok(body.page.shardReads <= 4, `shard reads ${body.page.shardReads}`);
  assert.ok(body.page.candidateCount > 0);
  if (body.page.hasMore) assert.ok(body.page.nextCursor);
});
