// Offline stub tests for cloud/basemap-tiles.mjs.
// No network, no real credentials, no Cloudflare/Git/D1 access.
// Run: node --test test-basemap-tiles.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  BASEMAP_MAX_CACHE_SECONDS,
  BASEMAP_MAX_TILE_BYTES,
  BASEMAP_MAX_ZOOM,
  handleBasemap,
} from './basemap-tiles.mjs';

const BASE = 'https://www.shengshixian.com';
const GEOVIS_SECRET = 'SYNTH_GEOVIS_9f3a?x=1&host=evil.example#frag';
const JILIN_MK = 'SYNTH_JILIN_MK_7c2e&mk=other';
const JILIN_TK = 'SYNTH_JILIN_TK_4b81#tail';
const ENV = Object.freeze({
  BASEMAP_GEOVIS_TOKEN: GEOVIS_SECRET,
  BASEMAP_JILIN_MK: JILIN_MK,
  BASEMAP_JILIN_TK: JILIN_TK,
});
const CACHE_CONTROL = 'public, max-age=300';

const WEBP = new Uint8Array([
  0x52, 0x49, 0x46, 0x46, 0x10, 0x00, 0x00, 0x00,
  0x57, 0x45, 0x42, 0x50, 0x56, 0x50, 0x38, 0x20,
  0x00, 0x00, 0x00, 0x00,
]);
const PNG = new Uint8Array([
  0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
  0x00, 0x00, 0x00, 0x0d,
]);
const JPEG = new Uint8Array([
  0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10,
  0x4a, 0x46, 0x49, 0x46, 0x00, 0x01,
]);

function imageResponse(bytes, contentType, extraHeaders = {}, status = 200) {
  const headers = new Headers({ 'Cache-Control': CACHE_CONTROL });
  for (const [name, value] of Object.entries(extraHeaders)) headers.set(name, value);
  if (contentType !== null) headers.set('Content-Type', contentType);
  headers.set('X-Upstream-Private', 'must-not-leak');
  return new Response(bytes, { status, headers });
}

function assertNoStore(res) {
  assert.equal(res.headers.get('cache-control'), 'no-store');
  assert.equal(res.headers.get('cdn-cache-control'), 'no-store');
  assert.equal(res.headers.get('cloudflare-cdn-cache-control'), 'no-store');
}

async function withFetchStub(handler, run) {
  const original = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input?.url;
    calls.push({ url, init });
    return await handler(url, init, calls.length);
  };
  try {
    await run(calls);
  } finally {
    globalThis.fetch = original;
  }
}

function noLeak(text, extra = []) {
  const forbidden = [
    GEOVIS_SECRET, JILIN_MK, JILIN_TK,
    encodeURIComponent(GEOVIS_SECRET), encodeURIComponent(JILIN_MK), encodeURIComponent(JILIN_TK),
    'tiles1.geovisearth.com', 'api.jl1mall.com',
    ...extra,
  ];
  for (const value of forbidden) {
    assert.equal(text.includes(value), false, `leaked forbidden value: ${value}`);
  }
}

