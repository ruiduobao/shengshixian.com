/*
 * Feature-patch active version UI/cache regressions (independent candidate).
 * Synthetic fixtures only; relative imports; no network/browser/D samples.
 * Covers:
 *  1. Home geometry cache does not reuse old geometry when rootVersion changes
 *     for the same year/scope (targeted geometry patch activation).
 *  2. Atlas component-level native province batch cache is rootVersion-isolated,
 *     so same year/level/province under a new root cannot show old geometry.
 *  3. geo.buildScene geometry cache honors geometryVersion (rootVersion) for
 *     same-reference geometry and new-reference patch replacements; Atlas wires
 *     rootVersion into buildScene for MapCanvas items.
 *  4. immutable full-scope browser cache keys stay isolated per rootVersion.
 * Run: node --test qa/test_feature_patch_active_version_ui_cache.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { buildScene } from '../src/atlas/geo.js';
import { requestNativeImmutable } from '../src/atlas/immutable-fullscope-cache.js';
import * as drilldown from '../src/atlas/drilldown.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = 'a'.repeat(64);
const ROOT2 = 'b'.repeat(64);
const encoder = new TextEncoder();
const sha = (s) => createHash('sha256').update(s).digest('hex');

function waitFor(predicate, label = 'condition', timeoutMs = 1500) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${label}`);
    return new Promise((resolve) => setTimeout(resolve, 1)).then(() => waitFor(predicate, label, timeoutMs));
  }
  return Promise.resolve();
}

function makeCounts(year = 1999, rootVersion = ROOT) {
  return {
    ok: true, year: Number(year), rootVersion,
    province: 35, prefecture: 347, county: 2871, total: 35 + 347 + 2871,
    catalogueOnly: { province: 0, prefecture: 0, county: 0, total: 0 },
    scope000000: { province: 1, prefecture: 1, county: 1, total: 3 },
  };
}

function homeFeature(year = 1999, rootVersion = ROOT) {
  const wide = rootVersion === ROOT2;
  const east = wide ? 119 : 117;
  return {
    type: 'Feature',
    properties: {
      featureId: `prov-${rootVersion === ROOT2 ? 'b' : 'a'}`,
      code: '110000', name: `合成省-${rootVersion === ROOT2 ? 'B' : 'A'}`,
      level: 'province', provinceCode: '110000', provinceName: '合成省',
      year, kind: '省',
    },
    geometry: {
      type: 'Polygon',
      coordinates: [[[115, 39], [east, 39], [east, 41], [115, 41], [115, 39]]],
    },
  };
}

function createHome({ state }) {
  const source = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('Home.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const fetchCalls = [];
  const lifecycle = { mounted: [], unmounted: [] };
  const host = {
    ref, computed,
    watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    AbortController,
    setTimeout, clearTimeout, console, URL, URLSearchParams,
    fetchNativeLevelCounts: async (value, signal) => {
      fetchCalls.push(`counts:${Number(value)}`);
      return makeCounts(Number(value), state.root);
    },
    fetch: async (url) => {
      const u = new URL(url, 'http://localhost');
      fetchCalls.push(`${u.pathname}${u.search}`);
      if (u.pathname === '/api/files') {
        return {
          ok: true,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? 'native' : '') },
          async json() {
            return {
              precision: 'native',
              files: [{ year: 1999, formats: { gpkg: { size: 1 } } }],
              scope: { availableYears: [1999] },
            };
          },
        };
      }
      if (u.pathname === '/api/features') {
        const year = Number(u.searchParams.get('year'));
        return {
          ok: true,
          headers: {
            get: (name) => (String(name).toLowerCase() === 'x-ctamap-root-version' ? state.root : ''),
          },
          async json() {
            return {
              type: 'FeatureCollection',
              rootVersion: state.root,
              features: [homeFeature(year, state.root)],
            };
          },
        };
      }
      throw new Error(`unexpected fetch ${u.pathname}${u.search}`);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__home = {
    loadYear, loadNativeStats, loadDownloadContract,
    state: { year, features, loading, error, count, stats },
    helpers: {
      featureCacheKey: typeof featureCacheKey === 'function' ? featureCacheKey : null,
      activeRootVersion: () => (typeof activeRootVersion === 'string' ? activeRootVersion : ''),
      cacheKeys: () => [...cache.keys()],
      cacheSize: () => cache.size,
    },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' });
  return { api: context.__home, state: context.__home.state, fetchCalls };
}

test('Home same-year revisit after rootVersion switch refetches geometry and never reuses old path', async () => {
  const server = { root: ROOT };
  const home = createHome({ state: server });
  const featureFetches = (year) => home.fetchCalls.filter((entry) => entry.startsWith(`/api/features?year=${year}`)).length;

  await home.api.loadYear(1999);
  await waitFor(() => !home.state.loading.value, 'Home 1999 first load');
  const pathA = home.state.features.value[0].path;
  assert.equal(home.state.features.value[0].name, '合成省-A');
  assert.equal(featureFetches(1999), 1);

  home.state.year.value = 2000;
  await home.api.loadYear(2000);
  await waitFor(() => !home.state.loading.value, 'Home 2000 load');
  assert.equal(home.state.features.value[0].name, '合成省-A');
  assert.equal(featureFetches(2000), 1);

  // Same-root cache reuse on the same year must still work (no extra fetch).
  home.state.year.value = 1999;
  await home.api.loadYear(1999);
  await waitFor(() => !home.state.loading.value, 'Home 1999 same-root revisit');
  assert.equal(home.state.features.value[0].path, pathA);
  assert.equal(featureFetches(1999), 1, 'same root/year should reuse cached geometry');

  // Targeted geometry patch activates a new composite rootVersion.
  server.root = ROOT2;
  home.state.year.value = 2000;
  await home.api.loadYear(2000);
  await waitFor(() => !home.state.loading.value, 'Home 2000 after root switch');
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.notEqual(home.state.features.value[0].path, pathA);
  assert.equal(featureFetches(2000), 2, 'new root must not reuse old-year cached geometry');

  home.state.year.value = 1999;
  await home.api.loadYear(1999);
  await waitFor(() => !home.state.loading.value, 'Home 1999 after root switch');
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.notEqual(home.state.features.value[0].path, pathA, 'same-year revisit under new root must not show old geometry');
  assert.equal(featureFetches(1999), 2);
  assert.equal(home.api.helpers.activeRootVersion(), ROOT2);
  assert.equal(home.api.helpers.featureCacheKey(1999), `${ROOT2}|1999`);
});

function atlasMeta(rootVersion) {
  return {
    ok: true, rootVersion, scope: 'native-test',
    fullCoverage: false, partial: true, previewOnly: false,
    coverage: {
      mode: 'phase', years: [1999], levels: ['province', 'prefecture', 'county'],
      provinces: ['110000'], complete: false, fullCoverage: false, notNationwide: true,
    },
    overlay: null,
  };
}

function countyFeature(provinceCode, rootVersion) {
  const wide = rootVersion === ROOT2;
  const east = wide ? 119 : 117;
  const props = {
    featureId: `county-${provinceCode}`,
    code: provinceCode, name: `合成县-${wide ? 'B' : 'A'}`,
    level: 'county', provinceCode, provinceName: '合成省', year: 1999, kind: '县',
  };
  return {
    type: 'Feature',
    featureId: props.featureId,
    code: props.code,
    name: props.name,
    level: 'county',
    provinceCode,
    provinceName: '合成省',
    year: 1999,
    kind: '县',
    properties: props,
    geometry: {
      type: 'Polygon',
      coordinates: [[[115, 39], [east, 39], [east, 41], [115, 41], [115, 39]]],
    },
  };
}

function createAtlasBatchHarness(server) {
  const source = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('Atlas.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const loc = { pathname: '/atlas/', search: '?year=1999&level=province' };
  const location = {
    get pathname() { return loc.pathname; }, get search() { return loc.search; },
    get origin() { return 'http://localhost'; }, get href() { return `http://localhost${loc.pathname}${loc.search}`; },
  };
  const windowMock = {
    location,
    history: { state: null, replaceState() {} },
    addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true; }, setTimeout, clearTimeout,
  };
  const calls = [];
  const lifecycle = { mounted: [], unmounted: [] };
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const host = {
    ref, computed, watch: () => {}, nextTick: () => Promise.resolve(),
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    window: windowMock, URL, URLSearchParams, AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    setTimeout, clearTimeout, console,
    FALLBACK_YEARS: [1999],
    fetchCatalog: async () => ({
      year: 1999, sourceYear: 1999, inherited: false,
      levels: { province: [{ code: '110000', name: '合成省', count: 1, bbox: [114, 38, 118, 42] }] },
    }),
    fetchReviews: async () => [],
    fetchYears: async () => [1999],
    fetchNativeLevelCounts: async (year) => makeCounts(Number(year), server.root),
    prepareNativeFeatures: async () => atlasMeta(server.root),
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: () => [1999],
    nativeAllowsCompleteScopeAll: () => false,
    qualityNotices: () => [],
    ...drilldown,
    buildScene: () => ({ bbox: null, items: [], pointCount: 0 }),
    project: () => [0, 0],
    geometryGate: () => false, isGeometryProposal: () => false, looksLikeGeometry: () => false, proposalFeatureId: () => '',
    fetchNativeFeatures: async (params = {}) => {
      const rec = {
        year: Number(params.year), level: String(params.level),
        province: String(params.province), root: server.root,
      };
      calls.push(rec);
      const feature = countyFeature(rec.province, rec.root);
      const meta = atlasMeta(rec.root);
      return {
        year: rec.year, level: rec.level, province: rec.province,
        features: [feature], precision: 'native', reviewedOverlay: null,
        catalogueOnlyIds: [], warnings: [], historicalReference: false,
        precisionNote: '', rejected: false,
        ...meta,
      };
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    fetchNativeProvinceBatch,
    state: { nativeContract },
    helpers: { cacheKeys: () => [...nativeProvinceCache.keys()], cacheSize: () => nativeProvinceCache.size },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' });
  return { api: context.__atlas, state: context.__atlas.state, calls };
}

test('Atlas native province batch component cache is rootVersion-isolated (same year/level/province)', async () => {
  const server = { root: ROOT };
  const app = createAtlasBatchHarness(server);
  app.state.nativeContract.value = atlasMeta(ROOT);

  const a1 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 1);
  assert.equal(a1.results[0].result.features[0].name, '合成县-A');
  assert.equal(a1.results[0].result.rootVersion, ROOT);
  assert.equal(app.api.helpers.cacheSize(), 1);

  // Same root revisit uses the component cache.
  const a2 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 1, 'same root must reuse component batch cache');
  assert.equal(a2.results[0].result.features[0].name, '合成县-A');

  // Targeted geometry patch activates ROOT2; same scope must refetch, not reuse old geometry.
  server.root = ROOT2;
  app.state.nativeContract.value = atlasMeta(ROOT2);
  const b1 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 2, 'new root must not reuse old-root province cache');
  assert.equal(b1.results[0].result.features[0].name, '合成县-B');
  assert.equal(b1.results[0].result.rootVersion, ROOT2);
  assert.equal(b1.results[0].result.features[0].geometry.coordinates[0][1][0], 119);
  assert.deepEqual([...app.api.helpers.cacheKeys()], [`${ROOT2}|1999|county|110000`]);

  const b2 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 2, 'new root cache should reuse only its own root entry');
  assert.equal(b2.results[0].result.features[0].name, '合成县-B');

  // Switching back to the older root also refetches (old-root entry was cleared, not resurrected stale).
  server.root = ROOT;
  app.state.nativeContract.value = atlasMeta(ROOT);
  const a3 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 3);
  assert.equal(a3.results[0].result.features[0].name, '合成县-A');
  assert.deepEqual([...app.api.helpers.cacheKeys()], [`${ROOT}|1999|county|110000`]);
});

test('geo.buildScene geometry cache honors rootVersion for same-reference and new-reference patch geometry', () => {
  const geometry = {
    type: 'Polygon',
    coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]],
  };
  const feature = { featureId: 'f1', level: 'province', name: '合成省', geometry };

  const sceneRootA = buildScene([feature], { precision: 'native', geometryVersion: ROOT });
  const pathRootA = sceneRootA.items[0].d;
  const bboxRootA = sceneRootA.items[0].bbox.join(',');

  // Normal feature patch replacement: new Feature + new geometry reference.
  const nextGeometry = {
    type: 'Polygon',
    coordinates: [[[115, 39], [119, 39], [119, 41], [115, 41], [115, 39]]],
  };
  const replaced = { ...feature, geometry: nextGeometry };
  const sceneReplaced = buildScene([replaced], { precision: 'native', geometryVersion: ROOT });
  assert.notEqual(sceneReplaced.items[0].d, pathRootA);
  const freshReplaced = buildScene([replaced], { precision: 'native', cache: false });
  assert.equal(sceneReplaced.items[0].d, freshReplaced.items[0].d);

  // Pathological same-reference rewrite: geometryVersion (rootVersion) change must not return old cached path/bbox.
  geometry.coordinates = [[[115, 39], [121, 39], [121, 41], [115, 41], [115, 39]]];
  const sceneRootB = buildScene([feature], { precision: 'native', geometryVersion: ROOT2 });
  const freshRootB = buildScene([feature], { precision: 'native', cache: false });
  assert.notEqual(sceneRootB.items[0].d, pathRootA);
  assert.equal(sceneRootB.items[0].d, freshRootB.items[0].d);
  assert.notEqual(sceneRootB.items[0].bbox.join(','), bboxRootA, 'bbox must recompute on rootVersion change');
});

test('Atlas wires native contract rootVersion into buildScene and Home cache keys; MapCanvas stays props-driven', () => {
  const atlas = fs.readFileSync(path.join(HERE, '..', 'src', 'views', 'Atlas.vue'), 'utf8');
  const home = fs.readFileSync(path.join(HERE, '..', 'src', 'views', 'Home.vue'), 'utf8');
  const canvas = fs.readFileSync(path.join(HERE, '..', 'src', 'atlas', 'MapCanvas.vue'), 'utf8');
  const geo = fs.readFileSync(path.join(HERE, '..', 'src', 'atlas', 'geo.js'), 'utf8');
  const cache = fs.readFileSync(path.join(HERE, '..', 'src', 'atlas', 'immutable-fullscope-cache.js'), 'utf8');

  assert.match(atlas, /geometryVersion:\s*typeof nativeContract\.value\?\.rootVersion === 'string'/);
  assert.match(atlas, /nativeProvinceCache\.delete\(key\)/);
  assert.match(home, /function syncFeatureCacheRoot/);
  assert.match(home, /featureCacheKey\(value\)/);
  assert.match(home, /syncFeatureCacheRoot\(data\.rootVersion\)/);
  assert.match(geo, /geometryVersion/);
  assert.match(geo, /const resultKey = `\$\{geometryVersion\}\|/);
  assert.match(cache, /const segments = \[\s*SCHEMA,\s*rootVersion,/);
  // MapCanvas must not keep a persistent geometry/item cache that could bypass props updates.
  assert.equal(/details\s*=\s*new Map|featureCache|itemCache|geometryCache/.test(canvas), false);
  assert.doesNotMatch(canvas, /rootVersion/);
});

class FakeCacheStore {
  constructor() { this.map = new Map(); }
  async match(request) {
    const url = typeof request === 'string' ? request : request.url;
    const entry = this.map.get(url);
    if (!entry) return undefined;
    return new Response(entry.body.slice(), { status: 200, headers: entry.headers });
  }
  async put(request, response) {
    const url = typeof request === 'string' ? request : request.url;
    const body = new Uint8Array(await response.arrayBuffer());
    this.map.set(url, { body, headers: new Headers(response.headers) });
  }
  async delete(request) {
    const url = typeof request === 'string' ? request : request.url;
    return this.map.delete(url);
  }
  async keys() { return [...this.map.keys()].map((url) => new Request(url, { method: 'GET' })); }
}

test('immutable full-scope cache keeps rootVersion keys isolated on root switch', async () => {
  const store = new FakeCacheStore();
  globalThis.caches = { open: async () => store };
  const rev = (root) => `${root}.${'c'.repeat(64)}.${'d'.repeat(64)}.${'e'.repeat(64)}.1999.province.all.rev:0`;
  const bodyOf = (root) => JSON.stringify({
    type: 'FeatureCollection', precision: 'native', rootVersion: root,
    features: [homeFeature(1999, root)], catalogueOnlyIds: [],
    scope: 'native-test', fullCoverage: false, partial: true, previewOnly: false,
    coverage: atlasMeta(root).coverage, overlay: null,
  });
  const makeFetch = (root, seen) => async (_url, init) => {
    seen.push(init?.headers?.['If-None-Match'] || '');
    return new Response(bodyOf(root), {
      status: 200,
      headers: { 'Content-Type': 'application/json', 'X-CTAmap-Root-Version': root, 'X-CTAmap-Immutable-Revision': rev(root) },
    });
  };
  const params = (root) => ({ year: 1999, level: 'province', province: 'all', rootVersion: root, anonymous: true });

  const seenA = [];
  const a = await requestNativeImmutable({ url: '/api/native-features?year=1999&level=province&province=all', params: params(ROOT), fetchImpl: makeFetch(ROOT, seenA) });
  assert.equal(a.rootVersion, ROOT);
  assert.equal(store.map.size, 1);
  assert.equal(seenA[0], '');

  const seenB = [];
  const b = await requestNativeImmutable({ url: '/api/native-features?year=1999&level=province&province=all', params: params(ROOT2), fetchImpl: makeFetch(ROOT2, seenB) });
  assert.equal(b.rootVersion, ROOT2);
  assert.equal(seenB[0], '', 'root switch must not send old root revision as If-None-Match');
  assert.equal(store.map.size, 2);
  assert.equal(store.map.has(`https://www.shengshixian.com/__ctamap_immutable_fullscope/ctamap-native-immutable-fullscope-v2/${ROOT}/1999/province/all`), true);
  assert.equal(store.map.has(`https://www.shengshixian.com/__ctamap_immutable_fullscope/ctamap-native-immutable-fullscope-v2/${ROOT2}/1999/province/all`), true);
  assert.notEqual(sha(bodyOf(ROOT)), sha(bodyOf(ROOT2)));
  assert.equal(encoder.encode(JSON.stringify(b)).byteLength > 0, true);
});
