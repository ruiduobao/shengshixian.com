import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';

import {
  startPreviewServer, applySqlMigrations, splitSqlStatements, openPreviewDatabase,
  validatePublicOrigin, validateDevOrigin, hostHeaderIsLoopback, mapLoopbackOrigin,
  verifyCoreSchema,
} from './preview-worker.mjs';
import { createAssetsAdapter, createDataBucket, createRegionEventsBucket } from './preview-static.mjs';
import { validateProxyOrigin, inspectReadProxy, READ_PROXY_ROUTES } from './preview-proxy.mjs';

function sha256(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

function writeFile(filePath, content) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, content);
}

function regionEventsFixture(dir) {
  const row = {
    schema: 'ctamap.region-event.v1',
    ordinal: 0,
    id: 'test-1950-rename',
    year: 1950,
    type: '更名',
    title: '北平改称北京',
    level: 'province',
    name: '北京市',
    code: '110000',
    province: '北京市',
    provinceCode: '110000',
    provinceName: '北京市',
    provinceCodeSource: 'bound-side',
    beforeName: '北平市',
    beforeCode: null,
    afterName: '北京市',
    afterCode: '110000',
    source: '本地测试样例',
    before: null,
    after: {
      featureId: 'f'.repeat(64),
      code: '110000',
      name: '北京市',
      level: 'province',
      provinceCode: '110000',
      provinceName: '北京市',
      year: 1950,
      kind: '直辖市',
    },
    when: {
      year: 1950,
      basis: 'first-annual-snapshot-after-change',
      calendarDate: null,
      note: '测试样例',
    },
    identityBinding: { before: false, after: true, both: false, neither: false },
  };
  const shardText = JSON.stringify({ schema: 'ctamap.region-event-shard.v1', rows: [row] });
  const shardBytes = Buffer.from(shardText, 'utf8');
  const index = {
    schema: 'ctamap.region-event-index.v1',
    indexVersion: 'v1',
    version: 'v1-test',
    rowCount: 1,
    selectors: {
      codes: { '110000': [0] },
      names: { '北京市': [0] },
      featureIds: { ['f'.repeat(64)]: [0] },
      provinceCodes: { '110000': [0] },
      provinceNames: { '北京市': [0] },
      years: { '1950': [0] },
    },
    shards: [{
      key: 'region-events/v1/shards/00.json',
      file: 'shards/00.json',
      first: 0,
      count: 1,
      firstYear: 1950,
      lastYear: 1950,
      bytes: shardBytes.length,
      sha256: sha256(shardBytes),
    }],
    coverage: {
      eventYears: { first: 1950, last: 1950, years: [1950], missingYears: [] },
      sideBinding: { before: 0, after: 1, both: 0, neither: 0 },
      notes: [],
    },
  };
  writeFile(path.join(dir, 'v1', 'index.json'), JSON.stringify(index));
  writeFile(path.join(dir, 'v1', 'shards', '00.json'), shardText);
}

function createFixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-preview-test-'));
  const dirs = {
    root,
    dist: path.join(root, 'dist'),
    publicDir: path.join(root, 'public'),
    changesDir: path.join(root, 'changes'),
    changesIndex: path.join(root, 'changes-index.json'),
    regionEvents: path.join(root, 'region-events'),
    searchHistory: path.join(root, 'search-history'),
    dataRoot: path.join(root, 'data'),
  };
  writeFile(path.join(dirs.dist, 'index.html'),
    '<!doctype html><html><body><div id="app">preview</div><script src="/assets/app.js"></script></body></html>');
  writeFile(path.join(dirs.dist, 'assets', 'app.js'), 'console.log("preview");');
  writeFile(path.join(dirs.dist, 'assets', 'style.css'), 'body{color:#111}');
  writeFile(path.join(dirs.dist, 'assets', 'notes.json'), '{"dist":true}');
  writeFile(path.join(dirs.dist, 'secret.sql'), 'CREATE TABLE secret(x);');
  writeFile(path.join(dirs.dist, '.env'), 'SECRET=1');
  writeFile(path.join(dirs.publicDir, 'home', 'map', '1949.json'), '{"year":1949,"from":"baseline"}');
  writeFile(path.join(dirs.publicDir, 'home', 'map', 'notes.txt'), 'not allowed');
  writeFile(path.join(dirs.publicDir, 'overview', '2026', 'province.json'), '{"year":2026,"from":"baseline"}');
  writeFile(path.join(dirs.publicDir, 'overview', '2026', 'notes.txt'), 'not allowed');
  writeFile(path.join(dirs.changesDir, 'index.json'), '{"source":"changes-dir"}');
  writeFile(path.join(dirs.changesDir, 'diffs', '2026.json'), '[{"id":"diff-1"}]');
  writeFile(dirs.changesIndex, '{"source":"explicit-changes-index"}');
  regionEventsFixture(dirs.regionEvents);
  const historySha = 'b'.repeat(64);
  writeFile(path.join(dirs.searchHistory, historySha, 'manifest.json'), '{"schema":"test-history"}');
  writeFile(path.join(dirs.searchHistory, historySha, 'objects', `${'c'.repeat(64)}.json`), '{"rows":[]}');
  writeFile(path.join(dirs.dataRoot, 'manifest.json'), '{"years":[2026]}');
  writeFile(path.join(dirs.dataRoot, 'native-features', 'index.json'), '{"schemaVersion":1}');
  writeFile(path.join(dirs.dataRoot, 'packages', '2026', 'catalog.json'), '{"year":2026}');
  writeFile(path.join(dirs.dataRoot, 'secret.txt'), 'nope');
  dirs.historySha = historySha;
  return dirs;
}