test('geovis: fixed allowlisted host/params, client query and request headers ignored, cached image', async () => {
  await withFetchStub(async (url, init) => {
    assert.equal(Object.prototype.hasOwnProperty.call(init, 'headers'), false);
    assert.equal(Object.prototype.hasOwnProperty.call(init, 'body'), false);
    assert.equal(init.method, 'GET');
    assert.equal(init.redirect, 'manual');
    assert.equal(init.credentials, 'omit');
    const upstream = new URL(url);
    assert.equal(upstream.origin, 'https://tiles1.geovisearth.com');
    assert.equal(upstream.pathname, '/base/v1/img/12/3401/1560');
    assert.deepEqual([...upstream.searchParams.keys()], ['format', 'tmsIds', 'token']);
    assert.deepEqual([...upstream.searchParams.values()], ['webp', 'w', GEOVIS_SECRET]);
    assert.equal(upstream.searchParams.get('host'), null);
    assert.equal(upstream.searchParams.get('url'), null);
    return imageResponse(WEBP, 'image/webp; charset=binary');
  }, async (calls) => {
    const request = new Request(
      `${BASE}/api/basemap/geovis/12/3401/1560?token=client-supplied&url=https://evil.example/&host=evil.example`,
      {
        headers: {
          Cookie: 'session=private-cookie',
          Authorization: 'Bearer private-token',
          Referer: 'https://evil.example/page',
          'X-Forwarded-For': '127.0.0.1',
        },
      },
    );
    const env = {
      ...ENV,
      BASEMAP_GEOVIS_HOST: 'evil.example',
      BASEMAP_ALLOWED_HOSTS: 'evil.example',
    };
    const res = await handleBasemap(request, env);
    assert.equal(calls.length, 1);
    assert.equal(res.status, 200);
    assert.equal(res.headers.get('content-type'), 'image/webp');
    assert.equal(res.headers.get('cache-control'), CACHE_CONTROL);
    assert.equal(res.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(res.headers.get('location'), null);
    assert.equal(res.headers.get('set-cookie'), null);
    assert.equal(res.headers.get('x-upstream-private'), null);
    assert.deepEqual(new Uint8Array(await res.arrayBuffer()), WEBP);
    noLeak(JSON.stringify([...res.headers]));
  });
});

test('jilin: upstream TMS flip is exactly 2**z-1-y; public coordinates are untouched; mk/tk only', async () => {
  const cases = [
    { z: 0, x: 0, y: 0, upstreamY: 0 },
    { z: 1, x: 1, y: 0, upstreamY: 1 },
    { z: 1, x: 0, y: 1, upstreamY: 0 },
    { z: 3, x: 4, y: 5, upstreamY: 2 },
    { z: 22, x: 4194303, y: 4194303, upstreamY: 0 },
    { z: 22, x: 0, y: 0, upstreamY: 4194303 },
  ];
  let index = 0;
  await withFetchStub(async (url, init) => {
    const item = cases[index];
    const upstream = new URL(url);
    assert.equal(init.method, 'GET');
    assert.equal(init.redirect, 'manual');
    assert.equal(upstream.origin, 'https://api.jl1mall.com');
    assert.equal(upstream.pathname, `/getMap/${item.z}/${item.x}/${item.upstreamY}`);
    assert.deepEqual([...upstream.searchParams.keys()], ['mk', 'tk']);
    assert.deepEqual([...upstream.searchParams.values()], [JILIN_MK, JILIN_TK]);
    assert.equal(upstream.searchParams.has('pro'), false);
    assert.equal(upstream.searchParams.has('host'), false);
    index += 1;
    return imageResponse(index % 2 ? JPEG : PNG, index % 2 ? 'image/jpeg' : 'image/png');
  }, async (calls) => {
    for (const item of cases) {
      const res = await handleBasemap(
        new Request(`${BASE}/api/basemap/jilin/${item.z}/${item.x}/${item.y}`),
        ENV,
      );
      assert.equal(res.status, 200, `${item.z}/${item.x}/${item.y}`);
      assert.equal(res.headers.get('cache-control'), CACHE_CONTROL);
      const expectedType = calls.length % 2 ? 'image/jpeg' : 'image/png';
      assert.equal(res.headers.get('content-type'), expectedType);
      noLeak(JSON.stringify([...res.headers]));
      await res.arrayBuffer();
    }
    assert.equal(calls.length, cases.length);
  });
});

test('missing or invalid secret configuration fails closed with 503 and no upstream call', async () => {
  const cases = [
    ['/api/basemap/geovis/1/0/0', {}],
    ['/api/basemap/geovis/1/0/0', { BASEMAP_GEOVIS_TOKEN: '' }],
    ['/api/basemap/geovis/1/0/0', { BASEMAP_GEOVIS_TOKEN: '   ' }],
    ['/api/basemap/geovis/1/0/0', { BASEMAP_GEOVIS_TOKEN: 'bad\nvalue' }],
    ['/api/basemap/geovis/1/0/0', { BASEMAP_GEOVIS_TOKEN: 12345 }],
    ['/api/basemap/geovis/1/0/0', { BASEMAP_GEOVIS_TOKEN: 'x'.repeat(1025) }],
    ['/api/basemap/jilin/1/0/0', {}],
    ['/api/basemap/jilin/1/0/0', { BASEMAP_GEOVIS_TOKEN: GEOVIS_SECRET }],
    ['/api/basemap/jilin/1/0/0', { BASEMAP_JILIN_MK: JILIN_MK }],
    ['/api/basemap/jilin/1/0/0', { BASEMAP_JILIN_TK: JILIN_TK }],
    ['/api/basemap/jilin/1/0/0', { BASEMAP_JILIN_MK: JILIN_MK, BASEMAP_JILIN_TK: '' }],
    ['/api/basemap/jilin/1/0/0', { BASEMAP_JILIN_MK: '', BASEMAP_JILIN_TK: JILIN_TK }],
    ['/api/basemap/jilin/1/0/0', { BASEMAP_JILIN_MK: 'bad\r\nX: y', BASEMAP_JILIN_TK: JILIN_TK }],
  ];
  await withFetchStub(async () => {
    throw new Error('upstream must not be called');
  }, async (calls) => {
    for (const [path, env] of cases) {
      const res = await handleBasemap(new Request(`${BASE}${path}`), env);
      assert.equal(res.status, 503, path);
      assertNoStore(res);
      assert.equal(res.headers.get('content-type'), 'application/json; charset=utf-8');
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { error: '底图服务暂不可用' });
      noLeak(text);
    }
    assert.equal(calls.length, 0);
  });
});

