// Lightweight worker test for the external parent-relation static namespace.
// Imports the actual composed worker and actual compat route map (no temp copy,
// no production shards, no network, no build).
// Run: node --test qa/test_relations_worker.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import worker from '../cloud/worker.mjs';
import routeMap from '../compat/legacy-route-map.json' with { type: 'json' };

const BASE = 'https://example.test';
const SOURCE_VERSION = 'a'.repeat(64);
const INDEX = JSON.stringify({
  schema: 'ctamap.public-parent-relation-index.v2',
  sourceVersionId: SOURCE_VERSION,
  years: {},
});
const SHARD = JSON.stringify({
  schema: 'ctamap.public-parent-relation.compact.v1',
  year: 2026,
  provinceFeatureId: 'prov-2026',
  sourceVersionId: SOURCE_VERSION,
  prefectures: {},
  counties: {},
});

class FakeAssets {
  constructor(files) {
    this.files = new Map(Object.entries(files));
    this.calls = [];
  }
  reset() { this.calls = []; }
  async fetch(request) {
    const url = new URL(request.url);
    this.calls.push({ path: url.pathname, method: request.method });
    if (!this.files.has(url.pathname)) {
      return new Response('missing', { status: 404, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
    }
    const body = request.method === 'HEAD' ? null : this.files.get(url.pathname);
    return new Response(body, {
      status: 200,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    });
  }
}

function call(env, target, options = {}) {
  return worker.fetch(new Request(new URL(target, BASE).toString(), {
    method: options.method || 'GET',
  }), env, {});
}

test('relations assets are allowlisted, served from ASSETS, and missing ones 404', async () => {
  const assets = new FakeAssets({
    '/index.html': '<!doctype html><div id="app">NEW HOME APP</div>',
    '/relations/index.json': INDEX,
    '/relations/by-year/2026/110000.json': SHARD,
  });
  const env = { ASSETS: assets };

  let res = await call(env, '/relations/index.json');
  assert.equal(res.status, 200);
  assert.equal(await res.text(), INDEX);
  assert.equal(res.headers.get('content-type'), 'application/json; charset=utf-8');
  assert.equal(res.headers.get('x-ctamap-site'), 'next');
  assert.equal(res.headers.get('location'), null);

  res = await call(env, '/relations/by-year/2026/110000.json');
  assert.equal(res.status, 200);
  assert.equal(await res.text(), SHARD);
  assert.equal(res.headers.get('x-ctamap-site'), 'next');

  res = await call(env, '/relations/by-year/2026/110000.json?x=1');
  assert.equal(res.status, 200);
  assert.equal(await res.text(), SHARD);

  res = await call(env, '/relations/by-year/2026/110000.json', { method: 'HEAD' });
  assert.equal(res.status, 200);
  assert.equal(await res.text(), '');

  for (const target of ['/relations', '/relations/', '/relations/index.json/',
    '/relations/foo.json', '/relations/notes.txt']) {
    assets.reset();
    res = await call(env, target);
    assert.equal(res.status, 404, target);
    assert.equal(res.headers.get('location'), null, target);
    assert.equal(assets.calls.length, 0, target);
    assert.equal((await res.text()).includes('NEW HOME APP'), false, target);
  }
  assets.reset();
  res = await call(env, '/relations/index.json', { method: 'POST' });
  assert.equal(res.status, 404);
  assert.equal(assets.calls.length, 0);

  // Valid allowlisted shape but missing asset: one ASSETS lookup then 404.
  assets.reset();
  res = await call(env, '/relations/by-year/2026/999999.json');
  assert.equal(res.status, 404);
  assert.equal(res.headers.get('location'), null);
  assert.equal((await res.text()).includes('NEW HOME APP'), false);
  assert.equal(assets.calls.length, 1);

  assets.reset();
  res = await call(env, '/relations/by-year/2026/999999.json', { method: 'HEAD' });
  assert.equal(res.status, 404);
  assert.equal(assets.calls.length, 1);
});

test('malformed relation paths never reach ASSETS or SPA fallback', async () => {
  const assets = new FakeAssets({
    '/index.html': '<!doctype html><div id="app">NEW HOME APP</div>',
    '/relations/index.json': INDEX,
  });
  const env = { ASSETS: assets };
  for (const target of [
    '/relations//index.json',
    '/relations/by-year/2026/110000.JSON',
    '/relations/by-year/2026/110000.json/',
    '/relations/by-year/2026/110000.json/extra',
    '/relations/by-year/1948/110000.json',
    '/relations/by-year/2027/110000.json',
    '/relations/by-year/2026/11000.json',
  ]) {
    assets.reset();
    const res = await call(env, target);
    assert.equal(res.status, 404, target);
    assert.equal(res.headers.get('location'), null, target);
    assert.equal(assets.calls.length, 0, target);
    assert.equal((await res.text()).includes('NEW HOME APP'), false, target);
  }
});

test('worker uses the actual compat route map for aliases', async () => {
  const alias = routeMap.aliases[0];
  const assets = new FakeAssets({ '/index.html': 'NEW HOME APP' });
  const env = { ASSETS: assets };
  const res = await call(env, `${encodeURI(alias.from)}?x=1`);
  assert.equal(res.status, alias.status);
  assert.equal(res.headers.get('location'), `${encodeURI(alias.to)}?x=1`);
  assert.equal(assets.calls.length, 0);
});