function startMockUpstream() {
  const records = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (chunk) => chunks.push(chunk));
    req.on('end', () => {
      records.push({
        method: req.method,
        url: req.url,
        headers: { ...req.headers },
        body: Buffer.concat(chunks).toString('utf8'),
      });
      let body = JSON.stringify({ mock: true, method: req.method, url: req.url });
      const contentType = 'application/json; charset=utf-8';
      if (req.url.startsWith('/api/download')) {
        body = 'fake-download-bytes';
      }
      res.writeHead(200, {
        'Content-Type': contentType,
        'Content-Length': String(Buffer.byteLength(body)),
        'X-Mock-Upstream': '1',
      });
      if (req.method === 'HEAD') res.end();
      else res.end(body);
    });
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        origin: `http://127.0.0.1:${port}`,
        port,
        records,
        reset() { records.length = 0; },
        close() { return new Promise((done) => server.close(done)); },
      });
    });
  });
}

function rawRequest(port, rawPath, options = {}) {
  return new Promise((resolve, reject) => {
    const method = options.method || 'GET';
    const headers = { ...(options.headers || {}) };
    let payload = null;
    if (options.body !== undefined && options.body !== null) {
      payload = Buffer.isBuffer(options.body) ? options.body : Buffer.from(String(options.body));
      if (headers['Content-Length'] === undefined && headers['content-length'] === undefined) {
        headers['Content-Length'] = String(payload.length);
      }
    }
    const req = http.request({
      host: '127.0.0.1',
      port,
      path: rawPath,
      method,
      headers,
      agent: false,
    }, (res) => {
      const chunks = [];
      res.on('data', (chunk) => chunks.push(chunk));
      res.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8');
        resolve({ status: res.statusCode, headers: res.headers, text });
      });
    });
    req.on('error', reject);
    if (payload) req.write(payload);
    req.end();
  });
}

async function startPreview(dirs, mock, extra = {}) {
  const controller = await startPreviewServer({
    port: 0,
    dist: dirs.dist,
    baselinePublic: dirs.publicDir,
    changesDir: dirs.changesDir,
    changesIndexFile: dirs.changesIndex,
    regionEventsDir: dirs.regionEvents,
    searchHistoryDir: dirs.searchHistory,
    proxyOrigin: mock ? mock.origin : undefined,
    noProxy: !mock,
    ...extra,
  });
  return { controller, base: controller.info.url.replace(/\/$/, ''), port: controller.info.port };
}

function cleanup(root) {
  try { fs.rmSync(root, { recursive: true, force: true }); } catch { /* ignore */ }
}