test('allowlist rejects unknown providers and malformed route shapes with 404 before any fetch', async () => {
  const paths = [
    '/api/basemap',
    '/api/basemap/',
    '/api/basemap/geovis',
    '/api/basemap/geovis/',
    '/api/basemap/geovis/1/0',
    '/api/basemap/geovis/1/0/0/',
    '/api/basemap/geovis/1/0/0/extra',
    '/api/basemap/unknown/1/0/0',
    '/api/basemap/GEOVIS/1/0/0',
    '/api/basemap/geov%69s/1/0/0',
    '/api/basemap/constructor/1/0/0',
    '/api/basemap/__proto__/1/0/0',
    '/api/basemap//geovis/1/0/0',
    '/api/basemap/geovis@evil.example/1/0/0',
    '/api/basemap/https%3A%2F%2Fevil.example/1/0/0',
  ];
  await withFetchStub(async () => {
    throw new Error('upstream must not be called');
  }, async (calls) => {
    for (const path of paths) {
      const res = await handleBasemap(new Request(`${BASE}${path}`), ENV);
      assert.equal(res.status, 404, path);
      assertNoStore(res);
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { error: '接口不存在' });
      noLeak(text, ['evil.example']);
    }
    assert.equal(calls.length, 0);
  });
});

test('coordinates are strict bounded canonical integers; invalid values never reach upstream', async () => {
  const badPaths = [
    '/api/basemap/geovis/23/0/0',
    '/api/basemap/geovis/99/0/0',
    '/api/basemap/geovis/1/2/0',
    '/api/basemap/geovis/1/0/2',
    '/api/basemap/geovis/0/1/0',
    '/api/basemap/geovis/0/0/1',
    '/api/basemap/geovis/-1/0/0',
    '/api/basemap/geovis/1/-0/0',
    '/api/basemap/geovis/1/0/-0',
    '/api/basemap/geovis/01/0/0',
    '/api/basemap/geovis/1/00/0',
    '/api/basemap/geovis/1/0/01',
    '/api/basemap/geovis/1.0/0/0',
    '/api/basemap/geovis/1/0.0/0',
    '/api/basemap/geovis/1/0/0.0',
    '/api/basemap/geovis/+1/0/0',
    '/api/basemap/geovis/0x1/0/0',
    '/api/basemap/geovis/1e2/0/0',
    '/api/basemap/geovis/9999999/0/0',
    '/api/basemap/geovis/1/9999999/0',
    '/api/basemap/geovis/1/0/9999999',
    '/api/basemap/geovis/%31/0/0',
    '/api/basemap/geovis/1/0/0%2f..',
    '/api/basemap/geovis/1/0/0%20',
    '/api/basemap/jilin/1/0/1x',
    '/api/basemap/jilin/1/0/ 0',
  ];
  await withFetchStub(async () => {
    throw new Error('upstream must not be called');
  }, async (calls) => {
    for (const path of badPaths) {
      const res = await handleBasemap(new Request(`${BASE}${path}`), ENV);
      assert.equal(res.status, 400, path);
      assertNoStore(res);
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { error: '瓦片坐标无效' });
      noLeak(text);
    }
    assert.equal(calls.length, 0);
  });

  assert.equal(BASEMAP_MAX_ZOOM, 22);
  await withFetchStub(async (url) => {
    const upstream = new URL(url);
    assert.equal(upstream.pathname, `/base/v1/img/${BASEMAP_MAX_ZOOM}/4194303/123`);
    return imageResponse(WEBP, 'image/webp');
  }, async (calls) => {
    const res = await handleBasemap(
      new Request(`${BASE}/api/basemap/geovis/${BASEMAP_MAX_ZOOM}/4194303/123`),
      ENV,
    );
    assert.equal(res.status, 200);
    assert.equal(calls.length, 1);
    await res.arrayBuffer();
  });
});

