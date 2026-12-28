import assert from 'node:assert/strict';
import test from 'node:test';
import { gzipSync } from 'node:zlib';
import { readNativeSnapshot } from './native-snapshot.mjs';
import worker from './worker.mjs';

const url = new URL('https://example.org/api/topology?year=2026&level=county&province=110000');
const pins = ['native-features/index.json', '.native-features-manifest.json', '.native-features-full-scope-registry.json'];
const version = 'a'.repeat(64);
const raw = gzipSync('{"ok":true}');
function fixture() {
  const row = [0, 4, raw.length, 0, 'c'.repeat(64)];
  return {
    NATIVE_FULL_SCOPE_REGISTRY_SHA256: version,
    NATIVE_SNAPSHOT: {
      registry: version, version,
      years: { 2026: JSON.stringify({ 't/2026/county/110000': row }) },
      objects: [['part', raw.length + 4, 'tag']], headers: [{ 'content-type': 'application/json' }],
      pins: pins.map(k => [k, 1, 'root']),
    },
    DATA: { head: async k => pins.includes(k) ? { etag: 'root', size: 1 } : null },
    DB: { prepare: () => ({ first: async () => ({ dirty: 0 }) }) },
    SNAPSHOT_BUCKET: { get: async (k, { range }) => ({ range, size: raw.length + 4, etag: 'tag', body: new Response(raw).body }) },
  };
}

test('只读快照按范围解压并经原 Worker 返回', async () => {
  const res = await worker.fetch(new Request(url), fixture());
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('X-CTAmap-Snapshot'), version.slice(0, 8));
  assert.deepEqual(await res.json(), { ok: true });
});

test('写入、身份、分段、额外或重复参数全部走原路', async () => {
  const env = fixture();
  for (const init of [{ method: 'POST' }, ...['Cookie', 'Authorization', 'Range', 'CF-Access-Jwt-Assertion'].map(k => ({ headers: { [k]: 'x' } }))]) {
    assert.equal(await readNativeSnapshot(new Request(url, init), url, env), null);
  }
  for (const suffix of ['&featureId=1', '&year=2026']) {
    const extra = new URL(url + suffix);
    assert.equal(await readNativeSnapshot(new Request(extra), extra, env), null);
  }
});

test('根、修订、目录和容器变化均使快照失效', async () => {
  for (const change of [
    env => { env.NATIVE_FULL_SCOPE_REGISTRY_SHA256 = 'd'.repeat(64); },
    env => { env.DATA.head = async () => ({ etag: 'root', size: 1 }); },
    env => { env.NATIVE_SNAPSHOT.pins.pop(); },
    env => { env.NATIVE_SNAPSHOT.pins[1][2] = 'changed'; },
    env => { env.DB.prepare = () => ({ first: async () => ({ dirty: 1 }) }); },
    env => { env.NATIVE_SNAPSHOT.objects[0][2] = 'changed'; },
    env => { env.NATIVE_SNAPSHOT.years[2026] = '{'; },
    env => { env.SNAPSHOT_BUCKET.get = async () => null; },
    env => { env.DB = null; },
  ]) {
    const env = fixture();
    change(env);
    assert.equal(await readNativeSnapshot(new Request(url), url, env), null);
  }
});

test('发行声明和摘要清单精确放行', async () => {
  for (const path of ['/data-license.txt', '/data-release.json', '/data-private.json']) {
    const res = await worker.fetch(new Request(new URL(path, url)), { ASSETS: { fetch: async () => new Response('ok') } });
    assert.equal(res.status, path === '/data-private.json' ? 404 : 200);
  }
});