test('static dist, baseline supplement, changes and sensitive path isolation', async (t) => {
  const dirs = createFixture();
  const mock = await startMockUpstream();
  const { controller, port } = await startPreview(dirs, mock);
  t.after(async () => { await controller.close(); await mock.close(); cleanup(dirs.root); });

  let res = await rawRequest(port, '/');
  assert.equal(res.status, 200);
  assert.match(res.headers['content-type'], /^text\/html/);
  assert.match(res.text, /preview/);

  res = await rawRequest(port, '/assets/app.js');
  assert.equal(res.status, 200);
  assert.match(res.headers['content-type'], /^text\/javascript/);
  assert.match(res.text, /console\.log\("preview"\)/);

  res = await rawRequest(port, '/favicon.svg');
  assert.equal(res.status, 404);

  // Sensitive dist files are never served (extension/dotfile allowlist).
  for (const bad of ['/secret.sql', '/.env']) {
    res = await rawRequest(port, bad);
    assert.equal(res.status, 404, bad);
  }
  res = await rawRequest(port, '/cloud/worker.mjs');
  assert.equal(res.status, 404);
  res = await rawRequest(port, '/assets/..%2f..%2fsecret.sql');
  assert.ok([400, 403, 404].includes(res.status), `traversal status ${res.status}`);
  assert.doesNotMatch(res.text, /CREATE TABLE secret/);

  // Baseline public is restricted to /home/map/*.json and /overview/*.json.
  res = await rawRequest(port, '/home/map/1949.json');
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(res.text), { year: 1949, from: 'baseline' });
  res = await rawRequest(port, '/home/map/notes.txt');
  assert.equal(res.status, 404);
  res = await rawRequest(port, '/overview/2026/province.json');
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(res.text), { year: 2026, from: 'baseline' });
  res = await rawRequest(port, '/overview/2026/notes.txt');
  assert.equal(res.status, 404);
  res = await rawRequest(port, '/overview/2026/..%2f..%2fhome%2fmap%2f1949.json');
  assert.ok([400, 403, 404].includes(res.status), `overview traversal status ${res.status}`);
  assert.equal(res.text.includes('baseline'), false);

  // Changes: explicit index file wins for index.json; changes dir supplies diffs.
  res = await rawRequest(port, '/changes/index.json');
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(res.text), { source: 'explicit-changes-index' });
  res = await rawRequest(port, '/changes/diffs/2026.json');
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(res.text), [{ id: 'diff-1' }]);
  for (const bad of ['/changes/diffs/1949.json', '/changes/diffs/2027.json', '/changes/other.json']) {
    res = await rawRequest(port, bad);
    assert.equal(res.status, 404, bad);
  }

  // Region events are read by the real Worker handler from the whitelisted dir.
  mock.reset();
  res = await rawRequest(port, '/api/v1/events?code=110000&year=1950');
  assert.equal(res.status, 200);
  const events = JSON.parse(res.text);
  assert.equal(events.ok, true);
  assert.equal(events.schema, 'ctamap.region-events.response.v1');
  assert.equal(events.events.length, 1);
  assert.equal(events.events[0].title, '北平改称北京');
  assert.equal(mock.records.length, 0);

  // Region query has no local data root: explicit structured missing answer,
  // never fabricated and never proxied.
  res = await rawRequest(port, '/api/v1/regions?year=2026&level=province&province=110000');
  assert.ok([404, 503].includes(res.status), `regions status ${res.status}`);
  const missingRegions = JSON.parse(res.text);
  assert.equal(missingRegions.ok, false);
  assert.equal(missingRegions.code, 'not_built');
  assert.equal(mock.records.length, 0);
});

test('read proxy whitelist forwards only GET/HEAD with allowlisted query and safe headers', async (t) => {
  const dirs = createFixture();
  const mock = await startMockUpstream();
  const { controller, port, base } = await startPreview(dirs, mock);
  t.after(async () => { await controller.close(); await mock.close(); cleanup(dirs.root); });

  mock.reset();
  let res = await rawRequest(port, '/api/years', {
    headers: {
      Cookie: 'ctamap_session=secret',
      Authorization: 'Bearer secret-token',
      'X-Review-Token': 'secret',
      Origin: 'http://evil.example',
      Referer: 'http://evil.example/x',
      Accept: 'application/json',
    },
  });
  assert.equal(res.status, 200);
  assert.equal(res.headers['x-ctamap-preview-proxy'], 'read-whitelist');
  assert.equal(JSON.parse(res.text).mock, true);
  assert.equal(mock.records.length, 1);
  const seen = mock.records[0];
  assert.equal(seen.method, 'GET');
  assert.equal(seen.url, '/api/years');
  assert.equal(seen.headers.cookie, undefined);
  assert.equal(seen.headers.authorization, undefined);
  assert.equal(seen.headers['x-review-token'], undefined);
  assert.equal(seen.headers.origin, undefined);
  assert.equal(seen.headers.referer, undefined);
  assert.equal(seen.headers.accept, 'application/json');

  const allowed = [
    '/api/catalog?year=2026',
    '/api/search?year=2026&q=' + encodeURIComponent('北京市'),
    '/api/features?year=2026&level=province&province=110000',
    '/api/native-features?year=2026&level=province&province=110000&featureId=abc',
    '/api/native-features-meta?year=2026&level=province&province=110000',
    '/api/topology?year=2026&level=province&province=110000',
    '/api/files?year=2026&format=geojson',
    '/api/download?year=2026&format=geojson',
  ];
  for (const target of allowed) {
    mock.reset();
    res = await rawRequest(port, target);
    assert.equal(res.status, 200, target);
    assert.equal(mock.records.length, 1, target);
    assert.equal(mock.records[0].method, 'GET', target);
    const seenUrl = new URL(mock.records[0].url, base);
    const targetUrl = new URL(target, base);
    assert.equal(seenUrl.pathname, targetUrl.pathname, target);
    for (const [key, value] of targetUrl.searchParams) {
      assert.equal(seenUrl.searchParams.get(key), value, `${target} ${key}`);
    }
  }

  mock.reset();
  res = await rawRequest(port, '/api/files?year=2026&format=geojson', { method: 'HEAD' });
  assert.equal(res.status, 200);
  assert.equal(res.text, '');
  assert.equal(mock.records[0].method, 'HEAD');
});