test('only GET/HEAD are allowed; HEAD returns headers without body', async () => {
  await withFetchStub(async () => {
    throw new Error('upstream must not be called');
  }, async (calls) => {
    for (const method of ['POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']) {
      const init = { method };
      if (method === 'POST') init.body = 'x';
      const res = await handleBasemap(
        new Request(`${BASE}/api/basemap/geovis/1/0/0`, init),
        ENV,
      );
      assert.equal(res.status, 405, method);
      assert.equal(res.headers.get('allow'), 'GET, HEAD');
      assertNoStore(res);
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { error: '仅支持 GET、HEAD 请求' });
      noLeak(text);
    }
    assert.equal(calls.length, 0);
  });

  await withFetchStub(async (url, init) => {
    assert.equal(init.method, 'GET');
    return imageResponse(PNG, 'image/png');
  }, async (calls) => {
    const res = await handleBasemap(
      new Request(`${BASE}/api/basemap/jilin/1/1/0`, { method: 'HEAD' }),
      ENV,
    );
    assert.equal(calls.length, 1);
    assert.equal(res.status, 200);
    assert.equal(res.body, null);
    assert.equal(res.headers.get('content-type'), 'image/png');
    assert.equal(res.headers.get('content-length'), String(PNG.byteLength));
    assert.equal(res.headers.get('cache-control'), CACHE_CONTROL);
    assert.equal(res.headers.get('x-content-type-options'), 'nosniff');
  });
});

test('non-image, spoofed, empty, missing-type, oversized and non-200 upstream bodies fail closed', async () => {
  const cases = [
    { type: 'text/html; charset=utf-8', bytes: new TextEncoder().encode('<html>not a tile</html>'), status: 200 },
    { type: 'image/svg+xml', bytes: new TextEncoder().encode('<svg xmlns="http://www.w3.org/2000/svg"></svg>'), status: 200 },
    { type: 'application/octet-stream', bytes: WEBP, status: 200 },
    { type: null, bytes: WEBP, status: 200 },
    { type: 'image/png', bytes: new TextEncoder().encode('<html>spoofed</html>'), status: 200 },
    { type: 'image/webp', bytes: new Uint8Array(0), status: 200 },
    { type: 'image/webp', bytes: new Uint8Array([0x52, 0x49, 0x46, 0x46, 0, 0, 0, 0, 0x58, 0x58, 0x58, 0x58]), status: 200 },
    {
      type: 'image/webp',
      bytes: WEBP,
      status: 200,
      headers: { 'content-length': String(BASEMAP_MAX_TILE_BYTES + 1) },
    },
    { type: 'image/webp', bytes: WEBP, status: 201 },
    { type: 'image/webp', bytes: null, status: 204 },
    { type: 'image/webp', bytes: null, status: 304 },
  ];
  let index = 0;
  await withFetchStub(async () => {
    const item = cases[index];
    index += 1;
    const headers = new Headers(item.headers || {});
    if (item.type !== null) headers.set('content-type', item.type);
    return new Response(item.bytes, { status: item.status, headers });
  }, async (calls) => {
    for (const item of cases) {
      const res = await handleBasemap(
        new Request(`${BASE}/api/basemap/geovis/1/0/0`),
        ENV,
      );
      assert.equal(res.status, 502, `${item.type}/${item.status}`);
      assertNoStore(res);
      assert.equal(res.headers.get('location'), null);
      assert.equal(res.headers.get('x-upstream-private'), null);
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { error: '底图暂不可用' });
      noLeak(text, ['not a tile']);
    }
    assert.equal(calls.length, cases.length);
  });
});