test('proxy never forwards POST/private/login/unknown params and keeps Worker routes local', async (t) => {
  const dirs = createFixture();
  const mock = await startMockUpstream();
  const { controller, port } = await startPreview(dirs, mock);
  t.after(async () => { await controller.close(); await mock.close(); cleanup(dirs.root); });

  mock.reset();
  // Writes are never forwarded; they either reach the real Worker (405/404) or fail locally.
  for (const [method, target] of [
    ['POST', '/api/years'],
    ['POST', '/api/catalog?year=2026'],
    ['POST', '/api/features?year=2026&level=province&province=110000'],
    ['POST', '/api/download?year=2026&format=geojson'],
    ['PUT', '/api/years'],
    ['DELETE', '/api/years'],
  ]) {
    const res = await rawRequest(port, target, {
      method,
      headers: { 'Content-Type': 'application/json', Origin: 'http://127.0.0.1:' + port },
      body: '{}',
    });
    assert.ok([403, 404, 405, 503].includes(res.status), `${method} ${target} -> ${res.status}`);
  }
  assert.equal(mock.records.length, 0, 'no write may reach the read proxy');

  for (const target of [
    '/api/auth', '/api/auth/email/start', '/api/auth/session', '/api/clues/public',
    '/api/clues', '/api/reviews?status=accepted&year=2026', '/api/proposals',
    '/api/topology/reviews?status=pending', '/api/admin/messages', '/api/admin/publish',
    '/api/owner-admin/session', '/api/v1/regions?year=2026&level=province&province=110000',
    '/api/v1/events?code=110000&year=1950',
  ]) {
    await rawRequest(port, target);
  }
  assert.equal(mock.records.length, 0, 'login/private/review paths must not use the read proxy');

  // No-year /api/search is the Worker's full-history search, not an annual proxy call.
  mock.reset();
  let res = await rawRequest(port, '/api/search?q=' + encodeURIComponent('北京'));
  assert.equal(res.status, 404);
  assert.equal(mock.records.length, 0);
  // Year-bound search remains an annual read proxied to the local data service.
  res = await rawRequest(port, '/api/search?year=2026&q=' + encodeURIComponent('北京'));
  assert.equal(res.status, 200);
  assert.equal(mock.records.length, 1);
  assert.equal(new URL(mock.records[0].url, 'http://x').searchParams.get('q'), '北京');

  // Query allowlist and duplicate rejection happen locally.
  mock.reset();
  for (const target of [
    '/api/catalog?year=2026&token=secret',
    '/api/catalog?year=2026&admin=1',
    '/api/years?x=1',
    '/api/catalog?year=2026&year=2025',
    '/api/search?year=2026&q=a&limit=10',
    '/api/download?year=2026&path=/etc/passwd',
  ]) {
    res = await rawRequest(port, target);
    assert.equal(res.status, 400, target);
    assert.equal(JSON.parse(res.text).code, 'proxy_query_rejected', target);
  }
  assert.equal(mock.records.length, 0);
});

test('real Worker D1 read/write chain: guest messages, admin gate and explicit proposal baseline', async (t) => {
  const dirs = createFixture();
  const mock = await startMockUpstream();
  const savedAdmin = process.env.CTA_ADMIN_TOKEN;
  delete process.env.CTA_ADMIN_TOKEN;
  const { controller, port, base } = await startPreview(dirs, mock, { allowAdminTokenEnv: false });
  t.after(async () => {
    await controller.close(); await mock.close(); cleanup(dirs.root);
    if (savedAdmin === undefined) delete process.env.CTA_ADMIN_TOKEN;
    else process.env.CTA_ADMIN_TOKEN = savedAdmin;
  });

  mock.reset();
  let res = await rawRequest(port, '/api/clues/public');
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(res.text), { items: [], nextOffset: null });

  const message = {
    body: '本地预览免登录留言（隔离内存库）',
    author: '预览测试者',
    username: '预览访客甲',
    email: 'guest.user@example.test',
    source: '本地预览测试',
  };
  res = await rawRequest(port, '/api/clues/public', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Origin: base },
    body: JSON.stringify(message),
  });
  assert.equal(res.status, 201);
  const created = JSON.parse(res.text);
  assert.match(created.sourceKey, /^message:[0-9a-f-]{36}$/);

  res = await rawRequest(port, '/api/clues/public');
  assert.equal(res.status, 200);
  const list = JSON.parse(res.text);
  assert.equal(list.items.length, 1);
  assert.equal(list.items[0].body, message.body);
  assert.equal(list.items[0].author, '预览访客甲');

  const stored = controller.db.sqlite.prepare('SELECT count(*) AS n FROM public_clues').get();
  assert.equal(stored.n, 1);
  const contact = controller.db.sqlite.prepare(
    'SELECT username, email FROM guest_message_contacts LIMIT 1').get();
  assert.equal(contact.username, '预览访客甲');

  // Cross-origin writes are rejected before reaching the Worker or proxy.
  res = await rawRequest(port, '/api/clues/public', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Origin: 'http://evil.example' },
    body: JSON.stringify(message),
  });
  assert.equal(res.status, 403);
  assert.equal(controller.db.sqlite.prepare('SELECT count(*) AS n FROM public_clues').get().n, 1);

  // Proposal submission without a native data root is an explicit 503, not a fake baseline.
  res = await rawRequest(port, '/api/proposals', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Origin: base },
    body: JSON.stringify({
      year: 2026, level: 'province', province: '110000', featureId: 'f'.repeat(64),
      field: 'note', newValue: '测试', reason: '本地预览测试', source: '本地预览',
      username: '预览访客甲', email: 'guest.user@example.test',
    }),
  });
  assert.equal(res.status, 503);
  assert.equal(JSON.parse(res.text).error, '目录暂不可用');

  // Admin message gate: token env is ignored unless explicitly enabled.
  res = await rawRequest(port, '/api/admin/messages?kind=public', {
    headers: { Authorization: 'Bearer ' + 'a'.repeat(48) },
  });
  assert.equal(res.status, 403);
  const health = JSON.parse((await rawRequest(port, '/__ctamap/preview/health')).text);
  assert.deepEqual(health.adminTokenEnv, { enabled: false, present: [] });
  assert.equal(mock.records.length, 0);
});

test('admin token env opt-in and Vite dev allow-origin mapping', async (t) => {
  const dirs = createFixture();
  const token = 'a'.repeat(48);
  const savedAdmin = process.env.CTA_ADMIN_TOKEN;
  process.env.CTA_ADMIN_TOKEN = token;
  const controller = await startPreviewServer({
    port: 0,
    dist: dirs.dist,
    noProxy: true,
    allowAdminTokenEnv: true,
    allowOrigins: ['http://127.0.0.1:8916'],
  });
  t.after(async () => {
    await controller.close(); cleanup(dirs.root);
    if (savedAdmin === undefined) delete process.env.CTA_ADMIN_TOKEN;
    else process.env.CTA_ADMIN_TOKEN = savedAdmin;
  });
  const port = controller.info.port;
  const base = controller.info.url.replace(/\/$/, '');

  let res = await rawRequest(port, '/api/admin/messages?kind=public');
  assert.equal(res.status, 403);
  res = await rawRequest(port, '/api/admin/messages?kind=public', {
    headers: { Authorization: 'Bearer ' + token },
  });
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(res.text), { items: [], nextBefore: null });

  const healthRaw = (await rawRequest(port, '/__ctamap/preview/health')).text;
  const health = JSON.parse(healthRaw);
  assert.deepEqual(health.adminTokenEnv, { enabled: true, present: ['CTA_ADMIN_TOKEN'] });
  assert.equal(healthRaw.includes(token), false);

  // The explicitly allowed Vite dev origin is mapped to the Worker origin; others are not.
  const message = {
    body: 'Vite dev origin 留言', author: '开发预览', username: '开发预览者',
    email: 'dev.user@example.test', source: 'Vite 本地开发',
  };
  res = await rawRequest(port, '/api/clues/public', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Origin: 'http://127.0.0.1:8916' },
    body: JSON.stringify(message),
  });
  assert.equal(res.status, 201);
  res = await rawRequest(port, '/api/clues/public', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Origin: 'http://127.0.0.1:9999' },
    body: JSON.stringify(message),
  });
  assert.equal(res.status, 403);
  assert.equal(mapLoopbackOrigin('http://127.0.0.1:8916/x', 'https://127.0.0.1:8915',
    new Set(['http://127.0.0.1:8916'])), 'https://127.0.0.1:8915/x');
});