test('streaming upstream body without content-length is bounded and rejected once oversized', async () => {
  const oversized = new Uint8Array(BASEMAP_MAX_TILE_BYTES + 1);
  oversized.set(WEBP.subarray(0, 12));
  await withFetchStub(async () => new Response(new ReadableStream({
    start(controller) {
      controller.enqueue(oversized);
      controller.close();
    },
  }), {
    status: 200,
    headers: { 'content-type': 'image/webp' },
  }), async (calls) => {
    const res = await handleBasemap(
      new Request(`${BASE}/api/basemap/geovis/1/0/0`),
      ENV,
    );
    assert.equal(calls.length, 1);
    assert.equal(res.status, 502);
    assertNoStore(res);
    const text = await res.text();
    assert.deepEqual(JSON.parse(text), { error: '底图暂不可用' });
    noLeak(text);
  });
});

test('success cache policy is explicitly granted by upstream, bounded, and otherwise fail-safe no-store', async () => {
  const cases = [
    { upstream: null, expected: 'no-store' },
    { upstream: '', expected: 'no-store' },
    { upstream: 'public, max-age=300', expected: 'public, max-age=300' },
    { upstream: 'public, max-age=120, stale-while-revalidate=60', expected: 'public, max-age=120, stale-while-revalidate=60' },
    {
      upstream: `public, max-age=${BASEMAP_MAX_CACHE_SECONDS + 999}, stale-while-revalidate=${BASEMAP_MAX_CACHE_SECONDS + 999999}`,
      expected: `public, max-age=${BASEMAP_MAX_CACHE_SECONDS}, stale-while-revalidate=${BASEMAP_MAX_CACHE_SECONDS}`,
    },
    { upstream: 'public, max-age=120, s-maxage=60', expected: 'public, max-age=60' },
    { upstream: 'public', expected: 'no-store' },
    { upstream: 'public, max-age=0', expected: 'no-store' },
    { upstream: 'public, max-age=120, s-maxage=0', expected: 'no-store' },
    { upstream: 'max-age=600', expected: 'no-store' },
    { upstream: 'private, max-age=600', expected: 'no-store' },
    { upstream: 'no-store, public, max-age=600', expected: 'no-store' },
    { upstream: 'no-cache, max-age=600', expected: 'no-store' },
  ];
  let index = 0;
  await withFetchStub(async () => {
    const item = cases[index];
    index += 1;
    const headers = { 'content-type': 'image/webp' };
    if (item.upstream !== null) headers['cache-control'] = item.upstream;
    return new Response(WEBP, { status: 200, headers });
  }, async (calls) => {
    for (const item of cases) {
      const res = await handleBasemap(
        new Request(`${BASE}/api/basemap/geovis/1/0/0`),
        ENV,
      );
      assert.equal(res.status, 200, String(item.upstream));
      assert.equal(res.headers.get('cache-control'), item.expected, String(item.upstream));
      if (item.expected === 'no-store') {
        assert.equal(res.headers.get('cdn-cache-control'), 'no-store');
        assert.equal(res.headers.get('cloudflare-cdn-cache-control'), 'no-store');
      } else {
        assert.equal(res.headers.get('cdn-cache-control'), null);
      }
      noLeak(JSON.stringify([...res.headers]));
      await res.arrayBuffer();
    }
    assert.equal(calls.length, cases.length);
  });
});