test('host header, method, origin and startup config validation', async (t) => {
  const dirs = createFixture();
  const mock = await startMockUpstream();
  const { controller, port } = await startPreview(dirs, mock);
  t.after(async () => { await controller.close(); await mock.close(); cleanup(dirs.root); });

  let res = await rawRequest(port, '/', { headers: { Host: 'evil.example' } });
  assert.equal(res.status, 403);
  res = await rawRequest(port, '/__ctamap/preview/health', { headers: { Host: '127.0.0.1:1' } });
  assert.equal(res.status, 403);
  res = await rawRequest(port, '/', { method: 'TRACE' });
  assert.equal(res.status, 405);
  res = await rawRequest(port, '/api/clues/public', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Origin: 'http://evil.example' },
    body: '{}',
  });
  assert.equal(res.status, 403);
  res = await rawRequest(port, '//evil.example/x');
  assert.equal(res.status, 400);

  assert.equal(hostHeaderIsLoopback(`127.0.0.1:${port}`, port), true);
  assert.equal(hostHeaderIsLoopback(`localhost:${port}`, port), true);
  assert.equal(hostHeaderIsLoopback(`127.0.0.1:${port + 1}`, port), false);
  assert.equal(hostHeaderIsLoopback('evil.example', port), false);
  assert.equal(hostHeaderIsLoopback(`[::1]:${port}`, port), true);

  // Source tree is never accepted as a static root, even if it has index.html.
  const fakeSource = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-preview-src-'));
  t.after(() => cleanup(fakeSource));
  writeFile(path.join(fakeSource, 'index.html'), '<!doctype html>');
  writeFile(path.join(fakeSource, 'cloud', 'worker.mjs'), 'export default {};');
  await assert.rejects(() => startPreviewServer({ port: 0, dist: fakeSource, noProxy: true }), /源码/);
  const noIndex = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-preview-noindex-'));
  t.after(() => cleanup(noIndex));
  await assert.rejects(() => startPreviewServer({ port: 0, dist: noIndex, noProxy: true }), /index\.html/);

  assert.equal(validateProxyOrigin('http://127.0.0.1:8911').origin, 'http://127.0.0.1:8911');
  for (const bad of ['http://192.168.1.10:8911', 'http://user:pw@127.0.0.1:8911', 'http://127.0.0.1:8911/x', 'ftp://127.0.0.1:8911']) {
    assert.throws(() => validateProxyOrigin(bad), undefined, bad);
  }
  assert.equal(validatePublicOrigin('https://127.0.0.1:8915/'), 'https://127.0.0.1:8915');
  for (const bad of ['http://127.0.0.1:8915', 'https://127.0.0.1:8915/path', 'https://u:p@127.0.0.1:8915']) {
    assert.throws(() => validatePublicOrigin(bad), undefined, bad);
  }
  assert.equal(validateDevOrigin('http://127.0.0.1:8916'), 'http://127.0.0.1:8916');
  assert.throws(() => validateDevOrigin('http://192.168.1.2:8916'), /回环/);
  await assert.rejects(() => startPreviewServer({
    port: 0, dist: dirs.dist, noProxy: true, allowOrigins: ['http://192.168.1.2:8916'],
  }), /回环/);
});

test('proxy query decision table covers whitelist and no-year search routing', () => {
  assert.equal(inspectReadProxy({ method: 'GET', pathname: '/api/years', query: new URLSearchParams() }).action, 'proxy');
  assert.equal(inspectReadProxy({ method: 'HEAD', pathname: '/api/years', query: new URLSearchParams() }).action, 'proxy');
  assert.equal(inspectReadProxy({ method: 'POST', pathname: '/api/years', query: new URLSearchParams() }).action, 'worker');
  assert.equal(inspectReadProxy({ method: 'GET', pathname: '/api/search', query: new URLSearchParams('q=x') }).action, 'worker');
  assert.equal(inspectReadProxy({ method: 'GET', pathname: '/api/search', query: new URLSearchParams('year=2026&q=x') }).action, 'proxy');
  assert.equal(inspectReadProxy({ method: 'GET', pathname: '/api/catalog', query: new URLSearchParams('year=2026&token=1') }).action, 'reject');
  assert.equal(inspectReadProxy({ method: 'GET', pathname: '/api/catalog', query: new URLSearchParams('year=2026&year=2025') }).action, 'reject');
  assert.equal(inspectReadProxy({ method: 'GET', pathname: '/api/topology/reviews', query: new URLSearchParams() }).action, 'worker');
  assert.ok(!Object.keys(READ_PROXY_ROUTES).includes('/api/clues/public'));
  assert.ok(!Object.keys(READ_PROXY_ROUTES).includes('/api/proposals'));
});

test('static/bucket adapters enforce whitelist paths and read-only keys', async (t) => {
  const dirs = createFixture();
  t.after(() => cleanup(dirs.root));
  const assets = createAssetsAdapter({
    dist: dirs.dist,
    baselinePublic: dirs.publicDir,
    changesDir: dirs.changesDir,
    changesIndexFile: dirs.changesIndex,
    regionEventsDir: dirs.regionEvents,
    searchHistoryDir: dirs.searchHistory,
  });
  let res = await assets.fetch(new Request(`https://x.invalid/search-history/${dirs.historySha}/manifest.json`));
  assert.equal(res.status, 200);
  assert.match(await res.text(), /test-history/);
  res = await assets.fetch(new Request(`https://x.invalid/search-history/${dirs.historySha}/objects/${'d'.repeat(64)}.json`));
  assert.equal(res.status, 404);
  res = await assets.fetch(new Request(`https://x.invalid/search-history/${'e'.repeat(64)}/manifest.json`));
  assert.equal(res.status, 404);
  res = await assets.fetch(new Request('https://x.invalid/assets/notes.json'));
  assert.equal(res.status, 200);
  res = await assets.fetch(new Request('https://x.invalid/assets/secret.sql'));
  assert.equal(res.status, 404);
  res = await assets.fetch(new Request('https://x.invalid/assets/notes.json', { method: 'POST' }));
  assert.equal(res.status, 405);

  const bucket = createDataBucket({ root: dirs.dataRoot });
  const manifest = await bucket.get('manifest.json');
  assert.equal(manifest.size, Buffer.byteLength('{"years":[2026]}', 'utf8'));
  assert.deepEqual(await manifest.json(), { years: [2026] });
  assert.equal(await manifest.text(), '{"years":[2026]}');
  assert.ok(manifest.etag);
  assert.equal((await bucket.head('manifest.json')).size, manifest.size);
  const body = await new Response(manifest.body).text();
  assert.equal(body, '{"years":[2026]}');

  assert.equal(await bucket.get('native-features/../../secret.txt'), null);
  assert.equal(await bucket.get('native-features/../manifest.json'), null);
  assert.equal(await bucket.get('.env'), null);
  assert.equal(await bucket.get('secret.txt'), null);
  assert.equal(await bucket.get('unknown/file.json'), null);
  assert.equal(await bucket.get('native-features/index.json').then((o) => o.text()), '{"schemaVersion":1}');

  const regionBucket = createRegionEventsBucket({ regionEventsDir: dirs.regionEvents });
  assert.ok((await regionBucket.get('region-events/v1/index.json')).size > 0);
  assert.equal(await regionBucket.get('region-events/v1/../../secret.txt'), null);
  const empty = createDataBucket({});
  assert.equal(await empty.get('manifest.json'), null);
});