test('redirects from upstream are rejected as 502 and never exposed as Location', async () => {
  for (const status of [301, 302, 303, 307, 308]) {
    await withFetchStub(async () => new Response(null, {
      status,
      headers: { Location: `https://evil.example/steal?token=${GEOVIS_SECRET}` },
    }), async (calls) => {
      const res = await handleBasemap(
        new Request(`${BASE}/api/basemap/geovis/9/1/1`),
        ENV,
      );
      assert.equal(calls.length, 1);
      assert.equal(res.status, 502, String(status));
      assert.equal(res.headers.get('location'), null);
      assertNoStore(res);
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { error: '底图暂不可用' });
      noLeak(text, ['evil.example', 'steal']);
    });
  }
});

test('upstream auth/quota/server errors keep status with safe body; other provider and later requests still work', async () => {
  const statuses = [400, 401, 403, 404, 408, 429, 500, 502, 503, 504];
  let index = 0;
  await withFetchStub(async () => {
    const status = statuses[index];
    index += 1;
    if (status === undefined) return imageResponse(WEBP, 'image/webp');
    const headers = {
      'content-type': 'text/html; charset=utf-8',
      'x-upstream-private': 'must-not-leak',
      'set-cookie': `session=${JILIN_TK}`,
      'www-authenticate': `Bearer ${GEOVIS_SECRET}`,
      location: `https://evil.example/${GEOVIS_SECRET}`,
    };
    if (status === 429) headers['retry-after'] = '120';
    if (status === 403) headers['retry-after'] = `120<script>${JILIN_TK}`;
    return new Response('<html>upstream denial</html>', { status, headers });
  }, async (calls) => {
    for (const status of statuses) {
      const res = await handleBasemap(
        new Request(`${BASE}/api/basemap/jilin/2/1/1`),
        ENV,
      );
      assert.equal(res.status, status);
      assertNoStore(res);
      assert.equal(res.headers.get('location'), null);
      assert.equal(res.headers.get('x-upstream-private'), null);
      assert.equal(res.headers.get('set-cookie'), null);
      assert.equal(res.headers.get('www-authenticate'), null);
      noLeak(JSON.stringify([...res.headers]), ['evil.example', 'upstream denial']);
      assert.equal(
        res.headers.get('retry-after'),
        status === 429 ? '120' : null,
        String(status),
      );
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { error: '底图暂不可用' });
      noLeak(text, ['upstream denial']);
    }

    const other = await handleBasemap(
      new Request(`${BASE}/api/basemap/geovis/2/1/1`),
      ENV,
    );
    assert.equal(other.status, 200);
    assert.equal(other.headers.get('content-type'), 'image/webp');
    assert.deepEqual(new Uint8Array(await other.arrayBuffer()), WEBP);
    assert.equal(calls.length, statuses.length + 1);
  });
});

test('upstream network errors return generic 502 without error text/URL; later provider succeeds', async () => {
  let failFirst = true;
  await withFetchStub(async (url) => {
    if (failFirst) {
      failFirst = false;
      throw new TypeError(`upstream failure at ${url}`);
    }
    return imageResponse(WEBP, 'image/webp');
  }, async (calls) => {
    const failed = await handleBasemap(
      new Request(`${BASE}/api/basemap/jilin/4/3/2`),
      ENV,
    );
    assert.equal(failed.status, 502);
    assertNoStore(failed);
    const text = await failed.text();
    assert.deepEqual(JSON.parse(text), { error: '底图暂不可用' });
    noLeak(text, ['upstream failure']);

    const ok = await handleBasemap(
      new Request(`${BASE}/api/basemap/geovis/4/3/2`),
      ENV,
    );
    assert.equal(ok.status, 200);
    assert.equal(calls.length, 2);
    await ok.arrayBuffer();
  });
});