test('SQL migration runner splits triggers, verifies duplicate columns and fails otherwise', (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-preview-mig-'));
  t.after(() => cleanup(root));

  const statements = splitSqlStatements(`
    -- header with 'quotes' and ; semicolons
    CREATE TABLE a(x TEXT);
    CREATE TRIGGER trg AFTER INSERT ON a BEGIN
      UPDATE a SET x = CASE WHEN NEW.x = ';' THEN 'end' ELSE NEW.x END;
      SELECT RAISE(ABORT, 'bad;');
    END;
    INSERT INTO a VALUES('ok');
  `);
  assert.equal(statements.length, 3);
  assert.match(statements[1], /CREATE TRIGGER trg/);
  assert.match(statements[1], /END;$/);

  // Verified same-definition duplicate column is skipped; no other error is hidden.
  const okDir = path.join(root, 'ok');
  writeFile(path.join(okDir, 'schema.sql'), 'CREATE TABLE IF NOT EXISTS t(a INTEGER, c TEXT);');
  writeFile(path.join(okDir, 'migrations', '001_same.sql'), 'ALTER TABLE t ADD COLUMN c TEXT;');
  const sqliteOk = new DatabaseSync(':memory:');
  sqliteOk.exec('CREATE TABLE t(a INTEGER, c TEXT);');
  let result = applySqlMigrations(sqliteOk, { cloudDir: okDir, baseFiles: ['schema.sql'] });
  assert.equal(result.errors.length, 0);
  assert.equal(result.skipped, 1);

  const mismatchDir = path.join(root, 'mismatch');
  writeFile(path.join(mismatchDir, 'schema.sql'), 'CREATE TABLE IF NOT EXISTS t(a INTEGER, c TEXT);');
  writeFile(path.join(mismatchDir, 'migrations', '001_wrong.sql'), 'ALTER TABLE t ADD COLUMN c TEXT;');
  const sqliteMismatch = new DatabaseSync(':memory:');
  sqliteMismatch.exec('CREATE TABLE t(a INTEGER, c INTEGER);');
  result = applySqlMigrations(sqliteMismatch, { cloudDir: mismatchDir, baseFiles: ['schema.sql'] });
  assert.equal(result.errors.length, 1);
  assert.match(result.errors[0].message, /duplicate column/);

  // NUL in any SQL file is always fatal (never sanitised or skipped).
  const nulDir = path.join(root, 'nul');
  writeFile(path.join(nulDir, 'schema.sql'), '-- sha uses \u0000 separator\nCREATE TABLE n(x TEXT);');
  writeFile(path.join(nulDir, 'migrations', '001_bad.sql'), 'CREATE TABLE broken (x TEXT;');
  const sqliteNul = new DatabaseSync(':memory:');
  result = applySqlMigrations(sqliteNul, { cloudDir: nulDir, baseFiles: ['schema.sql'] });
  assert.equal(result.applied, 0);
  assert.ok(result.errors.some((e) => e.kind === 'nul_byte' && e.file === 'schema.sql'));
  assert.ok(result.errors.some((e) => e.file === 'migrations/001_bad.sql'));
  assert.equal(sqliteNul.prepare("SELECT name FROM sqlite_master WHERE name='n'").get(), undefined);
  assert.throws(() => splitSqlStatements('-- a\u0000b'), /NUL/);
  assert.ok(verifyCoreSchema(sqliteNul).includes('table:web_proposals'));
  assert.ok(verifyCoreSchema(sqliteNul).includes('trigger:contribution_items_status_guard'));

  // openPreviewDatabase refuses an existing file unless --reuse-db, and cleans a
  // partially created fresh file when migrations fail.
  const dbFile = path.join(root, 'isolated.sqlite');
  const fresh = openPreviewDatabase({ dbPath: dbFile });
  assert.equal(fresh.mode, 'file-fresh');
  fresh.sqlite.close();
  assert.throws(() => openPreviewDatabase({ dbPath: dbFile }), /已存在/);
  const reused = openPreviewDatabase({ dbPath: dbFile, reuseDb: true });
  assert.equal(reused.mode, 'file-reused');
  reused.sqlite.close();

  const failingCloud = path.join(root, 'failing-cloud');
  writeFile(path.join(failingCloud, 'schema.sql'), 'CREATE TABLE t(a INTEGER);');
  writeFile(path.join(failingCloud, 'accounts.sql'), '');
  writeFile(path.join(failingCloud, 'clues.sql'), '');
  writeFile(path.join(failingCloud, 'migrations', '001_broken.sql'), 'THIS IS NOT SQL;');
  const failingDb = path.join(root, 'should-not-remain.sqlite');
  assert.throws(() => openPreviewDatabase({ dbPath: failingDb, cloudDir: failingCloud }), /SQL 迁移失败/);
  assert.equal(fs.existsSync(failingDb), false);
});

test('loopback-only global fetch guard blocks external hosts and restores on close', async (t) => {
  const dirs = createFixture();
  const originalFetch = globalThis.fetch;
  const controller = await startPreviewServer({ port: 0, dist: dirs.dist, noProxy: true });
  t.after(async () => { await controller.close(); cleanup(dirs.root); });
  await assert.rejects(() => fetch('https://example.invalid/path'), /已禁用外部网络/);
  await assert.rejects(() => fetch('http://192.168.1.20/x'), /已禁用外部网络/);
  const local = await fetch(controller.info.url + '__ctamap/preview/health');
  assert.equal(local.status, 200);
  await controller.close();
  assert.equal(globalThis.fetch, originalFetch);
});
